"""SYNTHETIC prototype data derived from (but stored separately from) the real GTFS timetable.

Nothing here is presented as real ridership: every row carries source='SYNTHETIC' or 'ESTIMATED'.
- Fleet: one synthetic vehicle per concurrently-running trip at the route's busiest moment (ESTIMATED
  from the timetable), plus a reserve pool of free buses.
- Fares: distance-based placeholder (GTFS feed has no fare data).
- Historical demand: deterministic synthetic hourly counts shaped by a time-of-day profile.
"""
from __future__ import annotations

import hashlib
from collections import defaultdict

from app.core.config import settings
from app.database.db import get_conn, iso, one, transaction
from app.services import network

# Relative ridership by hour (assumption; student-heavy morning and evening peaks).
HOUR_PROFILE = {5: .25, 6: .55, 7: .85, 8: 1.0, 9: .95, 10: .7, 11: .55, 12: .55, 13: .6, 14: .6, 15: .7,
                16: .85, 17: .95, 18: .9, 19: .7, 20: .5, 21: .35, 22: .2, 23: .1}
DOW_FACTOR = (1.0, 1.0, 1.0, 1.0, 1.0, 0.85, 0.55)  # Mon..Sun


def _unit(key: str) -> float:
    """Deterministic pseudo-random number in [0,1) from a string."""
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") / 2**64


def _max_concurrent_by_route() -> dict[str, int]:
    day = network.service_day()
    ids = sorted(network.active_service_ids(day))
    events: dict[str, list[tuple[int, int]]] = defaultdict(list)
    with get_conn() as conn:
        q = f"SELECT route_id, start_sec, end_sec FROM trips WHERE service_id IN ({','.join('?' * len(ids))})"
        for r in conn.execute(q, ids):
            events[r["route_id"]] += [(r["start_sec"], 1), (r["end_sec"] + 600, -1)]  # 10 min layover
    out = {}
    for rid, ev in events.items():
        cur = peak = 0
        for _, d in sorted(ev):
            cur += d
            peak = max(peak, cur)
        out[rid] = max(1, peak)
    return out


def seed_if_empty(force: bool = False) -> dict:
    with get_conn() as conn:
        if not one(conn, "SELECT 1 AS x FROM routes LIMIT 1"):
            return {"seeded": False, "reason": "no GTFS data imported"}
        if not force and one(conn, "SELECT 1 AS x FROM buses LIMIT 1"):
            return {"seeded": False, "reason": "already seeded"}
    fleet = _max_concurrent_by_route()
    cap = settings.bus_capacity
    bus_rows, ops_rows, hist_rows = [], [], []
    for rid, n in sorted(fleet.items()):
        for k in range(n):
            bus_rows.append((f"HDB-{rid}-{k + 1:02d}", cap, settings.trip_cost_inr, rid, rid, "Assigned", None, "SYNTHETIC"))
        km = network.route_length_km(rid)
        fare = float(min(45, max(10, round(10 + 1.5 * km))))
        factor = 0.40 + 1.00 * _unit("factor:" + rid)  # 0.40 .. 1.40
        ops_rows.append((rid, fare, round(factor, 3), None, "SYNTHETIC"))
        for dow in range(7):
            for hour, prof in HOUR_PROFILE.items():
                noise = 0.9 + 0.2 * _unit(f"{rid}:{dow}:{hour}")
                pax = round(n * cap * prof * factor * DOW_FACTOR[dow] * noise)
                hist_rows.append((rid, dow, hour, pax, "SYNTHETIC"))
    for i in range(settings.reserve_buses):
        bus_rows.append((f"RES-{i + 1:02d}", cap, settings.trip_cost_inr, None, None, "Available",
                         "Reserve pool " + ("Hubballi" if i % 2 == 0 else "Dharwad"), "SYNTHETIC"))
    with get_conn() as conn, transaction(conn):
        if force:
            for t in ("dispatch_history", "allocation_history", "buses", "route_operations", "historical_demand"):
                conn.execute(f"DELETE FROM {t}")
        conn.executemany("INSERT OR IGNORE INTO buses VALUES (?,?,?,?,?,?,?,?)", bus_rows)
        conn.executemany("INSERT OR IGNORE INTO route_operations VALUES (?,?,?,?,?)", ops_rows)
        conn.executemany("INSERT OR IGNORE INTO historical_demand VALUES (?,?,?,?,?)", hist_rows)
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('seeded_at', ?, ?, 'system')", (iso(), iso()))
    return {"seeded": True, "buses": len(bus_rows), "routes": len(ops_rows), "history_rows": len(hist_rows)}
