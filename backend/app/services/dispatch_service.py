"""Adapter between the persisted state (SQLite) and the standalone dispatch engine.

All scheduling decisions are made by app.algorithms.smart_transit_dispatch; this module only builds a
snapshot TransitSystem, calls the engine, and persists results.
"""
from __future__ import annotations

import json
import threading
from dataclasses import asdict
from datetime import datetime

from app.algorithms.smart_transit_dispatch import (
    Bus, BusStatus, DispatchAction, DispatchRecommendation, OperatorRole, Route, TransitOperator, TransitSystem,
)
from app.database.db import get_conn, iso, rows, transaction
from app.services import app_settings, audit, demand, network

WINDOW_MINS = 60  # each engine "operating window" is one service hour
_lock = threading.Lock()


def build_system(when: datetime | None = None) -> tuple[TransitSystem, dict[str, dict]]:
    cfg = app_settings.get_all()
    preds = demand.predict_all(when)
    system = TransitSystem(cfg["crowding_threshold"], cfg["underutilisation_threshold"])
    with get_conn() as conn:
        ops = {r["route_id"]: r for r in rows(conn, "SELECT route_id, ticket_fare FROM route_operations")}
        buses = rows(conn, "SELECT * FROM buses ORDER BY bus_id")
        bookings = rows(conn, "SELECT booking_id, user_id, route_id, origin_stop, destination_stop FROM bookings "
                              "WHERE status IN ('Booked','Waiting','Boarded')")
    with_buses = {b["assigned_route_id"] for b in buses if b["assigned_route_id"]}
    routes = network.route_map()
    for rid, r in routes.items():
        p = preds.get(rid, {}).get("estimated_demand", 0)
        if p <= 0 and rid not in with_buses:
            continue
        stops = [s["stop_id"] for s in network.route_stops(rid)]
        fare = ops.get(rid, {}).get("ticket_fare", 20.0)
        system.add_route(Route(rid, f"{r['short_name']} {r['long_name'] or ''}".strip(), stops, WINDOW_MINS, fare,
                               baseline_demand=p))
    sys_routes = system.routes
    for b in buses:
        bus = system.add_bus(Bus(b["bus_id"], b["capacity"], b["operating_cost_per_trip"]))
        status, rid = BusStatus(b["status"]), b["assigned_route_id"]
        if status in (BusStatus.ASSIGNED, BusStatus.RELIEF_DISPATCH) and rid in sys_routes:
            system.assign_bus(bus.bus_id, rid, is_relief=status is BusStatus.RELIEF_DISPATCH)
        elif status is BusStatus.MAINTENANCE:
            bus.enter_maintenance()
        elif status is BusStatus.RETIRED:
            bus.retire()
    for bk in bookings:
        if bk["route_id"] in sys_routes:
            system.register_booking(str(bk["user_id"]), bk["route_id"], bk["origin_stop"], bk["destination_stop"],
                                    booking_id=bk["booking_id"])
    return system, preds


def route_snapshot(system: TransitSystem) -> list[dict]:
    out = []
    for r in system.routes.values():
        lf = r.load_factor()
        out.append({"route_id": r.route_id, "name": r.name, "demand": r.passenger_demand, "capacity": r.total_capacity(),
                    "buses": r.bus_count, "load_factor": None if lf == float("inf") else round(lf, 3),
                    "overcrowded": r.is_overcrowded(system.crowding_threshold),
                    "avg_wait_mins": round(r.estimate_avg_wait_time(), 1), "overflow": r.overflow(),
                    "data_label": "ESTIMATED"})
    return sorted(out, key=lambda x: -(x["load_factor"] or 99))


def _rec_dict(rec: DispatchRecommendation, system: TransitSystem) -> dict:
    d = asdict(rec)
    d["action"] = rec.action.value
    d["route_name"] = system.routes[rec.route_id].name
    if rec.bus_id:
        stops = network.route_stops(rec.route_id)
        d["first_stop"] = stops[0]["name"] if stops else None
    return d


def recommendations(when: datetime | None = None) -> dict:
    system, _ = build_system(when)
    recs = system.recommend_additional_trips()
    return {"recommendations": [_rec_dict(r, system) for r in recs if r.action is DispatchAction.ADD_TRIP],
            "fleet_shortages": [_rec_dict(r, system) for r in recs if r.action is DispatchAction.FLEET_SHORTAGE],
            "free_buses": [b.bus_id for b in system.fleet.values() if b.is_available()],
            "thresholds": {"crowding": system.crowding_threshold, "underutilisation": system.underutilisation_threshold},
            "data_label": "ESTIMATED — requires operator approval before any dispatch"}


def _persist_bus(conn, bus: Bus) -> None:
    conn.execute("UPDATE buses SET status=?, assigned_route_id=? WHERE bus_id=?",
                 (bus.status.value, bus.assigned_route_id, bus.bus_id))


def approve(user: dict, route_id: str, bus_id: str) -> dict:
    """Server recomputes the recommendation; the client never supplies the numbers."""
    role = OperatorRole.ADMIN if "admin" in user["roles"] else OperatorRole.OPERATOR
    operator = TransitOperator(str(user["id"]), user["name"], role)
    with _lock:
        system, _ = build_system()
        recs = [r for r in system.recommend_additional_trips()
                if r.action is DispatchAction.ADD_TRIP and r.route_id == route_id and r.bus_id == bus_id]
        if not recs:
            raise LookupError("This recommendation is no longer valid. Refresh recommendations.")
        rec = recs[0]
        bus = operator.approve_dispatch(system, rec)
        route = system.routes[route_id]
        with get_conn() as conn, transaction(conn):
            _persist_bus(conn, bus)
            conn.execute("INSERT INTO dispatch_history (at, route_id, bus_id, approved_by, extra_passengers, "
                         "wait_saved_mins, net_gain, recommendation_json) VALUES (?,?,?,?,?,?,?,?)",
                         (iso(), route_id, bus_id, user["id"], rec.extra_passengers_served, rec.wait_time_saved_mins,
                          rec.net_gain, json.dumps(_rec_dict(rec, system))))
            conn.execute("INSERT INTO allocation_history (at, bus_id, route_id, action, actor_user_id, detail_json) "
                         "VALUES (?,?,?,?,?,?)", (iso(), bus_id, route_id, "relief_dispatch", user["id"], None))
            msg = (f"Relief bus added on {route.name}: expected wait now about "
                   f"{route.estimate_avg_wait_time():.0f} min.")
            affected = {r["user_id"] for r in rows(conn, "SELECT DISTINCT user_id FROM bookings WHERE route_id=? AND "
                                                         "status IN ('Booked','Waiting','Boarded')", (route_id,))}
            conn.execute("INSERT INTO alerts (user_id, route_id, kind, message, created_at) VALUES (NULL,?,?,?,?)",
                         (route_id, "relief_dispatch", msg, iso()))
            conn.executemany("INSERT INTO alerts (user_id, route_id, kind, message, created_at) VALUES (?,?,?,?,?)",
                             [(u, route_id, "relief_dispatch", msg, iso()) for u in affected])
    audit.log(user, "dispatch.approve", f"{route_id}/{bus_id}", {"net_gain": rec.net_gain})
    return {"dispatched": bus_id, "route_id": route_id, "status": bus.status.value,
            "new_wait_mins": round(route.estimate_avg_wait_time(), 1), "passengers_alerted": len(affected)}


def optimize(user: dict | None, apply: bool) -> dict:
    with _lock:
        system, _ = build_system()
        before = {b.bus_id: (b.status, b.assigned_route_id) for b in system.fleet.values()}
        released = system.rebalance_fleet()
        allocated = system.allocate_buses()
        changed = [b for b in system.fleet.values() if before[b.bus_id] != (b.status, b.assigned_route_id)]
        if apply and changed:
            with get_conn() as conn, transaction(conn):
                for b in changed:
                    _persist_bus(conn, b)
                    conn.execute("INSERT INTO allocation_history (at, bus_id, route_id, action, actor_user_id) VALUES (?,?,?,?,?)",
                                 (iso(), b.bus_id, b.assigned_route_id, "optimize", user["id"] if user else None))
    if apply and user:
        audit.log(user, "fleet.optimize", None, {"released": len(released), "allocated": len(allocated)})
    return {"applied": apply, "released": [{"bus_id": b, "from_route": r} for b, r in released],
            "allocated": [{"bus_id": b, "to_route": r} for b, r in allocated],
            "data_label": "ESTIMATED"}


def release_bus(user: dict, bus_id: str) -> dict:
    with _lock:
        system, _ = build_system()
        if bus_id not in system.fleet:
            raise LookupError("Unknown bus")
        bus = system.fleet[bus_id]
        prev = bus.assigned_route_id
        system.release_bus(bus_id)
        with get_conn() as conn, transaction(conn):
            _persist_bus(conn, bus)
            conn.execute("INSERT INTO allocation_history (at, bus_id, route_id, action, actor_user_id) VALUES (?,?,?,?,?)",
                         (iso(), bus_id, prev, "release", user["id"]))
    audit.log(user, "bus.release", bus_id, {"from_route": prev})
    return {"bus_id": bus_id, "status": bus.status.value}


def set_bus_status(user: dict, bus_id: str, action: str) -> dict:
    with _lock:
        system, _ = build_system()
        if bus_id not in system.fleet:
            raise LookupError("Unknown bus")
        bus = system.fleet[bus_id]
        if action == "maintenance":
            system.set_bus_maintenance(bus_id)
        elif action == "repair":
            bus.repair()
        elif action == "retire":
            bus.retire()
        else:
            raise ValueError("Unknown action")
        with get_conn() as conn, transaction(conn):
            _persist_bus(conn, bus)
            conn.execute("INSERT INTO allocation_history (at, bus_id, route_id, action, actor_user_id) VALUES (?,?,?,?,?)",
                         (iso(), bus_id, None, action, user["id"]))
    audit.log(user, f"bus.{action}", bus_id, None)
    return {"bus_id": bus_id, "status": bus.status.value}


def set_route_baseline(user: dict, route_id: str, baseline: int | None) -> None:
    if route_id not in network.route_map():
        raise LookupError("Unknown route")
    if baseline is not None and not (0 <= baseline <= 100000):
        raise ValueError("Baseline must be between 0 and 100000")
    with get_conn() as conn:
        conn.execute("UPDATE route_operations SET baseline_override=? WHERE route_id=?", (baseline, route_id))
    audit.log(user, "demand.update", route_id, {"baseline": baseline})
