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

__version__ = "0.10.0"


def _secret_key(data_dir):
    path = os.path.join(data_dir, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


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
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
        VERSION=__version__,
    )
    if test_config:
        app.config.update(test_config)

    db.migrate(app.config["DB_PATH"])
    app.teardown_appcontext(db.close_db)

    from . import api, auth, history, live, manage
    app.register_blueprint(live.bp)
    app.register_blueprint(auth.bp)
    app.register_blueprint(manage.bp)
    app.register_blueprint(api.bp)
    app.register_blueprint(history.bp)

    @app.before_request
    def first_run_and_csrf():
        auth.load_user()
        if request.endpoint in ("static", "api.health"):
            return None
        needs_setup = db.get_db().execute("SELECT 1 FROM users LIMIT 1").fetchone() is None
        if needs_setup and request.endpoint != "auth.setup":
            return redirect(url_for("auth.setup"))
        if request.method == "POST" and not request.path.startswith("/api/"):
            auth.check_csrf()
        return None

    @app.context_processor
    def inject():
        station = db.get_db().execute("SELECT * FROM station WHERE id = 1").fetchone()
        return {
            "station": station,
            "user": g.get("user"),
            "csrf_token": auth.csrf_token,
            "role_at_least": auth.role_at_least,
            "version": __version__,
        }

    if not app.config.get("TESTING"):
        from . import mirror, radio
        mirror.start(app)
        radio.start(app)

    @app.route("/")
    def index():
        if not g.get("user"):
            return redirect(url_for("auth.login"))
        return redirect(url_for("live.page"))

    return app
