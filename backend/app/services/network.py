"""Read-only queries over the imported (REAL) GTFS network."""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.database.db import get_conn, one, rows

TZ = ZoneInfo(settings.timezone)
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def now_local() -> datetime:
    return datetime.now(TZ)


def secs(dt: datetime) -> int:
    return dt.hour * 3600 + dt.minute * 60 + dt.second


def fmt_secs(s: int) -> str:
    h, rem = divmod(int(s), 3600)
    return f"{h % 24:02d}:{rem // 60:02d}"


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


@lru_cache(maxsize=16)
def active_service_ids(day: date) -> frozenset[str]:
    ymd = day.strftime("%Y%m%d")
    with get_conn() as conn:
        base = {r["service_id"] for r in rows(
            conn, f"SELECT service_id FROM service_calendars WHERE {_DAYS[day.weekday()]}=1 "
                  "AND start_date<=? AND end_date>=?", (ymd, ymd))}
        for r in rows(conn, "SELECT service_id, exception_type FROM service_calendar_dates WHERE date=?", (ymd,)):
            (base.add if r["exception_type"] == 1 else base.discard)(r["service_id"])
    return frozenset(base)


def _svc_clause(day: date) -> tuple[str, tuple]:
    ids = sorted(active_service_ids(day))
    if not ids:
        return "0", ()
    return f"t.service_id IN ({','.join('?' * len(ids))})", tuple(ids)


@lru_cache(maxsize=8)
def trips_per_hour(day: date) -> dict[tuple[str, int], int]:
    """(route_id, hour) -> scheduled trip departures in that hour, for the given service day."""
    clause, params = _svc_clause(day)
    out: dict[tuple[str, int], int] = defaultdict(int)
    with get_conn() as conn:
        for r in rows(conn, f"SELECT t.route_id, t.start_sec FROM trips t WHERE {clause}", params):
            out[(r["route_id"], (r["start_sec"] // 3600) % 24)] += 1
    return dict(out)


@lru_cache(maxsize=1)
def network_bounds() -> dict:
    with get_conn() as conn:
        b = one(conn, "SELECT MIN(lat) s, MAX(lat) n, MIN(lon) w, MAX(lon) e, COUNT(*) c FROM stops")
    return {"south": b["s"], "north": b["n"], "west": b["w"], "east": b["e"], "stop_count": b["c"]}


@lru_cache(maxsize=1)
def all_routes() -> list[dict]:
    with get_conn() as conn:
        return rows(conn, """
            SELECT r.route_id, r.short_name, r.long_name, r.shape_id,
                   (SELECT COUNT(*) FROM route_stops rs WHERE rs.route_id=r.route_id) AS stop_count,
                   (SELECT COUNT(*) FROM trips t WHERE t.route_id=r.route_id) AS trip_count
            FROM routes r ORDER BY r.short_name, r.route_id""")


def route_map() -> dict[str, dict]:
    return {r["route_id"]: r for r in all_routes()}


def search_routes(q: str = "", limit: int = 50) -> list[dict]:
    q = q.strip().lower()
    res = [r for r in all_routes() if not q or q in (r["short_name"] or "").lower()
           or q in (r["long_name"] or "").lower() or q == r["route_id"].lower()]
    return res[:limit]


@lru_cache(maxsize=1)
def all_stops() -> list[dict]:
    with get_conn() as conn:
        return rows(conn, "SELECT stop_id, name, lat, lon FROM stops ORDER BY name")


def stop_index() -> dict[str, dict]:
    return {s["stop_id"]: s for s in all_stops()}


def search_stops(q: str, limit: int = 20) -> list[dict]:
    q = q.strip().lower()
    if not q:
        return []
    starts = [s for s in all_stops() if s["name"].lower().startswith(q)]
    contains = [s for s in all_stops() if q in s["name"].lower() and s not in starts]
    return (starts + contains)[:limit]


@lru_cache(maxsize=1024)
def route_stops(route_id: str) -> list[dict]:
    with get_conn() as conn:
        return rows(conn, """SELECT rs.seq, rs.stop_id, rs.offset_sec, s.name, s.lat, s.lon
                             FROM route_stops rs JOIN stops s USING(stop_id) WHERE rs.route_id=? ORDER BY rs.seq""",
                    (route_id,))


@lru_cache(maxsize=1024)
def shape_coords(shape_id: str) -> list[tuple[float, float]]:
    with get_conn() as conn:
        return [(r["lat"], r["lon"]) for r in rows(conn, "SELECT lat, lon FROM route_shapes WHERE shape_id=? ORDER BY seq",
                                                   (shape_id,))]


def route_geometry(route_id: str) -> list[tuple[float, float]]:
    r = route_map().get(route_id)
    if r and r["shape_id"]:
        coords = shape_coords(r["shape_id"])
        if coords:
            return coords
    return [(s["lat"], s["lon"]) for s in route_stops(route_id)]  # fallback: stop-to-stop line


@lru_cache(maxsize=1024)
def route_length_km(route_id: str) -> float:
    c = route_geometry(route_id)
    return sum(haversine_km(*a, *b) for a, b in zip(c, c[1:]))


@lru_cache(maxsize=4096)
def routes_at_stop(stop_id: str) -> list[str]:
    with get_conn() as conn:
        return [r["route_id"] for r in rows(
            conn, "SELECT DISTINCT t.route_id FROM stop_times st JOIN trips t USING(trip_id) WHERE st.stop_id=?", (stop_id,))]


def scheduled_arrivals(stop_id: str, when: datetime | None = None, limit: int = 8) -> list[dict]:
    when = when or now_local()
    clause, params = _svc_clause(when.date())
    with get_conn() as conn:
        res = rows(conn, f"""
            SELECT st.trip_id, st.departure_sec, t.route_id, t.headsign, r.short_name
            FROM stop_times st JOIN trips t USING(trip_id) JOIN routes r ON r.route_id=t.route_id
            WHERE st.stop_id=? AND st.departure_sec>=? AND {clause}
            ORDER BY st.departure_sec LIMIT ?""", (stop_id, secs(when), *params, limit))
    for r in res:
        r["time"] = fmt_secs(r["departure_sec"])
        r["minutes_away"] = max(0, (r["departure_sec"] - secs(when)) // 60)
        r["data_label"] = "SCHEDULED (GTFS)"
    return res


def _cumulative(coords: list[tuple[float, float]]) -> list[float]:
    acc = [0.0]
    for a, b in zip(coords, coords[1:]):
        acc.append(acc[-1] + haversine_km(*a, *b))
    return acc


@lru_cache(maxsize=1024)
def stop_fractions(route_id: str) -> list[float]:
    """Fraction along the route geometry of each representative stop (monotonic)."""
    coords = route_geometry(route_id)
    cum = _cumulative(coords)
    total = cum[-1] or 1.0
    out, start = [], 0
    for s in route_stops(route_id):
        best, best_i = float("inf"), start
        for i in range(start, len(coords)):
            d = (coords[i][0] - s["lat"]) ** 2 + (coords[i][1] - s["lon"]) ** 2
            if d < best:
                best, best_i = d, i
        start = best_i
        out.append(cum[best_i] / total)
    return out


def simulated_vehicles(route_id: str, when: datetime | None = None) -> list[dict]:
    """SIMULATED positions: trips that the timetable says are running now, moved along the GTFS shape."""
    when = when or now_local()
    now_s = secs(when)
    clause, params = _svc_clause(when.date())
    with get_conn() as conn:
        trips = rows(conn, f"""SELECT trip_id, headsign, start_sec, end_sec FROM trips t
                               WHERE t.route_id=? AND t.start_sec<=? AND t.end_sec>=? AND {clause}
                               ORDER BY start_sec""", (route_id, now_s + 60, now_s - 60, *params))
    fr = stop_fractions(route_id)
    rs = route_stops(route_id)
    out = []
    for i, t in enumerate(trips):
        offsets = [s["offset_sec"] for s in rs]
        # timeline of (seconds, fraction) using this trip's start and the representative offsets
        timeline = [[t["start_sec"] + o, f] for o, f in zip(offsets, fr)]
        out.append({"vehicle_id": f"SIM-{route_id}-{i + 1}", "trip_id": t["trip_id"], "headsign": t["headsign"],
                    "timeline": timeline, "data_label": "SIMULATED"})
    return out


def clear_caches() -> None:
    """Call after a GTFS re-import."""
    for fn in (active_service_ids, trips_per_hour, network_bounds, all_routes, all_stops, route_stops,
               shape_coords, route_length_km, routes_at_stop, stop_fractions):
        fn.cache_clear()


def service_day(offset_days: int = 0) -> date:
    return (now_local() + timedelta(days=offset_days)).date()
