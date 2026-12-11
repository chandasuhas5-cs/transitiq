"""OpenID Connect sign-in with Google and Microsoft (Authorization Code + PKCE S256).

Validates state (single use, bound to the browser), nonce, issuer, audience, expiry and signature
(JWKS from the provider's discovery document). TRANSITIQ never sees provider passwords.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from urllib.parse import urlencode

import httpx
import jwt
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.security import _h, apply_allowlist
from app.database.db import get_conn, iso, one, transaction, utcnow

STATE_COOKIE = "tiq_oauth"
_discovery_cache: dict[str, tuple[float, dict]] = {}
_jwks_clients: dict[str, jwt.PyJWKClient] = {}


class OAuthError(Exception):
    pass


@dataclass(frozen=True)
class Provider:
    name: str
    client_id: str
    client_secret: str
    discovery_url: str
    scopes: str = "openid email profile"


def provider(name: str) -> Provider:
    if name == "google" and settings.google_enabled():
        return Provider("google", settings.google_client_id, settings.google_client_secret,
                        "https://accounts.google.com/.well-known/openid-configuration")
    if name == "microsoft" and settings.microsoft_enabled():
        return Provider("microsoft", settings.microsoft_client_id, settings.microsoft_client_secret,
                        f"https://login.microsoftonline.com/{settings.microsoft_tenant}/v2.0/.well-known/openid-configuration")
    raise OAuthError(f"{name.title()} sign-in is not configured on this server.")


def redirect_uri(name: str) -> str:
    return f"{settings.public_url}/auth/callback/{name}"


async def discovery(p: Provider) -> dict:
    cached = _discovery_cache.get(p.discovery_url)
    if cached and time.time() - cached[0] < 3600:
        return cached[1]
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.get(p.discovery_url)
        r.raise_for_status()
        doc = r.json()
    _discovery_cache[p.discovery_url] = (time.time(), doc)
    return doc


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


async def build_authorization_url(name: str) -> tuple[str, str]:
    """Returns (url, browser_binding). Caller sets the binding in an HttpOnly cookie."""
    p = provider(name)
    doc = await discovery(p)
    state, nonce, verifier, binding = (secrets.token_urlsafe(32) for _ in range(4))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    with get_conn() as conn:
        conn.execute("DELETE FROM oauth_states WHERE expires_at < ?", (iso(),))
        conn.execute("INSERT INTO oauth_states VALUES (?,?,?,?,?,?,?)",
                     (_h(state), name, nonce, verifier, _h(binding), iso(), iso(utcnow() + timedelta(minutes=10))))
    params = {"client_id": p.client_id, "response_type": "code", "redirect_uri": redirect_uri(name),
              "scope": p.scopes, "state": state, "nonce": nonce, "code_challenge": challenge,
              "code_challenge_method": "S256"}
    if name == "google":
        params["prompt"] = "select_account"
    return f"{doc['authorization_endpoint']}?{urlencode(params)}", binding


def consume_state(name: str, state: str, binding: str | None) -> dict:
    if not state or not binding:
        raise OAuthError("Sign-in session expired. Please try again.")
    with get_conn() as conn, transaction(conn):
        row = one(conn, "SELECT * FROM oauth_states WHERE state_hash=?", (_h(state),))
        conn.execute("DELETE FROM oauth_states WHERE state_hash=?", (_h(state),))  # single use
    if not row or row["provider"] != name or datetime.fromisoformat(row["expires_at"]) < utcnow():
        raise OAuthError("Sign-in session expired. Please try again.")
    if not secrets.compare_digest(row["browser_binding"], _h(binding)):
        raise OAuthError("Sign-in was started in a different browser.")
    return row


def expected_issuers(name: str, claims_unverified: dict) -> list[str]:
    if name == "google":
        return ["https://accounts.google.com", "accounts.google.com"]
    tid = claims_unverified.get("tid", "")
    if settings.microsoft_tenant not in ("common", "organizations", "consumers") and tid != settings.microsoft_tenant:
        raise OAuthError("Microsoft account is from a tenant that is not allowed.")
    if settings.microsoft_allowed_tenants and tid.lower() not in settings.microsoft_allowed_tenants:
        raise OAuthError("Microsoft account is from a tenant that is not allowed.")
    return [f"https://login.microsoftonline.com/{tid}/v2.0"]


def verify_id_token(name: str, id_token: str, client_id: str, nonce: str,
                    key_resolver: Callable[[str], object]) -> dict:
    """Signature, iss, aud, exp, iat and nonce checks. key_resolver(token) -> public key."""
    try:
        unverified = jwt.decode(id_token, options={"verify_signature": False})
        key = key_resolver(id_token)
        claims = jwt.decode(id_token, key=key, algorithms=["RS256"], audience=client_id,
                            issuer=expected_issuers(name, unverified), leeway=60,
                            options={"require": ["exp", "iat", "iss", "aud", "sub"]})
    except OAuthError:
        raise
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise OAuthError(f"Identity token rejected ({type(exc).__name__}).") from None
    if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
        raise OAuthError("Identity token rejected (nonce mismatch).")
    return claims


def verified_email(name: str, claims: dict) -> tuple[str, bool]:
    if name == "google":
        return claims.get("email", ""), claims.get("email_verified") is True
    # Microsoft: `email` is mutable/unverified unless the optional xms_edov claim says otherwise.
    email = claims.get("email") or claims.get("preferred_username") or ""
    return email, claims.get("xms_edov") is True or claims.get("email_verified") is True


async def complete_login(name: str, code: str, state_row: dict) -> dict:
    p = provider(name)
    doc = await discovery(p)
    async with httpx.AsyncClient(timeout=10) as client:
        r = await client.post(doc["token_endpoint"], data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(name),
            "client_id": p.client_id, "client_secret": p.client_secret, "code_verifier": state_row["code_verifier"]})
    if r.status_code != 200 or "id_token" not in r.json():
        raise OAuthError("The sign-in provider did not return a valid identity token.")
    jwks = _jwks_clients.setdefault(doc["jwks_uri"], jwt.PyJWKClient(doc["jwks_uri"], cache_keys=True))
    claims = await run_in_threadpool(verify_id_token, name, r.json()["id_token"], p.client_id, state_row["nonce"],
                                     lambda tok: jwks.get_signing_key_from_jwt(tok).key)
    subject = claims["oid"] if name == "microsoft" and claims.get("oid") else claims["sub"]
    if name == "microsoft":
        subject = f"{claims.get('tid', '')}:{subject}"
    email, email_ok = verified_email(name, claims)
    if not email:
        raise OAuthError("Your account did not share an email address.")
    display = (claims.get("name") or email.split("@")[0])[:80]
    with get_conn() as conn, transaction(conn):
        u = one(conn, "SELECT id FROM users WHERE provider=? AND provider_subject=?", (name, subject))
        if u:
            uid = u["id"]
            conn.execute("UPDATE users SET name=?, email_verified=? WHERE id=?", (display, int(email_ok), uid))
        else:
            if one(conn, "SELECT id FROM users WHERE email=?", (email,)):
                # never auto-link accounts across providers (prevents account takeover via unverified email)
                raise OAuthError("An account with this email already uses a different sign-in method.")
            uid = conn.execute("INSERT INTO users (email, email_verified, name, provider, provider_subject, created_at) "
                               "VALUES (?,?,?,?,?,?)", (email, int(email_ok), display, name, subject, iso())).lastrowid
        apply_allowlist(conn, uid, email, email_ok)
    from app.core.security import get_user
    return get_user(uid)
