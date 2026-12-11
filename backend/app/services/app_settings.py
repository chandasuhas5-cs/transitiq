"""Operator/admin-tunable model settings, persisted in the `settings` table."""
from __future__ import annotations

import json
import math

from app.database.db import get_conn, iso, rows

DEFAULTS: dict[str, float] = {
    "crowding_threshold": 0.90,
    "underutilisation_threshold": 0.30,
    "historical_weight": 0.4,         # assumption, not a scientific constant
    "recent_weight": 0.6,             # assumption, not a scientific constant
    "report_half_life_mins": 15.0,    # lambda = ln2 / half-life
    "report_stale_after_mins": 90.0,
    "duplicate_window_mins": 5.0,
    "max_reports_per_hour": 12.0,
}
BOUNDS: dict[str, tuple[float, float]] = {
    "crowding_threshold": (0.5, 2.0), "underutilisation_threshold": (0.05, 0.8),
    "historical_weight": (0.0, 1.0), "recent_weight": (0.0, 1.0),
    "report_half_life_mins": (1.0, 240.0), "report_stale_after_mins": (5.0, 720.0),
    "duplicate_window_mins": (0.5, 60.0), "max_reports_per_hour": (1.0, 100.0),
}


def get_all() -> dict[str, float]:
    out = dict(DEFAULTS)
    with get_conn() as conn:
        for r in rows(conn, "SELECT key, value FROM settings"):
            if r["key"] in DEFAULTS:
                out[r["key"]] = float(json.loads(r["value"]))
    return out


def get(key: str) -> float:
    return get_all()[key]


def decay_lambda() -> float:
    return math.log(2) / get("report_half_life_mins")


def update(values: dict[str, float], actor: str) -> dict[str, float]:
    merged = get_all()
    for k, v in values.items():
        if k not in DEFAULTS:
            raise ValueError(f"Unknown setting {k}")
        lo, hi = BOUNDS[k]
        if not (lo <= float(v) <= hi):
            raise ValueError(f"{k} must be between {lo} and {hi}")
        merged[k] = float(v)
    if not merged["underutilisation_threshold"] < merged["crowding_threshold"]:
        raise ValueError("underutilisation_threshold must be below crowding_threshold")
    if abs(merged["historical_weight"] + merged["recent_weight"] - 1.0) > 1e-6:
        raise ValueError("historical_weight + recent_weight must equal 1")
    with get_conn() as conn:
        conn.executemany("INSERT OR REPLACE INTO settings VALUES (?,?,?,?)",
                         [(k, json.dumps(merged[k]), iso(), actor) for k in values])
    return merged
