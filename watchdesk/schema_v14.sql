-- v14: email sign-in links and the signup page.
ALTER TABLE members ADD COLUMN email TEXT;

-- One-time links: "set your password" (welcome / reset). Only the hash is stored.
CREATE TABLE sign_in_links (
    id          INTEGER PRIMARY KEY,
    token_hash  TEXT NOT NULL UNIQUE,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose     TEXT NOT NULL DEFAULT 'welcome',      -- welcome | reset
    created_by  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at  TEXT NOT NULL,
    used_at     TEXT
);

-- Signup page: people asking for access. An officer or admin approves.
CREATE TABLE signup_requests (
    id          INTEGER PRIMARY KEY,
    first       TEXT NOT NULL,
    last        TEXT NOT NULL,
    losap       TEXT,
    email       TEXT NOT NULL,
    member_id   INTEGER REFERENCES members(id) ON DELETE SET NULL,   -- roster match, if any
    status      TEXT NOT NULL DEFAULT 'pending',                     -- pending | approved | declined
    ip          TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    decided_by  TEXT,
    decided_at  TEXT
);
