-- v13: ghost pages. "GS442" on a page = our S442 is off duty in CAD but this is its first-due call.
ALTER TABLE calls ADD COLUMN ghost_units TEXT NOT NULL DEFAULT '[]';
