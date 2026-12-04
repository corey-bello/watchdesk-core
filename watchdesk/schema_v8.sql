-- v8: call history. Officer corrections to a unit's outcome, and who rode each unit on each call.
ALTER TABLE unit_clears ADD COLUMN override      TEXT NOT NULL DEFAULT '';  -- '' = use the computed outcome
ALTER TABLE unit_clears ADD COLUMN override_note TEXT NOT NULL DEFAULT '';
ALTER TABLE unit_clears ADD COLUMN override_by   TEXT NOT NULL DEFAULT '';
ALTER TABLE unit_clears ADD COLUMN override_at   TEXT;
CREATE TABLE call_riders (
    call_id   INTEGER NOT NULL REFERENCES calls(id) ON DELETE CASCADE,
    unit      TEXT NOT NULL,
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    seat      TEXT NOT NULL DEFAULT '',
    state     TEXT NOT NULL DEFAULT 'assumed',   -- assumed | confirmed
    source    TEXT NOT NULL DEFAULT 'auto',      -- auto (live crews) | history (officer edit afterwards)
    set_by    TEXT NOT NULL DEFAULT 'system',
    PRIMARY KEY (call_id, member_id)
);
CREATE INDEX idx_call_riders_member ON call_riders(member_id);
