-- TRANSITIQ SQLite schema.
-- Section 1: REAL GTFS DATA (imported verbatim from the published feed, never edited by the app)
CREATE TABLE IF NOT EXISTS gtfs_agency (
    agency_id TEXT PRIMARY KEY, agency_name TEXT NOT NULL, agency_url TEXT, agency_timezone TEXT
);
CREATE TABLE IF NOT EXISTS routes (
    route_id TEXT PRIMARY KEY, agency_id TEXT, short_name TEXT, long_name TEXT,
    route_type INTEGER, shape_id TEXT, source TEXT NOT NULL DEFAULT 'GTFS'
);
CREATE TABLE IF NOT EXISTS stops (
    stop_id TEXT PRIMARY KEY, name TEXT NOT NULL,
    lat REAL NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lon REAL NOT NULL CHECK (lon BETWEEN -180 AND 180),
    source TEXT NOT NULL DEFAULT 'GTFS'
);
CREATE INDEX IF NOT EXISTS ix_stops_name ON stops(name);
CREATE TABLE IF NOT EXISTS service_calendars (
    service_id TEXT PRIMARY KEY, monday INTEGER, tuesday INTEGER, wednesday INTEGER, thursday INTEGER,
    friday INTEGER, saturday INTEGER, sunday INTEGER, start_date TEXT NOT NULL, end_date TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_calendar_dates (
    service_id TEXT NOT NULL, date TEXT NOT NULL, exception_type INTEGER NOT NULL,
    PRIMARY KEY (service_id, date)
);
CREATE TABLE IF NOT EXISTS trips (
    trip_id TEXT PRIMARY KEY, route_id TEXT NOT NULL REFERENCES routes(route_id),
    service_id TEXT NOT NULL, headsign TEXT, direction_id INTEGER, shape_id TEXT,
    start_sec INTEGER, end_sec INTEGER
);
CREATE INDEX IF NOT EXISTS ix_trips_route ON trips(route_id);
CREATE INDEX IF NOT EXISTS ix_trips_time ON trips(start_sec, end_sec);
CREATE TABLE IF NOT EXISTS stop_times (
    trip_id TEXT NOT NULL REFERENCES trips(trip_id) ON DELETE CASCADE,
    stop_sequence INTEGER NOT NULL, stop_id TEXT NOT NULL REFERENCES stops(stop_id),
    arrival_sec INTEGER NOT NULL, departure_sec INTEGER NOT NULL,
    PRIMARY KEY (trip_id, stop_sequence)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS ix_stop_times_stop ON stop_times(stop_id, departure_sec);
CREATE TABLE IF NOT EXISTS route_shapes (
    shape_id TEXT NOT NULL, seq INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL,
    PRIMARY KEY (shape_id, seq)
) WITHOUT ROWID;
-- derived from GTFS (representative trip per route); regenerated on each import
CREATE TABLE IF NOT EXISTS route_stops (
    route_id TEXT NOT NULL REFERENCES routes(route_id), seq INTEGER NOT NULL,
    stop_id TEXT NOT NULL REFERENCES stops(stop_id), offset_sec INTEGER NOT NULL,
    PRIMARY KEY (route_id, seq)
);
CREATE INDEX IF NOT EXISTS ix_route_stops_stop ON route_stops(stop_id);
CREATE TABLE IF NOT EXISTS gtfs_import_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, imported_at TEXT NOT NULL, source TEXT NOT NULL,
    stats_json TEXT NOT NULL, feed_start TEXT, feed_end TEXT
);

-- Section 2: ACCOUNTS & SECURITY
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE, email_verified INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL, provider TEXT NOT NULL CHECK (provider IN ('google','microsoft','local')),
    provider_subject TEXT, password_hash TEXT, totp_secret TEXT, mfa_enabled INTEGER NOT NULL DEFAULT 0,
    totp_last_step INTEGER NOT NULL DEFAULT 0,
    failed_logins INTEGER NOT NULL DEFAULT 0, locked_until TEXT, is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, UNIQUE (provider, provider_subject)
);
CREATE TABLE IF NOT EXISTS user_roles (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('passenger','operator','admin')),
    granted_by TEXT NOT NULL, granted_at TEXT NOT NULL, PRIMARY KEY (user_id, role)
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    csrf_token TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, last_seen TEXT NOT NULL,
    authenticated_at TEXT NOT NULL, mfa_verified INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0,
    ip TEXT, user_agent TEXT
);
CREATE INDEX IF NOT EXISTS ix_sessions_user ON sessions(user_id);
CREATE TABLE IF NOT EXISTS oauth_states (
    state_hash TEXT PRIMARY KEY, provider TEXT NOT NULL, nonce TEXT NOT NULL, code_verifier TEXT NOT NULL,
    browser_binding TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS password_resets (
    token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, actor_user_id INTEGER, actor_email TEXT,
    action TEXT NOT NULL, target TEXT, detail_json TEXT, ip TEXT, outcome TEXT NOT NULL DEFAULT 'success'
);
CREATE INDEX IF NOT EXISTS ix_audit_at ON audit_logs(at);

-- Section 3: OPERATIONS (synthetic fleet / config; labelled by `source`)
CREATE TABLE IF NOT EXISTS buses (
    bus_id TEXT PRIMARY KEY, capacity INTEGER NOT NULL CHECK (capacity > 0),
    operating_cost_per_trip REAL NOT NULL CHECK (operating_cost_per_trip >= 0),
    home_route_id TEXT REFERENCES routes(route_id), assigned_route_id TEXT REFERENCES routes(route_id),
    status TEXT NOT NULL CHECK (status IN ('Available','Assigned','ReliefDispatch','Maintenance','Retired')),
    depot TEXT, source TEXT NOT NULL DEFAULT 'SYNTHETIC'
);
CREATE INDEX IF NOT EXISTS ix_buses_route ON buses(assigned_route_id);
CREATE TABLE IF NOT EXISTS route_operations (
    route_id TEXT PRIMARY KEY REFERENCES routes(route_id), ticket_fare REAL NOT NULL,
    demand_factor REAL NOT NULL, baseline_override INTEGER, source TEXT NOT NULL DEFAULT 'SYNTHETIC'
);
CREATE TABLE IF NOT EXISTS historical_demand (
    route_id TEXT NOT NULL REFERENCES routes(route_id), day_of_week INTEGER NOT NULL, hour INTEGER NOT NULL,
    passengers INTEGER NOT NULL, source TEXT NOT NULL DEFAULT 'SYNTHETIC',
    PRIMARY KEY (route_id, day_of_week, hour)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL, updated_by TEXT
);
CREATE TABLE IF NOT EXISTS bookings (
    booking_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
    route_id TEXT NOT NULL REFERENCES routes(route_id), origin_stop TEXT NOT NULL REFERENCES stops(stop_id),
    destination_stop TEXT NOT NULL REFERENCES stops(stop_id), fare_paid REAL NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('Booked','Waiting','Boarded','Completed','Cancelled')),
    created_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'USER'
);
CREATE INDEX IF NOT EXISTS ix_bookings_user ON bookings(user_id);

-- Section 4: USER-SUBMITTED DATA
CREATE TABLE IF NOT EXISTS demand_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT, stop_id TEXT NOT NULL REFERENCES stops(stop_id),
    route_id TEXT REFERENCES routes(route_id), user_id INTEGER REFERENCES users(id),
    crowd_level TEXT NOT NULL CHECK (crowd_level IN ('Low','Moderate','High','Extreme')),
    passenger_count INTEGER CHECK (passenger_count IS NULL OR passenger_count BETWEEN 0 AND 500),
    reported_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'USER'
);
CREATE INDEX IF NOT EXISTS ix_reports_stop ON demand_reports(stop_id, reported_at);
CREATE TABLE IF NOT EXISTS passenger_queues (
    stop_id TEXT NOT NULL REFERENCES stops(stop_id), route_id TEXT NOT NULL REFERENCES routes(route_id),
    waiting INTEGER NOT NULL DEFAULT 0 CHECK (waiting >= 0), missed INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL, PRIMARY KEY (stop_id, route_id)
);
CREATE TABLE IF NOT EXISTS missed_boardings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id),
    stop_id TEXT NOT NULL REFERENCES stops(stop_id), route_id TEXT NOT NULL REFERENCES routes(route_id),
    reported_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id),
    route_id TEXT, stop_id TEXT, kind TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL,
    read INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_alerts_user ON alerts(user_id, created_at);

-- Section 5: OPERATOR INPUTS, DECISIONS & SIMULATIONS
CREATE TABLE IF NOT EXISTS class_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT, institution TEXT NOT NULL, stop_id TEXT NOT NULL REFERENCES stops(stop_id),
    day_of_week INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
    start_time TEXT NOT NULL, end_time TEXT NOT NULL, expected_students INTEGER NOT NULL CHECK (expected_students BETWEEN 1 AND 20000),
    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS special_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, stop_id TEXT NOT NULL REFERENCES stops(stop_id),
    event_date TEXT NOT NULL, start_time TEXT NOT NULL, end_time TEXT NOT NULL,
    expected_attendance INTEGER NOT NULL CHECK (expected_attendance BETWEEN 1 AND 200000),
    created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS allocation_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, bus_id TEXT NOT NULL, route_id TEXT,
    action TEXT NOT NULL, actor_user_id INTEGER, detail_json TEXT
);
CREATE TABLE IF NOT EXISTS dispatch_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, route_id TEXT NOT NULL, bus_id TEXT NOT NULL,
    approved_by INTEGER NOT NULL REFERENCES users(id), extra_passengers INTEGER, wait_saved_mins REAL,
    net_gain REAL, recommendation_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS simulation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, user_id INTEGER REFERENCES users(id),
    params_json TEXT NOT NULL, baseline_json TEXT NOT NULL, proposed_json TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'SIMULATED'
);
