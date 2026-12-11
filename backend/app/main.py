"""TRANSITIQ application: FastAPI REST API + NiceGUI (Python) frontend served from one process.

Run from the project root:  python run.py   (or: uvicorn app.main:app --app-dir backend)
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import FastAPI

from app.api import auth_routes, routes
from app.core.config import PROJECT_DIR, settings
from app.core.middleware import SecurityMiddleware
from app.database.db import get_conn, init_db, one
from app.services import seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("transitiq")


def _bootstrap() -> None:
    init_db()
    with get_conn() as conn:
        has_gtfs = one(conn, "SELECT 1 AS x FROM routes LIMIT 1")
    if not has_gtfs:
        log.warning("No GTFS data imported yet. Run: python backend/scripts/import_gtfs.py "
                    "(or upload a GTFS ZIP from the admin console).")
        return
    log.info("Synthetic data: %s", seed.seed_if_empty())


def create_app(with_ui: bool = True) -> FastAPI:
    _bootstrap()
    api = FastAPI(title="TRANSITIQ API", version="1.0.0", docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json")
    api.add_middleware(SecurityMiddleware)
    api.include_router(auth_routes.router)
    api.include_router(routes.router)
    if with_ui:
        sys.path.insert(0, str(PROJECT_DIR))
        from frontend import ui_app  # noqa: WPS433  (registers NiceGUI pages)
        ui_app.mount(api)
    return api


app = create_app(with_ui="pytest" not in sys.modules)
