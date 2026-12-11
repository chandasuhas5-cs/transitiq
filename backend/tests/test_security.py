import time
from datetime import timedelta

import jwt
import pyotp
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.conftest import login, make_user

ADMIN_ENDPOINTS = [("get", "/api/admin/users"), ("get", "/api/admin/audit"), ("get", "/api/admin/settings")]
OPERATOR_ENDPOINTS = [("get", "/api/buses"), ("get", "/api/analytics"), ("post", "/api/admin/dispatch/recommend"),
                      ("get", "/api/demand/predict")]


@pytest.mark.parametrize("method,path", ADMIN_ENDPOINTS + OPERATOR_ENDPOINTS)
def test_unauthenticated_rejected(client, method, path):
    assert getattr(client, method)(path).status_code == 401


@pytest.mark.parametrize("method,path", ADMIN_ENDPOINTS + OPERATOR_ENDPOINTS)
def test_passenger_cannot_use_operator_or_admin(passenger, method, path):
    client, csrf = passenger
    r = getattr(client, method)(path, headers={"x-csrf-token": csrf})
    assert r.status_code == 403


def test_operator_cannot_reach_admin_or_grant_admin(operator):
    client, csrf = operator
    h = {"x-csrf-token": csrf}
    for _, path in ADMIN_ENDPOINTS:
        assert client.get(path).status_code == 403
    me = client.get("/api/auth/me").json()["user"]
    r = client.post("/api/admin/users/roles", json={"user_id": me["id"], "role": "admin", "grant": True}, headers=h)
    assert r.status_code in (403, 422)
    r = client.post("/api/admin/users/roles", json={"user_id": me["id"], "role": "operator", "grant": True}, headers=h)
    assert r.status_code == 403
    assert "admin" not in client.get("/api/auth/me").json()["user"]["roles"]


def test_self_registration_never_grants_admin(client):
    # sneaky@ is on ADMIN_EMAILS, but local sign-up emails are unverified and roles never come from the request
    r = client.post("/auth/local/register", data={"name": "S", "email": "sneaky@example.test",
                                                  "password": "Unique-Pass-9182", "role": "admin"},
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/passenger"
    assert client.get("/api/auth/me").json()["user"]["roles"] == ["passenger"]


def test_passwords_hashed_with_argon2id(client):
    from app.database.db import get_conn, one
    uid, _, pw = make_user()
    with get_conn() as conn:
        h = one(conn, "SELECT password_hash FROM users WHERE id=?", (uid,))["password_hash"]
    assert h.startswith("$argon2id$") and pw not in h


def test_weak_passwords_rejected(client):
    from app.core import security
    assert security.password_problems("short")
    assert security.password_problems("password123")
    assert not security.password_problems("Correct-Horse-42!")


def test_csrf_required_for_state_change(passenger):
    client, csrf = passenger
    body = {"stop_id": "12182", "crowd_level": "High"}
    assert client.post("/api/reports", json=body).status_code == 403
    assert client.post("/api/reports", json=body, headers={"x-csrf-token": "wrong"}).status_code == 403
    assert client.post("/api/reports", json=body, headers={"x-csrf-token": csrf}).status_code == 201
    # duplicate report within the window is rejected
    assert client.post("/api/reports", json=body, headers={"x-csrf-token": csrf}).status_code == 429


def test_cross_origin_post_blocked(client):
    r = client.post("/auth/local/login", data={"email": "a@b.c", "password": "x"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_expired_and_revoked_sessions_rejected(passenger):
    from app.database.db import get_conn, iso, utcnow
    client, csrf = passenger
    assert client.get("/api/bookings").status_code == 200
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET expires_at=?", (iso(utcnow() - timedelta(minutes=1)),))
    assert client.get("/api/bookings").status_code == 401


def test_logout_revokes_session(passenger):
    client, csrf = passenger
    client.post("/auth/logout", data={"csrf_token": csrf}, follow_redirects=False)
    client.cookies.clear()
    assert client.get("/api/bookings").status_code == 401


def test_login_rate_limited_and_lockout(client):
    _, email, pw = make_user()
    for _ in range(5):
        r = client.post("/auth/local/login", data={"email": email, "password": "wrong-password"}, follow_redirects=False)
        assert "error" in r.headers["location"]
    # locked even with the correct password now
    r = client.post("/auth/local/login", data={"email": email, "password": pw}, follow_redirects=False)
    assert "Too%20many" in r.headers["location"]
    # per-IP limiter
    for _ in range(20):
        client.post("/auth/local/login", data={"email": "nobody@example.test", "password": "x"}, follow_redirects=False)
    r = client.post("/auth/local/login", data={"email": "nobody@example.test", "password": "x"}, follow_redirects=False)
    assert "Too%20many%20sign-in" in r.headers["location"]


def test_password_reset_does_not_reveal_accounts(client):
    a = client.post("/auth/password/forgot", data={"email": "ghost@example.test"}, follow_redirects=False)
    _, email, _ = make_user()
    b = client.post("/auth/password/forgot", data={"email": email}, follow_redirects=False)
    assert a.status_code == b.status_code == 303 and a.headers["location"] == b.headers["location"]


def test_admin_requires_mfa_then_works(client):
    from app.core import security
    uid, email, pw = make_user(("passenger", "admin"))
    csrf, loc = login(client, email, pw)
    assert loc == "/mfa"
    assert client.get("/api/admin/users").status_code == 403  # MFA pending
    secret = security.start_totp_enrollment(uid)
    r = client.post("/auth/mfa/verify", data={"code": "000000", "csrf_token": csrf}, follow_redirects=False)
    assert "error" in r.headers["location"]
    code = pyotp.TOTP(secret).now()
    r = client.post("/auth/mfa/verify", data={"code": code, "csrf_token": csrf}, follow_redirects=False)
    assert r.headers["location"] == "/admin"
    assert client.get("/api/admin/users").status_code == 200
    # replaying the same TOTP code fails
    assert not security.verify_totp(uid, code)


def test_dispatch_requires_operator_and_recent_auth(client):
    from app.database.db import get_conn, iso, utcnow
    _, email, pw = make_user(("passenger", "operator"))
    csrf, _ = login(client, email, pw)
    h = {"x-csrf-token": csrf}
    route = client.get("/api/routes/1").json()["route_id"]
    assert client.post("/api/demand", json={"route_id": route, "baseline": 400}, headers=h).status_code == 200
    recs = client.post("/api/admin/dispatch/recommend", headers=h).json()["recommendations"]
    rec = next(r for r in recs if r["route_id"] == route)
    with get_conn() as conn:  # make the sign-in "old"
        conn.execute("UPDATE sessions SET authenticated_at=?", (iso(utcnow() - timedelta(hours=1)),))
    body = {"route_id": rec["route_id"], "bus_id": rec["bus_id"]}
    assert client.post("/api/admin/dispatch/approve", json=body, headers=h).status_code == 403
    with get_conn() as conn:
        conn.execute("UPDATE sessions SET authenticated_at=?", (iso(),))
    r = client.post("/api/admin/dispatch/approve", json=body, headers=h)
    assert r.status_code == 200 and r.json()["status"] == "ReliefDispatch"
    # the same dispatch cannot be approved twice
    assert client.post("/api/admin/dispatch/approve", json=body, headers=h).status_code == 409
    client.post("/api/demand", json={"route_id": route, "baseline": None}, headers=h)


def test_passenger_cannot_dispatch(passenger):
    client, csrf = passenger
    r = client.post("/api/admin/dispatch/approve", json={"route_id": "1", "bus_id": "RES-02"},
                    headers={"x-csrf-token": csrf})
    assert r.status_code == 403


# ----------------------------------------------------------------- OIDC token validation
@pytest.fixture(scope="module")
def keys():
    good = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    evil = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return good, evil


def _token(key, **over):
    now = int(time.time())
    claims = {"iss": "https://accounts.google.com", "aud": "client-123", "sub": "42", "iat": now, "exp": now + 300,
              "nonce": "n-1", "email": "x@example.test", "email_verified": True, **over}
    return jwt.encode(claims, key, algorithm="RS256")


@pytest.mark.parametrize("over,signer", [
    ({"aud": "someone-else"}, "good"), ({"exp": int(time.time()) - 600}, "good"), ({"nonce": "other"}, "good"),
    ({"iss": "https://evil.example"}, "good"), ({}, "evil"),
])
def test_invalid_oauth_tokens_rejected(keys, over, signer):
    from app.core.oauth import OAuthError, verify_id_token
    good, evil = keys
    tok = _token(good if signer == "good" else evil, **over)
    with pytest.raises(OAuthError):
        verify_id_token("google", tok, "client-123", "n-1", lambda _t: good.public_key())


def test_valid_oauth_token_accepted(keys):
    from app.core.oauth import verified_email, verify_id_token
    good, _ = keys
    claims = verify_id_token("google", _token(good), "client-123", "n-1", lambda _t: good.public_key())
    assert verified_email("google", claims) == ("x@example.test", True)
    assert verified_email("microsoft", {"email": "x@corp.test"})[1] is False  # unverified MS email not trusted


def test_oauth_state_single_use_and_browser_bound(client):
    from app.core import oauth
    from app.core.security import _h
    from app.database.db import get_conn, iso, utcnow
    with get_conn() as conn:
        conn.execute("INSERT INTO oauth_states VALUES (?,?,?,?,?,?,?)",
                     (_h("st"), "google", "n", "v", _h("bind"), iso(), iso(utcnow() + timedelta(minutes=5))))
    with pytest.raises(oauth.OAuthError):
        oauth.consume_state("google", "st", "other-browser")
    with pytest.raises(oauth.OAuthError):   # consumed by the failed attempt: single use
        oauth.consume_state("google", "st", "bind")
