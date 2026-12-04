"""JSON API. Every screen (station TV, phone, the future app) reads from here,
so no screen ever does its own staffing math."""
import hashlib

from flask import Blueprint, abort, g, jsonify, request

from . import repo
from .auth import role_at_least
from .db import get_db
from .staffing import station_status

bp = Blueprint("api", __name__, url_prefix="/api")


def _token_ok():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    h = hashlib.sha256(auth[7:].encode()).hexdigest()
    db = get_db()
    row = db.execute("SELECT id FROM api_tokens WHERE token_hash = ? AND revoked = 0", (h,)).fetchone()
    if row:
        db.execute("UPDATE api_tokens SET last_used = datetime('now') WHERE id = ?", (row["id"],))
        db.commit()
    return bool(row)


def _require_read():
    if not (role_at_least("viewer") or _token_ok()):
        abort(401)


@bp.route("/health")
def health():
    get_db().execute("SELECT 1")
    from . import __version__
    return jsonify(ok=True, version=__version__)


@bp.route("/staffing")
def staffing():
    _require_read()
    status = station_status(repo.units(), repo.people())
    return jsonify(status)


@bp.route("/units")
def units():
    _require_read()
    db = get_db()
    out = []
    for u in db.execute("SELECT * FROM units WHERE active = 1 ORDER BY sort, code"):
        seats = db.execute("SELECT name, kind, required, crew_roles FROM unit_seats "
                           "WHERE unit_code = ? ORDER BY seat_no", (u["code"],)).fetchall()
        out.append({**dict(u), "seats": [dict(s) for s in seats]})
    return jsonify(out)


@bp.route("/on_duty")
def on_duty():
    _require_read()
    people = repo.people()
    return jsonify([{"id": p.id, "name": p.name, "ff": p.is_ff, "emt": p.is_emt,
                     "drives": sorted(p.quals)} for p in people])
