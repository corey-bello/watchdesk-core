"""Clock in / out: the timeclock, members on their phone, officers for anyone.

Who keeps the on-duty list (setting roster_source):
  mirror : Node-RED's roster is copied every few seconds (shadow mode, the default).
           Clocking in Watch Desk is refused: it would be overwritten.
  own    : Watch Desk keeps its own list (cutover phase 1). Timeclock emails and the
           buttons here change it; Node-RED's roster is only compared (mirror.compare).
"""
import json
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .db import audit, get_db, get_setting


def mode():
    return "own" if get_setting("roster_source", "mirror") == "own" else "mirror"


def parse_timeclock(text):
    """'INOUT:frrio_us_md_bco_hereford:21459638:IN' + 'DT: 2026-12-03 15:07:45' -> dict or None."""
    t = (text or "").strip()
    m = re.search(r"INOUT:([^:\s]*):([^:\s]+):(IN|OUT)\b", t, re.I)
    if not m:
        return None
    dt = re.search(r"^DT:\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", t, re.M)
    return {"station": m.group(1), "fob": m.group(2).strip(), "direction": m.group(3).lower(),
            "local_time": dt.group(1) if dt else None}


def _utc(local_text):
    """Station-local 'YYYY-MM-DD HH:MM:SS' -> UTC text for SQLite, or None."""
    if not local_text:
        return None
    db = get_db()
    row = db.execute("SELECT timezone FROM station WHERE id = 1").fetchone()
    try:
        tz = ZoneInfo(row["timezone"] if row and row["timezone"] else "America/New_York")
        dt = datetime.strptime(local_text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        return dt.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def clock(member_id, direction, source, by, key_code=None, when_local=None, announce=True):
    """Clock one member in or out. Returns (changed, text)."""
    from . import mirror
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (member_id,)).fetchone()
    if not m:
        return False, "no such member"
    name = f"{m['first']} {m['last']}"
    on = db.execute("SELECT 1 FROM on_duty WHERE member_id = ?", (member_id,)).fetchone() is not None
    if direction == "in":
        if on:
            return False, f"{name} is already in"
        when = _utc(when_local)
        if when:
            db.execute("INSERT INTO on_duty (member_id, key_code, clocked_in, source) VALUES (?,?,?,?)",
                       (member_id, key_code, when, source))
        else:
            db.execute("INSERT INTO on_duty (member_id, key_code, source) VALUES (?,?,?)", (member_id, key_code, source))
        changes = {"in": [name], "out": []}
    else:
        if not on:
            return False, f"{name} is already out"
        db.execute("DELETE FROM on_duty WHERE member_id = ?", (member_id,))
        changes = {"in": [], "out": [name]}
    db.execute("INSERT INTO events (type, payload) VALUES (?, ?)",
               ("clock_" + direction, json.dumps({"member_id": member_id, "source": source, "by": by})))
    audit(by, "clock_" + direction, f"{name} ({source})")
    if announce:
        mirror.after_change(db, changes)
    else:
        db.commit()
    return True, f"{name} clocked {direction}"


def from_timeclock(text):
    """Timeclock email body -> clock in/out (own mode only). Returns a short result string."""
    from .db import set_setting
    p = parse_timeclock(text)
    if not p:
        return "not a timeclock entry (ignored)"
    db = get_db()
    set_setting("timeclock_last", json.dumps({"at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), **p}))
    row = db.execute("SELECT member_id FROM fobs WHERE key_code = ?", (p["fob"],)).fetchone()
    if not row:
        db.commit()
        return f"fob {p['fob']} not in the roster"
    if mode() != "own":
        db.commit()
        return "seen (Watch Desk follows Node-RED's roster right now)"
    changed, text = clock(row["member_id"], p["direction"], "timeclock", "timeclock",
                          key_code=p["fob"], when_local=p["local_time"])
    return text
