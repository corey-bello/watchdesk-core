"""Units out on calls, crew counts, and the standby crew. Nothing here guesses who rides.

Decision log 2026-12-03 (evening): the system says what's *possible*; which unit went and
who's on it come from the radio or a person.

  1. Dispatch:  "Hereford's Direct" if the people in station can staff at least one unit
     that can take this call type, on top of everything already committed. Otherwise
     "Hereford's received · waiting on …".
  2. Until a unit goes enroute, the call holds "one of its possible units, with the crew
     the call type needs" (a *pending* call) without picking which.
  3. A *run* starts when a unit goes enroute (radio or a tap). Its crew count is reported by
     anyone clocked in or an officer; "full" / "short" is measured against what this call
     type needs from that unit. No count reported = the math assumes the unit took what the
     call needs, and a reminder goes out.
  4. Standby: can the people left in station staff a primary unit? Re-posted on every change.

The math never names anyone. Named riders (entered by people) are taken out of the pool;
the rest of each commitment is a set of seats filled anonymously by bipartite matching
(staffing.assign), trying every combination of the pending calls' options.

Where facts come from, most trusted first (a later entry from the same or a more trusted
source replaces the earlier one): officer > self (the person on the unit / anyone clocked in)
> groupme > radio / standby confirm > system.
"""
import json
from dataclasses import replace
from itertools import product

from . import categories, notify
from .db import audit, get_db, get_setting, set_setting
from .staffing import Person, Seat, Unit, assign, unit_state, STATE_LABELS, seat_dots

RANK = {"officer": 5, "self": 4, "groupme": 3, "radio": 2, "standby": 2, "system": 1}
PENDING_MIN_DEFAULT = 30      # a call with nothing enroute stops holding a crew after this
SETTLE_SECS = 120             # standby waits this long for a crew count after a unit goes


# ------------------------------------------------------------------ people and units

def _people_on_duty(db):
    from . import repo
    ranks = repo.ranks_by_id()
    rows = db.execute("SELECT m.* FROM members m JOIN on_duty d ON d.member_id = m.id WHERE m.active = 1").fetchall()
    quals = {}
    for r in db.execute("SELECT member_id, unit_code FROM driver_quals"):
        quals.setdefault(r["member_id"], set()).add(r["unit_code"])
    return [Person(r["id"], repo.display_name(r, ranks), bool(r["is_ff"]), bool(r["is_emt"]),
                   frozenset(quals.get(r["id"], ()))) for r in rows]


def _duty_units(db):
    """All active units by code, with their standard seats; in_service = on duty (ignores runs)."""
    from . import repo
    return {u.code: u for u in repo.units(raw=True)}


TEST_RUN_MIN = 15      # a test call's run ends by itself: nothing will ever clear it
STALE_RUN_HOURS = 6    # safety net: a real run with no clear ends after this


def end_test_runs(db, units=None, reason="test call over"):
    """End runs on test calls (all, or just these units). A real page always beats a test call."""
    q = ("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = ? WHERE ended_at IS NULL "
         "AND call_id IN (SELECT id FROM calls WHERE a911_id LIKE 'test-%')")
    args = [reason]
    if units:
        q += f" AND unit IN ({','.join('?' * len(units))})"
        args += list(units)
    return db.execute(q, args).rowcount


def expire_runs(db):
    """Runs never stay open forever: test runs end after TEST_RUN_MIN, any run after STALE_RUN_HOURS."""
    n = db.execute("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = 'test call over' "
                   "WHERE ended_at IS NULL AND started_at < datetime('now', ?) "
                   "AND call_id IN (SELECT id FROM calls WHERE a911_id LIKE 'test-%')", (f"-{TEST_RUN_MIN} minutes",)).rowcount
    n += db.execute("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = 'ended automatically, no clear' "
                    "WHERE ended_at IS NULL AND started_at < datetime('now', ?)", (f"-{STALE_RUN_HOURS} hours",)).rowcount
    if n:
        db.commit()
    return n


def active_runs(db):
    expire_runs(db)
    return db.execute("SELECT * FROM unit_runs WHERE ended_at IS NULL ORDER BY started_at, id").fetchall()


def run_for(db, unit):
    return db.execute("SELECT * FROM unit_runs WHERE unit = ? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                      (unit,)).fetchone()


def riders(db, call_id, unit):
    return db.execute("SELECT * FROM call_riders WHERE call_id = ? AND unit = ? ORDER BY rowid", (call_id, unit)).fetchall()


def named_riders(db):
    """{member_id: unit} for people entered on a unit that's out right now."""
    out = {}
    for r in active_runs(db):
        if r["call_id"] is None:
            continue
        for x in riders(db, r["call_id"], r["unit"]):
            out[x["member_id"]] = r["unit"]
    return out


def _call_plan(db, call, home):
    """Options for a call: [(Unit with the call's crew seats, size)] among units in `home`."""
    cat, _ = categories.match(call["code"])
    alerted = json.loads(call["our_units"] or "[]")
    opts = []
    for u, size, _why in categories.plan(cat, alerted, list(home.values())):
        if u.in_service:
            opts.append((u, size or len([s for s in u.seats if s.required])))
    return opts


def needed_for(db, unit_code, call):
    """Crew this call type needs from this unit (its standard crew if the call's plan doesn't list it)."""
    units = _duty_units(db)
    u = units.get(unit_code)
    std = len([s for s in u.seats if s.required]) if u else 1
    if call is None or u is None:
        return std
    cat, _ = categories.match(call["code"])
    alerted = json.loads(call["our_units"] or "[]")
    for pu, size, _why in categories.plan(cat, list(dict.fromkeys(alerted + [unit_code])), [replace(u, in_service=True)]):
        if pu.code == unit_code:
            return size or std
    return std


# ------------------------------------------------------------------ the math

def _seats_for(unit, remaining, has_named_driver):
    if remaining <= 0:
        return ()
    if has_named_driver:
        return tuple(Seat("Crew", "crew", True, "any") for _ in range(remaining))
    return categories.crew_seats(remaining)


def _feasible(pool, fixed, pending, extra=()):
    """Can `pool` staff every fixed unit, one option of each pending call, and every extra unit,
    all at once with different people? Returns the matching or None."""
    combos = product(*pending) if pending else [()]
    for combo in combos:
        units = list(fixed) + list(combo) + list(extra)
        codes = [u.code for u in units]
        if len(set(codes)) != len(codes):
            continue
        res = assign(units, pool)
        if res is not None:
            return res
    return None


def snapshot(db, exclude_call_id=None):
    """Everything the station screen, dispatch check and standby need. Nobody is named."""
    people = _people_on_duty(db)
    named = named_riders(db)
    pool = [p for p in people if p.id not in named]
    duty = _duty_units(db)
    runs = active_runs(db)
    out_codes = {r["unit"] for r in runs}
    home = {c: u for c, u in duty.items() if c not in out_codes}

    fixed = []
    run_info = []
    for r in runs:
        u = duty.get(r["unit"])
        names = riders(db, r["call_id"], r["unit"]) if r["call_id"] else []
        total = r["crew_count"] if r["crew_count"] is not None else (r["needed"] or 0)
        remaining = max(0, total - len(names))
        has_driver = any(r["unit"] in next((p.quals for p in people if p.id == n["member_id"]), ()) for n in names)
        if u is not None and remaining:
            fixed.append(Unit(r["unit"], _seats_for(u, remaining, has_driver)))
        run_info.append({"run": r, "names": names})

    # Calls still waiting for a unit to go: hold one of their options, oldest call first.
    timeout = int(get_setting("assumed_timeout_min", str(PENDING_MIN_DEFAULT)) or PENDING_MIN_DEFAULT)
    pending, pending_calls = [], []
    for c in db.execute("SELECT * FROM calls WHERE our_units != '[]' AND received_at > datetime('now', ?) ORDER BY id",
                        (f"-{timeout} minutes",)):
        if c["id"] == exclude_call_id:
            continue
        if db.execute("SELECT 1 FROM unit_runs WHERE call_id = ?", (c["id"],)).fetchone():
            continue   # a unit went (or is out) on it
        if db.execute("SELECT 1 FROM unit_clears WHERE call_id = ?", (c["id"],)).fetchone():
            continue   # cleared / cancelled before anyone went
        opts = [replace(u, seats=categories.crew_seats(size)) for u, size in _call_plan(db, c, home)]
        info = {"call": c, "options": [u.code for u in opts], "held": False}
        if opts and _feasible(pool, fixed, pending + [opts]) is not None:
            pending.append(opts)
            info["held"] = True
        pending_calls.append(info)

    base = _feasible(pool, fixed, pending)
    used = {p.id for crew in (base or {}).values() for _s, p in crew}
    leftover = [p for p in pool if p.id not in used]
    return {"people": people, "pool": pool, "leftover": leftover, "named": named, "duty": duty, "home": home,
            "runs": run_info, "fixed": fixed, "pending": pending, "pending_calls": pending_calls}


def band(snap):
    """Station band from what's left after every commitment."""
    home = snap["home"]
    primaries = [u for u in home.values() if u.primary and u.in_service]
    can = [u.code for u in primaries if _feasible(snap["pool"], snap["fixed"], snap["pending"], [u]) is not None]
    others = [u.code for u in home.values() if not u.primary and u.in_service
              and _feasible(snap["pool"], snap["fixed"], snap["pending"], [u]) is not None]
    if not snap["leftover"] and not can:
        color, text = "red", "Nobody in station" if not snap["pool"] else "Nobody left in station"
    elif len(primaries) >= 2 and len(can) == len(primaries) and \
            _feasible(snap["pool"], snap["fixed"], snap["pending"], primaries) is not None:
        color, text = "blue", "Staffed: " + " and ".join(can)
    elif can:
        color, text = "green", "Staffed: " + " or ".join(can)
    else:
        color, text = "yellow", "Understaffed"
        if others:
            text += " · " + ", ".join(others) + " staffed"
    outs = []
    for ri in snap["runs"]:
        r = ri["run"]
        n = r["crew_count"]
        outs.append(f"{n if n is not None else '?'} out on {r['unit']}")
    if outs:
        text += " · " + ", ".join(outs)
    return {"color": color, "text": text}, can


def strip(snap):
    rows = []
    out = {ri["run"]["unit"]: ri["run"]["status"] for ri in snap["runs"]}
    for code, u in snap["duty"].items():
        if code in out:
            state = out[code]
        elif not u.in_service:
            state = "off_duty"
        else:
            state = unit_state(u, snap["leftover"])
        rows.append({"unit": code, "state": state, "label": STATE_LABELS.get(state, state), "primary": u.primary,
                     # seat dots: who's left in station (not out on a unit), this unit going alone
                     "seats": seat_dots(u, snap["leftover"]) if state not in out.values() and u.in_service and code not in out else []})
    return rows


# ------------------------------------------------------------------ dispatch check

STATE_WAIT = {
    "needs_driver": "a driver for {u}",
    "needs_crew": "crew for {u}",
    "needs_driver_and_crew": "a driver and crew for {u}",
    "off_duty": "{u} (off duty)",
    "out": "{u} (on another call)",
}


def dispatch_check(db, call_row_like, alerted, short_name, exclude_call_id=None, ignore_duty=False):
    """Message 1. Returns (check dict, text). Direct = some option can be staffed on top of
    everything already committed. Never names a unit. ignore_duty: ghost tones (off duty in CAD,
    the question is whether it could be put in service)."""
    snap = snapshot(db, exclude_call_id=exclude_call_id)
    cat, _ = categories.match(call_row_like["code"])
    duty = snap["duty"]
    options, results = [], []
    for u, size, why in categories.plan(cat, alerted, [replace(x, in_service=(x.in_service or ignore_duty) and c in snap["home"])
                                                        for c, x in duty.items()]):
        if u.code not in snap["home"]:
            results.append({"unit": u.code, "state": "out", "why": why})
            continue
        if not u.in_service:
            results.append({"unit": u.code, "state": "off_duty", "why": why})
            continue
        sized = replace(u, seats=categories.crew_seats(size)) if size else u
        ok = _feasible(snap["pool"], snap["fixed"], snap["pending"], [sized]) is not None
        state = "staffed" if ok else unit_state(sized, snap["leftover"])
        results.append({"unit": u.code, "state": state, "why": why, "crew_size": size})
        if ok:
            options.append(u.code)
    check = {"direct": bool(options), "options": options, "results": results,
             "category": cat["name"] if cat is not None else None}
    if options:
        return check, f"🟢 {short_name}'s Direct"
    waits = [STATE_WAIT.get(r["state"], "{u}").format(u=r["unit"]) for r in results if r["why"] == "alerted"]
    text = f"🟡 {short_name}'s received"
    if waits:
        text += " · waiting on " + ", ".join(waits)
    return check, text


# ------------------------------------------------------------------ runs (message 2)

def _call(db, call_id):
    return db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone() if call_id else None


def match_call(db, unit):
    """Which call did this unit just go on? The newest call still waiting for a unit that this
    unit can take (paged, or a stand-in its category allows); else the newest call in the last
    hour that paged it."""
    duty = _duty_units(db)
    for c in db.execute("SELECT * FROM calls WHERE our_units != '[]' AND received_at > datetime('now', '-60 minutes') "
                        "ORDER BY id DESC").fetchall():
        if db.execute("SELECT 1 FROM unit_runs WHERE call_id = ?", (c["id"],)).fetchone():
            continue
        if unit in [u.code for u, _n in _call_plan(db, c, {k: replace(v, in_service=True) for k, v in duty.items()})]:
            return c
    ghost = db.execute("SELECT * FROM calls WHERE received_at > datetime('now', '-60 minutes') AND ghost_units LIKE ? "
                       "AND id NOT IN (SELECT call_id FROM unit_runs WHERE call_id IS NOT NULL) ORDER BY id DESC LIMIT 1",
                       (f'%"{unit}"%',)).fetchone()
    if ghost is not None:
        return ghost   # ghost toned (off duty in CAD) and the crew took it anyway
    return db.execute("SELECT * FROM calls WHERE received_at > datetime('now', '-60 minutes') AND our_units LIKE ? "
                      "ORDER BY id DESC LIMIT 1", (f'%"{unit}"%',)).fetchone()


def crew_words(count, needed):
    if count is None:
        return "full crew"
    if needed and count < needed:
        return f"short with {count}"
    return f"full with {count}"


def start(unit, call, source, status="enroute", announce=True):
    """A unit went enroute / on scene (radio or a tap). Handles a unit picked up for another call."""
    db = get_db()
    cur = run_for(db, unit)
    if call is None and cur is None:
        call = match_call(db, unit)
    if call is not None and unit not in json.loads(call["our_units"] or "[]"):
        # A stand-in went (SU448 on E441's page): it's on this call now.
        db.execute("UPDATE calls SET our_units = ? WHERE id = ?",
                   (json.dumps(json.loads(call["our_units"] or "[]") + [unit]), call["id"]))
        call = _call(db, call["id"])
    where = (" · " + " ".join(x for x in (call["code"], call["address"]) if x)) if call else ""
    if cur and call is not None and cur["call_id"] not in (None, call["id"]):
        # Picked up for another call while out: check its crew against the new call.
        need = needed_for(db, unit, call)
        db.execute("UPDATE unit_runs SET call_id = ?, needed = ?, status = ? WHERE id = ?",
                   (call["id"], need, status, cur["id"]))
        for x in riders(db, cur["call_id"], unit):
            db.execute("INSERT OR REPLACE INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
                       "VALUES (?,?,?,?,?,?,?)", (call["id"], unit, x["member_id"], x["seat"], x["state"], x["source"], x["set_by"]))
        n = cur["crew_count"]
        msg = f"🟠 {unit} now on {call['code']} · " + crew_words(n, need)
        if n is not None and n < need:
            msg += f" · needs {need - n} more"
        if announce:
            notify.send("crew", msg + where.replace(" · " + call["code"], "", 1))
        db.commit()
        recompute()
        return msg
    if cur:
        if status != cur["status"]:
            db.execute("UPDATE unit_runs SET status = ? WHERE id = ?", (status, cur["id"]))
            if announce and status == "on_scene":
                notify.send("enroute", f"🔵 {unit} on scene{where}")
            db.commit()
            recompute()
        return None
    need = needed_for(db, unit, call)
    db.execute("INSERT INTO unit_runs (call_id, unit, status, source, needed) VALUES (?,?,?,?,?)",
               (call["id"] if call else None, unit, status, source, need))
    db.execute("INSERT INTO unit_events (unit, status, call_id, source) VALUES (?,?,?,?)",
               (unit, status, call["id"] if call else None, source))
    if announce:
        word = "enroute" if status == "enroute" else "on scene"
        notify.send("enroute", f"{'🟣' if status == 'enroute' else '🔵'} {unit} {word}{where}")
    db.commit()
    recompute()
    return unit + " " + status


def set_count(unit, count, source, by, announce=True):
    """Message 2's crew count. Equal or more trusted source replaces; posts 'full / short / now with'."""
    db = get_db()
    r = run_for(db, unit)
    if r is None:
        return False, f"{unit} isn't out on a call"
    count = max(0, int(count))
    rank = RANK.get(source, 1)
    if r["crew_count"] is not None and rank < r["count_rank"]:
        return False, f"{unit} count was set by {r['count_by']}; only they or an officer can change it"
    if r["crew_count"] == count:
        return True, f"{unit} already {crew_words(count, r['needed'])}"
    need = r["needed"] or 0
    was_short = r["crew_count"] is not None and need and r["crew_count"] < need
    first = r["crew_count"] is None
    db.execute("UPDATE unit_runs SET crew_count = ?, count_by = ?, count_source = ?, count_rank = ?, "
               "count_at = datetime('now') WHERE id = ?", (count, by, source, rank, r["id"]))
    audit(by, "crew_count", f"{unit}: {count} ({source})")
    words = crew_words(count, r["needed"])
    short = bool(need) and count < need
    if first:
        text = f"🟣 {unit} {r['status'].replace('_', ' ')} · {words}"
    else:
        text = f"🟣 {unit} now {words}"
    if short:
        text += f" (needs {need})"
    # Enroute already means "full crew"; only a short crew (or short -> full) is worth a message.
    if announce and (short or was_short):
        notify.send("crew", text)
    db.commit()
    recompute()
    return True, text


def add_rider(unit, member_id, source, by, announce=True):
    db = get_db()
    r = run_for(db, unit)
    if r is None or r["call_id"] is None:
        return False, f"{unit} isn't out on a call"
    if not db.execute("SELECT 1 FROM on_duty WHERE member_id = ?", (member_id,)).fetchone() and source != "officer":
        return False, "Only people clocked in can be put on a unit"
    other = named_riders(db).get(member_id)
    if other and other != unit:
        oth = run_for(db, other)
        db.execute("DELETE FROM call_riders WHERE call_id = ? AND member_id = ?", (oth["call_id"], member_id))
    db.execute("INSERT OR REPLACE INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
               "VALUES (?,?,?, 'Crew', 'confirmed', ?, ?)", (r["call_id"], unit, member_id, source, by))
    m = db.execute("SELECT first, last FROM members WHERE id = ?", (member_id,)).fetchone()
    audit(by, "rider_added", f"{unit}: {m['first']} {m['last']} ({source})")
    db.commit()
    # Names are just names. With no count reported the unit is assumed full, so naming one person
    # doesn't make it "short with 1". Names only raise a count someone already reported.
    n = len(riders(db, r["call_id"], unit))
    if r["crew_count"] is not None and n > r["crew_count"]:
        set_count(unit, n, source, by, announce=announce)
    else:
        recompute()
    return True, f"{m['first']} {m['last']} on {unit}"


def set_crew(unit, member_ids, source, by):
    """'Who's on SU448?' checklist: these people, exactly. Sets the names and the count in one step."""
    db = get_db()
    r = run_for(db, unit)
    if r is None or r["call_id"] is None:
        return False, f"{unit} isn't out on a call"
    want = [int(m) for m in dict.fromkeys(member_ids)]
    on = {x["member_id"] for x in db.execute("SELECT member_id FROM on_duty")}
    if source != "officer" and any(m not in on for m in want):
        return False, "Only people clocked in can be put on a unit"
    named = named_riders(db)
    for m in want:   # someone moved off another unit
        other = named.get(m)
        if other and other != unit:
            oth = run_for(db, other)
            db.execute("DELETE FROM call_riders WHERE call_id = ? AND member_id = ?", (oth["call_id"], m))
    db.execute(f"DELETE FROM call_riders WHERE call_id = ? AND unit = ? AND member_id NOT IN ({','.join('?' * len(want)) or 'NULL'})",
               [r["call_id"], unit] + want)
    for m in want:
        db.execute("INSERT OR IGNORE INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
                   "VALUES (?,?,?, 'Crew', 'confirmed', ?, ?)", (r["call_id"], unit, m, source, by))
    audit(by, "crew_set", f"{unit}: {len(want)} named ({source})")
    db.commit()
    if want:
        ok, text = set_count(unit, len(want), source, by)
        if not ok:   # a more trusted count stands; names are still saved
            recompute()
            return True, f"Names saved. {text}"
        return True, text
    recompute()
    return True, f"{unit}: names cleared"


def remove_rider(unit, member_id, by):
    db = get_db()
    r = run_for(db, unit)
    if r is None or r["call_id"] is None:
        return False, f"{unit} isn't out on a call"
    db.execute("DELETE FROM call_riders WHERE call_id = ? AND unit = ? AND member_id = ?", (r["call_id"], unit, member_id))
    audit(by, "rider_removed", f"{unit}: member {member_id}")
    db.commit()
    recompute()
    return True, "removed"


def standby_roster(present_ids, by, source):
    """'These people are still in station.' With one unit out, everyone else clocked in (and not
    already named on a unit) is that unit's crew: names and count. With several out, nothing is split."""
    db = get_db()
    present = {int(i) for i in present_ids}
    on = {r["member_id"] for r in db.execute("SELECT member_id FROM on_duty")}
    named = named_riders(db)
    gone = [m for m in on if m not in present and m not in named]
    runs = active_runs(db)
    set_setting("standby_roster", json.dumps({"present": sorted(present), "by": by}))
    audit(by, "standby_roster", f"{len(present)} in station")
    db.commit()
    if len(runs) == 1 and runs[0]["call_id"] is not None:
        unit = runs[0]["unit"]
        for m in gone:
            db.execute("INSERT OR IGNORE INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
                       "VALUES (?,?,?, 'Crew', 'confirmed', 'standby', ?)", (runs[0]["call_id"], unit, m, by))
        db.commit()
        total = len(riders(db, runs[0]["call_id"], unit))
        if total == 0:
            # Nobody left and nobody named: no crew info, so don't record a count of 0.
            recompute()
            return f"{len(present)} in station"
        set_count(unit, total, "standby" if source != "officer" else "officer", by)
        return f"{unit}: {total} on board ({len(gone)} from the standby list)"
    recompute()
    return f"{len(present)} in station" + (f" · {len(gone)} out on {len(runs)} units (tap each unit's count)" if runs else "")


def set_status(unit, status):
    db = get_db()
    r = run_for(db, unit)
    if r and r["status"] != status:
        db.execute("UPDATE unit_runs SET status = ? WHERE id = ?", (status, r["id"]))
        db.commit()


def end(unit, reason, announce=False):
    """The unit is back (clear email, radio clear, or a tap)."""
    db = get_db()
    r = run_for(db, unit)
    if r is None:
        return False
    db.execute("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = ? WHERE id = ?", (reason, r["id"]))
    db.commit()
    recompute()
    return True


def reminders():
    """Housekeeping each pass: end runs nobody closed."""
    db = get_db()
    n = 0
    # (No crew-count reminder: enroute means a full crew unless someone reports it short.)
    # Safety: runs nobody closed (no radio, no clear email) end after 6 hours.
    db.execute("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = 'timeout' "
               "WHERE ended_at IS NULL AND started_at < datetime('now', '-6 hours')")
    db.commit()
    return n


# ------------------------------------------------------------------ standby (message 3)

def recompute(announce=True, clear_note=None):
    """Re-evaluate standby after any change and post it when it changes.
    clear_note: a unit's clear message. If that clear brings every unit home, it goes out as one
    message with "All units available" and recompute returns (snap, True); else (snap, False)."""
    db = get_db()
    snap = snapshot(db)
    used = _standby(db, snap, announce, clear_note)
    db.commit()
    return (snap, used) if clear_note is not None else snap


def _standby(db, snap, announce, clear_note=None):
    # Standby starts when a unit actually goes (enroute), never at dispatch (decision 2026-12-03).
    # A call still waiting for a unit only holds a crew for the second-call check and the band.
    busy = bool(snap["runs"])
    _band, can = band(snap)
    unsettled = [ri["run"]["unit"] for ri in snap["runs"]
                 if ri["run"]["crew_count"] is None and not _older_than(ri["run"]["started_at"], SETTLE_SECS)]
    if not busy:
        status, text = "none", ""
    elif unsettled:
        # Wait for the crew count (or 2 minutes) so standby is posted once, from the right numbers.
        set_setting("standby_status", "waiting")
        set_setting("standby_text", "Standby: waiting on " + ", ".join(unsettled) + " crew")
        return
    elif get_setting("standby_manual", "") and get_setting("standby_status", "") == "confirmed":
        status, text = "confirmed", f"🟢 Standby crew confirmed (manual: {get_setting('standby_manual')})"
    elif can:
        status, text = "confirmed", "🟢 Standby crew confirmed · Staffed: " + " or ".join(can)
    else:
        status, text = "pending", "🟡 Standby crew pending"
    last = get_setting("standby_status", "none")
    last_text = get_setting("standby_text", "")
    if last == "waiting":
        last, last_text = "none", ""   # the first standby post after a unit went: no "now"
    if status == "none":
        set_setting("standby_manual", "")
        set_setting("standby_roster", "")
    set_setting("standby_status", status)
    set_setting("standby_text", text)
    if not announce or (status == last and text == last_text):
        return False
    if status == "none" and last != "none":
        name = (db.execute("SELECT name FROM station WHERE id = 1").fetchone() or {"name": "Station"})["name"].split()[0]
        if clear_note:
            notify.send("standby", f"{clear_note}\n🟢 All {name} units available")   # one message, not two
            return True
        notify.send("standby", f"🟢 All {name} units available")
    elif status != "none":
        word = "now " if last not in ("none", "") else ""
        shown = text.replace("Standby crew ", "Standby crew " + word, 1)
        notify.send("standby", f"{shown} · {left_in_station(snap)} in station")


def _older_than(ts, secs):
    from datetime import datetime, timezone
    try:
        t = datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - t).total_seconds() >= secs
    except Exception:
        return True


def left_in_station(snap):
    """People actually still in station: everyone not named on a unit, minus the unnamed rest of each crew."""
    gone = sum(len(u.seats) for u in snap["fixed"])
    return max(0, len(snap["pool"]) - gone)


def station(db=None):
    """Band + unit strip + counts for every screen (station TV, Manage, API, staffing posts)."""
    db = db or get_db()
    snap = snapshot(db)
    b, _can = band(snap)
    return {"band": b, "strip": strip(snap), "in_station": left_in_station(snap),
            "drivers": sum(1 for p in snap["pool"] if p.quals), "snap": snap}


# ------------------------------------------------------------------ compatibility

def units_out(db, this_call_a911=None):
    """[(unit_code, status, call_row, order_key)] for units actually out (runs only)."""
    out = []
    for r in active_runs(db):
        out.append((r["unit"], r["status"], _call(db, r["call_id"]), (0, r["started_at"])))
    return out


def riding():
    """{member_id: unit_code} for people entered on a unit that's out."""
    return named_riders(get_db())
