# TRANSITIQ

**Predict Demand. Prevent Crowding. Move Smarter.**

TRANSITIQ is a public-transport intelligence platform for the Hubballi–Dharwad twin cities. It puts the real
HDBRTS bus network (GTFS) on an OpenStreetMap map. Riders report crowding and missed boardings. Demand is
estimated with an explainable model. A standalone dispatch engine recommends relief buses, and operators approve
each dispatch before anything moves.

> Independent prototype. Not an official HDBRTS service. Demand, fleet and occupancy figures are synthetic or
> estimated. Bus positions are simulated from the timetable (see [Data labelling](#data-labelling)).

## Architecture

```
Browser ──HTTP/WebSocket──▶ one Python process (uvicorn)
                            ├── FastAPI REST API        /api/*      (role checks on every protected route)
                            ├── Auth endpoints          /auth/*     (OIDC + local fallback, form posts)
                            └── NiceGUI frontend        /, /passenger, /operator, /admin …
                                     │  (UI actions call the same services and re-check the session)
                                     ▼
                         app/services  ──▶ app/algorithms/smart_transit_dispatch.py  (stdlib only, no I/O)
                                     │
                                     ▼
                                SQLite (WAL)
```

The frontend is written in **Python with NiceGUI** (Vue/Quasar under the hood), not React. The map is
Leaflet + Leaflet.markercluster, driven by a small module (`frontend/static/transitmap.js`) that reads only from
the TRANSITIQ API. Charts use ECharts through NiceGUI.

```
transitiq/
├── run.py                         start everything
├── backend/
│   ├── app/
│   │   ├── algorithms/smart_transit_dispatch.py   core dispatch engine (standalone)
│   │   ├── api/        routes.py (REST), auth_routes.py, deps.py (authorization)
│   │   ├── core/       config, security (Argon2id, sessions, CSRF, TOTP, rate limits), oauth, middleware
│   │   ├── database/   schema.sql, db.py
│   │   ├── schemas/    Pydantic request models
│   │   └── services/   network (GTFS), demand, queue_model, dispatch_service (engine adapter),
│   │                   simulation, analytics, passenger, seed (synthetic data), audit
│   ├── scripts/        import_gtfs.py, manage_users.py, create_demo_accounts.py
│   ├── data/gtfs/      hubballi.zip (downloaded)
│   └── tests/          engine, security and service tests
└── frontend/
    ├── ui_app.py       landing page and mount
    ├── pages_auth.py   sign-in, register, reset, MFA, re-auth
    ├── pages_passenger.py / pages_operator.py / pages_admin.py
    ├── theme.py, widgets.py, session.py
    └── static/         transitiq.css, transitmap.js
```

## Technology

| Layer | Used |
|---|---|
| Frontend | Python 3.11+, NiceGUI 4 (Vue 3 + Quasar + Tailwind), Leaflet 1.9.4, Leaflet.markercluster 1.5.3, ECharts |
| Backend | FastAPI, Pydantic v2, SQLite, uvicorn |
| Security | argon2-cffi (Argon2id), PyJWT + cryptography (OIDC ID-token checks), pyotp (TOTP), segno (QR) |
| Data | HDBRTS GTFS, OpenStreetMap tiles |

Pandas is not used: the standard-library `csv` module is enough for this feed.

## Installation

Prerequisites: Python ≥ 3.11 (developed on 3.14) and [uv](https://docs.astral.sh/uv/) or pip.

```bash
cd transitiq
uv venv .venv && uv pip install --python .venv/bin/python nicegui fastapi "uvicorn[standard]" argon2-cffi "pyjwt[crypto]" httpx pyotp segno pytest
cp .env.example .env      # then set APP_SECRET_KEY at minimum
```

## Import the GTFS network

```bash
.venv/bin/python backend/scripts/import_gtfs.py              # downloads hubballi.zip if missing, then imports
.venv/bin/python backend/scripts/import_gtfs.py --download   # force a fresh download
.venv/bin/python backend/scripts/import_gtfs.py --zip /path/feed.zip
```

The importer reads the ZIP in memory, with size and compression-ratio guards. It checks that the required files
are present and validates coordinates, route/trip/stop/service references and time formats. Shape points are
sorted by `shape_pt_sequence`, and missing intermediate times are interpolated. Everything runs in one
transaction. Re-running it is safe: routes and stops are upserted so rider reports keep working, and the other
GTFS tables are rebuilt. It prints statistics and sample errors. Rows that fail validation are skipped and counted,
never invented. Admins can also upload a ZIP from **Admin → GTFS data** if the download is unavailable.

The current feed imports **2,332 stops, 632 routes, 8,669 trips, 194,059 stop times and 626 shapes (63,584 points)**,
with 2 service calendars valid 2026‑08‑24 to 2027‑02‑20 and 0 validation errors. `calendar_dates.txt` is absent
from this feed; the importer handles it when present.

On first start the server generates the synthetic layer (fleet, fares, historical demand) from the timetable.

## Run

```bash
.venv/bin/python run.py            # http://localhost:8080   (API docs: /api/docs)
```

Frontend and backend are the same process, so there is nothing separate to start.

### Accounts

- **Passengers**: sign up at `/register`, or use Google/Microsoft once configured.
- **Demo accounts (development only)**: `.venv/bin/python backend/scripts/create_demo_accounts.py` creates a
  rider, an operator and an admin with random passwords and writes them to `.demo-accounts` (git-ignored,
  mode 600).

### Secure admin provisioning

Nobody can choose a role at sign-up. Self-registration always produces a passenger. Elevated roles come from:

1. **Allowlists**: `ADMIN_EMAILS` / `OPERATOR_EMAILS`, applied at sign-in **only** when the identity provider
   asserts the email is verified (Google `email_verified=true`; Microsoft `xms_edov=true`). Locally registered
   emails are unverified and never match.
2. **Provisioning script** (server shell only):
   `python backend/scripts/manage_users.py create-admin --email you@org --name "Ops Lead"`
   (prompts for the password; also `grant`, `revoke`, `reset-mfa`, `list`).
3. In the UI or API, admins can grant or revoke **operator** only. The admin role cannot be granted over HTTP.

Admins must enrol **TOTP MFA** at first sign-in (QR code at `/mfa`). Until they verify, every admin endpoint
returns 403.

## Google and Microsoft sign-in

Both use the OpenID Connect **Authorization Code flow with PKCE (S256)**:

1. `/auth/login/{provider}` creates `state`, `nonce` and a PKCE verifier. They are stored server-side (state
   hashed, 10‑minute expiry) and bound to the browser with an HttpOnly cookie.
2. The provider redirects to `/auth/callback/{provider}`. The state is single-use and must match the browser
   binding. The code is exchanged with the client secret plus the PKCE verifier.
3. The ID token is verified with the provider's JWKS (RS256 signature) and checked for `iss`, `aud`, `exp`, `iat`
   and `nonce`. Microsoft tokens must also come from an allowed tenant if one is configured.
4. Users are keyed by provider + subject (Microsoft: `tid:oid`). Accounts are never auto-linked by email.

TRANSITIQ never sees or stores Google or Microsoft passwords.

**Google**: Google Cloud Console → APIs & Services → Credentials → OAuth client (Web). Authorized redirect URI:
`{PUBLIC_URL}/auth/callback/google`. Put the ID and secret in `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`.

**Microsoft**: Entra admin center → App registrations → New (Web). Redirect URI:
`{PUBLIC_URL}/auth/callback/microsoft`. Create a client secret. Set `MICROSOFT_CLIENT_ID`,
`MICROSOFT_CLIENT_SECRET`, `MICROSOFT_TENANT` (`common`, `organizations` or a tenant ID) and optionally
`MICROSOFT_ALLOWED_TENANTS`. To let Microsoft accounts match the allowlists, add the optional claim `xms_edov`.

Until configured, the provider buttons appear greyed out. Local login can be disabled with `ENABLE_LOCAL_LOGIN=false`.

## Security summary

- Passwords: Argon2id (argon2-cffi defaults, unique salts), minimum 8 characters with 12+ recommended,
  common-password blocklist, rehash on parameter change.
- Sessions: random 256-bit token in an `HttpOnly; Secure; SameSite=Lax` cookie, stored only as a SHA-256 hash.
  Absolute expiry (8 h; 2 h for admins), idle timeout (2 h; 20 min for admins), revocation on logout,
  password reset and role change. No tokens in localStorage.
- CSRF: per-session token required in `X-CSRF-Token` for API writes and as a hidden field for form posts. An
  Origin check blocks cross-site POSTs and WebSocket upgrades.
- Rate limiting and lockout: per-IP login limit, progressive per-account lockout (5 failures → 5, 10, 20 … min),
  limits on registration, password reset, MFA attempts and crowd reports.
- Re-authentication within `REAUTH_MINUTES` (TOTP or password, or signing in again for OIDC users) is required
  for dispatch approval, applying fleet changes, settings, role changes and GTFS import.
- Authorization is enforced on every protected API route (`require(...)`), and every UI action re-checks the
  session and role.
- Audit log of logins, failures, MFA, dispatches, fleet, settings, roles and imports.
- Security headers: CSP, `X-Frame-Options: DENY`, `nosniff`, Referrer-Policy, and HSTS when served over HTTPS.
  No CORS is enabled (same-origin only).
- Password reset never reveals whether an account exists. Without a mail server, reset links are written to the
  server log (configure a mailer before production use).

## The dispatch engine

`backend/app/algorithms/smart_transit_dispatch.py`: Python 3.11+, standard library only, dataclasses with slots,
`str` Enums, dict lookups, `heapq` allocation, and a frozen `DispatchRecommendation`.

```bash
cd backend && ../.venv/bin/python -m app.algorithms.smart_transit_dispatch   # runs the R1/R2 demo
```

Demo R1 output: demand 145, capacity 100, overflow 45, wait 24.31 → 10.0 min, saved 14.3, benefit 698.38,
net gain 578.38.

The backend calls the engine through `services/dispatch_service.py`. That module builds a snapshot
`TransitSystem` (one engine route per GTFS route, one-hour operating window, demand = estimate + active
bookings), asks the engine, and persists the result. When approving, the server recomputes the recommendation
and never trusts numbers sent by the client.

## Demand and queue model

- Report weight `w(t) = exp(−λt)`, with `λ = ln2 / half-life` (15 min by default). Reports older than 90 min are
  ignored. A rider can't report the same stop twice within 5 minutes, and there is a per-rider hourly cap.
  Disagreeing reports are flagged as conflicting.
- Crowd level maps to occupancy: Low 0.35, Moderate 0.65, High 0.95, Extreme 1.20 (assumption).
- **Estimated demand = 0.4 × historical + 0.6 × recent estimate.** The weights are configurable assumptions, set
  in **Admin → Thresholds**.
- Class schedules and events add an uplift, spread across the routes that serve the stop.
- Queue: served = min(waiting, available seats), unserved = waiting − served, next queue = unserved + arrivals.
  Baseline wait is headway ÷ 2, and each missed bus adds one headway.

## Tests

```bash
cd backend && ../.venv/bin/python -m pytest -q
```

55 tests:
- Dispatch engine: all demo assertions; invalid bus and booking transitions; cancellation; capacity; demand sync;
  allocation; rebalancing; dispatch with and without approval; fleet shortage; immutability.
- Security: unauthenticated and passenger access to admin and operator endpoints; operator privilege escalation;
  self-registration can't become admin; Argon2id storage; weak passwords; CSRF; cross-origin block; expired and
  revoked sessions; rate limiting and lockout; reset non-disclosure; admin MFA plus TOTP replay; dispatch needing
  recent auth; invalid OIDC tokens (wrong audience, issuer, nonce or signature; expired); single-use, browser-bound
  OAuth state.
- Services: GTFS import validity and repeatability, decay weighting, report validation, queue model, public
  endpoints and journeys, and simulation reporting only calculated changes.

## Data labelling

| Label | What |
|---|---|
| **REAL GTFS** | route IDs and names, stop names and coordinates, route shapes, scheduled trips and times |
| **SYNTHETIC** | fleet (one vehicle per concurrently running trip, plus 12 reserve buses), fares, historical hourly demand, trip costs |
| **USER-SUBMITTED** | crowd reports, passenger counts, missed-boarding reports, bookings |
| **SIMULATED** | bus positions (timetable-based progress along the GTFS shape), what-if scenarios |
| **ESTIMATED** | demand forecasts, occupancy, seats free, waiting times, recommendations |

**Bus locations are simulated.** No live GPS feed is used, and the UI labels positions SIMULATED everywhere they
appear.

## Map data and attribution

- Tiles: © OpenStreetMap contributors (`tile.openstreetmap.org`). Usage follows the OSMF tile policy: the
  attribution stays visible and nothing is bulk-downloaded. The tile URL is configurable via `MAP_TILE_URL`. Use
  your own or a commercial tile server for production traffic.
- Transit data: Hubballi–Dharwad (HDBRTS) GTFS from [Reclaim Chennai / India_GTFS](https://github.com/reclaimchennai/India_GTFS/blob/main/karnataka/README.md),
  downloaded from `https://maps.reclaim.city/gtfs/hubballi.zip`.

## Known limitations

- No live vehicle locations or occupancy. Both are simulated or estimated as described above.
- Demand history, fares, fleet size and trip costs are synthetic placeholders, not HDBRTS figures. The default
  relief-trip cost is ₹350 (marginal cost assumption). With the spec's benefit weight of 0.25 per
  passenger-minute, a higher cost makes most relief trips unprofitable.
- One bus is modelled as one trip per one-hour window, a simplification of real vehicle blocks.
- The journey planner handles direct and one-transfer trips and uses representative stop sequences per route.
- In-memory rate limits reset on restart and are per process. Use a shared store if you run several workers.
- Password-reset emails are not sent (no mailer configured); links go to the server log.
- Leaflet and the fonts load from public CDNs (unpkg, Google Fonts). Self-host them for offline or strict-CSP
  deployments.
- The SQLite database is single-node. Use PostgreSQL for multi-instance deployments.
