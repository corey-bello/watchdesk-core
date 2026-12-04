"""Crews committed to calls, and the standby crew.

Every clocked-in person is either riding (committed to a unit that's out) or in
station. Staffing only counts people in station and units in station.

Which units are out:
  - the radio module's status board says alerted / enroute / on scene, or
  - a call alerted the unit in the last N minutes and no clear has come in
    (assumed; covers the radio module being down).
A unit's crew is released when its clear-times email arrives (or the radio
board shows it clear), or after the safety timeout if it never went enroute.

Who rides: picked automatically ("assumed") from who's in station, using the
call category's crew for that unit. Units that called enroute pick first, in the
order they went enroute; then alerted units in dispatch order. Officers can
correct it later (confirmed crews are kept as-is).

Standby: while any unit is out, everyone left in station. Confirmed when they can
fill a primary unit that's still in station; pending otherwise.
"""
import json
from dataclasses import replace

from . import categories, notify
from .db import get_db, get_setting, set_setting
from .staffing import Person, assign, seat_ok


def _people_on_duty(db):
    rows = db.execute("SELECT m.* FROM members m JOIN on_duty d ON d.member_id = m.id WHERE m.active = 1").fetchall()
    quals = {}
    for r in db.execute("SELECT member_id, unit_code FROM driver_quals"):
        quals.setdefault(r["member_id"], set()).add(r["unit_code"])
    return [Person(r["id"], f"{r['first']} {r['last']}", bool(r["is_ff"]), bool(r["is_emt"]),
                   frozenset(quals.get(r["id"], ()))) for r in rows]


def units_out(db, this_call_a911=None):
    """[(unit_code, status, call_row_or_None, order_key)] for units committed to a call.

    With the radio module's board on, the board decides (it already tracks alerted,
    enroute, on scene and clear). Without it, units alerted by a call in the last
    N minutes with no clear yet count as out.
    this_call_a911: when checking a new call, its own alerted units aren't "out".
    """
    timeout = int(get_setting("assumed_timeout_min", "30") or 30)
    out = {}
    if get_setting("radio_enabled", "0") == "1":
        # Test calls never reach the radio board, so they count from the call itself.
        for c in db.execute("SELECT * FROM calls WHERE a911_id LIKE 'test-%' AND received_at > datetime('now', ?)",
                            (f"-{timeout} minutes",)):
            cleared = {r["unit"] for r in db.execute("SELECT unit FROM unit_clears WHERE call_id = ?", (c["id"],))}
            for u in json.loads(c["our_units"] or "[]"):
                if u not in cleared and not (this_call_a911 and c["a911_id"] == this_call_a911):
                    out[u] = {"status": "alerted", "call": c}
        for r in db.execute("SELECT * FROM unit_status WHERE status IN ('alerted','enroute','on_scene')"):
            if this_call_a911 and r["status"] == "alerted" and r["a911_id"] == this_call_a911:
                continue
            call = db.execute("SELECT * FROM calls WHERE a911_id = ?", (r["a911_id"],)).fetchone() if r["a911_id"] else None
            out[r["unit"]] = {"status": r["status"], "call": call}
    else:
        for c in db.execute("SELECT * FROM calls WHERE received_at > datetime('now', ?) ORDER BY id",
                            (f"-{timeout} minutes",)):
            if this_call_a911 and c["a911_id"] == this_call_a911:
                continue
            cleared = {r["unit"] for r in db.execute("SELECT unit FROM unit_clears WHERE call_id = ?", (c["id"],))}
            for u in json.loads(c["our_units"] or "[]"):
                if u not in cleared:
                    out[u] = {"status": "alerted", "call": c}
    result = []
    for u, info in out.items():
        if info["call"] is None:
            info["call"] = db.execute("SELECT * FROM calls WHERE received_at > datetime('now', '-12 hours') "
                                      "AND our_units LIKE ? ORDER BY id DESC LIMIT 1", (f'%"{u}"%',)).fetchone()
        went = db.execute("SELECT ts FROM unit_events WHERE unit = ? AND status = 'enroute' ORDER BY id DESC LIMIT 1",
                          (u,)).fetchone()
        moving = info["status"] in ("enroute", "on_scene")
        key = (0, went["ts"] if went else "~") if moving else (1, info["call"]["received_at"] if info["call"] else "~")
        result.append((u, info["status"], info["call"], key))
    result.sort(key=lambda x: x[3])
    return result


def _greedy(unit, pool):
    """Best guess when a full crew can't be filled: a qualified driver plus whoever fits, up to crew size."""
    picked = []
    left = list(pool)
    for seat in [s for s in unit.seats if s.required]:
        p = next((p for p in left if seat_ok(p, seat, unit.code)), None)
        if p is None and seat.kind == "crew":
            p = left[0] if left else None
        if p is not None:
            picked.append((seat.name, p))
            left.remove(p)
    return picked


def recompute(announce=True):
    """Re-pick every assumed crew. Confirmed (officer-set) assignments are kept."""
    db = get_db()
    from . import repo
    units = {u.code: u for u in repo.units(include_inactive=True, raw=True)}
    people = {p.id: p for p in _people_on_duty(db)}
    out = units_out(db)
    out_codes = {u for u, *_ in out}
    db.execute("DELETE FROM assignments WHERE state = 'assumed'")
    db.execute("DELETE FROM assignments WHERE member_id NOT IN (SELECT member_id FROM on_duty)")
    # Officer-set crews end when their unit is back; "keep in station" ends when nothing is out.
    for r in db.execute("SELECT member_id, unit_code FROM assignments").fetchall():
        if (r["unit_code"] == "_station" and not out_codes) or (r["unit_code"] != "_station" and r["unit_code"] not in out_codes):
            db.execute("DELETE FROM assignments WHERE member_id = ?", (r["member_id"],))
    confirmed = {r["member_id"]: r for r in db.execute("SELECT * FROM assignments WHERE state = 'confirmed'")}
    pool = [p for pid, p in people.items() if pid not in confirmed]
    # Someone who already came back from this call on another unit isn't assumed onto a unit
    # still showing out on the same call (E441 clears, S442 hasn't sent its clear yet).
    back = {}
    for r in db.execute("SELECT call_id, unit, member_id FROM call_riders").fetchall():
        if r["unit"] not in out_codes:
            back.setdefault(r["call_id"], set()).add(r["member_id"])
    for code, status, call, _ in out:
        if code not in units:
            continue
        have = [r for r in confirmed.values() if r["unit_code"] == code]
        if have:
            continue  # an officer set this crew
        unit = units[code]
        if call is not None:
            cat, _ = categories.match(call["code"])
            plan = {u.code: (u, size) for u, size, _why in categories.plan(cat, [code], [unit])}
            if code in plan and plan[code][1]:
                unit = plan[code][0]
        avail = [p for p in pool if not (call is not None and p.id in back.get(call["id"], ()))]
        crew = assign([unit], avail)
        picked = crew[code] if crew else _greedy(unit, avail)
        for seat, p in picked:
            db.execute("INSERT OR REPLACE INTO assignments (member_id, unit_code, call_id, seat, state) "
                       "VALUES (?,?,?,?, 'assumed')", (p.id, code, call["id"] if call else None, seat))
            pool.remove(p)
    _snapshot_riders(db, out)
    standby = pool + [people[pid] for pid, r in confirmed.items() if r["unit_code"] == "_station" and pid in people]
    _standby(db, out, units, standby, announce)
    db.commit()
    return out


def _snapshot_riders(db, out):
    """Keep who rode each unit on each call, for History. Frozen once the unit is back.
    An officer's edit in History (source='history') is never overwritten."""
    for code, _status, call, _ in out:
        if call is None:
            continue
        if db.execute("SELECT 1 FROM call_riders WHERE call_id = ? AND unit = ? AND source = 'history'",
                      (call["id"], code)).fetchone():
            continue
        db.execute("DELETE FROM call_riders WHERE call_id = ? AND unit = ? AND source = 'auto'", (call["id"], code))
        for r in db.execute("SELECT * FROM assignments WHERE unit_code = ?", (code,)).fetchall():
            db.execute("INSERT OR REPLACE INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
                       "VALUES (?,?,?,?,?, 'auto', ?)", (call["id"], code, r["member_id"], r["seat"], r["state"], r["set_by"]))


def _standby(db, out, units, pool, announce):
    """Standby crew status: pending / confirmed / none, posted to the incident group on change."""
    from .staffing import Unit, unit_state
    out_codes = {u for u, *_ in out}
    if not out_codes:
        status, text = "none", ""
    else:
        home = [u for c, u in units.items() if u.primary and c not in out_codes and u.in_service]
        can = [u.code for u in home if unit_state(u, pool) == "staffed"]
        if get_setting("standby_manual", "") and get_setting("standby_status", "") == "confirmed":
            status, text = "confirmed", f"🟢 Standby crew confirmed (manual: {get_setting('standby_manual')})"
        elif can:
            status, text = "confirmed", "🟢 Standby crew confirmed · Staffed: " + " or ".join(can)
        else:
            status, text = "pending", "🟡 Standby crew pending"
    last = get_setting("standby_status", "none")
    last_text = get_setting("standby_text", "")
    if status == "none":
        set_setting("standby_manual", "")
    set_setting("standby_status", status)
    set_setting("standby_text", text)
    if not announce or (status == last and text == last_text):
        return
    if status == "none" and last != "none":
        name = (db.execute("SELECT name FROM station WHERE id = 1").fetchone() or {"name": "Station"})["name"].split()[0]
        notify.send("standby", f"🟢 All {name} units available")
    elif status != "none":
        names = ", ".join(p.name for p in pool) or "nobody"
        notify.send("standby", f"{text} · {len(pool)} in station: {names}")


def riding():
    """{member_id: unit_code} for everyone committed to a unit."""
    return {r["member_id"]: r["unit_code"] for r in get_db().execute(
        "SELECT member_id, unit_code FROM assignments WHERE unit_code != '_station'")}
