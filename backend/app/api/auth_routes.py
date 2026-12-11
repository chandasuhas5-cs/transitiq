"""Browser authentication endpoints (form posts + redirects, cookie sessions)."""
from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.deps import client_ip, session_from_request
from app.core import oauth, security
from app.core.config import settings
from app.database.db import get_conn
from app.services import audit

router = APIRouter()
log = logging.getLogger("transitiq.auth")


def _cookie(resp, name: str, value: str, max_age: int) -> None:
    resp.set_cookie(name, value, max_age=max_age, httponly=True, secure=settings.cookie_secure,
                    samesite="lax", path="/")


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _err(path: str, msg: str) -> RedirectResponse:
    return _redirect(f"{path}?error={quote(msg)}")


def _start_session(request: Request, user: dict, target: str | None = None) -> RedirectResponse:
    admin = "admin" in user["roles"]
    token = security.create_session(user, mfa_verified=not admin, ip=client_ip(request),
                                    ua=request.headers.get("user-agent"))
    dest = "/mfa" if admin else (target or ("/operator" if "operator" in user["roles"] else "/passenger"))
    resp = _redirect(dest)
    _cookie(resp, security.SESSION_COOKIE, token, 60 * 60 * settings.session_hours)
    resp.delete_cookie(oauth.STATE_COOKIE, path="/")
    audit.log(user, "auth.login", user["provider"], None, ip=client_ip(request))
    return resp


def _form_csrf(request: Request, s: dict | None, token: str) -> dict:
    if not s or not security.csrf_ok(s, token):
        raise HTTPException(403, "Invalid session or CSRF token")
    return s


# ------------------------------------------------------------------ OIDC
@router.get("/auth/login/{provider}")
async def oauth_start(provider: str):
    if provider not in ("google", "microsoft"):
        raise HTTPException(404)
    try:
        url, binding = await oauth.build_authorization_url(provider)
    except oauth.OAuthError as exc:
        return _err("/login", str(exc))
    except Exception:  # network/discovery failure
        log.exception("OIDC discovery failed")
        return _err("/login", f"Could not reach {provider.title()} right now.")
    resp = RedirectResponse(url, status_code=302)
    _cookie(resp, oauth.STATE_COOKIE, binding, 600)
    return resp


@router.get("/auth/callback/{provider}")
async def oauth_callback(provider: str, request: Request, code: str = "", state: str = "", error: str = ""):
    if provider not in ("google", "microsoft"):
        raise HTTPException(404)
    if error:
        return _err("/login", "Sign-in was cancelled.")
    try:
        row = oauth.consume_state(provider, state, request.cookies.get(oauth.STATE_COOKIE))
        user = await oauth.complete_login(provider, code, row)
    except oauth.OAuthError as exc:
        audit.log(None, "auth.oauth_failed", provider, {"reason": str(exc)}, "failure", client_ip(request))
        return _err("/login", str(exc))
    if not user["is_active"]:
        return _err("/login", "This account is disabled.")
    return _start_session(request, user)


# ------------------------------------------------------------------ local fallback
@router.post("/auth/local/login")
def local_login(request: Request, email: str = Form(..., max_length=254), password: str = Form(..., max_length=256)):
    if not settings.enable_local_login:
        raise HTTPException(404)
    ip = client_ip(request) or "?"
    if not security.login_ip_limiter.hit(ip):
        return _err("/login", "Too many sign-in attempts. Wait a few minutes.")
    try:
        user = security.authenticate_local(email, password)
    except security.AuthError as exc:
        audit.log(None, "auth.login_failed", email[:254], None, "failure", ip)
        return _err("/login", str(exc))
    return _start_session(request, user)


@router.post("/auth/local/register")
def local_register(request: Request, name: str = Form(..., min_length=1, max_length=80),
                   email: str = Form(..., max_length=254), password: str = Form(..., max_length=256)):
    if not settings.enable_local_login:
        raise HTTPException(404)
    if not security.register_limiter.hit(client_ip(request) or "?"):
        return _err("/register", "Too many registrations from this network. Try later.")
    if "@" not in email or len(email) < 5:
        return _err("/register", "Enter a valid email address.")
    try:
        # self-registration always yields a passenger; the role is never taken from the request
        security.create_local_user(email, name, password)
    except ValueError as exc:
        if str(exc) == "ACCOUNT_EXISTS":
            return _redirect("/login?info=" + quote("If that email can be registered, you can now sign in."))
        return _err("/register", str(exc))
    user = security.authenticate_local(email, password)
    return _start_session(request, user)


@router.post("/auth/logout")
def logout(request: Request, csrf_token: str = Form("")):
    s = session_from_request(request)
    if s and security.csrf_ok(s, csrf_token):
        security.revoke_session(request.cookies.get(security.SESSION_COOKIE))
        audit.log(s["user"], "auth.logout", None, None, ip=client_ip(request))
    resp = _redirect("/")
    resp.delete_cookie(security.SESSION_COOKIE, path="/")
    return resp


# ------------------------------------------------------------------ MFA & re-auth
@router.post("/auth/mfa/verify")
def mfa_verify(request: Request, code: str = Form(..., max_length=10), csrf_token: str = Form(...)):
    s = _form_csrf(request, session_from_request(request), csrf_token)
    uid = s["user"]["id"]
    if not security.mfa_limiter.hit(f"mfa:{uid}"):
        return _err("/mfa", "Too many attempts. Wait a few minutes.")
    if not security.verify_totp(uid, code, confirm_enrollment=not s["user"]["mfa_enabled"]):
        audit.log(s["user"], "auth.mfa_failed", None, None, "failure", client_ip(request))
        return _err("/mfa", "That code is not valid.")
    token = request.cookies.get(security.SESSION_COOKIE)
    security.mark_session(token, mfa_verified=True, reauth=True)
    audit.log(s["user"], "auth.mfa_verified", None, None, ip=client_ip(request))
    return _redirect("/admin")


@router.post("/auth/reauth")
def reauth(request: Request, csrf_token: str = Form(...), code: str = Form(""), password: str = Form(""),
           next: str = Form("/operator")):
    s = _form_csrf(request, session_from_request(request), csrf_token)
    u = s["user"]
    if not security.mfa_limiter.hit(f"reauth:{u['id']}"):
        return _err("/reauth", "Too many attempts. Wait a few minutes.")
    ok = False
    if u["mfa_enabled"] and code:
        ok = security.verify_totp(u["id"], code)
    elif u["provider"] == "local" and password:
        try:
            ok = security.authenticate_local(u["email"], password)["id"] == u["id"]
        except security.AuthError:
            ok = False
    if not ok:
        audit.log(u, "auth.reauth_failed", None, None, "failure", client_ip(request))
        return _err("/reauth", "Verification failed.")
    security.mark_session(request.cookies.get(security.SESSION_COOKIE), reauth=True)
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
    return _redirect(safe_next)


# ------------------------------------------------------------------ password reset
@router.post("/auth/password/forgot")
def forgot(request: Request, email: str = Form(..., max_length=254)):
    generic = _redirect("/login?info=" + quote("If an account exists for that email, a reset link has been sent."))
    if not security.reset_limiter.hit(client_ip(request) or "?"):
        return generic
    token = security.create_reset_token(email)
    if token:
        # No mail server is configured in this prototype: the link goes to the server log only.
        log.warning("Password reset link for %s: %s/reset?token=%s", email, settings.public_url, token)
    return generic


@router.post("/auth/password/reset")
def do_reset(token: str = Form(..., max_length=100), password: str = Form(..., max_length=256)):
    try:
        security.reset_password(token, password)
    except (security.AuthError, ValueError) as exc:
        return _redirect(f"/reset?token={quote(token)}&error={quote(str(exc))}")
    return _redirect("/login?info=" + quote("Password updated. Please sign in."))


@router.get("/api/auth/me")
def me(request: Request):
    s = session_from_request(request)
    if not s:
        return JSONResponse({"authenticated": False}, status_code=401)
    u = s["user"]
    return {"authenticated": True, "user": {k: u[k] for k in ("id", "email", "name", "provider", "roles", "mfa_enabled")},
            "mfa_verified": s["mfa_verified"], "csrf_token": s["csrf"]}


@router.get("/api/auth/providers")
def providers():
    return {"google": settings.google_enabled(), "microsoft": settings.microsoft_enabled(),
            "local": settings.enable_local_login}


def admin_count() -> int:
    with get_conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM user_roles WHERE role='admin'").fetchone()[0]
