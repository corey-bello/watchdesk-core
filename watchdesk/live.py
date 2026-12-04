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
    from . import crews as crews_mod
    db = get_db()
    st = db.execute("SELECT * FROM station WHERE id = 1").fetchone()
    tz = st["timezone"] if st else "America/New_York"
    ranks = repo.ranks_by_id()
    quals = repo.quals_by_member()

    on_duty = db.execute("SELECT m.*, d.clocked_in FROM members m JOIN on_duty d ON d.member_id = m.id "
                         "WHERE m.active = 1").fetchall()
    names = repo.short_names(on_duty, ranks)

    status = crews_mod.station(db)
    snap = status.pop("snap")
    units = repo.units()
    raw_units = {r["code"]: r for r in db.execute("SELECT * FROM units WHERE active = 1")}
    for s_ in status["strip"]:
        u = raw_units.get(s_["unit"])
        s_["duty_toggle"] = bool(u and u["has_duty_toggle"])
        s_["duty"] = u["duty_status"] if u else "on_duty"

    named = snap["named"]

    def person(r):
        return {"id": r["id"], "name": names[r["id"]], "roles": _roles(r, quals), "since": r["clocked_in"]}

    in_station = [person(r) for r in on_duty if r["id"] not in named]

    # Units actually out (runs). Crew names only if someone entered them.
    runs = {}
    for ri in snap["runs"]:
        r = ri["run"]
        runs[r["unit"]] = {
            "unit": r["unit"], "status": r["status"], "count": r["crew_count"], "needed": r["needed"],
            "words": crews_mod.crew_words(r["crew_count"], r["needed"]),
            "short": bool(r["needed"] and r["crew_count"] is not None and r["crew_count"] < r["needed"]),
            "count_by": r["count_by"], "call_id": r["call_id"],
            "crew": [person(x) for x in on_duty if named.get(x["id"]) == r["unit"]],
        }
    riding = {u: info["crew"] for u, info in runs.items()}

    # Active calls: a unit is out on it, or it's still waiting for a unit to go.
    dismissed_keys = set(json.loads(get_setting("dismissed_calls", "[]") or "[]"))
    dismissed = {r["id"] for r in db.execute("SELECT id, received_at FROM calls")
                 if f"{r['id']}|{r['received_at']}" in dismissed_keys}
    active = {}
    for info in runs.values():
        if info["call_id"] and info["call_id"] not in dismissed:
            active.setdefault(info["call_id"], {"waiting": False, "options": []})
    for pc in snap["pending_calls"]:
        cid = pc["call"]["id"]
        if cid not in dismissed:
            active.setdefault(cid, {"waiting": True, "options": pc["options"], "held": pc["held"]})
    now = time.time()
    check_secs = int(get_setting("response_check_seconds", "180") or 180)
    calls_out = []
    for cid in sorted(active, reverse=True):
        call = db.execute("SELECT * FROM calls WHERE id = ?", (cid,)).fetchone()
        if call is None:
            continue
        t0 = dispatch_epoch(call, tz)
        unit_rows = [dict(info) for info in runs.values() if info["call_id"] == cid]
        shown = {u["unit"] for u in unit_rows}
        for u in json.loads(call["our_units"] or "[]"):
            if u in shown:
                continue
            clr = db.execute("SELECT outcome FROM unit_clears WHERE call_id = ? AND unit = ? ORDER BY id DESC",
                             (cid, u)).fetchone()
            ended = db.execute("SELECT 1 FROM unit_runs WHERE call_id = ? AND unit = ?", (cid, u)).fetchone()
            unit_rows.append({"unit": u, "status": clr["outcome"] if clr else ("responded" if ended else "alerted"),
                              "crew": [], "count": None, "needed": None, "words": ""})
        # The clock stops when the first unit goes (time to enroute); it keeps running while we wait.
        first = db.execute("SELECT MIN(started_at) AS t FROM unit_runs WHERE call_id = ?", (cid,)).fetchone()["t"]
        out_epoch = None
        if first:
            from datetime import datetime, timezone
            out_epoch = int(datetime.strptime(first[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
            out_epoch = max(out_epoch, int(t0))
        calls_out.append({
            "out_epoch": out_epoch,
            "id": cid, "code": call["code"], "description": call["description"], "box": call["box"],
            "address": call["address"], "city": call["city"], "lat": call["lat"], "lon": call["lon"],
            "dispatched_epoch": t0, "elapsed": max(0, int(now - t0)), "check_at": check_secs,
            "check_text": call["check_text"], "units": unit_rows,
            "waiting": active[cid]["waiting"], "options": active[cid].get("options", []),
        })

    # Recent calls with what happened.
    from .clears import responded_summary
    recent = []
    for c in db.execute("SELECT * FROM calls WHERE our_units != '[]' ORDER BY id DESC LIMIT 8"):
        t0 = dispatch_epoch(c, tz)
        recent.append({"id": c["id"], "when": t0, "box": c["box"], "code": c["code"],
                       "description": c["description"], "address": c["address"],
                       "responded": responded_summary(c["id"]), "units": json.loads(c["our_units"])})

    today = db.execute("SELECT COUNT(*) n, SUM(check_json LIKE '%\"direct\": \"%' OR check_json LIKE '%\"direct\": true%') d FROM calls "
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
        "me": _me(named),
        "runs": list(runs.values()),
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


def _me(named):
    """What the person looking can report: anyone clocked in, officers any time. Kiosk screens: nothing."""
    u = g.get("user")
    if not u or _kiosk_only():
        return {"can_report": False}
    on = bool(u["member_id"]) and get_db().execute("SELECT 1 FROM on_duty WHERE member_id = ?",
                                                    (u["member_id"],)).fetchone() is not None
    return {"can_report": role_at_least("officer") or (on and role_at_least("viewer")),
            "officer": role_at_least("officer"), "member_id": u["member_id"], "on_duty": on,
            "riding": named.get(u["member_id"]) if u["member_id"] else None}


def _kiosk_only():
    return bool(request.args.get("k")) and g.get("user") is None


def _radio():
    from . import radio
    h = radio.health()
    return {"state": h["state"], "short": h["short"], "text": h["text"]}


@bp.route("/live")
def page():
    if not _can_view():
        from flask import redirect, url_for
        return redirect(url_for("auth.login", next=request.full_path))
    from . import __version__
    return render_template("live.html", kiosk=request.args.get("k", ""), build=__version__)


@bp.route("/api/live")
def api_live():
    if not _can_view():
        abort(401)
    from . import __version__
    return jsonify(dict(build(), version=__version__))


def _officer():
    if not role_at_least("officer"):
        abort(403)
    from .auth import check_csrf
    check_csrf()


def _reporter():
    """Anyone clocked in, or an officer at any time. Returns (who, source)."""
    from .auth import check_csrf
    u = g.get("user")
    if u is None:
        abort(401)
    check_csrf()
    if role_at_least("officer"):
        return u["username"], "officer"
    if u["member_id"] and get_db().execute("SELECT 1 FROM on_duty WHERE member_id = ?", (u["member_id"],)).fetchone():
        return u["username"], "self"
    abort(403, "Clock in first (or ask an officer).")


@bp.route("/api/run/enroute", methods=["POST"])
def run_enroute():
    """'SU448 enroute' / 'on scene' when the radio missed it."""
    who, _src = _reporter()
    db = get_db()
    data = request.get_json(silent=True) or {}
    unit = str(data.get("unit") or "").upper()
    if not db.execute("SELECT 1 FROM units WHERE code = ?", (unit,)).fetchone():
        abort(400, "Unknown unit")
    call = db.execute("SELECT * FROM calls WHERE id = ?", (int(data.get("call_id") or 0),)).fetchone()
    status = "on_scene" if data.get("status") == "on_scene" else "enroute"
    audit(who, "unit_" + status, unit + (f" (call {call['id']})" if call else ""))
    crews.start(unit, call, "tap", status=status)
    return jsonify(ok=True)


@bp.route("/api/run/count", methods=["POST"])
def run_count():
    who, src = _reporter()
    data = request.get_json(silent=True) or {}
    try:
        n = int(data.get("count"))
    except (TypeError, ValueError):
        abort(400)
    ok, text = crews.set_count(str(data.get("unit") or "").upper(), n, src, who)
    return jsonify(ok=ok, detail=text)


@bp.route("/api/run/rider", methods=["POST"])
def run_rider():
    """Put someone on a unit or take them off: anyone clocked in, or any officer (decision 2026-12-03)."""
    who, src = _reporter()
    data = request.get_json(silent=True) or {}
    unit = str(data.get("unit") or "").upper()
    mid = int(data.get("member_id") or g.user["member_id"] or 0)
    if not mid:
        abort(400, "Your login isn't linked to a member.")
    if data.get("remove"):
        ok, text = crews.remove_rider(unit, mid, who)
    else:
        ok, text = crews.add_rider(unit, mid, src, who)
    return jsonify(ok=ok, detail=text)


@bp.route("/api/run/crew", methods=["POST"])
def run_crew():
    """'Who's on SU448?' checklist: the exact crew (names + count)."""
    who, src = _reporter()
    data = request.get_json(silent=True) or {}
    ok, text = crews.set_crew(str(data.get("unit") or "").upper(), data.get("member_ids") or [], src, who)
    return jsonify(ok=ok, detail=text)


@bp.route("/api/run/back", methods=["POST"])
def run_back():
    """The unit is back in station (when no clear email or radio clear comes)."""
    who, _src = _reporter()
    unit = str((request.get_json(silent=True) or {}).get("unit") or "").upper()
    audit(who, "unit_back", unit)
    return jsonify(ok=crews.end(unit, "tap: back in station"))


@bp.route("/api/standby/roster", methods=["POST"])
def standby_roster():
    """'These people are still in station.' With one unit out, everyone else is its crew."""
    who, src = _reporter()
    present = (request.get_json(silent=True) or {}).get("present") or []
    return jsonify(ok=True, detail=crews.standby_roster(present, who, src))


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
