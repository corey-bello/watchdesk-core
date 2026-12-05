-- v12: call timing. When each source reached Watch Desk, and when Node-RED's post went out (from the GroupMe feed).
ALTER TABLE calls ADD COLUMN source TEXT NOT NULL DEFAULT '';   -- first source: active911 | cad_email | test
ALTER TABLE calls ADD COLUMN a911_at TEXT;                       -- Active911 copy arrived (UTC)
ALTER TABLE calls ADD COLUMN cad_at  TEXT;                       -- CAD page email arrived (UTC)
ALTER TABLE calls ADD COLUMN nr_at   TEXT;                       -- Node-RED's KGC post (GroupMe created_at, UTC)
