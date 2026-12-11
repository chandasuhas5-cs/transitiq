"""Authorization dependencies applied to every protected endpoint."""
from __future__ import annotations

from typing import Callable

from fastapi import HTTPException, Request

from app.core import security

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def session_from_request(request: Request) -> dict | None:
    return security.get_session(request.cookies.get(security.SESSION_COOKIE))


def require(*roles: str, recent: bool = False) -> Callable[[Request], dict]:
    """Dependency: authenticated session with one of `roles`; admins must have passed MFA;
    unsafe methods need a valid CSRF header; `recent` demands re-authentication within REAUTH_MINUTES."""

    def dep(request: Request) -> dict:
        s = session_from_request(request)
        if not s:
            raise HTTPException(401, "Authentication required")
        if security.needs_mfa(s):
            raise HTTPException(403, "MFA verification required")
        if roles and not set(roles) & set(s["user"]["roles"]):
            raise HTTPException(403, "Insufficient role")
        if request.method in UNSAFE and not security.csrf_ok(s, request.headers.get("x-csrf-token")):
            raise HTTPException(403, "CSRF token missing or invalid")
        if recent and not security.is_recent(s):
            raise HTTPException(403, "Re-authentication required")
        return s

    return dep


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None
