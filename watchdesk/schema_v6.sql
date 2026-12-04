-- v6: unit status from the radio module (shadow: mirrored from monitor_config.py on the PC).
CREATE TABLE unit_status (
    unit       TEXT PRIMARY KEY,
    status     TEXT NOT NULL,            -- alerted | enroute | on_scene | clear | unknown
    updated_at TEXT,
    a911_id    TEXT,
    source     TEXT
);
CREATE TABLE unit_events (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    unit    TEXT NOT NULL,
    status  TEXT NOT NULL,
    call_id INTEGER REFERENCES calls(id) ON DELETE SET NULL,
    source  TEXT
);
CREATE INDEX idx_unit_events_call ON unit_events(call_id);
