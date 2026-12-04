"""Notifier: events go out through outputs.

GroupMe (two destinations: staffing group, incident group) and web push
to installed phones (push.py, per user). Later: email. Each message kind has a destination setting.

Bot IDs live in the settings table, entered on Manage → Integrations.
"""
import json
import threading
import urllib.request

from .db import get_db, get_setting

GROUPME_URL = "https://api.groupme.com/v3/bots/post"

# Which group each kind of message goes to (decision log 2026-12-03).
DESTINATIONS = {
    "staffing_change": "staffing",
    "unit_duty": "staffing",
    "dispatch": "incident",
    "enroute": "incident",
    "crew": "incident",      # full / short / now with / picked up for another call / count reminder
    "response_check": "incident",
    "clear": "incident",
    "standby": "incident",
    "test": "staffing",
    "test_incident": "incident",
    "system": None,   # radio monitor offline / back: phones only (My notifications), not GroupMe
}


def groupme_config():
    return {
        "enabled": get_setting("groupme_enabled", "0") == "1",
        "staffing_bot": get_setting("groupme_staffing_bot", ""),
        "incident_bot": get_setting("groupme_incident_bot", ""),
        "prefix": get_setting("groupme_prefix", ""),
    }


def _post(bot_id, text):
    body = json.dumps({"bot_id": bot_id, "text": text[:1000]}).encode()
    req = urllib.request.Request(GROUPME_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def send(kind, text, wait=False):
    """Send a message of this kind to its group. Returns (ok, detail).

    Normally fire-and-forget on a background thread so a slow GroupMe never
    holds up a page or an incoming webhook. wait=True is for the test button.
    """
    if kind not in ("test", "test_incident"):
        try:
            from . import push
            push.send(kind, text)   # phones, per each user's choices; never blocks or breaks GroupMe
        except Exception:
            pass
    cfg = groupme_config()
    if not cfg["enabled"]:
        return False, "GroupMe is off"
    dest = DESTINATIONS.get(kind, "incident")
    if dest is None:
        return False, "phones only"
    bot = cfg["staffing_bot"] if dest == "staffing" else cfg["incident_bot"]
    if not bot:
        return False, f"No bot set for the {dest} group"
    if cfg["prefix"]:
        text = f"{cfg['prefix']} {text}"
    db = get_db()
    db.execute("INSERT INTO events (type, payload) VALUES ('notify', ?)",
               (json.dumps({"kind": kind, "dest": dest, "text": text}),))
    if wait:
        try:
            status = _post(bot, text)
            return status in (200, 201, 202), f"GroupMe answered {status}"
        except Exception as e:
            return False, f"GroupMe error: {e}"

    def run():
        try:
            _post(bot, text)
        except Exception:
            pass  # logged as an event above; a failed post must never break the app

    threading.Thread(target=run, daemon=True).start()
    return True, "queued"
