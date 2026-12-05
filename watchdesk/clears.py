"""CodeMessaging clear-times email: when each unit cleared, and whether it went.

Format seen: "CodeMessaging message: ... unit E441 ... d 17:07:03 e 00:00:00
a 00:00:00 t 00:00:00 h 00:00:00 c 17:08:02 title ..."
  e = 00:00:00 means the unit never went enroute.

Outcome for a unit that went: arrival time present -> responded; enroute but no
arrival -> cancelled enroute.

Outcome for a unit that never went (decision log 2026-12-03):
  - another of our units on the call responded  -> cancelled ("E441 cxl")
  - nobody went, cleared before the response check -> cancelled
  - nobody went, cleared after the response check  -> no response
"""
import json
import re

from . import notify, repo
from .calls import our_units_in
from .db import get_db, get_setting

ZERO = "00:00:00"


def parse(text):
    t = (text or "").strip()
    if not t.lower().startswith("codemessaging message:"):
        return None
    unit = re.search(r"\bunit\s+(\S+)", t, re.I)
    if not unit:
        return None

    def field(letter, nxt):
        m = re.search(rf"\b{letter}\s+([\d:]+)\s+{nxt}\b", t, re.I)
        return m.group(1) if m else None

    cad = re.search(r"\bcc#\s*(\S+)", t, re.I)
    box = re.search(r"\bb\s+(\d{1,3}-\d{1,3})\b", t, re.I)
    return {
        "cad": cad.group(1) if cad else None,          # e.g. F1203-263370085
        "box": box.group(1) if box else None,
        "unit": unit.group(1),
        "d": field("d", "e"),
        "e": field("e", "a"),
        "a": field("a", "t"),
        "c": field("c", "title"),
    }


def _secs(hms):
    try:
        h, m, s = (int(x) for x in hms.split(":"))
        return h * 3600 + m * 60 + s
    except Exception:
        return None


def went(e):
    return bool(e) and e != ZERO


def outcome_for(row, others_responded, check_secs):
    if went(row["enroute"]):
        return "responded" if went(row["arrived"]) else "cancelled_enroute"
    if others_responded:
        return "cancelled"
    d, c = _secs(row["dispatched"] or ""), _secs(row["cleared"] or "")
    if d is None or c is None:
        return "cancelled"
    if c < d:
        c += 86400  # cleared after midnight
    return "cancelled" if c - d < check_secs else "no_response"


def handle(text):
    db = get_db()
    p = parse(text)
    if not p or not p["c"] or p["c"] == ZERO:
        return None, "not a clear (ignored)"
    codes = [u.code for u in repo.units()]
    mine = our_units_in(p["unit"], codes)
    if not mine:
        return None, f"{p['unit']} isn't one of our units (ignored)"
    unit = mine[0]

    # 1) Same CAD number as an earlier clear, or found in the Active911 alert text.
    call = None
    cad_num = re.sub(r"^\D*\d*-", "", p["cad"]) if p["cad"] else None   # F1203-263370085 -> 263370085
    if cad_num:
        call = db.execute("SELECT * FROM calls WHERE cad = ? ORDER BY id DESC LIMIT 1", (cad_num,)).fetchone() \
            or db.execute("SELECT * FROM calls WHERE received_at > datetime('now', '-24 hours') AND raw LIKE ? "
                          "ORDER BY id DESC LIMIT 1", (f"%{cad_num}%",)).fetchone()
    # 2) Same box, alerted this unit, last 12 h.
    if call is None and p["box"]:
        call = db.execute(
            "SELECT * FROM calls WHERE received_at > datetime('now', '-12 hours') AND box = ? AND our_units LIKE ? "
            "ORDER BY id DESC LIMIT 1", (p["box"], f'%"{unit}"%')).fetchone()
    # 3) Most recent call in the last 12 h that alerted this unit and has no clear for it yet.
    if call is None:
        call = db.execute(
        "SELECT * FROM calls WHERE received_at > datetime('now', '-12 hours') AND our_units LIKE ? "
        "AND id NOT IN (SELECT call_id FROM unit_clears WHERE unit = ? AND call_id IS NOT NULL) "
        "ORDER BY id DESC LIMIT 1", (f'%"{unit}"%', unit)).fetchone()
    if call is not None and cad_num and not call["cad"]:
        db.execute("UPDATE calls SET cad = ? WHERE id = ?", (cad_num, call["id"]))
    if call is not None and unit not in json.loads(call["our_units"] or "[]"):
        units_on = json.loads(call["our_units"] or "[]") + [unit]
        db.execute("UPDATE calls SET our_units = ? WHERE id = ?", (json.dumps(units_on), call["id"]))
        call = db.execute("SELECT * FROM calls WHERE id = ?", (call["id"],)).fetchone()
    if call is None:
        # A unit that went on a call it wasn't alerted for (e.g. SU448 taking E441's call):
        # attach it to the most recent call of ours in the last 3 hours, and add it to that call.
        call = db.execute(
            "SELECT * FROM calls WHERE received_at > datetime('now', '-3 hours') AND our_units != '[]' "
            "AND id NOT IN (SELECT call_id FROM unit_clears WHERE unit = ? AND call_id IS NOT NULL) "
            "ORDER BY id DESC LIMIT 1", (unit,)).fetchone()
        if call is not None:
            units_on = json.loads(call["our_units"] or "[]") + [unit]
            db.execute("UPDATE calls SET our_units = ? WHERE id = ?", (json.dumps(units_on), call["id"]))
            call = db.execute("SELECT * FROM calls WHERE id = ?", (call["id"],)).fetchone()
    dup = db.execute("SELECT id FROM unit_clears WHERE unit = ? AND cleared = ? AND dispatched IS ? "
                     "AND received_at > datetime('now', '-1 day')", (unit, p["c"], p["d"])).fetchone()
    if dup:
        return dup["id"], "duplicate (ignored)"
    cid = db.execute(
        "INSERT INTO unit_clears (call_id, unit, dispatched, enroute, arrived, cleared, raw, cad, box) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (call["id"] if call else None, unit, p["d"], p["e"], p["a"], p["c"], text[:5000], cad_num, p["box"])).lastrowid
    db.execute("INSERT INTO events (type, payload) VALUES ('unit_clear', ?)",
               (json.dumps({"unit": unit, "call_id": call["id"] if call else None, "enroute": p["e"]}),))
    if call:
        recompute(call["id"])
    from . import crews
    run = crews.run_for(db, unit)
    if run is None and went(p["e"]) and call is not None and \
            not db.execute("SELECT 1 FROM unit_runs WHERE call_id = ? AND unit = ?", (call["id"], unit)).fetchone():
        # It went but neither the radio nor a tap caught it: record the run (closed) so History has it.
        db.execute("INSERT INTO unit_runs (call_id, unit, status, source, needed, ended_at, end_reason) "
                   "VALUES (?,?, 'enroute', 'clear email', ?, datetime('now'), 'clear email')",
                   (call["id"], unit, crews.needed_for(db, unit, call)))
    elif run is not None:
        db.execute("UPDATE unit_runs SET ended_at = datetime('now'), end_reason = 'clear email' WHERE id = ?", (run["id"],))
    row = db.execute("SELECT * FROM unit_clears WHERE id = ?", (cid,)).fetchone()
    where = ""
    if call:
        where = " · " + " ".join(x for x in (call["code"], call["address"]) if x)
    outcome = row["outcome"]
    if call and outcome == "no_response":
        # Other units on this call haven't cleared yet: one of them may still go, which makes this a cxl.
        cleared = {r["unit"] for r in db.execute("SELECT unit FROM unit_clears WHERE call_id = ?", (call["id"],))}
        if any(u not in cleared for u in json.loads(call["our_units"] or "[]")):
            outcome = "pending"
    words = {"responded": f"⚪ {unit} clear", "cancelled": f"⚪ {unit} cancelled",
             "cancelled_enroute": f"⚪ {unit} cancelled enroute",
             "no_response": f"🔴 {unit} no response",
             "pending": f"⚪ {unit} cleared without responding"}.get(outcome, f"⚪ {unit} clear")
    times = ""
    if went(p["e"]):
        times = f" · enroute {p['e'][:5]}" + (f" · on scene {p['a'][:5]}" if went(p["a"]) else "") + f" · clear {p['c'][:5]}"
    text_out = words + where + times
    db.commit()
    from . import crews
    _snap, merged = crews.recompute(clear_note=text_out)
    if not merged:
        notify.send("clear", text_out)   # other units still out: the clear goes on its own
    db.commit()
    return cid, text_out


def recompute(call_id):
    """Set the outcome of every clear on a call (a later clear can turn 'no response' into 'cxl')."""
    db = get_db()
    rows = db.execute("SELECT * FROM unit_clears WHERE call_id = ?", (call_id,)).fetchall()
    anyone = any(went(r["enroute"]) for r in rows)
    check_secs = int(get_setting("response_check_seconds", "180") or 180)
    for r in rows:
        others = anyone and not went(r["enroute"])
        db.execute("UPDATE unit_clears SET outcome = ? WHERE id = ?",
                   (outcome_for(r, others, check_secs), r["id"]))


def responded_summary(call_id):
    """For the Calls page: [('E441', 'responded'), ('S442', 'cancelled'), ...]"""
    rows = get_db().execute("SELECT unit, outcome FROM unit_clears WHERE call_id = ? ORDER BY id", (call_id,)).fetchall()
    return [(r["unit"], r["outcome"]) for r in rows]
