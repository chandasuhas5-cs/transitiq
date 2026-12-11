"""Runtime configuration, read from environment variables (and an optional .env file).

Secrets are only ever read from the environment; nothing secret is hardcoded.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
PROJECT_DIR = BACKEND_DIR.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_dotenv(PROJECT_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _csv(name: str) -> frozenset[str]:
    return frozenset(x.strip().lower() for x in _env(name).split(",") if x.strip())


def _bool(name: str, default: bool) -> bool:
    v = _env(name)
    return default if not v else v.lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    env: str = field(default_factory=lambda: _env("TRANSITIQ_ENV", "development"))
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL", "http://localhost:8080").rstrip("/"))
    db_path: Path = field(default_factory=lambda: Path(_env("DATABASE_PATH", str(BACKEND_DIR / "data" / "transitiq.db"))))
    gtfs_zip: Path = field(default_factory=lambda: Path(_env("GTFS_ZIP_PATH", str(BACKEND_DIR / "data" / "gtfs" / "hubballi.zip"))))
    gtfs_url: str = field(default_factory=lambda: _env("GTFS_URL", "https://maps.reclaim.city/gtfs/hubballi.zip"))
    timezone: str = field(default_factory=lambda: _env("TRANSIT_TIMEZONE", "Asia/Kolkata"))
    # A random per-process fallback means sessions don't survive restarts unless configured.
    storage_secret: str = field(default_factory=lambda: _env("APP_SECRET_KEY") or secrets.token_urlsafe(32))
    cookie_secure: bool = field(default_factory=lambda: _bool("COOKIE_SECURE", True))
    session_hours: int = field(default_factory=lambda: int(_env("SESSION_HOURS", "8")))
    admin_session_hours: int = field(default_factory=lambda: int(_env("ADMIN_SESSION_HOURS", "2")))
    reauth_minutes: int = field(default_factory=lambda: int(_env("REAUTH_MINUTES", "10")))
    allowed_origins: frozenset[str] = field(default_factory=lambda: _csv("ALLOWED_ORIGINS"))
    admin_emails: frozenset[str] = field(default_factory=lambda: _csv("ADMIN_EMAILS"))
    operator_emails: frozenset[str] = field(default_factory=lambda: _csv("OPERATOR_EMAILS"))
    enable_local_login: bool = field(default_factory=lambda: _bool("ENABLE_LOCAL_LOGIN", True))
    google_client_id: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_ID"))
    google_client_secret: str = field(default_factory=lambda: _env("GOOGLE_CLIENT_SECRET"))
    microsoft_client_id: str = field(default_factory=lambda: _env("MICROSOFT_CLIENT_ID"))
    microsoft_client_secret: str = field(default_factory=lambda: _env("MICROSOFT_CLIENT_SECRET"))
    microsoft_tenant: str = field(default_factory=lambda: _env("MICROSOFT_TENANT", "common"))
    microsoft_allowed_tenants: frozenset[str] = field(default_factory=lambda: _csv("MICROSOFT_ALLOWED_TENANTS"))
    tile_url: str = field(default_factory=lambda: _env("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"))
    tile_attribution: str = field(default_factory=lambda: _env(
        "MAP_TILE_ATTRIBUTION", '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'))
    # Model assumptions (configurable, not scientific constants)
    bus_capacity: int = field(default_factory=lambda: int(_env("DEFAULT_BUS_CAPACITY", "60")))
    trip_cost_inr: float = field(default_factory=lambda: float(_env("DEFAULT_TRIP_COST_INR", "350")))
    fare_inr: float = field(default_factory=lambda: float(_env("DEFAULT_FARE_INR", "20")))
    reserve_buses: int = field(default_factory=lambda: int(_env("RESERVE_BUSES", "12")))

    @property
    def origins(self) -> frozenset[str]:
        return self.allowed_origins or frozenset({self.public_url.lower()})

    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    def microsoft_enabled(self) -> bool:
        return bool(self.microsoft_client_id and self.microsoft_client_secret)


settings = Settings()
