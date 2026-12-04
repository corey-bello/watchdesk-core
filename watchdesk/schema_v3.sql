-- v3: call categories (response profiles).
-- A call type code (first word of the Active911 description, e.g. TRBRD) is
-- filed into a category by an exact code, else the longest matching prefix,
-- else the Default category.
CREATE TABLE categories (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    sort         INTEGER NOT NULL DEFAULT 0,
    default_crew INTEGER,              -- crew size for any alerted unit not listed below; NULL = unit's standard crew
    is_default   INTEGER NOT NULL DEFAULT 0,
    active       INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE category_codes (
    code        TEXT PRIMARY KEY COLLATE NOCASE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE
);

CREATE TABLE category_prefixes (
    prefix      TEXT PRIMARY KEY COLLATE NOCASE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE
);

-- Units listed on a category: preference order, crew size override, and
-- whether the unit may go in place of the alerted one (substitute).
CREATE TABLE category_units (
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    unit_code   TEXT NOT NULL REFERENCES units(code) ON DELETE CASCADE ON UPDATE CASCADE,
    rank_order  INTEGER NOT NULL DEFAULT 0,
    crew_size   INTEGER,               -- NULL = category default_crew, else unit standard crew
    substitute  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (category_id, unit_code)
);

ALTER TABLE calls ADD COLUMN category_id INTEGER;
