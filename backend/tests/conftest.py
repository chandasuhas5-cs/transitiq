import os
import sys
import tempfile
from pathlib import Path

import pytest

_TMP = tempfile.mkdtemp(prefix="transitiq-test-")
os.environ.update({
    "DATABASE_PATH": str(Path(_TMP) / "test.db"), "COOKIE_SECURE": "false", "PUBLIC_URL": "http://testserver",
    "ADMIN_EMAILS": "boss@example.test,sneaky@example.test", "OPERATOR_EMAILS": "",
    "APP_SECRET_KEY": "test-secret-key-not-for-production",
})
BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


@pytest.fixture(scope="session")
def app():
    from scripts.import_gtfs import import_feed
    from app.core.config import settings
    assert settings.gtfs_zip.exists(), "GTFS zip required for integration tests"
    import_feed(settings.gtfs_zip)
    from app.main import create_app
    return create_app(with_ui=False)


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient
    from app.core import security
    for lim in (security.login_ip_limiter, security.register_limiter, security.mfa_limiter, security.reset_limiter):
        lim.reset()
    with TestClient(app, base_url="http://testserver") as c:
        yield c


_counter = iter(range(10_000))


def make_user(roles=("passenger",), email=None, password="Correct-Horse-42!"):
    from app.core import security
    email = email or f"user{next(_counter)}@example.test"
    uid = security.create_local_user(email, "Test User", password, roles=roles, granted_by="test")
    return uid, email, password


def login(client, email, password):
    r = client.post("/auth/local/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    me = client.get("/api/auth/me").json()
    return me.get("csrf_token"), r.headers["location"]


@pytest.fixture()
def passenger(client):
    _, email, pw = make_user()
    csrf, _ = login(client, email, pw)
    return client, csrf


@pytest.fixture()
def operator(client):
    _, email, pw = make_user(("passenger", "operator"))
    csrf, _ = login(client, email, pw)
    return client, csrf
