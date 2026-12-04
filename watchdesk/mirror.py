"""Shadow mode: copy who's on duty from the old system.

While Watch Desk runs alongside the old Node-RED setup, the simplest and
safest input is to read the old system's on-duty list every few seconds and
make ours match. It catches every way people clock in or out (timeclock email,
GroupMe /in /out, the ops dashboard) and changes nothing in the old system.

At cutover this is switched off and the real inputs take over.

Expected JSON (Node-RED GET /api/ops/roster):
  {"roster": [{"id": "<key fob>", "displayName": "...", "clockedIn": "..."}, ...]}
"""
import json
import threading
import time
import urllib.request

from . import notify, repo
from .db import get_setting, set_setting
from .staffing import station_status


def fetch(url, timeout=8, user="", password=""):
    headers = {"User-Agent": "watchdesk-mirror"}
    if user:
        import base64
        headers["Authorization"] = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    return parse_roster(data)


def sync(db, url):
    """Pull the old system's list and make on_duty match it."""
    remote = fetch(url, user=get_setting("mirror_user", ""), password=get_setting("mirror_password", ""))
    return apply_remote(db, remote)


def parse_roster(data):
    roster = data.get("roster", data if isinstance(data, list) else [])
    return {str(e.get("id", "")).strip(): e for e in roster if isinstance(e, dict) and e.get("id")}


def apply_remote(db, remote):
    """Make on_duty match the given {fob: entry} list. Returns a summary dict."""
    fob_owner = {r["key_code"]: r["member_id"] for r in db.execute("SELECT * FROM fobs")}
    names = {r["id"]: f"{r['first']} {r['last']}" for r in db.execute("SELECT id, first, last FROM members")}

    wanted, unknown = {}, []
    for fob, entry in remote.items():
        mid = fob_owner.get(fob)
        if mid is None:
            unknown.append(f"{entry.get('displayName', '?')} (fob {fob})")
        else:
            wanted[mid] = (fob, entry.get("clockedIn") or "")

    current = {r["member_id"] for r in db.execute("SELECT member_id FROM on_duty")}
    ins = [m for m in wanted if m not in current]
    outs = [m for m in current if m not in wanted]
    for m in ins:
        db.execute("INSERT INTO on_duty (member_id, key_code, source) VALUES (?, ?, 'mirror')",
                   (m, wanted[m][0]))
        db.execute("INSERT INTO events (type, payload) VALUES ('clock_in', ?)",
                   (json.dumps({"member_id": m, "source": "mirror"}),))
    for m in outs:
        db.execute("DELETE FROM on_duty WHERE member_id = ?", (m,))
        db.execute("INSERT INTO events (type, payload) VALUES ('clock_out', ?)",
                   (json.dumps({"member_id": m, "source": "mirror"}),))
    return {
        "in": [names.get(m, str(m)) for m in ins],
        "out": [names.get(m, str(m)) for m in outs],
        "unknown": unknown,
        "on_duty": len(wanted),
    }


def band_message(status, changes):
    icons = {"red": "🔴", "yellow": "🟡", "green": "🟢", "blue": "🔵"}
    b = status["band"]
    who = ""
    if changes.get("in"):
        who += " · in: " + ", ".join(changes["in"])
    if changes.get("out"):
        who += " · out: " + ", ".join(changes["out"])
    return f"{icons[b['color']]} {b['text']} · {status['in_station']} in station{who}"


def after_change(db, changes):
    """Recompute crews and staffing; post to the staffing group if the band changed."""
    from . import crews
    crews.recompute()
    status = station_status(repo.units(), repo.people(), repo.riding())
    key = status["band"]["color"] + "|" + status["band"]["text"].split(" · ")[0]
    last = get_setting("last_band", "")
    if key != last:
        set_setting("last_band", key)
        if last:  # don't announce on the very first sync
            notify.send("staffing_change", band_message(status, changes))
    set_setting("mirror_last_ok", time.strftime("%Y-%m-%d %H:%M:%S"))
    set_setting("mirror_last_error", "")
    db.commit()
    return status


def compare(db, remote):
    """Own-roster mode: don't change anything, just record who differs from Node-RED."""
    fob_owner = {r["key_code"]: r["member_id"] for r in db.execute("SELECT * FROM fobs")}
    names = {r["id"]: f"{r['first']} {r['last']}" for r in db.execute("SELECT id, first, last FROM members")}
    theirs = {fob_owner[f] for f in remote if f in fob_owner}
    unknown = [f"{e.get('displayName', '?')} (fob {f})" for f, e in remote.items() if f not in fob_owner]
    ours = {r["member_id"] for r in db.execute("SELECT member_id FROM on_duty")}
    diff = {"only_node_red": sorted(names.get(m, str(m)) for m in theirs - ours),
            "only_watch_desk": sorted(names.get(m, str(m)) for m in ours - theirs),
            "unknown": unknown, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    set_setting("mirror_diff", json.dumps(diff))
    set_setting("mirror_last_ok", diff["at"])
    set_setting("mirror_last_error", "")
    db.commit()
    return diff


def run_once(app):
    """One pull pass inside an app context."""
    with app.app_context():
        from .db import get_db
        from .clock import mode
        db = get_db()
        url = get_setting("mirror_url", "")
        if get_setting("mirror_enabled", "0") != "1" or not url:
            return None
        if mode() == "own":
            remote = fetch(url, user=get_setting("mirror_user", ""), password=get_setting("mirror_password", ""))
            return compare(db, remote)
        changes = sync(db, url)
        after_change(db, changes)
        return changes


def start(app):
    """Background loop. One thread per process; waitress runs one process."""
    def loop():
        while True:
            interval = 15
            try:
                with app.app_context():
                    interval = max(5, int(get_setting("mirror_interval", "15") or 15))
                run_once(app)
            except Exception as e:  # network down, old system restarting: try again next pass
                try:
                    with app.app_context():
                        from .db import get_db
                        set_setting("mirror_last_error", f"{time.strftime('%H:%M:%S')} {e}"[:300])
                        get_db().commit()
                except Exception:
                    pass
            time.sleep(interval)

    threading.Thread(target=loop, name="mirror", daemon=True).start()
