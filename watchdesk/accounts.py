"""Getting people signed in: emailed set-password links, the signup page, forgot password.

- Emails never contain a password. They carry a one-time link to set one
  (welcome: 3 days, reset: 2 hours). Printed slips keep the temporary password.
- The signup page doesn't create accounts. It files a request, matched to the roster
  by LOSAP + last name; an admin approves it, then the person gets the welcome email.
- Forgot password always answers the same way, so it can't be used to find out who has a login.
"""
import hashlib
import secrets
import time
from collections import defaultdict, deque

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import generate_password_hash

from . import mailer
from .auth import ROLES, actor, check_csrf, password_problem
from .db import audit, get_db, get_setting

bp = Blueprint("accounts", __name__)

LINK_HOURS = {"welcome": 72, "reset": 2}
_hits = defaultdict(deque)   # per IP, signup + forgot: 5 per hour


def _limited(key):
    q, now = _hits[key + (request.remote_addr or "?")], time.time()
    while q and now - q[0] > 3600:
        q.popleft()
    if len(q) >= 5:
        return True
    q.append(now)
    return False


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def base_url():
    return (get_setting("public_url", "") or request.host_url).rstrip("/")


def station_name():
    st = get_db().execute("SELECT name, short_name FROM station WHERE id = 1").fetchone()
    return (st["name"] if st else "") or "Watch Desk"


def send_link(user, email, first, purpose="welcome"):
    """Make a one-time link for this login and email it. Returns (ok, detail)."""
    db = get_db()
    token = secrets.token_urlsafe(32)
    hours = LINK_HOURS[purpose]
    db.execute("UPDATE sign_in_links SET used_at = datetime('now') WHERE user_id = ? AND used_at IS NULL", (user["id"],))
    db.execute("INSERT INTO sign_in_links (token_hash, user_id, purpose, created_by, expires_at) "
               "VALUES (?,?,?,?, datetime('now', ?))", (_hash(token), user["id"], purpose, actor(), f"+{hours} hours"))
    link = f"{base_url()}/welcome/{token}"
    name = station_name()
    if purpose == "welcome":
        subject = f"Your Watch Desk login for {name}"
        text = (f"Hi {first},\n\nYou have a login for Watch Desk, {name}'s staffing and call board.\n\n"
                f"Sign in with: {user['username']}" + (f" or {email}" if "@" not in user["username"] else "") + "\n\n"
                f"1. Set your password (link works once, for {hours // 24} days):\n   {link}\n\n"
                f"2. Get notifications on your phone:\n"
                f"   iPhone: open {base_url()} in Safari, tap Share, then Add to Home Screen. Open it from the home screen.\n"
                f"   Android: open {base_url()} in Chrome, tap ⋮, then Add to Home screen (or Install app).\n"
                f"   Then tap your initials (top right) → My notifications → Turn on notifications.\n\n"
                f"Active911 is still the dispatch alert. Watch Desk is for staffing, standby and who's riding.\n")
    else:
        subject = f"Reset your Watch Desk password ({name})"
        text = (f"Hi {first},\n\nSomeone asked to reset the Watch Desk password for {user['username']}.\n\n"
                f"Set a new password (link works once, for {hours} hours):\n   {link}\n\n"
                f"If it wasn't you, ignore this email. Your password hasn't changed.\n")
    html = "<div style='font:15px/1.5 -apple-system,Segoe UI,sans-serif;max-width:520px'>" + \
        text.replace("&", "&amp;").replace("<", "&lt;").replace("\n", "<br>").replace(
            link, f"<a href='{link}' style='display:inline-block;background:#111;color:#fff;padding:10px 16px;"
                  f"border-radius:6px;text-decoration:none;font-weight:600'>Set my password</a>") + "</div>"
    ok, detail = mailer.send(email, subject, text, html)
    audit(actor(), f"link_{purpose}_{'sent' if ok else 'failed'}", f"{user['username']} → {email}" + ("" if ok else f" ({detail})"))
    db.commit()
    return ok, detail


def _open_link(token):
    return get_db().execute(
        "SELECT l.*, u.username, m.email FROM sign_in_links l JOIN users u ON u.id = l.user_id "
        "LEFT JOIN members m ON m.id = u.member_id "
        "WHERE l.token_hash = ? AND l.used_at IS NULL AND l.expires_at > datetime('now') AND u.active = 1",
        (_hash(token),)).fetchone()


@bp.route("/welcome/<token>", methods=["GET", "POST"])
def welcome(token):
    """Set a password from an emailed link, then sign in."""
    link = _open_link(token)
    if link is None:
        return render_template("account_link.html", bad=True), 410
    error = None
    if request.method == "POST":
        check_csrf()
        error = password_problem(request.form.get("password", ""), request.form.get("password2", ""))
        if not error:
            db = get_db()
            db.execute("UPDATE users SET password_hash = ?, must_change_pw = 0 WHERE id = ?",
                       (generate_password_hash(request.form["password"]), link["user_id"]))
            db.execute("UPDATE sign_in_links SET used_at = datetime('now') WHERE id = ?", (link["id"],))
            db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (link["user_id"],))
            audit(link["username"], "password_set_by_link", link["purpose"])
            db.commit()
            session.clear()
            session.permanent = True
            session["uid"] = link["user_id"]
            if link["purpose"] == "welcome":
                flash("You're in. Next: get notifications on this phone.")
                return redirect(url_for("phone.my_notifications"))
            flash("Password changed.")
            return redirect(url_for("index"))
    return render_template("account_link.html", link=link, error=error)


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    done = error = None
    f = request.form
    if request.method == "POST":
        check_csrf()
        first, last = f.get("first", "").strip(), f.get("last", "").strip()
        losap, email = f.get("losap", "").strip(), f.get("email", "").strip()
        if not (first and last and email) or "@" not in email:
            error = "Fill in your name and a working email address."
        elif _limited("signup"):
            error = "Too many requests from here. Try again in an hour."
        else:
            db = get_db()
            m = db.execute("SELECT * FROM members WHERE active = 1 AND losap = ? AND lower(last) = lower(?)",
                           (losap, last)).fetchone() if losap else None
            if m and db.execute("SELECT 1 FROM users WHERE member_id = ?", (m["id"],)).fetchone():
                done = "existing"
            elif db.execute("SELECT 1 FROM signup_requests WHERE status = 'pending' AND lower(email) = lower(?)", (email,)).fetchone():
                done = "pending"
            else:
                db.execute("INSERT INTO signup_requests (first, last, losap, email, member_id, ip) VALUES (?,?,?,?,?,?)",
                           (first, last, losap or None, email, m["id"] if m else None, request.remote_addr))
                audit(f"{first} {last}", "signup_requested", email)
                db.commit()
                done = "sent"
    return render_template("signup.html", done=done, error=error, form=f, station_name=station_name())


@bp.route("/forgot", methods=["GET", "POST"])
def forgot():
    sent = False
    if request.method == "POST":
        check_csrf()
        who = request.form.get("who", "").strip()
        if who and not _limited("forgot"):
            db = get_db()
            row = db.execute(
                "SELECT u.*, m.email, m.first FROM users u JOIN members m ON m.id = u.member_id "
                "WHERE u.active = 1 AND m.active = 1 AND m.email IS NOT NULL AND m.email != '' "
                "AND (lower(u.username) = lower(?) OR lower(m.email) = lower(?))", (who, who)).fetchone()
            if row:
                send_link(row, row["email"], row["first"], "reset")
        sent = True   # same answer either way
    return render_template("forgot.html", sent=sent)


# ---------------------------------------------------------------- approving requests (Members page)

def pending():
    return get_db().execute(
        "SELECT r.*, m.first AS m_first, m.last AS m_last, m.losap AS m_losap FROM signup_requests r "
        "LEFT JOIN members m ON m.id = r.member_id WHERE r.status = 'pending' ORDER BY r.id").fetchall()


def pending_count():
    return get_db().execute("SELECT COUNT(*) FROM signup_requests WHERE status = 'pending'").fetchone()[0]


def approve(rid):
    """Approve a signup request: link or add the member, make the login, email the welcome link."""
    db = get_db()
    r = db.execute("SELECT * FROM signup_requests WHERE id = ? AND status = 'pending'", (rid,)).fetchone()
    if r is None:
        return "That request was already handled."
    mid = r["member_id"]
    if mid is None:
        mid = db.execute("INSERT INTO members (losap, first, last, email) VALUES (?,?,?,?)",
                         (r["losap"], r["first"], r["last"], r["email"])).lastrowid
        audit(actor(), "member_added", f"{r['first']} {r['last']} (from signup)")
    else:
        db.execute("UPDATE members SET email = ? WHERE id = ?", (r["email"], mid))
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    user = db.execute("SELECT * FROM users WHERE member_id = ?", (mid,)).fetchone()
    if user is None:
        username = (m["losap"] or r["email"].split("@")[0]).strip()
        if db.execute("SELECT 1 FROM users WHERE lower(username) = lower(?)", (username,)).fetchone():
            username = r["email"]
        officer = m["rank_id"] and (db.execute("SELECT is_officer FROM ranks WHERE id = ?", (m["rank_id"],)).fetchone() or [0])[0]
        uid = db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) VALUES (?,?,?,?,0)",
                         (username, generate_password_hash(secrets.token_urlsafe(24)), "officer" if officer else "member", mid)).lastrowid
        user = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        audit(actor(), "user_added", f"{username} for {m['first']} {m['last']} (signup)")
    db.execute("UPDATE signup_requests SET status = 'approved', member_id = ?, decided_by = ?, decided_at = datetime('now') "
               "WHERE id = ?", (mid, actor(), rid))
    db.commit()
    ok, detail = send_link(user, r["email"], m["first"], "welcome")
    return f"Approved {m['first']} {m['last']}. " + (f"Welcome email {detail.lower()}." if ok else detail)


def decline(rid):
    db = get_db()
    db.execute("UPDATE signup_requests SET status = 'declined', decided_by = ?, decided_at = datetime('now') "
               "WHERE id = ? AND status = 'pending'", (actor(), rid))
    audit(actor(), "signup_declined", str(rid))
    db.commit()
    return "Declined."
