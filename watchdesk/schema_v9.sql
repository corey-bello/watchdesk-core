-- v9: phone app (installable web app) and web push.
CREATE TABLE devices (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint   TEXT NOT NULL UNIQUE,
    p256dh     TEXT NOT NULL,
    auth       TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',     -- "iPhone", "Android"...
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_ok    TEXT,
    last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE notify_prefs (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind    TEXT NOT NULL,
    push    INTEGER NOT NULL,
    PRIMARY KEY (user_id, kind)
);
