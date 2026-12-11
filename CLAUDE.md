# TRANSITIQ: notes for Claude

- One process: `python run.py` serves the FastAPI API (`/api`, `/auth`) and the NiceGUI frontend.
  The venv is at `.venv`. Run tests with `cd backend && ../.venv/bin/python -m pytest -q`.
- `backend/app/algorithms/smart_transit_dispatch.py` is the single source of scheduling logic. Keep it
  stdlib-only and free of I/O. Never re-implement allocation, recommendation or dispatch rules elsewhere: call it
  through `services/dispatch_service.py`. The R1 demo assertions in `tests/test_dispatch_engine.py` are
  authoritative.
- Never fabricate transit data. GTFS tables are written only by `scripts/import_gtfs.py`. Synthetic data lives in
  separate tables and is created by `services/seed.py`. Label UI data as REAL GTFS / SYNTHETIC / USER-SUBMITTED /
  SIMULATED / ESTIMATED.
- Security invariants: roles never come from requests; admin is only granted via the allowlist (verified email)
  or `manage_users.py`. Every protected route uses `api/deps.require(...)`. UI handlers call `Ctx.check(...)`.
  Sensitive actions need `recent=True`. Credentials are posted by native forms, never through the NiceGUI
  websocket. Escape user and API strings (`esc()` in Python, `esc()` in transitmap.js).
- NiceGUI 4: an async `@ui.refreshable` must be started with `widgets.defer(fn, *args)` from sync builders.
  Use `run.io_bound` for heavier service calls.
- Static assets are cache-busted by file mtime (`theme._V`). Restart the server after Python changes.
