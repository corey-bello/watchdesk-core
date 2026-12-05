"""Send email from the station Gmail (the same account and app password Watch Desk reads).

send() returns (ok, detail). Messages are plain text + simple HTML. Nothing is queued:
the caller shows the result right away ("Sent to …" / "Not sent: …").
"""
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from .db import get_db, get_setting

HOST, PORT = "smtp.gmail.com", 465
_sent = []   # tests read this when TESTING is set


def ready():
    """(ok, why not). Sending needs the Gmail address and app password from Setup → Gmail."""
    if not get_setting("gmail_user", "") or not get_setting("gmail_password", ""):
        return False, "Set up Gmail first (Setup → Gmail)."
    return True, ""


def send(to, subject, text, html=None):
    from flask import current_app
    ok, why = ready()
    if current_app.config.get("TESTING"):
        _sent.append({"to": to, "subject": subject, "text": text})
        return True, f"Sent to {to}"
    if not ok:
        return False, why
    user, pw = get_setting("gmail_user", ""), get_setting("gmail_password", "")
    st = get_db().execute("SELECT name FROM station WHERE id = 1").fetchone()
    msg = EmailMessage()
    msg["From"] = formataddr((f"{st['name'] if st else 'Watch Desk'} · Watch Desk", user))
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        with smtplib.SMTP_SSL(HOST, PORT, context=ssl.create_default_context(), timeout=20) as s:
            s.login(user, pw)
            s.send_message(msg)
        return True, f"Sent to {to}"
    except Exception as e:
        return False, f"Not sent: {e}"
