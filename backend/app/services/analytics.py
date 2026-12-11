"""Network analytics (ESTIMATED from synthetic demand + real GTFS schedule)."""
from __future__ import annotations

from datetime import timedelta

from app.database.db import get_conn, iso, one, rows, utcnow
from app.services import dispatch_service, network, simulation


def summary() -> dict:
    system, preds = dispatch_service.build_system()
    m = simulation._metrics(system, {b.bus_id: b.operating_cost_per_trip for b in system.fleet.values()})
    fleet = system.fleet.values()
    status_counts: dict[str, int] = {}
    for b in fleet:
        status_counts[b.status.value] = status_counts.get(b.status.value, 0) + 1
    active = sum(1 for b in fleet if b.status.value not in ("Retired",))
    in_service = status_counts.get("Assigned", 0) + status_counts.get("ReliefDispatch", 0)
    with get_conn() as conn:
        reports_24h = one(conn, "SELECT COUNT(*) c FROM demand_reports WHERE reported_at >= ?", (iso(utcnow() - timedelta(days=1)),))["c"]
        dispatches = one(conn, "SELECT COUNT(*) c FROM dispatch_history")["c"]
        missed = one(conn, "SELECT COALESCE(SUM(waiting),0) c FROM passenger_queues")["c"]
    return {**m, "fleet_status": status_counts, "fleet_in_service_pct": round(in_service / active * 100, 1) if active else 0,
            "reports_24h": reports_24h, "relief_dispatches": dispatches, "queued_missed_passengers": missed,
            "network": {"routes": len(network.route_map()), "stops": len(network.stop_index())},
            "hour": network.now_local().strftime("%A %H:00"), "data_label": "ESTIMATED"}


def hourly_profile() -> list[dict]:
    """Network demand vs seat capacity per service hour today (SYNTHETIC history + ESTIMATED capacity)."""
    now = network.now_local()
    with get_conn() as conn:
        hist = {r["hour"]: r["p"] for r in rows(
            conn, "SELECT hour, SUM(passengers) p FROM historical_demand WHERE day_of_week=? GROUP BY hour", (now.weekday(),))}
        cap = one(conn, "SELECT COALESCE(SUM(capacity),0) c FROM buses WHERE status IN ('Assigned','ReliefDispatch')")["c"]
    tph = network.trips_per_hour(now.date())
    trips_by_hour: dict[int, int] = {}
    for (_, h), c in tph.items():
        trips_by_hour[h] = trips_by_hour.get(h, 0) + c
    return [{"hour": f"{h:02d}:00", "demand": hist.get(h, 0), "seat_capacity": cap,
             "scheduled_trips": trips_by_hour.get(h, 0)} for h in range(5, 24)]


def top_routes(n: int = 10) -> list[dict]:
    system, _ = dispatch_service.build_system()
    return dispatch_service.route_snapshot(system)[:n]


def dispatch_log(limit: int = 50) -> list[dict]:
    with get_conn() as conn:
        return rows(conn, "SELECT d.*, u.email AS approved_by_email FROM dispatch_history d JOIN users u ON u.id=d.approved_by "
                          "ORDER BY d.id DESC LIMIT ?", (limit,))


def headway_monitor(route_id: str) -> dict:
    """Bus Spacing Monitor: scheduled gaps between consecutive departures today (GTFS)."""
    day = network.service_day()
    ids = sorted(network.active_service_ids(day))
    with get_conn() as conn:
        starts = [r["start_sec"] for r in rows(
            conn, f"SELECT start_sec FROM trips WHERE route_id=? AND service_id IN ({','.join('?' * len(ids))}) ORDER BY start_sec",
            (route_id, *ids))] if ids else []
    gaps = [{"after": network.fmt_secs(a), "before": network.fmt_secs(b), "gap_mins": (b - a) / 60}
            for a, b in zip(starts, starts[1:])]
    if not gaps:
        return {"route_id": route_id, "departures": len(starts), "gaps": [], "issues": [], "recommendation": None}
    mean = sum(g["gap_mins"] for g in gaps) / len(gaps)
    issues = []
    for g in gaps:
        if g["gap_mins"] <= max(2, 0.35 * mean):
            issues.append({**g, "type": "bunching", "detail": f"Only {g['gap_mins']:.0f} min apart (avg {mean:.0f})"})
        elif g["gap_mins"] >= 1.8 * mean and g["gap_mins"] >= 20:
            issues.append({**g, "type": "long_gap", "detail": f"{g['gap_mins']:.0f} min gap (avg {mean:.0f})"})
    span = (starts[-1] - starts[0]) / 60
    rec = (f"Even spacing over {network.fmt_secs(starts[0])}–{network.fmt_secs(starts[-1])} would give one departure every "
           f"{span / max(1, len(starts) - 1):.0f} min.")
    return {"route_id": route_id, "departures": len(starts), "mean_gap_mins": round(mean, 1),
            "gaps": gaps, "issues": issues, "recommendation": rec, "data_label": "SCHEDULED (GTFS)"}
