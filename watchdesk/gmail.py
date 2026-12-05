"""Read the station's Gmail directly (IMAP IDLE), no Node-RED in between.

Two mailboxes (Gmail labels), one IDLE connection each:
  Times             timeclock emails  -> clock.from_timeclock
  ClearTimesfromCM  CAD dispatch pages (BOX: ...) -> calls.handle; CodeMessaging clears -> clears.handle

IDLE: Gmail tells us the moment mail lands. Every 30 s we also leave IDLE and look for anything
newer than the last message we handled, so a dropped connection never loses an email (we pick up
from the last UID on reconnect). Read-only: messages are never marked read or moved.
"""
import email
import email.policy
import html
import json
import re
import threading
import time
from datetime import datetime, timezone

from .db import get_db, get_setting, set_setting

HOST = "imap.gmail.com"
BOXES = {"times": ("gmail_times_box", "Times"), "clears": ("gmail_clears_box", "ClearTimesfromCM")}


def config():
    return {
        "enabled": get_setting("gmail_enabled", "") == "1",
        "user": get_setting("gmail_user", ""),
        "password_set": bool(get_setting("gmail_password", "")),
        "times_box": get_setting("gmail_times_box", "Times") or "Times",
        "clears_box": get_setting("gmail_clears_box", "ClearTimesfromCM") or "ClearTimesfromCM",
    }


def status():
    out = {}
    for key in BOXES:
        out[key] = json.loads(get_setting(f"gmail_status_{key}", "") or "{}")
    return out


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _status(key, **kw):
    s = json.loads(get_setting(f"gmail_status_{key}", "") or "{}")
    s.update(kw)
    set_setting(f"gmail_status_{key}", json.dumps(s))
    get_db().commit()


def body_text(raw):
    """Plain text of an email, the same shape the old watcher sent (text part, else HTML stripped)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
        text = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
        text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    return text.strip()


def handle(key, text):
    """Route one email. Returns a short result string."""
    if key == "times":
        from . import clock
        return clock.from_timeclock(text)
    if text.lstrip().upper().startswith("BOX:"):
        from . import calls
        cid, created, posted = calls.handle(calls.from_cad_email(text), source="cad_email")
        return ("dispatch: " + (posted or "not ours")) if created else "dispatch already in"
    from . import clears
    _cid, result = clears.handle(text)
    return result


def _process_new(app, client, key):
    """Handle every message newer than the last UID we handled. Returns how many."""
    with app.app_context():
        last = int(get_setting(f"gmail_last_{key}", "0") or 0)
    uids = [u for u in client.search(["UID", f"{last + 1}:*"]) if u > last]
    n = 0
    for uid in sorted(uids):
        data = client.fetch([uid], ["BODY.PEEK[]", "INTERNALDATE"]).get(uid, {})
        raw = data.get(b"BODY[]") or b""
        with app.app_context():
            try:
                text = body_text(raw)
                result = handle(key, text) if text else "empty"
            except Exception as e:   # one bad email must not stop the rest
                result = f"error: {e}"[:200]
            got = data.get(b"INTERNALDATE")
            lag = None
            if isinstance(got, datetime):
                g = got if got.tzinfo else got.replace(tzinfo=timezone.utc)
                lag = round((datetime.now(timezone.utc) - g).total_seconds(), 1)
            set_setting(f"gmail_last_{key}", str(uid))
            _status(key, last_email=_now(), last_result=result[:200], last_lag=lag)
            n += 1
    return n


def watch(app, key):
    """One mailbox, forever: connect, catch up, IDLE, repeat."""
    from imapclient import IMAPClient
    backoff = 5
    while True:
        with app.app_context():
            cfg = config()
            pw = get_setting("gmail_password", "")
        box = cfg["times_box"] if key == "times" else cfg["clears_box"]
        if not (cfg["enabled"] and cfg["user"] and pw):
            time.sleep(15)
            continue
        client = None
        try:
            client = IMAPClient(HOST, ssl=True, timeout=60)
            client.login(cfg["user"], pw)
            client.select_folder(box, readonly=True)
            with app.app_context():
                if not get_setting(f"gmail_last_{key}", ""):
                    # First start: begin from now, don't replay the mailbox's history.
                    existing = client.search(["ALL"])
                    set_setting(f"gmail_last_{key}", str(max(existing) if existing else 0))
                _status(key, connected=_now(), error="", box=box)
            backoff = 5
            _process_new(app, client, key)
            started = time.time()
            while True:
                with app.app_context():
                    if get_setting("gmail_enabled", "") != "1":
                        break
                client.idle()
                client.idle_check(timeout=30)   # returns as soon as Gmail says something arrived
                client.idle_done()
                _process_new(app, client, key)
                with app.app_context():
                    _status(key, alive=_now())
                if time.time() - started > 20 * 60:
                    break   # fresh connection every 20 min (Gmail drops idle ones at ~29)
        except Exception as e:
            with app.app_context():
                _status(key, error=f"{time.strftime('%H:%M:%S')} {e}"[:300])
            time.sleep(backoff)
            backoff = min(backoff * 2, 120)
        finally:
            try:
                if client is not None:
                    client.logout()
            except Exception:
                pass


def start(app):
    for key in BOXES:
        threading.Thread(target=watch, args=(app, key), name=f"gmail-{key}", daemon=True).start()
