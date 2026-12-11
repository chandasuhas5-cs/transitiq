"""Import a GTFS feed (default: Hubballi–Dharwad, HDBRTS) into the TRANSITIQ SQLite database.

Usage (from backend/):
    python scripts/import_gtfs.py                       # uses GTFS_ZIP_PATH, downloads if missing
    python scripts/import_gtfs.py --zip path/to/feed.zip
    python scripts/import_gtfs.py --download            # re-download from GTFS_URL first

Repeatable: GTFS tables are refreshed inside one transaction; routes/stops are upserted so that
user reports referencing stops stay valid. Nothing is invented: rows that fail validation are
skipped and counted.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
import urllib.request
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.database.db import get_conn, init_db, iso, transaction  # noqa: E402

REQUIRED = ("agency.txt", "stops.txt", "routes.txt", "trips.txt", "stop_times.txt")
MAX_UNCOMPRESSED = 600 * 1024 * 1024
MAX_RATIO = 200


class GTFSError(Exception):
    pass


def parse_time(value: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    parts = value.split(":")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"bad time {value!r}")
    h, m, s = map(int, parts)
    if m > 59 or s > 59 or h > 47:
        raise ValueError(f"bad time {value!r}")
    return h * 3600 + m * 60 + s


def _open_zip(path: Path) -> zipfile.ZipFile:
    if not path.is_file():
        raise GTFSError(f"GTFS zip not found: {path}")
    if not zipfile.is_zipfile(path):
        raise GTFSError("File is not a valid ZIP archive")
    zf = zipfile.ZipFile(path)
    total = 0
    for info in zf.infolist():
        if info.flag_bits & 0x1:
            raise GTFSError("Encrypted ZIP members are not supported")
        if info.compress_size and info.file_size / info.compress_size > MAX_RATIO:
            raise GTFSError(f"Suspicious compression ratio for {info.filename}")
        total += info.file_size
    if total > MAX_UNCOMPRESSED:
        raise GTFSError("Feed is too large")
    return zf


def _member(zf: zipfile.ZipFile, name: str) -> str | None:
    # GTFS files may sit at the root or inside one folder; never extract to disk.
    for n in zf.namelist():
        if n == name or n.endswith("/" + name):
            return n
    return None


def _read(zf: zipfile.ZipFile, name: str):
    member = _member(zf, name)
    if member is None:
        return None
    with zf.open(member) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")
        yield from csv.DictReader(text)


def download(url: str, dest: Path) -> None:
    if not url.startswith("https://"):
        raise GTFSError("Only https GTFS URLs are allowed")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    req = urllib.request.Request(url, headers={"User-Agent": "TRANSITIQ-GTFS-importer/1.0"})
    with urllib.request.urlopen(req, timeout=60) as resp, tmp.open("wb") as fh:
        size = 0
        while chunk := resp.read(1 << 16):
            size += len(chunk)
            if size > 200 * 1024 * 1024:
                raise GTFSError("Download too large")
            fh.write(chunk)
    tmp.replace(dest)


def import_feed(zip_path: Path, db_path: Path | None = None, source: str | None = None) -> dict:
    zf = _open_zip(zip_path)
    missing = [f for f in REQUIRED if _member(zf, f) is None]
    if _member(zf, "calendar.txt") is None and _member(zf, "calendar_dates.txt") is None:
        missing.append("calendar.txt|calendar_dates.txt")
    if missing:
        raise GTFSError(f"Missing required GTFS files: {', '.join(missing)}")

    stats: Counter[str] = Counter()
    errors: list[str] = []

    def err(msg: str) -> None:
        stats["errors"] += 1
        if len(errors) < 50:
            errors.append(msg)

    agencies = {r["agency_id"] or "default": r for r in _read(zf, "agency.txt")}

    stops: dict[str, tuple] = {}
    for r in _read(zf, "stops.txt"):
        sid = (r.get("stop_id") or "").strip()
        try:
            lat, lon = float(r["stop_lat"]), float(r["stop_lon"])
        except (TypeError, ValueError, KeyError):
            err(f"stop {sid}: invalid coordinates"); continue
        if not sid or not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
            err(f"stop {sid}: out-of-range coordinates"); continue
        if sid in stops:
            stats["duplicate_stops"] += 1; continue
        stops[sid] = (sid, (r.get("stop_name") or sid).strip(), lat, lon)

    routes: dict[str, dict] = {}
    for r in _read(zf, "routes.txt"):
        rid = (r.get("route_id") or "").strip()
        if not rid:
            err("route without route_id"); continue
        if rid in routes:
            stats["duplicate_routes"] += 1; continue
        routes[rid] = r

    calendars: dict[str, tuple] = {}
    for r in _read(zf, "calendar.txt") or []:
        days = [r.get(d, "0") for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")]
        if not all(d in ("0", "1") for d in days) or len(r.get("start_date", "")) != 8 or len(r.get("end_date", "")) != 8:
            err(f"calendar {r.get('service_id')}: invalid row"); continue
        calendars[r["service_id"]] = (r["service_id"], *map(int, days), r["start_date"], r["end_date"])
    cal_dates = [(r["service_id"], r["date"], int(r["exception_type"]))
                 for r in (_read(zf, "calendar_dates.txt") or [])]
    service_ids = set(calendars) | {c[0] for c in cal_dates}

    shapes: dict[str, list[tuple[int, float, float]]] = defaultdict(list)
    for r in _read(zf, "shapes.txt") or []:
        try:
            lat, lon, seq = float(r["shape_pt_lat"]), float(r["shape_pt_lon"]), int(r["shape_pt_sequence"])
        except (TypeError, ValueError, KeyError):
            err(f"shape {r.get('shape_id')}: invalid point"); continue
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            shapes[r["shape_id"]].append((seq, lat, lon))
    for pts in shapes.values():
        pts.sort(key=lambda p: p[0])  # sort by shape_pt_sequence

    trips: dict[str, dict] = {}
    for r in _read(zf, "trips.txt"):
        tid, rid = r.get("trip_id", ""), r.get("route_id", "")
        if rid not in routes:
            err(f"trip {tid}: unknown route {rid}"); continue
        if r.get("service_id") not in service_ids:
            err(f"trip {tid}: unknown service {r.get('service_id')}"); continue
        shape = r.get("shape_id") or None
        if shape and shape not in shapes:
            stats["trips_missing_shape"] += 1; shape = None
        if tid in trips:
            stats["duplicate_trips"] += 1; continue
        trips[tid] = {"route_id": rid, "service_id": r["service_id"], "headsign": r.get("trip_headsign"),
                      "direction_id": int(r["direction_id"]) if (r.get("direction_id") or "").isdigit() else None,
                      "shape_id": shape}

    stop_times: dict[str, list[list]] = defaultdict(list)
    for r in _read(zf, "stop_times.txt"):
        tid, sid = r.get("trip_id"), r.get("stop_id")
        if tid not in trips:
            stats["stop_times_unknown_trip"] += 1; continue
        if sid not in stops:
            err(f"stop_time {tid}: unknown stop {sid}"); continue
        try:
            arr, dep, seq = parse_time(r.get("arrival_time")), parse_time(r.get("departure_time")), int(r["stop_sequence"])
        except (ValueError, KeyError) as exc:
            err(f"stop_time {tid}: {exc}"); continue
        stop_times[tid].append([seq, sid, arr if arr is not None else dep, dep if dep is not None else arr])

    # finalise trips: sort, interpolate missing times, drop trips that can't be timed
    st_rows: list[tuple] = []
    for tid, lst in stop_times.items():
        lst.sort(key=lambda x: x[0])
        known = [i for i, x in enumerate(lst) if x[2] is not None]
        if not known or known[0] != 0 or known[-1] != len(lst) - 1:
            err(f"trip {tid}: first/last stop without time"); trips.pop(tid, None); continue
        for a, b in zip(known, known[1:]):
            for i in range(a + 1, b):
                t = lst[a][3] + (lst[b][2] - lst[a][3]) * (i - a) // (b - a)
                lst[i][2] = lst[i][3] = t
        trips[tid]["start_sec"], trips[tid]["end_sec"] = lst[0][3], lst[-1][2]
        st_rows.extend((tid, x[0], x[1], x[2], x[3]) for x in lst)
    for tid in [t for t in trips if t not in stop_times]:
        stats["trips_without_stop_times"] += 1; trips.pop(tid)

    # per-route derived data: dominant shape + representative stop sequence
    by_route: dict[str, list[str]] = defaultdict(list)
    for tid, t in trips.items():
        by_route[t["route_id"]].append(tid)
    route_shape: dict[str, str | None] = {}
    route_stop_rows: list[tuple] = []
    for rid, tids in by_route.items():
        shape_counts = Counter(trips[t]["shape_id"] for t in tids if trips[t]["shape_id"])
        route_shape[rid] = shape_counts.most_common(1)[0][0] if shape_counts else None
        rep = max(sorted(tids), key=lambda t: len(stop_times[t]))
        first = stop_times[rep][0][3]
        route_stop_rows.extend((rid, i, x[1], x[2] - first) for i, x in enumerate(stop_times[rep]))

    feed_start = min((c[8] for c in calendars.values()), default=None)
    feed_end = max((c[9] for c in calendars.values()), default=None)

    init_db(db_path)
    with get_conn(db_path) as conn, transaction(conn):
        conn.executemany("INSERT INTO gtfs_agency VALUES (?,?,?,?) ON CONFLICT(agency_id) DO UPDATE SET "
                         "agency_name=excluded.agency_name, agency_url=excluded.agency_url, agency_timezone=excluded.agency_timezone",
                         [(k, a.get("agency_name", k), a.get("agency_url"), a.get("agency_timezone")) for k, a in agencies.items()])
        conn.executemany(
            "INSERT INTO stops (stop_id,name,lat,lon) VALUES (?,?,?,?) ON CONFLICT(stop_id) DO UPDATE SET "
            "name=excluded.name, lat=excluded.lat, lon=excluded.lon", list(stops.values()))
        conn.executemany(
            "INSERT INTO routes (route_id,agency_id,short_name,long_name,route_type,shape_id) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(route_id) DO UPDATE SET agency_id=excluded.agency_id, short_name=excluded.short_name, "
            "long_name=excluded.long_name, route_type=excluded.route_type, shape_id=excluded.shape_id",
            [(rid, r.get("agency_id"), r.get("route_short_name"), r.get("route_long_name"),
              int(r["route_type"]) if (r.get("route_type") or "").isdigit() else None, route_shape.get(rid))
             for rid, r in routes.items()])
        for table in ("route_stops", "stop_times", "trips", "route_shapes", "service_calendars", "service_calendar_dates"):
            conn.execute(f"DELETE FROM {table}")
        conn.executemany("INSERT INTO service_calendars VALUES (?,?,?,?,?,?,?,?,?,?)", list(calendars.values()))
        conn.executemany("INSERT OR IGNORE INTO service_calendar_dates VALUES (?,?,?)", cal_dates)
        conn.executemany("INSERT INTO route_shapes VALUES (?,?,?,?)",
                         [(sid, seq, lat, lon) for sid, pts in shapes.items() for seq, lat, lon in pts])
        conn.executemany("INSERT INTO trips VALUES (?,?,?,?,?,?,?,?)",
                         [(tid, t["route_id"], t["service_id"], t["headsign"], t["direction_id"], t["shape_id"],
                           t["start_sec"], t["end_sec"]) for tid, t in trips.items()])
        conn.executemany("INSERT INTO stop_times VALUES (?,?,?,?,?)", st_rows)
        conn.executemany("INSERT INTO route_stops VALUES (?,?,?,?)", route_stop_rows)
        summary = {
            "agencies": len(agencies), "stops": len(stops), "routes": len(routes),
            "routes_with_trips": len(by_route), "trips": len(trips), "stop_times": len(st_rows),
            "shapes": len(shapes), "shape_points": sum(len(p) for p in shapes.values()),
            "service_calendars": len(calendars), "calendar_dates": len(cal_dates),
            "feed_start": feed_start, "feed_end": feed_end, **dict(stats), "sample_errors": errors[:10],
        }
        conn.execute("INSERT INTO gtfs_import_log (imported_at, source, stats_json, feed_start, feed_end) VALUES (?,?,?,?,?)",
                     (iso(), source or str(zip_path.name), json.dumps(summary), feed_start, feed_end))
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--zip", type=Path, default=settings.gtfs_zip)
    ap.add_argument("--download", action="store_true", help=f"download from {settings.gtfs_url}")
    args = ap.parse_args()
    try:
        if args.download or not args.zip.exists():
            print(f"Downloading {settings.gtfs_url} ...")
            download(settings.gtfs_url, args.zip)
        summary = import_feed(args.zip)
    except (GTFSError, OSError) as exc:
        print(f"GTFS import failed: {exc}\nYou can download the ZIP manually and pass --zip PATH.", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
