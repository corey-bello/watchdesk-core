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


DOWN_AFTER = 30          # seconds without an answer from the .111 before it shows offline
ALERT_AFTER = 120        # seconds offline (or quiet past the limit) before an alert goes out


def health(now=None):
    """Is the radio side working, so we know whether to expect enroute / on scene?

    off   : not connected in Integrations (no radio statuses at all)
    down  : the radio monitor PC (.111) isn't answering
    quiet : it answers, but no radio traffic heard for longer than radio_quiet_min
            (only once a heartbeat has ever been received; see /api/in/radio_heartbeat)
    ok    : working
    """
    import time
    now = now or time.time()
    if get_setting("radio_enabled", "0") != "1" or not get_setting("radio_url", ""):
        return {"state": "off", "short": "Radio not connected", "text": "Radio monitor not connected: enroute / on scene won't show."}
    last_ok = float(get_setting("radio_last_ok", "0") or 0)
    heard = float(get_setting("radio_last_heard", "0") or 0)
    quiet_min = int(get_setting("radio_quiet_min", "60") or 60)
    mins = lambda t: int((now - t) // 60)
    if now - last_ok > DOWN_AFTER:
        ago = f" for {mins(last_ok)} min" if last_ok and mins(last_ok) >= 1 else ""
        return {"state": "down", "short": "Radio offline", "since": last_ok,
                "text": f"Radio monitor offline (not answering{ago}): enroute / on scene won't update."}
    if heard and now - heard > quiet_min * 60:
        return {"state": "quiet", "short": f"No radio traffic {mins(heard)} min", "since": heard,
                "text": f"Radio monitor is up but hasn't heard any radio traffic in {mins(heard)} min. Check the scanner: enroute / on scene may not update."}
    extra = f" · last traffic {mins(heard)} min ago" if heard else ""
    return {"state": "ok", "short": "Radio live", "text": "Radio monitor live" + extra}


def check_alert(now=None):
    """Post once when the radio side has been down/quiet a couple of minutes, and once when it's back."""
    import time
    now = now or time.time()
    h = health(now)
    alerted = get_setting("radio_alerted", "")
    from .db import set_setting
    if h["state"] in ("down", "quiet") and not alerted and now - (h.get("since") or 0) >= ALERT_AFTER + (DOWN_AFTER if h["state"] == "down" else 0):
        set_setting("radio_alerted", h["state"])
        notify.send("system", "⚠️ " + h["text"])
    elif h["state"] == "ok" and alerted:
        set_setting("radio_alerted", "")
        notify.send("system", "✅ Radio monitor back: enroute / on scene updating again.")


def heard(now=None):
    import time
    from .db import set_setting
    set_setting("radio_last_heard", str(now or time.time()))


def poll_once():
    import time
    from . import crews
    from .db import set_setting
    url = get_setting("radio_url", "")
    changes = None
    if get_setting("radio_enabled", "0") == "1" and url:
        changes = apply(fetch(url))
        set_setting("radio_last_ok", str(time.time()))
    crews.recompute()  # also runs the safety timeout and standby status
    from .calls import response_checks
    response_checks()
    return changes


def start(app):
    """Background loop: read the PC's unit status board every few seconds."""
    import threading
    import time

    from .db import set_setting

    nonlocal_pass = [0]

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
            try:
                with app.app_context():
                    check_alert()
                    get_db().commit()
            except Exception:
                pass
            nonlocal_pass[0] += 1
            if nonlocal_pass[0] % 12 == 1:   # about once a minute: Node-RED's call posts, for the parity page
                try:
                    with app.app_context():
                        from . import parity
                        parity.poll_once()
                except Exception as e:
                    try:
                        with app.app_context():
                            set_setting("parity_last_error", f"{time.strftime('%H:%M:%S')} {e}"[:300])
                            get_db().commit()
                    except Exception:
                        pass
            time.sleep(5)

    threading.Thread(target=loop, name="radio", daemon=True).start()
