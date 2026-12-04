-- Watch Desk core database, version 1.
-- Nothing station-specific lives in code: every name, unit, seat and rule is a row here.

CREATE TABLE station (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    name          TEXT NOT NULL,
    short_name    TEXT NOT NULL DEFAULT '',
    timezone      TEXT NOT NULL DEFAULT 'America/New_York',
    lat           REAL,
    lon           REAL,
    color_primary TEXT NOT NULL DEFAULT '#0b2545',
    color_accent  TEXT NOT NULL DEFAULT '#d4a017',
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE ranks (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    abbrev     TEXT NOT NULL DEFAULT '',
    sort       INTEGER NOT NULL DEFAULT 0,
    is_officer INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE members (
    id              INTEGER PRIMARY KEY,
    losap           TEXT UNIQUE,
    first           TEXT NOT NULL,
    last            TEXT NOT NULL,
    rank_id         INTEGER REFERENCES ranks(id) ON DELETE SET NULL,
    is_ff           INTEGER NOT NULL DEFAULT 0,
    is_emt          INTEGER NOT NULL DEFAULT 0,
    groupme_user_id TEXT,
    active          INTEGER NOT NULL DEFAULT 1,
    notes           TEXT NOT NULL DEFAULT ''
);

CREATE TABLE fobs (
    key_code  TEXT PRIMARY KEY,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE
);

CREATE TABLE units (
    code              TEXT PRIMARY KEY,
    label             TEXT NOT NULL DEFAULT '',
    primary_for_status INTEGER NOT NULL DEFAULT 0,
    has_duty_toggle   INTEGER NOT NULL DEFAULT 0,
    duty_status       TEXT NOT NULL DEFAULT 'on_duty'
                      CHECK (duty_status IN ('on_duty', 'off_duty', 'oos')),
    duty_changed_at   TEXT,
    duty_changed_by   TEXT,
    sort              INTEGER NOT NULL DEFAULT 0,
    active            INTEGER NOT NULL DEFAULT 1
);

-- Seats on a unit. Required seats = the unit's standard crew.
-- kind: driver | crew.  crew_roles (who may sit in a crew seat): ff | emt | ff_or_emt | any
CREATE TABLE unit_seats (
    id         INTEGER PRIMARY KEY,
    unit_code  TEXT NOT NULL REFERENCES units(code) ON DELETE CASCADE ON UPDATE CASCADE,
    seat_no    INTEGER NOT NULL,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('driver', 'crew')),
    required   INTEGER NOT NULL DEFAULT 1,
    crew_roles TEXT NOT NULL DEFAULT 'any' CHECK (crew_roles IN ('ff', 'emt', 'ff_or_emt', 'any'))
);

CREATE TABLE driver_quals (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    unit_code TEXT NOT NULL REFERENCES units(code) ON DELETE CASCADE ON UPDATE CASCADE,
    PRIMARY KEY (member_id, unit_code)
);

CREATE TABLE on_duty (
    member_id  INTEGER PRIMARY KEY REFERENCES members(id) ON DELETE CASCADE,
    key_code   TEXT,
    clocked_in TEXT NOT NULL DEFAULT (datetime('now')),
    source     TEXT NOT NULL DEFAULT ''
);

-- App logins. role = what someone can do in the app (not their fire rank).
CREATE TABLE users (
    id             INTEGER PRIMARY KEY,
    username       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash  TEXT NOT NULL,
    role           TEXT NOT NULL CHECK (role IN ('viewer', 'member', 'officer', 'admin')),
    member_id      INTEGER REFERENCES members(id) ON DELETE SET NULL,
    active         INTEGER NOT NULL DEFAULT 1,
    must_change_pw INTEGER NOT NULL DEFAULT 0,
    last_login     TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Machine access (radio module, webhooks). Only the hash is stored.
CREATE TABLE api_tokens (
    id         INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scope      TEXT NOT NULL DEFAULT 'read',
    created_by TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_used  TEXT,
    revoked    INTEGER NOT NULL DEFAULT 0
);

-- Every state change. Feeds live screens and (later) the notifier: GroupMe, push, email.
CREATE TABLE events (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    type    TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE audit_log (
    id     INTEGER PRIMARY KEY,
    ts     TEXT NOT NULL DEFAULT (datetime('now')),
    actor  TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE INDEX idx_events_ts ON events(ts);
CREATE INDEX idx_audit_ts ON audit_log(ts);
CREATE INDEX idx_fobs_member ON fobs(member_id);
