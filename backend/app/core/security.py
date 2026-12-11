"""Authentication primitives: password hashing (Argon2id), server-side sessions, CSRF tokens,
rate limiting / lockout, TOTP MFA, role grants. Uses established libraries only."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path

import pyotp
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import settings
from app.database.db import get_conn, iso, one, rows, transaction, utcnow

SESSION_COOKIE = "tiq_session"
ROLES = ("passenger", "operator", "admin")
_ph = PasswordHasher()  # argon2-cffi default = Argon2id with per-hash random salt
_DUMMY_HASH = _ph.hash(secrets.token_urlsafe(16))
_COMMON = frozenset(
    (Path(__file__).with_name("common_passwords.txt").read_text(encoding="utf-8").split())
    if Path(__file__).with_name("common_passwords.txt").exists() else ())

MAX_FAILED = 5
LOCK_BASE_MINUTES = 5
IDLE_MINUTES = {"admin": 20, "default": 120}


class AuthError(Exception):
    """Generic authentication failure (message safe to show)."""


# ----------------------------------------------------------------------------- passwords
def password_problems(password: str, email: str = "") -> list[str]:
    probs = []
    if len(password) < 8:
        probs.append("Use at least 8 characters (12+ recommended).")
    if len(password) > 128:
        probs.append("Use at most 128 characters.")
    if password.lower() in _COMMON:
        probs.append("This password is too common.")
    local = email.split("@")[0].lower()
    if local and len(local) >= 4 and local in password.lower():
        probs.append("Don't include your email name in the password.")
    if len(set(password)) < 4:
        probs.append("Use a less repetitive password.")
    return probs


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    try:
        return _ph.verify(stored or _DUMMY_HASH, password) and stored is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


# ----------------------------------------------------------------------------- rate limiting
class RateLimiter:
    def __init__(self, limit: int, window_s: float) -> None:
        self.limit, self.window = limit, window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Record a hit; return False when the key is over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


login_ip_limiter = RateLimiter(20, 300)     # 20 login attempts per IP per 5 min
register_limiter = RateLimiter(5, 3600)
reset_limiter = RateLimiter(5, 3600)
mfa_limiter = RateLimiter(6, 300)


# ----------------------------------------------------------------------------- users & roles
def _user_with_roles(conn, user_id: int) -> dict | None:
    u = one(conn, "SELECT id, email, email_verified, name, provider, mfa_enabled, is_active, totp_secret "
                  "FROM users WHERE id=?", (user_id,))
    if not u:
        return None
    u["roles"] = sorted(r["role"] for r in rows(conn, "SELECT role FROM user_roles WHERE user_id=?", (user_id,)))
    return u


def get_user(user_id: int) -> dict | None:
    with get_conn() as conn:
        return _user_with_roles(conn, user_id)


def grant_role(conn, user_id: int, role: str, granted_by: str) -> None:
    if role not in ROLES:
        raise ValueError("Unknown role")
    conn.execute("INSERT OR IGNORE INTO user_roles VALUES (?,?,?,?)", (user_id, role, granted_by, iso()))


def apply_allowlist(conn, user_id: int, email: str, email_verified: bool) -> None:
    """Operator/admin roles come only from a server-side allowlist matched on a provider-verified email."""
    grant_role(conn, user_id, "passenger", "default")
    if not email_verified:
        return
    e = email.lower()
    if e in settings.operator_emails:
        grant_role(conn, user_id, "operator", "allowlist:OPERATOR_EMAILS")
    if e in settings.admin_emails:
        grant_role(conn, user_id, "admin", "allowlist:ADMIN_EMAILS")


def create_local_user(email: str, name: str, password: str, roles: tuple[str, ...] = ("passenger",),
                      granted_by: str = "self-registration", email_verified: bool = False) -> int:
    probs = password_problems(password, email)
    if probs:
        raise ValueError(" ".join(probs))
    with get_conn() as conn, transaction(conn):
        if one(conn, "SELECT id FROM users WHERE email=?", (email,)):
            raise ValueError("ACCOUNT_EXISTS")
        cur = conn.execute("INSERT INTO users (email, email_verified, name, provider, password_hash, created_at) "
                           "VALUES (?,?,?,?,?,?)", (email.strip(), int(email_verified), name.strip()[:80], "local",
                                                    hash_password(password), iso()))
        uid = cur.lastrowid
        for r in roles:
            grant_role(conn, uid, r, granted_by)
    return uid


def authenticate_local(email: str, password: str) -> dict:
    """Constant-ish work for unknown users; progressive lockout after repeated failures."""
    failure: str | None = None
    with get_conn() as conn:
        with transaction(conn):  # failure counters must commit, so errors are raised after the transaction
            u = one(conn, "SELECT id, password_hash, failed_logins, locked_until, is_active FROM users "
                          "WHERE email=? AND provider='local'", (email.strip(),))
            if not u:
                verify_password(None, password)
                failure = "Invalid email or password."
            elif u["locked_until"] and datetime.fromisoformat(u["locked_until"]) > utcnow():
                verify_password(None, password)
                failure = "Too many failed attempts. Try again later."
            elif not verify_password(u["password_hash"], password) or not u["is_active"]:
                fails = u["failed_logins"] + 1
                lock = None
                if fails >= MAX_FAILED:
                    lock = iso(utcnow() + timedelta(minutes=LOCK_BASE_MINUTES * 2 ** min(fails - MAX_FAILED, 6)))
                conn.execute("UPDATE users SET failed_logins=?, locked_until=? WHERE id=?", (fails, lock, u["id"]))
                failure = "Invalid email or password."
            else:
                if _ph.check_needs_rehash(u["password_hash"]):
                    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(password), u["id"]))
                conn.execute("UPDATE users SET failed_logins=0, locked_until=NULL WHERE id=?", (u["id"],))
        if failure:
            raise AuthError(failure)
        return _user_with_roles(conn, u["id"])


# ----------------------------------------------------------------------------- sessions
def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # tokens are 256-bit random; hashing protects DB leaks


def create_session(user: dict, mfa_verified: bool, ip: str | None = None, ua: str | None = None) -> str:
    token = secrets.token_urlsafe(32)
    hours = settings.admin_session_hours if "admin" in user["roles"] else settings.session_hours
    now = utcnow()
    with get_conn() as conn:
        conn.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?,0,?,?)",
                     (_h(token), user["id"], secrets.token_urlsafe(32), iso(now), iso(now + timedelta(hours=hours)),
                      iso(now), iso(now), int(mfa_verified), ip, (ua or "")[:200]))
    return token


def get_session(token: str | None, touch: bool = True) -> dict | None:
    """Returns {'user':..., 'csrf':..., 'mfa_verified':..., 'authenticated_at':...} or None."""
    if not token or len(token) > 100:
        return None
    now = utcnow()
    with get_conn() as conn:
        s = one(conn, "SELECT * FROM sessions WHERE token_hash=?", (_h(token),))
        if not s or s["revoked"] or datetime.fromisoformat(s["expires_at"]) <= now:
            return None
        user = _user_with_roles(conn, s["user_id"])
        if not user or not user["is_active"]:
            return None
        idle = IDLE_MINUTES["admin" if "admin" in user["roles"] else "default"]
        if now - datetime.fromisoformat(s["last_seen"]) > timedelta(minutes=idle):
            conn.execute("UPDATE sessions SET revoked=1 WHERE token_hash=?", (s["token_hash"],))
            return None
        if touch:
            conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (iso(now), s["token_hash"]))
    user.pop("totp_secret", None)
    return {"user": user, "csrf": s["csrf_token"], "mfa_verified": bool(s["mfa_verified"]),
            "authenticated_at": datetime.fromisoformat(s["authenticated_at"]), "token_hash": s["token_hash"]}


def needs_mfa(session: dict) -> bool:
    return "admin" in session["user"]["roles"] and not session["mfa_verified"]


def is_recent(session: dict) -> bool:
    return utcnow() - session["authenticated_at"] <= timedelta(minutes=settings.reauth_minutes)


def mark_session(token: str, *, mfa_verified: bool | None = None, reauth: bool = False) -> None:
    with get_conn() as conn:
        if mfa_verified is not None:
            conn.execute("UPDATE sessions SET mfa_verified=? WHERE token_hash=?", (int(mfa_verified), _h(token)))
        if reauth:
            conn.execute("UPDATE sessions SET authenticated_at=? WHERE token_hash=?", (iso(), _h(token)))


def revoke_session(token: str | None) -> None:
    if token:
        with get_conn() as conn:
            conn.execute("UPDATE sessions SET revoked=1 WHERE token_hash=?", (_h(token),))


def revoke_all_sessions(user_id: int) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (user_id,))


def csrf_ok(session: dict, supplied: str | None) -> bool:
    return bool(supplied) and hmac.compare_digest(session["csrf"], supplied)


# ----------------------------------------------------------------------------- TOTP MFA
def start_totp_enrollment(user_id: int) -> str:
    with get_conn() as conn:
        u = one(conn, "SELECT mfa_enabled, totp_secret FROM users WHERE id=?", (user_id,))
        if u and u["mfa_enabled"]:
            raise ValueError("MFA already enrolled")
        if u and u["totp_secret"]:
            return u["totp_secret"]  # keep the pending secret stable across page reloads
        secret = pyotp.random_base32()
        conn.execute("UPDATE users SET totp_secret=? WHERE id=?", (secret, user_id))
    return secret


def totp_uri(secret: str, email: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name="TRANSITIQ")


def verify_totp(user_id: int, code: str, confirm_enrollment: bool = False) -> bool:
    code = (code or "").strip().replace(" ", "")
    if not (code.isdigit() and len(code) == 6):
        return False
    with get_conn() as conn, transaction(conn):
        u = one(conn, "SELECT totp_secret, mfa_enabled, totp_last_step FROM users WHERE id=?", (user_id,))
        if not u or not u["totp_secret"] or (not u["mfa_enabled"] and not confirm_enrollment):
            return False
        totp = pyotp.TOTP(u["totp_secret"])
        now_step = int(time.time()) // 30
        for step in (now_step - 1, now_step, now_step + 1):
            if hmac.compare_digest(totp.at(step * 30), code):
                if step <= u["totp_last_step"]:
                    return False  # replayed code
                conn.execute("UPDATE users SET totp_last_step=?, mfa_enabled=1 WHERE id=?", (step, user_id))
                return True
    return False


# ----------------------------------------------------------------------------- password reset
def create_reset_token(email: str) -> str | None:
    """Returns a token for delivery, or None. Callers must respond identically either way."""
    with get_conn() as conn:
        u = one(conn, "SELECT id FROM users WHERE email=? AND provider='local' AND is_active=1", (email.strip(),))
        if not u:
            return None
        token = secrets.token_urlsafe(32)
        conn.execute("INSERT INTO password_resets VALUES (?,?,?,0)",
                     (_h(token), u["id"], iso(utcnow() + timedelta(minutes=30))))
        return token


def reset_password(token: str, new_password: str) -> None:
    with get_conn() as conn, transaction(conn):
        r = one(conn, "SELECT pr.user_id, pr.expires_at, pr.used, u.email FROM password_resets pr "
                      "JOIN users u ON u.id=pr.user_id WHERE token_hash=?", (_h(token or ""),))
        if not r or r["used"] or datetime.fromisoformat(r["expires_at"]) <= utcnow():
            raise AuthError("This reset link is invalid or has expired.")
        probs = password_problems(new_password, r["email"])
        if probs:
            raise ValueError(" ".join(probs))
        conn.execute("UPDATE password_resets SET used=1 WHERE token_hash=?", (_h(token),))
        conn.execute("UPDATE users SET password_hash=?, failed_logins=0, locked_until=NULL WHERE id=?",
                     (hash_password(new_password), r["user_id"]))
        conn.execute("UPDATE sessions SET revoked=1 WHERE user_id=?", (r["user_id"],))
