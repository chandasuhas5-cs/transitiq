"""Session context for NiceGUI pages. Every server-side UI action re-validates the session and role,
using the same rules as the REST API (app.core.security)."""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import ui

from app.core import security


class Ctx:
    def __init__(self, request: Request) -> None:
        self.token = request.cookies.get(security.SESSION_COOKIE)
        self.session = security.get_session(self.token)

    @property
    def user(self) -> dict | None:
        return self.session["user"] if self.session else None

    @property
    def csrf(self) -> str:
        return self.session["csrf"] if self.session else ""

    def has(self, *roles: str) -> bool:
        return bool(self.user) and bool(set(roles) & set(self.user["roles"]))

    def guard_page(self, *roles: str) -> RedirectResponse | None:
        """Use at page build: returns a redirect when the visitor may not see this page."""
        if not self.session:
            return RedirectResponse("/login", 303)
        if security.needs_mfa(self.session):
            return RedirectResponse("/mfa", 303)
        if roles and not self.has(*roles):
            return RedirectResponse("/forbidden", 303)
        return None

    def check(self, *roles: str, recent: bool = False, next_url: str = "/") -> dict | None:
        """Use inside event handlers. Returns the current user or None (after telling the user why)."""
        s = security.get_session(self.token)
        if not s:
            ui.notify("Your session has ended. Please sign in again.", type="warning")
            ui.navigate.to("/login")
            return None
        if security.needs_mfa(s):
            ui.navigate.to("/mfa")
            return None
        if roles and not set(roles) & set(s["user"]["roles"]):
            ui.notify("You don't have permission for that action.", type="negative")
            return None
        if recent and not security.is_recent(s):
            ui.notify("Please confirm it's you before this sensitive action.", type="warning",
                      actions=[{"label": "Verify", "color": "cyan",
                                ":handler": f"() => window.location = '/reauth?next={next_url}'"}])
            return None
        self.session = s
        return s["user"]
