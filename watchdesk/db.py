"""SQLite access and schema migrations.

The database is one file: <data dir>/watchdesk.db. Back it up by copying the
backups folder (a nightly copy is made by the watchdesk-backup timer).
"""
import json
import os
import sqlite3

from flask import current_app, g

# Each entry upgrades the database by one version. Never edit an old entry;
# add a new one at the end.
MIGRATIONS = [
    "schema.sql",     # v1
    "schema_v2.sql",  # v2: calls
    "schema_v3.sql",  # v3: call categories
    "schema_v4.sql",  # v4: unit clears
    "schema_v5.sql",  # v5: CAD numbers
    "schema_v6.sql",  # v6: unit status
    "schema_v7.sql",  # v7: crews (assignments)
    "schema_v8.sql",  # v8: history (outcome overrides, riders per call)
    "schema_v9.sql",  # v9: phone devices + push preferences
    "schema_v10.sql",  # v10: Node-RED verdict per call (parity)
    "schema_v11.sql",  # v11: unit runs (no assumed crews)
    "schema_v12.sql",  # v12: call timing (source arrival times, Node-RED post time)
    "schema_v13.sql",  # v13: ghost pages (G + our unit code)
    "schema_v14.sql",  # v14: member email, sign-in links, signup requests
]


def connect(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def migrate(path):
    """Bring the database up to the latest version. Safe to run every start."""
    conn = connect(path)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        here = os.path.dirname(__file__)
        for i, step in enumerate(MIGRATIONS, start=1):
            if version >= i:
                continue
            with open(os.path.join(here, step), encoding="utf-8") as f:
                conn.executescript(f.read())
            conn.execute(f"PRAGMA user_version = {i}")
            conn.commit()
    finally:
        conn.close()


def audit(actor, action, detail=""):
    db = get_db()
    db.execute(
        "INSERT INTO audit_log (actor, action, detail) VALUES (?, ?, ?)",
        (actor, action, detail),
    )


def event(type_, payload=None):
    db = get_db()
    db.execute(
        "INSERT INTO events (type, payload) VALUES (?, ?)",
        (type_, json.dumps(payload or {})),
    )


def get_setting(key, default=None):
    row = get_db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    get_db().execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
