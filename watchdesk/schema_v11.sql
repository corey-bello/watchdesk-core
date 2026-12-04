-- v11: no assumed crews. A "run" = one of our units actually out on a call (from the radio or a tap).
-- Crew count and names come from people (anyone clocked in, officers any time), never from a guess.
CREATE TABLE unit_runs (
    id           INTEGER PRIMARY KEY,
    call_id      INTEGER REFERENCES calls(id) ON DELETE SET NULL,
    unit         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'enroute',   -- enroute | on_scene
    source       TEXT NOT NULL DEFAULT '',          -- radio | tap
    started_at   TEXT NOT NULL DEFAULT (datetime('now')),
    needed       INTEGER,                           -- crew this call type needs from this unit
    crew_count   INTEGER,                           -- reported; NULL = not reported (math assumes `needed`)
    count_by     TEXT NOT NULL DEFAULT '',          -- who (username, 'radio', 'standby confirm' …)
    count_source TEXT NOT NULL DEFAULT '',          -- officer | self | groupme | radio | standby
    count_rank   INTEGER NOT NULL DEFAULT 0,        -- higher source wins; equal or higher replaces
    count_at     TEXT,
    reminded     INTEGER NOT NULL DEFAULT 0,
    ended_at     TEXT,
    end_reason   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_runs_active ON unit_runs(ended_at, unit);
CREATE INDEX idx_runs_call ON unit_runs(call_id);
DELETE FROM assignments;   -- assumed crews are gone
