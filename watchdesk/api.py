"""JSON API. Every screen (station TV, phone, the future app) reads from here,
so no screen ever does its own staffing math."""
import hashlib

from flask import Blueprint, abort, g, jsonify, request

from . import repo
from .auth import role_at_least
from .db import get_db
from .staffing import station_status

bp = Blueprint("api", __name__, url_prefix="/api")


def hash_token(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def _token_ok(scope=None):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return False
    h = hash_token(auth[7:].strip())
    db = get_db()
    q = "SELECT id FROM api_tokens WHERE token_hash = ? AND revoked = 0"
    args = [h]
    if scope:
        q += " AND scope = ?"
        args.append(scope)
    row = db.execute(q, args).fetchone()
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
    from .db import get_setting
    from . import crews
    status = crews.station()
    snap = status.pop("snap")
    status["runs"] = [{"unit": ri["run"]["unit"], "status": ri["run"]["status"], "crew_count": ri["run"]["crew_count"],
                       "needed": ri["run"]["needed"], "call_id": ri["run"]["call_id"],
                       "names": [n["member_id"] for n in ri["names"]]} for ri in snap["runs"]]
    status["standby"] = {"status": get_setting("standby_status", "none"), "text": get_setting("standby_text", "")}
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


@bp.route("/in/roster", methods=["POST"])
def in_roster():
    """Shadow mode push: the old system sends its on-duty list here.
    Body: {"roster": [{"id": "<fob>", "displayName": "...", "clockedIn": "..."}]}"""
    if not _token_ok("input"):
        abort(401)
    from . import mirror
    from .db import get_setting, set_setting
    data = request.get_json(silent=True)
    if not isinstance(data, (dict, list)):
        abort(400, "Send JSON")
    db = get_db()
    from .clock import mode
    if mode() == "own":   # Watch Desk keeps its own list: only compare
        set_setting("push_last", __import__("time").strftime("%Y-%m-%d %H:%M:%S"))
        return jsonify(ok=True, compared=mirror.compare(db, mirror.parse_roster(data)))
    changes = mirror.apply_remote(db, mirror.parse_roster(data))
    set_setting("push_last", __import__("time").strftime("%Y-%m-%d %H:%M:%S"))
    status = mirror.after_change(db, changes)
    return jsonify(ok=True, changes=changes, band=status["band"])


@bp.route("/in/active911", methods=["POST"])
def in_active911():
    """Copy of the Active911 webhook body (Node-RED forwards it)."""
    if not _token_ok("input"):
        abort(401)
    from . import calls
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, "Send the Active911 JSON")
    cid, created, text = calls.handle(body)
    return jsonify(ok=True, call_id=cid, new=created, posted=text)


@bp.route("/in/timeclock", methods=["POST"])
def in_timeclock():
    """Copy of the timeclock email (Gmail 'Times'). Body: {"body": "INOUT:<station>:<fob>:IN|OUT\nDT: ..."}"""
    if not _token_ok("input"):
        abort(401)
    from . import clock
    data = request.get_json(silent=True) or {}
    text = data.get("body") if isinstance(data, dict) else None
    if not isinstance(text, str):
        abort(400, "Send {\"body\": \"...\"}")
    return jsonify(result=clock.from_timeclock(text), mode=clock.mode())


@bp.route("/clock", methods=["POST"])
def clock_in_out():
    """Clock in/out from the station screen or phone. Members: themselves. Officers: anyone."""
    from flask import g
    from . import clock
    from .auth import check_csrf
    if g.get("user") is None:
        abort(401)
    check_csrf()
    data = request.get_json(silent=True) or {}
    direction = data.get("direction")
    if direction not in ("in", "out"):
        abort(400)
    own = g.user["member_id"]
    mid = int(data.get("member_id") or own or 0)
    if not mid:
        abort(400, "Your login isn't linked to a member.")
    if mid != own and not role_at_least("officer"):
        abort(403, "Only officers can clock someone else.")
    if mid == own and not role_at_least("member"):
        abort(403)
    if clock.mode() != "own":
        return jsonify(ok=False, detail="Watch Desk follows Node-RED's roster right now. Clock in or out there.")
    changed, text = clock.clock(mid, direction, "self" if mid == own else "officer", g.user["username"])
    return jsonify(ok=changed, detail=text)


@bp.route("/in/alert", methods=["POST"])
def in_alert():
    """Server watchdog (Uptime Kuma webhook) -> push to phones that turned on 'Server watchdog'.
    Kuma sends {"msg": "[Node-RED] [🔴 Down] ...", "heartbeat": {"status": 0|1, "msg": ...}, "monitor": {"name": ...}}."""
    if not _token_ok("input"):
        abort(401)
    from . import push
    data = request.get_json(silent=True) or {}
    mon = (data.get("monitor") or {}).get("name") or ""
    hb = data.get("heartbeat") or {}
    if hb and "status" in hb:
        up = hb.get("status") == 1
        text = f"{'✅' if up else '🔴'} {mon or 'Watchdog'} {'back up' if up else 'DOWN'}" + (f" · {hb.get('msg')}" if hb.get("msg") and not up else "")
    else:
        text = str(data.get("msg") or data.get("text") or "Watchdog test")[:300]
    db = get_db()
    db.execute("INSERT INTO events (type, payload) VALUES ('watchdog', ?)", (__import__("json").dumps({"text": text}),))
    db.commit()
    n, detail = push.send("watchdog", text)
    return jsonify(ok=True, sent_to=n)


@bp.route("/in/radio_heartbeat", methods=["POST"])
def in_radio_heartbeat():
    """The radio side heard traffic (Node-RED copy off /scanner-transcript). Any body."""
    if not _token_ok("input"):
        abort(401)
    from . import radio
    radio.heard()
    get_db().commit()
    return jsonify(ok=True)


@bp.route("/in/cleartimes", methods=["POST"])
def in_cleartimes():
    """Copy of the CodeMessaging clear-times email text. Body: {"body": "<email text>"}"""
    if not _token_ok("input"):
        abort(401)
    from . import clears
    data = request.get_json(silent=True) or {}
    text = data.get("body") if isinstance(data, dict) else None
    if not isinstance(text, str):
        abort(400, "Send {\"body\": \"...\"}")
    if text.lstrip().upper().startswith("BOX:"):
        # A CAD dispatch page lands in the same Gmail label as the clears.
        from . import calls
        cid, created, posted = calls.handle(calls.from_cad_email(text), source="cad_email")
        return jsonify(ok=True, call_id=cid, new=created,
                       result=("dispatch: " + (posted or "not ours")) if created else "dispatch already in")
    cid, result = clears.handle(text)
    return jsonify(ok=True, clear_id=cid, result=result)
