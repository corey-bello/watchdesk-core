-- v4: unit clears from the CodeMessaging clear-times email.
CREATE TABLE unit_clears (
    id          INTEGER PRIMARY KEY,
    call_id     INTEGER REFERENCES calls(id) ON DELETE SET NULL,
    unit        TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    dispatched  TEXT,   -- d  HH:MM:SS local
    enroute     TEXT,   -- e  (00:00:00 = never went)
    arrived     TEXT,   -- a
    cleared     TEXT,   -- c
    outcome     TEXT NOT NULL DEFAULT '',  -- responded | cancelled | no_response
    raw         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_clears_call ON unit_clears(call_id);
