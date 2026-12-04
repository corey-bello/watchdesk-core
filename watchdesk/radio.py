"""Unit status (alerted / enroute / on scene / clear).

Shadow mode: read the status board from monitor_config.py on the PC
(GET http://<pc>:5050/api/unit_status). Later the radio module posts here directly.

Enroute and on scene post to the incident group. Alerted comes from the
Active911 copy and clear from the clear-times email, so those don't post again.
"""
import json
import urllib.request

from . import notify
from .db import get_db, get_setting

OUT = ("alerted", "enroute", "on_scene")
WORDS = {"enroute": "🟣 {u} enroute", "on_scene": "🔵 {u} on scene"}


def fetch(url, timeout=5):
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "watchdesk"}), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def apply(board, announce=True):
    """board: list of {unit, status, updated_at, call_id?, source?}. Returns list of changes."""
    db = get_db()
    ours = {r["code"] for r in db.execute("SELECT code FROM units")}
    changes = []
    for e in board:
        unit = str(e.get("unit") or "").upper()
        status = str(e.get("status") or "unknown")
        if unit not in ours:
            continue
        cur = db.execute("SELECT * FROM unit_status WHERE unit = ?", (unit,)).fetchone()
        if cur and cur["status"] == status and cur["updated_at"] == e.get("updated_at"):
            continue
        a911 = str(e.get("call_id") or "") or None
        db.execute("INSERT INTO unit_status (unit, status, updated_at, a911_id, source) VALUES (?,?,?,?,?) "
                   "ON CONFLICT(unit) DO UPDATE SET status=excluded.status, updated_at=excluded.updated_at, "
                   "a911_id=excluded.a911_id, source=excluded.source",
                   (unit, status, e.get("updated_at"), a911, e.get("source")))
        if cur is None or cur["status"] == status:
            continue  # first sight of this unit, or only the timestamp moved
        call = None
        if a911:
            call = db.execute("SELECT * FROM calls WHERE a911_id = ?", (a911,)).fetchone()
        if call is None and status in ("enroute", "on_scene"):
            call = db.execute("SELECT * FROM calls WHERE received_at > datetime('now', '-3 hours') "
                              "AND our_units LIKE ? ORDER BY id DESC LIMIT 1", (f'%"{unit}"%',)).fetchone()
        db.execute("INSERT INTO unit_events (unit, status, call_id, source) VALUES (?,?,?,?)",
                   (unit, status, call["id"] if call else None, e.get("source")))
        changes.append((unit, cur["status"], status))
        if announce and status in WORDS:
            where = (" · " + " ".join(x for x in (call["code"], call["address"]) if x)) if call else ""
            notify.send("enroute", WORDS[status].format(u=unit) + where)
    db.commit()
    return changes


def units_out():
    """Units currently committed to a call (alerted, enroute or on scene)."""
    return {r["unit"]: r["status"] for r in get_db().execute(
        "SELECT unit, status FROM unit_status WHERE status IN ('alerted','enroute','on_scene')")}


def poll_once():
    from . import crews
    url = get_setting("radio_url", "")
    changes = None
    if get_setting("radio_enabled", "0") == "1" and url:
        changes = apply(fetch(url))
    crews.recompute()  # also runs the safety timeout and standby status
    from .calls import response_checks
    response_checks()
    return changes


def start(app):
    """Background loop: read the PC's unit status board every few seconds."""
    import threading
    import time

    from .db import set_setting

    def loop():
        while True:
            try:
                with app.app_context():
                    poll_once()
                    set_setting("radio_last_error", "")
                    get_db().commit()
            except Exception as e:  # PC asleep or restarting: try again next pass
                try:
                    with app.app_context():
                        set_setting("radio_last_error", f"{time.strftime('%H:%M:%S')} {e}"[:300])
                        get_db().commit()
                except Exception:
                    pass
            time.sleep(5)

    threading.Thread(target=loop, name="radio", daemon=True).start()
