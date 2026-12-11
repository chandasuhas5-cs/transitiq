"""Explainable demand estimation.

Estimated demand = w_h * historical (SYNTHETIC) + w_r * recent crowd estimate (USER reports),
where reports are weighted by w(t) = exp(-lambda * t), t = report age in minutes.
Class schedules and special events add an uplift for the hours they affect.
All outputs are ESTIMATED.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.database.db import get_conn, iso, one, rows, utcnow
from app.services import app_settings, network

LEVEL_OCCUPANCY = {"Low": 0.35, "Moderate": 0.65, "High": 0.95, "Extreme": 1.20}  # assumption


class ReportRejected(ValueError):
    pass


@dataclass(slots=True)
class StopCrowd:
    stop_id: str
    reports: int
    weight: float            # sum of decay weights ("evidence")
    occupancy: float | None  # weighted occupancy ratio (0..1.2+)
    level: str | None
    passenger_estimate: float | None
    conflicting: bool
    latest_at: str | None

    def as_dict(self) -> dict:
        return {"stop_id": self.stop_id, "reports": self.reports, "evidence": round(self.weight, 3),
                "occupancy": None if self.occupancy is None else round(self.occupancy, 3),
                "level": self.level, "passenger_estimate": None if self.passenger_estimate is None
                else round(self.passenger_estimate, 1), "conflicting": self.conflicting,
                "latest_at": self.latest_at, "data_label": "USER-SUBMITTED (time-weighted)"}


def occupancy_to_level(occ: float) -> str:
    if occ < 0.5:
        return "Low"
    if occ < 0.8:
        return "Moderate"
    if occ < 1.05:
        return "High"
    return "Extreme"


# ------------------------------------------------------------------ reports
def submit_report(user_id: int | None, stop_id: str, crowd_level: str, passenger_count: int | None,
                  route_id: str | None = None) -> dict:
    if crowd_level not in LEVEL_OCCUPANCY:
        raise ReportRejected("Invalid crowd level")
    if passenger_count is not None and not (0 <= passenger_count <= 500):
        raise ReportRejected("Passenger count must be between 0 and 500")
    if stop_id not in network.stop_index():
        raise ReportRejected("Unknown stop")
    if route_id and route_id not in network.route_map():
        raise ReportRejected("Unknown route")
    cfg = app_settings.get_all()
    now = utcnow()
    with get_conn() as conn:
        if user_id is not None:
            dup = one(conn, "SELECT id FROM demand_reports WHERE user_id=? AND stop_id=? AND reported_at>=?",
                      (user_id, stop_id, iso(now - timedelta(minutes=cfg["duplicate_window_mins"]))))
            if dup:
                raise ReportRejected("You already reported this stop recently. Thanks — try again in a few minutes.")
            recent = one(conn, "SELECT COUNT(*) AS c FROM demand_reports WHERE user_id=? AND reported_at>=?",
                         (user_id, iso(now - timedelta(hours=1))))["c"]
            if recent >= cfg["max_reports_per_hour"]:
                raise ReportRejected("Report limit reached for this hour.")
        cur = conn.execute("INSERT INTO demand_reports (stop_id, route_id, user_id, crowd_level, passenger_count, "
                           "reported_at, source) VALUES (?,?,?,?,?,?, 'USER')",
                           (stop_id, route_id, user_id, crowd_level, passenger_count, iso(now)))
    return {"id": cur.lastrowid, "stop_id": stop_id, "crowd_level": crowd_level, "reported_at": iso(now)}


def recent_reports(stop_id: str | None = None, limit: int = 50) -> list[dict]:
    cutoff = iso(utcnow() - timedelta(minutes=app_settings.get("report_stale_after_mins")))
    with get_conn() as conn:
        if stop_id:
            res = rows(conn, "SELECT id, stop_id, route_id, crowd_level, passenger_count, reported_at FROM demand_reports "
                             "WHERE stop_id=? AND reported_at>=? ORDER BY reported_at DESC LIMIT ?", (stop_id, cutoff, limit))
        else:
            res = rows(conn, "SELECT id, stop_id, route_id, crowd_level, passenger_count, reported_at FROM demand_reports "
                             "WHERE reported_at>=? ORDER BY reported_at DESC LIMIT ?", (cutoff, limit))
    for r in res:
        r["data_label"] = "USER-SUBMITTED"
    return res


def _aggregate(reports: list[dict], now: datetime, lam: float) -> StopCrowd | None:
    if not reports:
        return None
    w_sum = occ_sum = cnt_w = cnt_sum = 0.0
    occs = []
    for r in reports:
        age = max(0.0, (now - datetime.fromisoformat(r["reported_at"])).total_seconds() / 60)
        w = math.exp(-lam * age)
        occ = LEVEL_OCCUPANCY[r["crowd_level"]]
        occs.append(occ)
        w_sum += w
        occ_sum += w * occ
        if r["passenger_count"] is not None:
            cnt_w += w
            cnt_sum += w * r["passenger_count"]
    occupancy = occ_sum / w_sum if w_sum else None
    return StopCrowd(reports[0]["stop_id"], len(reports), w_sum, occupancy,
                     occupancy_to_level(occupancy) if occupancy is not None else None,
                     cnt_sum / cnt_w if cnt_w else None, (max(occs) - min(occs)) >= 0.6,
                     max(r["reported_at"] for r in reports))


def crowd_by_stop() -> dict[str, StopCrowd]:
    now, lam = utcnow(), app_settings.decay_lambda()
    grouped: dict[str, list[dict]] = defaultdict(list)
    for r in recent_reports(limit=5000):
        grouped[r["stop_id"]].append(r)
    return {sid: agg for sid, lst in grouped.items() if (agg := _aggregate(lst, now, lam))}


def stop_crowd(stop_id: str) -> StopCrowd | None:
    return _aggregate(recent_reports(stop_id, 200), utcnow(), app_settings.decay_lambda())


# ------------------------------------------------------------------ route demand
def historical_demand(route_id: str, dow: int, hour: int) -> int:
    with get_conn() as conn:
        r = one(conn, "SELECT passengers FROM historical_demand WHERE route_id=? AND day_of_week=? AND hour=?",
                (route_id, dow, hour))
    return r["passengers"] if r else 0


def _historical_all(dow: int, hour: int) -> dict[str, int]:
    with get_conn() as conn:
        return {r["route_id"]: r["passengers"] for r in rows(
            conn, "SELECT route_id, passengers FROM historical_demand WHERE day_of_week=? AND hour=?", (dow, hour))}


def _calendar_uplift(when: datetime) -> dict[str, float]:
    """Students/attendees spread across routes serving the stop, weighted by trips that hour."""
    hour, dow, day = when.hour, when.weekday(), when.date().isoformat()
    loads: list[tuple[str, float]] = []
    with get_conn() as conn:
        for c in rows(conn, "SELECT stop_id, start_time, end_time, expected_students FROM class_schedules WHERE day_of_week=?", (dow,)):
            sh, eh = int(c["start_time"][:2]), int(c["end_time"][:2])
            if hour in (sh - 1, sh):      # arrive in the hour before/at class start
                loads.append((c["stop_id"], c["expected_students"] * (0.7 if hour == sh - 1 else 0.3)))
            if hour == eh:                # depart when class ends
                loads.append((c["stop_id"], c["expected_students"] * 0.8))
        for e in rows(conn, "SELECT stop_id, start_time, end_time, expected_attendance FROM special_events WHERE event_date=?", (day,)):
            sh, eh = int(e["start_time"][:2]), int(e["end_time"][:2])
            if hour in (sh - 1, eh):
                loads.append((e["stop_id"], e["expected_attendance"] * 0.4))  # assume 40% use the bus
    tph = network.trips_per_hour(when.date())
    out: dict[str, float] = defaultdict(float)
    for stop_id, pax in loads:
        serving = network.routes_at_stop(stop_id)
        weights = {r: tph.get((r, hour), 0) + 0.1 for r in serving}
        total = sum(weights.values()) or 1
        for r, w in weights.items():
            out[r] += pax * w / total
    return out


def route_capacities() -> dict[str, int]:
    with get_conn() as conn:
        return {r["assigned_route_id"]: r["cap"] for r in rows(
            conn, "SELECT assigned_route_id, SUM(capacity) cap FROM buses WHERE assigned_route_id IS NOT NULL "
                  "AND status IN ('Assigned','ReliefDispatch') GROUP BY assigned_route_id")}


def predict_all(when: datetime | None = None) -> dict[str, dict]:
    """Per-route predicted demand for the hour containing `when`."""
    when = when or network.now_local()
    cfg = app_settings.get_all()
    hist = _historical_all(when.weekday(), when.hour)
    uplift = _calendar_uplift(when)
    caps = route_capacities()
    crowd = crowd_by_stop() if abs((network.now_local() - when).total_seconds()) < 3600 else {}
    with get_conn() as conn:
        overrides = {r["route_id"]: r["baseline_override"] for r in rows(
            conn, "SELECT route_id, baseline_override FROM route_operations WHERE baseline_override IS NOT NULL")}
    recent_by_route: dict[str, list[StopCrowd]] = defaultdict(list)
    for sid, sc in crowd.items():
        for rid in network.routes_at_stop(sid):
            recent_by_route[rid].append(sc)
    out = {}
    for rid in network.route_map():
        h = overrides.get(rid, hist.get(rid, 0)) + uplift.get(rid, 0.0)
        recent = None
        obs = recent_by_route.get(rid)
        if obs and caps.get(rid):
            w = sum(o.weight for o in obs)
            occ = sum(o.weight * (o.occupancy or 0) for o in obs) / w if w else 0
            recent = occ * caps[rid]
        est = h if recent is None else cfg["historical_weight"] * h + cfg["recent_weight"] * recent
        out[rid] = {"route_id": rid, "historical": round(h), "recent_estimate": None if recent is None else round(recent),
                    "calendar_uplift": round(uplift.get(rid, 0.0)), "operator_override": rid in overrides,
                    "estimated_demand": max(0, round(est)), "hour": when.hour, "day_of_week": when.weekday(),
                    "data_label": "ESTIMATED"}
    return out


def predict_route_day(route_id: str, when: datetime | None = None) -> list[dict]:
    when = when or network.now_local()
    with get_conn() as conn:
        hist = {r["hour"]: r["passengers"] for r in rows(
            conn, "SELECT hour, passengers FROM historical_demand WHERE route_id=? AND day_of_week=?",
            (route_id, when.weekday()))}
    cap = route_capacities().get(route_id, 0)
    return [{"hour": h, "historical": hist.get(h, 0), "capacity": cap} for h in range(5, 24)]


def estimated_waiting_at_stop(stop_id: str, predictions: dict[str, dict] | None = None) -> dict:
    sc = stop_crowd(stop_id)
    if sc and sc.passenger_estimate is not None:
        return {"waiting": round(sc.passenger_estimate), "basis": "time-weighted passenger reports",
                "data_label": "ESTIMATED"}
    predictions = predictions or predict_all()
    total = 0.0
    for rid in network.routes_at_stop(stop_id):
        n = max(1, len(network.route_stops(rid)))
        # boardings per stop per hour, queued for on average half a headway
        tph = max(1, network.trips_per_hour(network.service_day()).get((rid, network.now_local().hour), 1))
        total += predictions.get(rid, {}).get("estimated_demand", 0) / n / tph
    return {"waiting": round(total), "basis": "route demand spread over stops and departures",
            "data_label": "ESTIMATED"}
