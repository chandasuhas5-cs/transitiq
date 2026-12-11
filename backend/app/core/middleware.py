"""ASGI middleware: Origin checks for state-changing requests and WebSockets, plus security headers."""
from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import settings

UNSAFE = {b"POST", b"PUT", b"PATCH", b"DELETE"}

CSP = ("default-src 'self'; "
       "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://unpkg.com; "  # NiceGUI/Vue runtime needs inline+eval
       "style-src 'self' 'unsafe-inline' https://unpkg.com https://fonts.googleapis.com; "
       "font-src 'self' data: https://fonts.gstatic.com; "
       "img-src 'self' data: blob: https://*.tile.openstreetmap.org https://tile.openstreetmap.org https://unpkg.com; "
       "connect-src 'self' ws: wss:; frame-ancestors 'none'; base-uri 'self'; "
       "form-action 'self' https://accounts.google.com https://login.microsoftonline.com")


class SecurityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        origin = headers.get(b"origin", b"").decode().lower().rstrip("/")
        is_ws = scope["type"] == "websocket" or headers.get(b"upgrade", b"").lower() == b"websocket"
        method = scope.get("method", "GET").encode()
        if (is_ws or method in UNSAFE) and origin and origin not in settings.origins and not _same_host(origin, headers):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"Cross-origin request blocked"})
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                h = list(message.get("headers", []))
                h += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                      (b"referrer-policy", b"strict-origin-when-cross-origin"),
                      (b"permissions-policy", b"camera=(), microphone=(), geolocation=(self)"),
                      (b"content-security-policy", CSP.encode())]
                if settings.cookie_secure and settings.public_url.startswith("https://"):
                    h.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))
                path = scope.get("path", "")
                if path.startswith("/api/") or path.startswith("/auth/"):
                    h.append((b"cache-control", b"no-store"))
                message["headers"] = h
            await send(message)

        await self.app(scope, receive, send_wrapper)


def _same_host(origin: str, headers: dict) -> bool:
    """Allow same-origin requests when served on a host:port not listed (e.g. 127.0.0.1 vs localhost)."""
    host = headers.get(b"host", b"").decode().lower()
    return bool(host) and origin.split("://", 1)[-1] == host
