"""Station screen (/live): the dashboard on the TV and phones.

Normal: status band, unit strip, crews / in station, recent calls.
Call mode: when units are out on calls, the screen shows the call(s): timer since
dispatch, response check, unit statuses, who's riding, map. 2 calls side by side,
3-4 in a grid, 5+ newest four. Leaves call mode when all units clear or Dismiss.

The page reads /api/live every few seconds. Station TVs use a kiosk link
(/live?k=<token>) so they don't need a login; officers logged in can move people,
confirm crews and confirm standby.
"""
import hashlib
import json
import time
from datetime import datetime, timezone

from flask import Blueprint, abort, g, jsonify, render_template, request

from . import crews, repo
from .auth import actor, role_at_least
from .db import audit, get_db, get_setting, set_setting
from .staffing import station_status

bp = Blueprint("live", __name__)


def _kiosk_ok():
    k = request.args.get("k") or request.headers.get("X-Kiosk", "")
    if not k:
        return False
    row = get_db().execute("SELECT id FROM api_tokens WHERE token_hash = ? AND scope = 'kiosk' AND revoked = 0",
                           (hashlib.sha256(k.encode()).hexdigest(),)).fetchone()
    return bool(row)


def _can_view():
    return role_at_least("viewer") or _kiosk_ok()


def dispatch_epoch(call, tzname):
    """Dispatch moment as epoch seconds: the time on the page, else when we got it."""
    d = (call["dispatched"] or "").strip() if call["dispatched"] else ""
    try:
        if d.isdigit():
            v = int(d)
            return v / 1000 if v > 10**11 else v
        if d:
            if d.endswith("Z") or "+" in d[10:] or d[10:].count("-"):
                return datetime.fromisoformat(d.replace("Z", "+00:00")).timestamp()
            from zoneinfo import ZoneInfo
            return datetime.fromisoformat(d).replace(tzinfo=ZoneInfo(tzname)).timestamp()
    except Exception:
        pass
    return datetime.fromisoformat(call["received_at"]).replace(tzinfo=timezone.utc).timestamp()


def _roles(r, quals):
    out = []
    if quals.get(r["id"]):
        out.append("DRV")
    if r["is_ff"]:
        out.append("FF")
    if r["is_emt"]:
        out.append("EMT")
    return " · ".join(out)


def build():
    db = get_db()
    st = db.execute("SELECT * FROM station WHERE id = 1").fetchone()
    tz = st["timezone"] if st else "America/New_York"
    ranks = repo.ranks_by_id()
    quals = repo.quals_by_member()

    on_duty = db.execute("SELECT m.*, d.clocked_in FROM members m JOIN on_duty d ON d.member_id = m.id "
                         "WHERE m.active = 1").fetchall()
    names = repo.short_names(on_duty, ranks)
    assign = {r["member_id"]: r for r in db.execute("SELECT * FROM assignments")}

    units = repo.units()
    raw_units = {r["code"]: r for r in db.execute("SELECT * FROM units WHERE active = 1")}
    status = station_status(units, repo.people(), repo.riding())
    for s in status["strip"]:
        u = raw_units.get(s["unit"])
        s["duty_toggle"] = bool(u and u["has_duty_toggle"])
        s["duty"] = u["duty_status"] if u else "on_duty"

    def person(r):
        a = assign.get(r["id"])
        return {"id": r["id"], "name": names[r["id"]], "roles": _roles(r, quals),
                "since": r["clocked_in"], "seat": a["seat"] if a else "",
                "state": a["state"] if a else ""}

    in_station = [person(r) for r in on_duty if r["id"] not in assign or assign[r["id"]]["unit_code"] == "_station"]
    riding = {}
    for r in on_duty:
        a = assign.get(r["id"])
        if a and a["unit_code"] != "_station":
            riding.setdefault(a["unit_code"], []).append(person(r))

    # Active calls: calls that units are out on.
    out = crews.units_out(db)
    # Dismissed calls are remembered by id + time received, so a reused id never hides a new call.
    dismissed_keys = set(json.loads(get_setting("dismissed_calls", "[]") or "[]"))
    dismissed = {r["id"] for r in db.execute("SELECT id, received_at FROM calls")
                 if f"{r['id']}|{r['received_at']}" in dismissed_keys}
    active = {}
    for code, ustatus, call, _k in out:
        if call is None or call["id"] in dismissed:
            continue
        c = active.setdefault(call["id"], {"call": call, "units": []})
        c["units"].append({"unit": code, "status": ustatus, "crew": riding.get(code, [])})
    # Test calls each get their own panel, even when they share units.
    for call in db.execute("SELECT * FROM calls WHERE a911_id LIKE 'test-%' AND received_at > datetime('now', '-30 minutes')"):
        if call["id"] in dismissed or call["id"] in active:
            continue
        cleared = {r["unit"] for r in db.execute("SELECT unit FROM unit_clears WHERE call_id = ?", (call["id"],))}
        units_left = [u for u in json.loads(call["our_units"] or "[]") if u not in cleared]
        if units_left:
            active[call["id"]] = {"call": call, "units": [{"unit": u, "status": "alerted", "crew": []} for u in units_left]}
    now = time.time()
    check_secs = int(get_setting("response_check_seconds", "180") or 180)
    calls_out = []
    for cid, c in sorted(active.items(), key=lambda kv: kv[0], reverse=True):
        call = c["call"]
        t0 = dispatch_epoch(call, tz)
        # Alerted units on this call that aren't out anymore (cleared / cancelled) still show.
        shown = {u["unit"] for u in c["units"]}
        for u in json.loads(call["our_units"] or "[]"):
            if u not in shown:
                clr = db.execute("SELECT outcome FROM unit_clears WHERE call_id = ? AND unit = ?", (cid, u)).fetchone()
                c["units"].append({"unit": u, "status": (clr["outcome"] if clr else "clear"), "crew": []})
        calls_out.append({
            "id": cid, "code": call["code"], "description": call["description"], "box": call["box"],
            "address": call["address"], "city": call["city"], "lat": call["lat"], "lon": call["lon"],
            "dispatched_epoch": t0, "elapsed": max(0, int(now - t0)), "check_at": check_secs,
            "check_text": call["check_text"], "units": c["units"],
        })

    # Recent calls with what happened.
    from .clears import responded_summary
    recent = []
    for c in db.execute("SELECT * FROM calls WHERE our_units != '[]' ORDER BY id DESC LIMIT 8"):
        t0 = dispatch_epoch(c, tz)
        recent.append({"id": c["id"], "when": t0, "box": c["box"], "code": c["code"],
                       "description": c["description"], "address": c["address"],
                       "responded": responded_summary(c["id"]), "units": json.loads(c["our_units"])})

    today = db.execute("SELECT COUNT(*) n, SUM(check_json LIKE '%\"direct\": \"%') d FROM calls "
                       "WHERE our_units != '[]' AND received_at > datetime('now', 'start of day')").fetchone()
    return {
        "now": now,
        "tz": tz,
        "station": {"name": st["name"] if st else "", "short": st["short_name"] if st else "",
                    "lat": st["lat"] if st else None, "lon": st["lon"] if st else None},
        "band": status["band"], "strip": status["strip"], "in_station_count": status["in_station"],
        "drivers": status["drivers"],
        "in_station": in_station, "riding": riding,
        "standby": {"status": get_setting("standby_status", "none"), "text": get_setting("standby_text", "")},
        "calls": calls_out,
        "recent": recent,
        "today": {"calls": today["n"] or 0, "direct": today["d"] or 0},
        "radio": _radio(),
        "clock": _clock(on_duty, ranks),
        "can_edit": role_at_least("officer"),
        "unit_codes": [u.code for u in units],
    }


def _clock(on_duty, ranks):
    """Clock buttons: only when Watch Desk keeps its own roster, and never on kiosk screens."""
    from flask import g
    from . import clock
    u = g.get("user")
    if clock.mode() != "own" or not u:
        return None
    on_ids = {r["id"] for r in on_duty}
    me = None
    if u["member_id"] and role_at_least("member"):
        me = {"member_id": u["member_id"], "on_duty": u["member_id"] in on_ids}
    cands = []
    if role_at_least("officer"):
        rows = get_db().execute("SELECT * FROM members WHERE active = 1 ORDER BY last, first").fetchall()
        cands = [{"id": r["id"], "name": repo.display_name(r, ranks)} for r in rows if r["id"] not in on_ids]
    return {"me": me, "others": role_at_least("officer"), "candidates": cands}


def _radio():
    from . import radio
    h = radio.health()
    return {"state": h["state"], "short": h["short"], "text": h["text"]}


@bp.route("/live")
def page():
    if not _can_view():
        from flask import redirect, url_for
        return redirect(url_for("auth.login", next=request.full_path))
    return render_template("live.html", kiosk=request.args.get("k", ""))


@bp.route("/api/live")
def api_live():
    if not _can_view():
        abort(401)
    return jsonify(build())


def _officer():
    if not role_at_least("officer"):
        abort(403)
    from .auth import check_csrf
    check_csrf()


@bp.route("/api/crew/move", methods=["POST"])
def crew_move():
    """Officer moves a person to a unit's crew, or back to station/standby. Marks it confirmed."""
    _officer()
    db = get_db()
    data = request.get_json(silent=True) or {}
    mid = int(data.get("member_id", 0))
    unit = data.get("unit") or "_station"
    if not db.execute("SELECT 1 FROM on_duty WHERE member_id = ?", (mid,)).fetchone():
        abort(400, "Not clocked in")
    db.execute("INSERT INTO assignments (member_id, unit_code, seat, state, set_by) VALUES (?,?,?, 'confirmed', ?) "
               "ON CONFLICT(member_id) DO UPDATE SET unit_code = excluded.unit_code, seat = excluded.seat, "
               "state = 'confirmed', set_by = excluded.set_by, set_at = datetime('now')",
               (mid, unit, "" if unit == "_station" else "Crew", actor()))
    # Confirming one rider confirms that unit's whole crew as it stands.
    if unit != "_station":
        db.execute("UPDATE assignments SET state = 'confirmed', set_by = ? WHERE unit_code = ?", (actor(), unit))
    m = db.execute("SELECT first, last FROM members WHERE id = ?", (mid,)).fetchone()
    audit(actor(), "crew_move", f"{m['first']} {m['last']} → {'in station' if unit == '_station' else unit}")
    db.commit()
    crews.recompute()
    return jsonify(ok=True)


@bp.route("/api/crew/confirm", methods=["POST"])
def crew_confirm():
    _officer()
    db = get_db()
    unit = (request.get_json(silent=True) or {}).get("unit", "")
    db.execute("UPDATE assignments SET state = 'confirmed', set_by = ? WHERE unit_code = ?", (actor(), unit))
    audit(actor(), "crew_confirmed", unit)
    db.commit()
    return jsonify(ok=True)


@bp.route("/api/standby/confirm", methods=["POST"])
def standby_confirm():
    _officer()
    set_setting("standby_manual", g.user["username"])
    set_setting("standby_status", "confirmed")
    audit(actor(), "standby_confirmed", "manual")
    get_db().commit()
    crews.recompute()
    return jsonify(ok=True)


@bp.route("/api/calls/<int:cid>/dismiss", methods=["POST"])
def dismiss(cid):
    if not (role_at_least("member") or _kiosk_ok()):
        abort(403)
    if role_at_least("member"):
        from .auth import check_csrf
        check_csrf()
    row = get_db().execute("SELECT received_at FROM calls WHERE id = ?", (cid,)).fetchone()
    if not row:
        abort(404)
    d = [x for x in json.loads(get_setting("dismissed_calls", "[]") or "[]") if isinstance(x, str)]
    d = (d + [f"{cid}|{row['received_at']}"])[-50:]
    set_setting("dismissed_calls", json.dumps(d))
    get_db().commit()
    return jsonify(ok=True)
