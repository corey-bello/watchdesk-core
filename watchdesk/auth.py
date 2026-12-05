"""Logins, roles, first-run setup.

App roles (what someone can do in the app; separate from fire rank):
  viewer < member < officer < admin
"""
import functools
import secrets
import time
from collections import defaultdict, deque

from flask import (Blueprint, abort, flash, g, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from .db import audit, get_db

bp = Blueprint("auth", __name__)

ROLES = ["viewer", "member", "officer", "admin"]
MIN_PASSWORD = 10

# Failed logins per IP address: block after 5 in 10 minutes.
_fails = defaultdict(deque)
FAIL_LIMIT, FAIL_WINDOW = 5, 600


def role_at_least(role):
    u = g.get("user")
    return bool(u) and ROLES.index(u["role"]) >= ROLES.index(role)


def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        row = get_db().execute(
            "SELECT u.* FROM users u LEFT JOIN members m ON m.id = u.member_id "
            "WHERE u.id = ? AND u.active = 1 AND (u.member_id IS NULL OR m.active = 1)", (uid,)
        ).fetchone()
        if row is None:
            session.clear()
        else:
            g.user = row


def login_required(role="viewer"):
    def deco(view):
        @functools.wraps(view)
        def wrapped(*a, **kw):
            if g.get("user") is None:
                return redirect(url_for("auth.login", next=request.path))
            if g.user["must_change_pw"] and request.endpoint != "auth.change_password":
                return redirect(url_for("auth.change_password"))
            if not role_at_least(role):
                abort(403)
            return view(*a, **kw)
        return wrapped
    return deco


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def check_csrf():
    sent = request.form.get("csrf") or request.headers.get("X-CSRF")
    if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
        abort(400, "Form expired. Go back, reload the page and try again.")


TEMP_CHARS = "abcdefghjkmnpqrstuvwxyz23456789"   # no l/1/i/o/0: easy to read off a slip and type on a phone


def temp_password():
    """e.g. 'k7mq-x3vd-9rbt' (12 random characters, ~60 bits)."""
    return "-".join("".join(secrets.choice(TEMP_CHARS) for _ in range(4)) for _ in range(3))


def password_problem(pw, pw2):
    if pw != pw2:
        return "Passwords don't match."
    if len(pw) < MIN_PASSWORD:
        return f"Password must be at least {MIN_PASSWORD} characters."
    return None


def actor():
    u = g.get("user")
    return u["username"] if u else "system"


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    db = get_db()
    if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return redirect(url_for("auth.login"))
    error = None
    if request.method == "POST":
        f = request.form
        name = f.get("station_name", "").strip()
        username = f.get("username", "").strip()
        error = (
            ("Enter the station name." if not name else None)
            or ("Enter a username." if not username else None)
            or password_problem(f.get("password", ""), f.get("password2", ""))
        )
        if not error:
            db.execute(
                "INSERT OR REPLACE INTO station (id, name, short_name, timezone) VALUES (1, ?, ?, ?)",
                (name, f.get("short_name", "").strip(), f.get("timezone", "America/New_York")),
            )
            cur = db.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
                (username, generate_password_hash(f["password"])),
            )
            audit(username, "setup", f"station '{name}', first admin '{username}'")
            db.commit()
            session.clear()
            session.permanent = True
            session["uid"] = cur.lastrowid
            flash("Setup done. Next: add units, then import or add members.")
            return redirect(url_for("manage.units"))
    return render_template("setup.html", error=error)


@bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    ip = request.remote_addr or "?"
    if request.method == "POST":
        q = _fails[ip]
        now = time.time()
        while q and now - q[0] > FAIL_WINDOW:
            q.popleft()
        if len(q) >= FAIL_LIMIT:
            error = "Too many failed logins. Wait 10 minutes."
        else:
            db = get_db()
            row = db.execute(
                # Username (usually the LOSAP number) or the member's email. An email shared by two
                # members matches neither, so it can never sign in as the wrong person.
                "SELECT u.* FROM users u LEFT JOIN members m ON m.id = u.member_id "
                "WHERE u.active = 1 AND (u.member_id IS NULL OR m.active = 1) AND ("
                "  lower(u.username) = lower(:who) OR (instr(:who, '@') > 0 AND lower(m.email) = lower(:who) AND "
                "  (SELECT COUNT(*) FROM members m2 JOIN users u2 ON u2.member_id = m2.id WHERE lower(m2.email) = lower(:who)) = 1)) "
                "ORDER BY lower(u.username) = lower(:who) DESC LIMIT 1",
                {"who": request.form.get("username", "").strip()},
            ).fetchone()
            if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
                q.clear()
                session.clear()
                session.permanent = True
                session["uid"] = row["id"]
                db.execute("UPDATE users SET last_login = datetime('now') WHERE id = ?", (row["id"],))
                audit(row["username"], "login", ip)
                db.commit()
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
            q.append(now)
            audit(request.form.get("username", "?")[:40], "login_failed", ip)
            get_db().commit()
            error = "Wrong LOSAP number, email or password."
    return render_template("login.html", error=error)


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/account/password", methods=["GET", "POST"])
@login_required()
def change_password():
    error = None
    if request.method == "POST":
        f = request.form
        if not check_password_hash(g.user["password_hash"], f.get("current", "")):
            error = "Current password is wrong."
        else:
            error = password_problem(f.get("password", ""), f.get("password2", ""))
        if not error:
            db = get_db()
            db.execute(
                "UPDATE users SET password_hash = ?, must_change_pw = 0 WHERE id = ?",
                (generate_password_hash(f["password"]), g.user["id"]),
            )
            first_time = bool(g.user["must_change_pw"])
            audit(actor(), "password_changed")
            db.commit()
            if first_time:
                flash("Password set. Next: get notifications on this phone.")
                return redirect(url_for("phone.my_notifications"))
            flash("Password changed.")
            return redirect(url_for("index"))
    return render_template("password.html", error=error)
