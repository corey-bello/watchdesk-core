-- v2: calls from Active911.
CREATE TABLE calls (
    id          INTEGER PRIMARY KEY,
    a911_id     TEXT UNIQUE,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),  -- when we got it
    dispatched  TEXT,                                     -- Active911's dispatch time
    code        TEXT NOT NULL DEFAULT '',                 -- first token of description, e.g. TRBRD
    description TEXT NOT NULL DEFAULT '',
    box         TEXT,
    address     TEXT,
    city        TEXT,
    lat         REAL,
    lon         REAL,
    units_raw   TEXT NOT NULL DEFAULT '',
    our_units   TEXT NOT NULL DEFAULT '[]',               -- JSON list of our unit codes alerted
    check_text  TEXT NOT NULL DEFAULT '',                 -- what we posted ("direct with E441" / "received · waiting on ...")
    check_json  TEXT NOT NULL DEFAULT '{}',
    raw         TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_calls_received ON calls(received_at);
