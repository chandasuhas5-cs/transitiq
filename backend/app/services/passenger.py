"""Passenger-facing services: RouteEscape planner, bookings, BusPulse and alerts."""
from __future__ import annotations

import re
import secrets
from collections import defaultdict
from datetime import timedelta
from functools import lru_cache

from app.algorithms.smart_transit_dispatch import Booking as EngineBooking, BookingStatus
from app.database.db import get_conn, iso, one, rows, transaction, utcnow
from app.services import dispatch_service, network, queue_model

TRANSFER_PENALTY_MINS = 5.0  # assumption: walking/transfer overhead


def _place(name: str) -> str:
    """'Pearl Layout 2' / 'CBT 5' -> 'pearl layout' / 'cbt' (GTFS numbers platforms/sides of one place)."""
    return re.sub(r"\s+\d+$", "", name.strip().lower())


@lru_cache(maxsize=1)
def _places() -> dict[str, set[str]]:
    out: dict[str, set[str]] = defaultdict(set)
    for s in network.all_stops():
        out[_place(s["name"])].add(s["stop_id"])
    return out


def _names_to_ids(stop_id: str) -> set[str]:
    """All platforms/sides of the same named place, within 600 m of the chosen stop."""
    idx = network.stop_index()
    me = idx[stop_id]
    return {sid for sid in _places()[_place(me["name"])]
            if network.haversine_km(me["lat"], me["lon"], idx[sid]["lat"], idx[sid]["lon"]) <= 0.6}


def _route_conditions() -> dict[str, dict]:
    system, _ = dispatch_service.build_system()
    return {r["route_id"]: r for r in dispatch_service.route_snapshot(system)}


def plan_journey(origin: str, destination: str, max_results: int = 6) -> dict:
    idx = network.stop_index()
    if origin not in idx or destination not in idx:
        raise LookupError("Unknown stop")
    o_ids, d_ids = _names_to_ids(origin), _names_to_ids(destination)
    tph = network.trips_per_hour(network.service_day())
    hour = network.now_local().hour
    cond = _route_conditions()

    def wait(rid: str) -> float:
        n = tph.get((rid, hour), 0)
        return 30.0 if n == 0 else 60 / n / 2

    def leg(rid: str, a: int, b: int) -> dict:
        st = network.route_stops(rid)
        r = network.route_map()[rid]
        c = cond.get(rid, {})
        return {"route_id": rid, "route": r["short_name"], "name": r["long_name"],
                "from": st[a]["name"], "from_stop_id": st[a]["stop_id"], "to": st[b]["name"], "to_stop_id": st[b]["stop_id"],
                "ride_mins": round((st[b]["offset_sec"] - st[a]["offset_sec"]) / 60, 1), "stops": b - a,
                "wait_mins": round(wait(rid), 1), "load_factor": c.get("load_factor"),
                "crowding": "Extreme" if (c.get("load_factor") or 0) > 1.05 else "High" if (c.get("load_factor") or 0) > 0.9
                else "Moderate" if (c.get("load_factor") or 0) > 0.6 else "Low",
                "trips_this_hour": tph.get((rid, hour), 0)}

    # stop positions per route
    pos: dict[str, dict[str, int]] = {}
    for rid in network.route_map():
        pos[rid] = {}
        for i, s in enumerate(network.route_stops(rid)):
            pos[rid].setdefault(s["stop_id"], i)

    options = []
    origin_routes = [(rid, min(p[s] for s in o_ids if s in p)) for rid, p in pos.items() if o_ids & p.keys()]
    for rid, a in origin_routes:
        b = [p for s, p in pos[rid].items() if s in d_ids and p > a]
        if b:
            options.append([leg(rid, a, min(b))])
    if len(options) < 3:  # one-transfer itineraries
        dest_routes = {rid: max(p[s] for s in d_ids if s in p) for rid, p in pos.items() if d_ids & p.keys()}
        for r1, a in origin_routes:
            seq1 = network.route_stops(r1)
            for i in range(a + 1, len(seq1)):
                t_ids = _names_to_ids(seq1[i]["stop_id"])
                for r2, bpos in dest_routes.items():
                    if r2 == r1:
                        continue
                    tpos = [pos[r2][s] for s in t_ids if s in pos[r2] and pos[r2][s] < bpos]
                    if tpos:
                        options.append([leg(r1, a, i), leg(r2, min(tpos), bpos)])
                if len(options) > 400:
                    break
    scored = []
    seen = set()
    for legs in options:
        key = tuple(l["route_id"] for l in legs)
        if key in seen:
            continue
        seen.add(key)
        total_wait = sum(l["wait_mins"] for l in legs)
        ride = sum(l["ride_mins"] for l in legs)
        crowd = max((l["load_factor"] or 0) for l in legs)
        total = ride + total_wait + TRANSFER_PENALTY_MINS * (len(legs) - 1)
        # crowding penalty: minutes of perceived cost (assumption)
        score = total + max(0, crowd - 0.9) * 30
        scored.append({"legs": legs, "transfers": len(legs) - 1, "ride_mins": round(ride, 1),
                       "wait_mins": round(total_wait, 1), "total_mins": round(total, 1),
                       "peak_load_factor": round(crowd, 2), "score": round(score, 1)})
    scored.sort(key=lambda x: (x["score"], x["transfers"]))
    scored = scored[:max_results]
    explanation = None
    if scored:
        best = scored[0]
        fastest = min(scored, key=lambda x: x["total_mins"])
        if best is not fastest:
            explanation = (f"Recommended option takes {best['total_mins'] - fastest['total_mins']:.0f} min longer than the "
                           f"fastest, but avoids crowding (peak load {best['peak_load_factor']:.0%} vs "
                           f"{fastest['peak_load_factor']:.0%}).")
        else:
            explanation = "Recommended option is both the fastest and the least crowded of the alternatives found."
    return {"origin": idx[origin]["name"], "destination": idx[destination]["name"], "options": scored,
            "explanation": explanation,
            "data_label": "Times: SCHEDULED (GTFS). Waits and crowding: ESTIMATED."}


# ------------------------------------------------------------------ bookings
def create_booking(user_id: int, route_id: str, origin: str, destination: str) -> dict:
    stops = network.route_stops(route_id)
    if not stops:
        raise LookupError("Unknown route")
    seq = {s["stop_id"]: s["seq"] for s in stops}
    if origin not in seq or destination not in seq or seq[origin] >= seq[destination]:
        raise ValueError("Origin must come before destination on this route")
    with get_conn() as conn, transaction(conn):
        active = one(conn, "SELECT COUNT(*) c FROM bookings WHERE user_id=? AND status IN ('Booked','Waiting')", (user_id,))["c"]
        if active >= 5:
            raise ValueError("You can hold at most 5 active bookings")
        fare = (one(conn, "SELECT ticket_fare FROM route_operations WHERE route_id=?", (route_id,)) or {"ticket_fare": 20.0})["ticket_fare"]
        bid = "BK-" + secrets.token_hex(4).upper()
        conn.execute("INSERT INTO bookings VALUES (?,?,?,?,?,?,?,?, 'USER')",
                     (bid, user_id, route_id, origin, destination, fare, "Booked", iso()))
    return {"booking_id": bid, "route_id": route_id, "fare_paid": fare, "status": "Booked"}


def list_bookings(user_id: int) -> list[dict]:
    with get_conn() as conn:
        return rows(conn, """SELECT b.*, r.short_name, so.name AS origin_name, sd.name AS destination_name
                             FROM bookings b JOIN routes r USING(route_id)
                             JOIN stops so ON so.stop_id=b.origin_stop JOIN stops sd ON sd.stop_id=b.destination_stop
                             WHERE b.user_id=? ORDER BY b.created_at DESC LIMIT 50""", (user_id,))


def change_booking_status(user_id: int, booking_id: str, new_status: str) -> dict:
    """Ownership enforced in SQL; transition validated by the dispatch engine's Booking model."""
    with get_conn() as conn, transaction(conn):
        b = one(conn, "SELECT * FROM bookings WHERE booking_id=? AND user_id=?", (booking_id, user_id))
        if not b:
            raise LookupError("Booking not found")
        eb = EngineBooking(b["booking_id"], str(user_id), b["route_id"], b["origin_stop"], b["destination_stop"],
                           b["fare_paid"], _status=BookingStatus(b["status"]))
        eb.update_status(new_status)
        conn.execute("UPDATE bookings SET status=? WHERE booking_id=?", (eb.status.value, booking_id))
    return {"booking_id": booking_id, "status": eb.status.value}


# ------------------------------------------------------------------ BusPulse & alerts
def bus_pulse(stop_id: str) -> dict:
    arrivals = network.scheduled_arrivals(stop_id, limit=8)
    cond = _route_conditions()
    from app.services import demand
    now = network.now_local()
    out = []
    for a in arrivals:
        c = cond.get(a["route_id"], {})
        lf = c.get("load_factor") or 0.0
        cap = round(c["capacity"] / c["buses"]) if c.get("buses") else 60
        hour = (a["departure_sec"] // 3600) % 24
        if hour != now.hour and c.get("capacity"):
            # later departures: that hour's forecast, not the current hour's reports
            lf = demand.historical_demand(a["route_id"], now.weekday(), hour) / c["capacity"]
        onboard = min(cap, round(lf * cap))
        out.append({**a, "capacity": cap, "estimated_onboard": onboard,
                    "estimated_seats_free": queue_model.available_capacity(onboard, cap),
                    "occupancy_pct": round(queue_model.occupancy_pct(onboard, cap)),
                    "crowd_level": "Extreme" if lf > 1.05 else "High" if lf > 0.9 else "Moderate" if lf > 0.6 else "Low",
                    "occupancy_label": "ESTIMATED (no live occupancy feed)", "position_label": "SCHEDULED, not live GPS"})
    return {"stop": network.stop_index()[stop_id], "arrivals": out}


def alerts_for(user_id: int) -> list[dict]:
    with get_conn() as conn:
        since = iso(utcnow() - timedelta(hours=24))
        stored = rows(conn, """SELECT id, route_id, stop_id, kind, message, created_at FROM alerts
                               WHERE (user_id=? AND kind <> 'relief_dispatch')
                                  OR (user_id IS NULL AND kind IN ('service_delay','stop_notice'))
                                  OR (user_id IS NULL AND kind = 'relief_dispatch' AND created_at >= ?)
                               ORDER BY id DESC LIMIT 30""", (user_id, since))
        booked = rows(conn, "SELECT DISTINCT route_id, origin_stop FROM bookings WHERE user_id=? AND status IN ('Booked','Waiting')",
                      (user_id,))
    live: list[dict] = []
    if booked:
        cond = _route_conditions()
        for b in booked:
            c = cond.get(b["route_id"])
            if not c:
                continue
            name = network.route_map()[b["route_id"]]["short_name"]
            if (c["load_factor"] or 0) > 1.0:
                live.append({"kind": "bus_full", "route_id": b["route_id"],
                             "message": f"Route {name} is likely to be full this hour (est. load {c['load_factor']:.0%})."})
            elif c["overcrowded"]:
                live.append({"kind": "high_crowding", "route_id": b["route_id"],
                             "message": f"High crowding expected on route {name}."})
            if c["overcrowded"]:
                alt = [r for r in network.routes_at_stop(b["origin_stop"]) if r != b["route_id"]
                       and cond.get(r) and not cond[r]["overcrowded"]]
                if alt:
                    live.append({"kind": "alternative", "route_id": alt[0],
                                 "message": f"Less crowded alternative from your stop: route {network.route_map()[alt[0]]['short_name']}."})
    for a in live:
        a["data_label"] = "ESTIMATED"
    return live + stored


def broadcast_alert(kind: str, message: str, route_id: str | None, stop_id: str | None) -> None:
    if kind not in ("service_delay", "stop_notice"):
        raise ValueError("Unknown alert type")
    if not 3 <= len(message) <= 300:
        raise ValueError("Message must be 3–300 characters")
    with get_conn() as conn:
        conn.execute("INSERT INTO alerts (user_id, route_id, stop_id, kind, message, created_at) VALUES (NULL,?,?,?,?,?)",
                     (route_id, stop_id, kind, message, iso()))


def crowd_overview() -> dict:
    """Route-level and stop-level crowd status for the Crowd Radar."""
    from app.services import demand
    system, _ = dispatch_service.build_system()
    routes = dispatch_service.route_snapshot(system)
    stops = {sid: sc.as_dict() for sid, sc in demand.crowd_by_stop().items()}
    stop_status: dict[str, float] = defaultdict(float)
    for r in routes:
        if r["load_factor"]:
            for s in network.route_stops(r["route_id"]):
                stop_status[s["stop_id"]] = max(stop_status[s["stop_id"]], r["load_factor"])
    return {"routes": routes, "stop_reports": stops,
            "stop_load": {k: round(v, 2) for k, v in stop_status.items()},
            "alerts": [r for r in routes if r["overcrowded"]][:25]}
