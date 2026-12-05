"""Parity check for cutover: what Node-RED posted for each call vs what Watch Desk decided.

Node-RED's call posts (KGC bot) show up in monitor_config's GroupMe feed log
(GET <radio host>/api/state -> groupme_feed_log). Each bot post looks like:
  "🟢 Hereford is Direct on the Call. KGC ⚡ 672\n\n🚨 TRBRD - TROUBLE BREATHING\n📍 …\n🚒 E441 STA44A"
  "🟡 Hereford's received, waiting on a driver and 2 firefighters. …"
"""
import json
import re
import urllib.request
from datetime import datetime, timezone

from .db import get_db, get_setting, set_setting


def state_url():
    url = get_setting("parity_url", "")
    if url:
        return url
    radio = get_setting("radio_url", "")
    return re.sub(r"/api/unit_status/?$", "/api/state", radio) if radio else ""


def verdict(text):
    t = (text or "").lower()
    if "direct on the call" in t or "is direct" in t:
        return "direct"
    if "received" in t:
        return "received"
    return None


def wd_verdict(call):
    try:
        return "direct" if json.loads(call["check_json"] or "{}").get("direct") else "received"
    except Exception:
        return None


def apply_feed(feed):
    """Match Node-RED bot posts to calls by call code and time. Returns how many calls got a verdict."""
    db = get_db()
    n = 0
    for msg in feed or []:
        if msg.get("sender_type") != "bot":
            continue
        text = msg.get("text") or ""
        v = verdict(text)
        code = re.search(r"🚨\s*([A-Z0-9]+)\b", text)
        if not v or not code or not msg.get("created_at"):
            continue
        at = datetime.fromtimestamp(int(msg["created_at"]), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        call = db.execute("SELECT * FROM calls WHERE code = ? AND a911_id NOT LIKE 'test-%' "
                          "AND received_at BETWEEN datetime(?, '-10 minutes') AND datetime(?, '+10 minutes') "
                          "ORDER BY abs(julianday(received_at) - julianday(?)) LIMIT 1",
                          (code.group(1), at, at, at)).fetchone()
        if call and (call["nr_text"] != text or not call["nr_at"]):
            db.execute("UPDATE calls SET nr_text = ?, nr_verdict = ?, nr_at = ? WHERE id = ?", (text, v, at, call["id"]))
            n += 1
    db.commit()
    return n


def poll_once(timeout=6):
    url = state_url()
    if not url:
        return None
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "watchdesk"}), timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8"))
    n = apply_feed(data.get("groupme_feed_log") or [])
    set_setting("parity_last_ok", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
    get_db().commit()
    return n
