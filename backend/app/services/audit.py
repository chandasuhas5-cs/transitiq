from __future__ import annotations

import json

from app.database.db import get_conn, iso, rows


def log(user: dict | None, action: str, target: str | None, detail: dict | None,
        outcome: str = "success", ip: str | None = None) -> None:
    with get_conn() as conn:
        conn.execute("INSERT INTO audit_logs (at, actor_user_id, actor_email, action, target, detail_json, ip, outcome) "
                     "VALUES (?,?,?,?,?,?,?,?)",
                     (iso(), user["id"] if user else None, user["email"] if user else None, action, target,
                      json.dumps(detail) if detail else None, ip, outcome))


def recent(limit: int = 200) -> list[dict]:
    with get_conn() as conn:
        return rows(conn, "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (min(limit, 1000),))
