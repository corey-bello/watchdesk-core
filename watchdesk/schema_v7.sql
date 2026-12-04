-- v7: who is riding which unit (crews committed to calls).
-- No row = in station. While any unit is out, everyone in station is the standby crew.
CREATE TABLE assignments (
    member_id INTEGER PRIMARY KEY REFERENCES members(id) ON DELETE CASCADE,
    unit_code TEXT NOT NULL,
    call_id   INTEGER REFERENCES calls(id) ON DELETE SET NULL,
    seat      TEXT NOT NULL DEFAULT '',
    state     TEXT NOT NULL DEFAULT 'assumed' CHECK (state IN ('assumed', 'confirmed')),
    set_by    TEXT NOT NULL DEFAULT 'system',
    set_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
