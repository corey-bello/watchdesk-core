"""Watch Desk core.

Run for development:   flask --app watchdesk run
Run in production:     waitress-serve --call watchdesk:create_app   (see deploy/)

Settings come from environment variables (deploy/watchdesk.env):
  WATCHDESK_DATA   folder for the database and secret key (default ./data)
"""
import os
import secrets
from datetime import timedelta

from flask import Flask, g, redirect, request, session, url_for

from . import db

__version__ = "0.20.0"


def _secret_key(data_dir):
    path = os.path.join(data_dir, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


class FromTunnel:
    """Requests that arrive through the Cloudflare tunnel come from cloudflared on this
    machine (127.0.0.1). Only for those, take the real visitor IP (CF-Connecting-IP) and
    https from the headers, so login rate limits and HTTPS-only features work.
    Anyone on the LAN connecting directly can't fake these headers."""
    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        if environ.get("REMOTE_ADDR") in ("127.0.0.1", "::1"):
            ip = environ.get("HTTP_CF_CONNECTING_IP") or (environ.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip())
            if ip:
                environ["REMOTE_ADDR"] = ip
            if environ.get("HTTP_X_FORWARDED_PROTO") == "https":
                environ["wsgi.url_scheme"] = "https"
            environ["watchdesk.tunnel"] = True
        return self.app(environ, start_response)


def _nav_counts():
    """Small count badges in the nav: signup requests waiting (admins only)."""
    from .auth import role_at_least
    if not role_at_least("admin"):
        return {}
    n = db.get_db().execute("SELECT COUNT(*) FROM signup_requests WHERE status = 'pending'").fetchone()[0]
    return {"manage.members": n, "people": n} if n else {}


def connection_dots():
    """Side-nav status dot per connection: ok / warn / bad (none = off)."""
    import json as _json
    from .db import get_setting
    from . import radio
    dots = {}
    if get_setting("gmail_enabled", "") == "1":
        st = [_json.loads(get_setting(f"gmail_status_{k}", "") or "{}") for k in ("times", "clears")]
        dots["gmail"] = "bad" if any(s.get("error") for s in st) else ("ok" if all(s.get("connected") for s in st) else "warn")
    if get_setting("groupme_enabled", "0") == "1":
        dots["groupme"] = "ok" if get_setting("groupme_staffing_bot", "") and get_setting("groupme_incident_bot", "") else "warn"
    h = radio.health()["state"]
    if h != "off":
        dots["radio"] = {"ok": "ok", "quiet": "warn"}.get(h, "bad")
    if get_setting("watchdog_url", ""):
        dots["watchdog"] = "ok"
    return dots


def create_app(test_config=None):
    app = Flask(__name__)
    data_dir = os.environ.get("WATCHDESK_DATA", os.path.abspath("data"))
    if test_config and "DATA_DIR" in test_config:
        data_dir = test_config["DATA_DIR"]
    os.makedirs(data_dir, exist_ok=True)

    app.config.update(
        DATA_DIR=data_dir,
        DB_PATH=os.path.join(data_dir, "watchdesk.db"),
        SECRET_KEY=_secret_key(data_dir),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_NAME="watchdesk_session",
        PERMANENT_SESSION_LIFETIME=timedelta(days=90),  # phones stay signed in; renewed on each visit
        VERSION=__version__,
    )
    if test_config:
        app.config.update(test_config)

    db.migrate(app.config["DB_PATH"])
    app.teardown_appcontext(db.close_db)

    app.wsgi_app = FromTunnel(app.wsgi_app)

    from . import api, auth, history, live, manage, phone
    app.register_blueprint(live.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(manage.bp)
    app.register_blueprint(api.bp)
    app.register_blueprint(history.bp)
    app.register_blueprint(phone.bp)
    from . import accounts
    app.register_blueprint(accounts.bp)

    @app.before_request
    def first_run_and_csrf():
        auth.load_user()
        if request.endpoint in ("static", "api.health", "phone.manifest", "phone.service_worker", "phone.icon"):
            return None
        needs_setup = db.get_db().execute("SELECT 1 FROM users LIMIT 1").fetchone() is None
        if needs_setup and request.endpoint != "auth.setup":
            return redirect(url_for("auth.setup"))
        if request.method == "POST" and not request.path.startswith("/api/"):
            auth.check_csrf()
        u = g.get("user")
        if u and u["must_change_pw"] and request.endpoint not in ("auth.change_password", "auth.logout") \
                and not request.path.startswith("/api/"):
            return redirect(url_for("auth.change_password"))
        return None

    @app.after_request
    def security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if request.is_secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if not request.path.startswith("/live") or "k" not in request.args:
            resp.headers.setdefault("X-Frame-Options", "DENY")
        return resp

    @app.context_processor
    def inject():
        from . import nav as nav_mod
        station = db.get_db().execute("SELECT * FROM station WHERE id = 1").fetchone()
        n = nav_mod.build(g.get("user"))
        return {
            "station": station,
            "nav": n,
            "nav_dots": connection_dots() if n["current"] == "setup" else {},
            "nav_counts": _nav_counts(),
            "user": g.get("user"),
            "csrf_token": auth.csrf_token,
            "role_at_least": auth.role_at_least,
            "version": __version__,
        }

    if not app.config.get("TESTING"):
        from . import mirror, radio, gmail
        mirror.start(app)
        radio.start(app)
        gmail.start(app)

    @app.route("/")
    def index():
        if not g.get("user"):
            return redirect(url_for("auth.login"))
        return redirect(url_for("live.page"))

    return app
