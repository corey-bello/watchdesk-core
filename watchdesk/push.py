"""Web push to installed phones (the Watch Desk app = installable web app).

Each install has its own VAPID key pair, made on first use and kept in settings.
Who gets what: each user picks message kinds on My notifications; defaults below.
Active911 stays the official dispatch alert: a missed push must never mean a missed call.
"""
import base64
import json
import time
import threading

from .db import get_db, get_setting, set_setting

# Message kinds a user can turn on or off, with the default for a new phone.
KINDS = [
    ("dispatch", "New call (Hereford direct / received)", True),
    ("response_check", "Response check (unit not enroute at 3:00)", True),
    ("standby", "Standby crew pending / confirmed / all units available", True),
    ("crew", "Unit crew: full / short with N / upgrade needed / count not reported", True),
    ("enroute", "Unit enroute / on scene", False),
    ("clear", "Unit cleared", False),
    ("staffing_change", "Station staffing band changes", False),
    ("unit_duty", "Unit placed on / off duty", False),
    ("system", "Radio monitor offline / back online", False),
    ("watchdog", "Server watchdog: a service on the server is down / back up", False),
]
TITLES = {
    "dispatch": "Call", "response_check": "Response check", "crew": "Crew", "standby": "Standby",
    "enroute": "Unit status", "clear": "Clear", "staffing_change": "Staffing",
    "unit_duty": "Units", "system": "System", "watchdog": "Server", "test": "Test", "test_incident": "Test",
}
URGENT = {"dispatch", "response_check", "standby", "system", "watchdog", "crew"}


def _b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def keys():
    """(private_pem, public_b64url). Made once per install."""
    pem = get_setting("vapid_private", "")
    pub = get_setting("vapid_public", "")
    if not pem or not pub:
        from cryptography.hazmat.primitives import serialization
        from py_vapid import Vapid
        v = Vapid()
        v.generate_keys()
        pem = v.private_pem().decode()
        pub = _b64(v.public_key.public_bytes(serialization.Encoding.X962,
                                             serialization.PublicFormat.UncompressedPoint))
        set_setting("vapid_private", pem)
        set_setting("vapid_public", pub)
        get_db().commit()
    return pem, pub


def wants(user_id, kind):
    row = get_db().execute("SELECT push FROM notify_prefs WHERE user_id = ? AND kind = ?", (user_id, kind)).fetchone()
    if row is not None:
        return bool(row["push"])
    return next((d for k, _l, d in KINDS if k == kind), False)


def prefs(user_id):
    return {k: wants(user_id, k) for k, _l, _d in KINDS}


def _contact():
    url = get_setting("public_url", "").strip().rstrip("/")
    return url if url.startswith("https://") else "mailto:watchdesk@example.com"


def _deliver(subs, payload, ttl, urgency, pem, contact, results):
    """results: (device_id, state, error, sent_at, ms). ms = how long until the push service (Apple/Google) accepted it."""
    from py_vapid import Vapid
    from pywebpush import WebPushException, webpush
    vapid = Vapid.from_pem(pem.encode())
    for sub in subs:
        t0 = time.time()
        sent = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t0))
        try:
            webpush({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}},
                    data=json.dumps(payload), vapid_private_key=vapid,
                    vapid_claims={"sub": contact}, ttl=ttl, headers={"Urgency": urgency}, timeout=10)
            results.append((sub["id"], "ok", "", sent, int((time.time() - t0) * 1000)))
        except WebPushException as e:
            code = getattr(e.response, "status_code", None)
            results.append((sub["id"], "gone" if code in (404, 410) else "error", f"{code}: {str(e)[:150]}", sent, int((time.time() - t0) * 1000)))
        except Exception as e:
            results.append((sub["id"], "error", str(e)[:150], sent, int((time.time() - t0) * 1000)))


def _record(db_path, results, kind="", queued=""):
    """Device health plus a delivery log: when each push went out and how long the push service took."""
    from .db import connect
    db = connect(db_path)
    try:
        for did, state, err, sent, ms in results:
            if state == "gone":   # phone uninstalled or turned notifications off
                db.execute("DELETE FROM devices WHERE id = ?", (did,))
            elif state == "ok":
                db.execute("UPDATE devices SET last_ok = datetime('now'), last_error = '' WHERE id = ?", (did,))
            else:
                db.execute("UPDATE devices SET last_error = ? WHERE id = ?", (err, did))
            db.execute("INSERT INTO events (type, payload) VALUES ('push', ?)",
                       (json.dumps({"kind": kind, "device_id": did, "state": state, "queued": queued, "sent": sent,
                                    "ms": ms, "error": err[:120]}),))
        db.commit()
    finally:
        db.close()


def send(kind, text, device_ids=None, wait=False, url="/live"):
    """Push to every phone whose user wants this kind (or just device_ids).
    Returns (sent_to, detail)."""
    from flask import current_app
    db = get_db()
    if device_ids is not None:
        subs = db.execute(f"SELECT d.* FROM devices d JOIN users u ON u.id = d.user_id WHERE u.active = 1 "
                          f"AND d.id IN ({','.join('?' * len(device_ids)) or 'NULL'})", list(device_ids)).fetchall()
    else:
        subs = [s for s in db.execute("SELECT d.* FROM devices d JOIN users u ON u.id = d.user_id WHERE u.active = 1")
                if wants(s["user_id"], kind)]
    if not subs:
        return 0, "no phones for this"
    pem, _pub = keys()
    station = db.execute("SELECT short_name, name FROM station WHERE id = 1").fetchone()
    who = (station["short_name"] or station["name"]) if station else "Watch Desk"
    first, _, rest = text.partition("\n")
    payload = {"title": f"{who} · {TITLES.get(kind, 'Watch Desk')}", "body": text[:300], "url": url,
               "tag": kind if kind in ("standby", "system") else f"{kind}-{first[:40]}"}
    if kind == "watchdog" and get_setting("watchdog_url", ""):
        payload["url"] = get_setting("watchdog_url")   # the watchdog's dashboard (Integrations)
    ttl, urgency = (600, "high") if kind in URGENT else (3600, "normal")
    rows = [dict(s) for s in subs]
    path = current_app.config["DB_PATH"]
    contact = _contact()   # read settings here: the delivery thread has no app context
    results = []
    queued = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    if wait:
        _deliver(rows, payload, ttl, urgency, pem, contact, results)
        _record(path, results, kind, queued)
        ok = sum(1 for r in results if r[1] == "ok")
        errs = [r[2] for r in results if r[1] != "ok"]
        return ok, f"sent to {ok} of {len(rows)} phone(s)" + (f" · {errs[0]}" if errs else "")

    def run():
        _deliver(rows, payload, ttl, urgency, pem, contact, results)
        _record(path, results, kind, queued)
    threading.Thread(target=run, daemon=True).start()
    return len(rows), "queued"
