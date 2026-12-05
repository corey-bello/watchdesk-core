"""Call history: every call, what each of our units did, who rode, with officer corrections.

Outcome of a unit on a call = the officer's correction if there is one, else the
computed outcome from the clear-times email (clears.outcome_for).
"""
import csv
import io
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for

from . import repo
from .crews import crew_words
from .auth import actor, login_required
from .db import audit, get_db

bp = Blueprint("history", __name__)

OUTCOMES = {
    "responded": "Responded",
    "cancelled_enroute": "Cxl enroute",
    "cancelled": "Cancelled",
    "no_response": "No response",
}
WENT = ("responded", "cancelled_enroute")


def _tz():
    row = get_db().execute("SELECT timezone FROM station WHERE id = 1").fetchone()
    try:
        return ZoneInfo(row["timezone"] if row and row["timezone"] else "America/New_York")
    except Exception:
        return ZoneInfo("America/New_York")


def local(utc_text, tz, fmt="%m/%d %H:%M"):
    """'2026-12-03 13:05:00' (UTC, as SQLite stores it) -> station local text."""
    if not utc_text:
        return ""
    try:
        dt = datetime.strptime(utc_text[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(tz).strftime(fmt)
    except ValueError:
        return utc_text


def _range(tz):
    """Filter dates (station local) -> UTC bounds for SQL."""
    today = datetime.now(tz).date()
    try:
        start = datetime.strptime(request.args.get("from", ""), "%Y-%m-%d").date()
    except ValueError:
        start = today - timedelta(days=30)
    try:
        end = datetime.strptime(request.args.get("to", ""), "%Y-%m-%d").date()
    except ValueError:
        end = today
    lo = datetime.combine(start, datetime.min.time(), tz).astimezone(timezone.utc)
    hi = datetime.combine(end + timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc)
    return start, end, lo.strftime("%Y-%m-%d %H:%M:%S"), hi.strftime("%Y-%m-%d %H:%M:%S")


def effective(r):
    return (r["override"] or r["outcome"] or "") if r else ""


def collect(lo, hi, unit="", outcome="", include_tests=False, call_id=None):
    """Rows for the page and the CSV: one per call, with per-unit results and riders."""
    db = get_db()
    ranks = repo.ranks_by_id()
    sql = "SELECT c.*, k.name AS category FROM calls c LEFT JOIN categories k ON k.id = c.category_id " \
          "WHERE c.received_at >= ? AND c.received_at < ? AND c.our_units != '[]'"
    params = [lo, hi]
    if not include_tests:
        sql += " AND c.a911_id NOT LIKE 'test-%'"
    if call_id is not None:
        sql += " AND c.id = ?"
        params.append(call_id)
    calls = db.execute(sql + " ORDER BY c.received_at DESC", params).fetchall()
    out = []
    for c in calls:
        alerted = json.loads(c["our_units"] or "[]")
        clears = {r["unit"]: r for r in db.execute("SELECT * FROM unit_clears WHERE call_id = ? ORDER BY id", (c["id"],))}
        riders = {}
        for r in db.execute("SELECT cr.*, m.first, m.last, m.rank_id, m.losap FROM call_riders cr "
                            "JOIN members m ON m.id = cr.member_id WHERE cr.call_id = ? ORDER BY cr.unit, cr.seat", (c["id"],)):
            riders.setdefault(r["unit"], []).append(r)
        runs = {r["unit"]: r for r in db.execute("SELECT * FROM unit_runs WHERE call_id = ? ORDER BY id", (c["id"],))}
        units = []
        for u in alerted + [x for x in clears if x not in alerted] + [x for x in runs if x not in alerted and x not in clears]:
            cl = clears.get(u)
            run = runs.get(u)
            units.append({
                "unit": u,
                "alerted": u in alerted,
                "outcome": effective(cl),
                "computed": cl["outcome"] if cl else "",
                "override": cl["override"] if cl else "",
                "note": cl["override_note"] if cl else "",
                "by": cl["override_by"] if cl else "",
                "times": {k: (cl[k] if cl else None) for k in ("dispatched", "enroute", "arrived", "cleared")},
                "went": run is not None,
                "crew": crew_words(run["crew_count"], run["needed"]) if run is not None else "",
                "crew_by": (run["count_by"] if run is not None else "") or "",
                "riders": [{"id": r["member_id"], "name": repo.display_name(r, ranks), "losap": r["losap"] or "",
                            "seat": r["seat"], "state": r["state"], "source": r["source"]} for r in riders.get(u, [])],
            })
        any_went = any(x["outcome"] in WENT for x in units)
        for x in units:  # "cxl" = another of our units took it
            x["label"] = ("Cxl (other unit went)" if x["outcome"] == "cancelled" and any_went
                          else OUTCOMES.get(x["outcome"], "Open" if not x["outcome"] else x["outcome"]))
        if unit and unit not in [x["unit"] for x in units]:
            continue
        if outcome:
            pick = [x for x in units if not unit or x["unit"] == unit]
            want = {"open": ("",)}.get(outcome, (outcome,))
            if not any(x["outcome"] in want for x in pick):
                continue
        out.append({"call": c, "units": units, "went": any_went})
    return out


def summarize(rows):
    """Per unit and per member counts for the summary tables."""
    per_unit, per_member = {}, {}
    for row in rows:
        for x in row["units"]:
            s = per_unit.setdefault(x["unit"], {"alerted": 0, "responded": 0, "cancelled_enroute": 0,
                                                 "cancelled": 0, "no_response": 0, "open": 0})
            s["alerted"] += 1
            s[x["outcome"] if x["outcome"] in OUTCOMES else "open"] += 1
            if x["outcome"] in WENT:
                for r in x["riders"]:
                    m = per_member.setdefault(r["id"], {"name": r["name"], "losap": r["losap"], "calls": 0, "confirmed": 0})
                    m["calls"] += 1
                    m["confirmed"] += r["state"] == "confirmed"
    for s in per_unit.values():
        decided = s["responded"] + s["cancelled_enroute"] + s["no_response"]
        s["rate"] = round(100 * (s["responded"] + s["cancelled_enroute"]) / decided) if decided else None
    members = sorted(per_member.values(), key=lambda m: (-m["calls"], m["name"]))
    return dict(sorted(per_unit.items())), members


@bp.route("/history")
@login_required("viewer")
def page():
    tz = _tz()
    start, end, lo, hi = _range(tz)
    unit = request.args.get("unit", "")
    outcome = request.args.get("outcome", "")
    tests = request.args.get("tests") == "1"
    rows = collect(lo, hi, unit, outcome, tests)
    per_unit, per_member = summarize(rows)
    return render_template("history.html", rows=rows, per_unit=per_unit, per_member=per_member,
                           start=start, end=end, unit=unit, outcome=outcome, tests=tests,
                           units=repo.units(include_inactive=True, raw=True), outcomes=OUTCOMES,
                           local=lambda t: local(t, tz), args=request.args)


@bp.route("/history.csv")
@login_required("viewer")
def export():
    tz = _tz()
    start, end, lo, hi = _range(tz)
    rows = collect(lo, hi, request.args.get("unit", ""), request.args.get("outcome", ""),
                   request.args.get("tests") == "1")
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date", "time", "cad", "box", "code", "category", "address", "city", "unit",
                "outcome", "corrected_by", "note", "dispatched", "enroute", "arrived", "cleared", "crew", "riders", "rider_losap"])
    for row in rows:
        c = row["call"]
        for x in row["units"]:
            w.writerow([local(c["received_at"], tz, "%Y-%m-%d"), local(c["received_at"], tz, "%H:%M"),
                        c["cad"] or "", c["box"] or "", c["code"], c["category"] or "", c["address"] or "", c["city"] or "",
                        x["unit"], x["label"], x["by"], x["note"],
                        *(x["times"][k] or "" for k in ("dispatched", "enroute", "arrived", "cleared")),
                        x["crew"], "; ".join(r["name"] for r in x["riders"]), "; ".join(r["losap"] for r in x["riders"])])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=calls_{start}_{end}.csv"})


@bp.route("/history/<int:call_id>", methods=["GET", "POST"])
@login_required("viewer")
def call(call_id):
    db = get_db()
    c = db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
    if not c:
        abort(404)
    if request.method == "POST":
        from .auth import role_at_least
        if not role_at_least("officer"):
            abort(403)
        f = request.form
        u = f.get("unit", "").strip().upper()
        if not u:
            abort(400)
        act = f.get("action")
        if act == "outcome":
            val = f.get("override", "")
            if val and val not in OUTCOMES:
                abort(400)
            row = db.execute("SELECT id FROM unit_clears WHERE call_id = ? AND unit = ? ORDER BY id DESC LIMIT 1",
                             (call_id, u)).fetchone()
            if not row:
                rid = db.execute("INSERT INTO unit_clears (call_id, unit, raw, cad, box) VALUES (?,?, '', ?, ?)",
                                 (call_id, u, c["cad"], c["box"])).lastrowid
            else:
                rid = row["id"]
            db.execute("UPDATE unit_clears SET override = ?, override_note = ?, override_by = ?, "
                       "override_at = datetime('now') WHERE id = ?",
                       (val, f.get("note", "").strip()[:200], actor() if val else "", rid))
            audit(actor(), "outcome_corrected", f"call {call_id} {u}: {OUTCOMES.get(val, 'back to clear times')}"
                  + (f" ({f.get('note').strip()})" if f.get("note", "").strip() else ""))
            flash(f"{u}: {OUTCOMES.get(val, 'back to the clear-times outcome')}.")
        elif act in ("rider_add", "rider_remove", "riders_confirm"):
            # Any edit makes this unit's rider list the officer's (live crews stop changing it).
            db.execute("UPDATE call_riders SET source = 'history' WHERE call_id = ? AND unit = ?", (call_id, u))
            if act == "rider_add":
                mid = int(f.get("member_id") or 0)
                if not db.execute("SELECT 1 FROM members WHERE id = ?", (mid,)).fetchone():
                    abort(400)
                db.execute("INSERT INTO call_riders (call_id, unit, member_id, seat, state, source, set_by) "
                           "VALUES (?,?,?, 'Crew', 'confirmed', 'history', ?) ON CONFLICT(call_id, member_id) DO UPDATE SET "
                           "unit = excluded.unit, state = 'confirmed', source = 'history', set_by = excluded.set_by",
                           (call_id, u, mid, actor()))
            elif act == "rider_remove":
                db.execute("DELETE FROM call_riders WHERE call_id = ? AND member_id = ?", (call_id, int(f.get("member_id") or 0)))
            else:
                db.execute("UPDATE call_riders SET state = 'confirmed', set_by = ? WHERE call_id = ? AND unit = ?",
                           (actor(), call_id, u))
            m = db.execute("SELECT first, last FROM members WHERE id = ?", (int(f.get("member_id") or 0),)).fetchone()
            audit(actor(), act, f"call {call_id} {u}" + (f": {m['first']} {m['last']}" if m else ""))
            flash("Crew updated.")
        db.commit()
        return redirect(url_for("history.call", call_id=call_id))
    tz = _tz()
    rows = collect("0000", "9999", include_tests=True, call_id=call_id)
    row = rows[0] if rows else {"call": c, "units": [], "went": False}
    members = db.execute("SELECT * FROM members WHERE active = 1 ORDER BY last, first").fetchall()
    ranks = repo.ranks_by_id()
    events = db.execute("SELECT * FROM unit_events WHERE call_id = ? ORDER BY id", (call_id,)).fetchall()
    auto_end = {r["unit"]: r["end_reason"] for r in db.execute(
        "SELECT unit, end_reason FROM unit_runs WHERE call_id = ? AND end_reason IN "
        "('ended automatically, no clear', 'test call over', 'replaced by a real call')", (call_id,))}
    return render_template("history_call.html", row=row, c=c, outcomes=OUTCOMES, events=events, auto_end=auto_end,
                           members=[(m["id"], repo.display_name(m, ranks)) for m in members],
                           local=lambda t: local(t, tz, "%m/%d/%Y %H:%M:%S"))


@bp.route("/parity")
@login_required("viewer")
def parity():
    """Cutover check: Node-RED's call post vs Watch Desk's verdict, per real call."""
    from . import parity as par
    from .db import get_setting
    tz = _tz()
    start, end, lo, hi = _range(tz)
    rows = get_db().execute("SELECT * FROM calls WHERE a911_id NOT LIKE 'test-%' AND our_units != '[]' "
                            "AND received_at >= ? AND received_at < ? ORDER BY received_at DESC", (lo, hi)).fetchall()
    out, counts = [], {"same": 0, "differ": 0, "missing": 0}
    for c in rows:
        wd = par.wd_verdict(c)
        nr = c["nr_verdict"]
        state = "missing" if not nr else ("same" if nr == wd else "differ")
        counts[state] += 1
        def secs(a, b):
            try:
                return int((datetime.strptime(a[:19], "%Y-%m-%d %H:%M:%S") - datetime.strptime(b[:19], "%Y-%m-%d %H:%M:%S")).total_seconds())
            except (TypeError, ValueError):
                return None
        lead = secs(c["nr_at"], c["received_at"]) if c["nr_at"] else None   # + = Watch Desk had it first
        out.append({"c": c, "wd": wd, "nr": nr, "state": state, "lead": lead,
                    "a911_after": secs(c["a911_at"], c["received_at"]) if c["a911_at"] and c["source"] != "active911" else None,
                    "cad_after": secs(c["cad_at"], c["received_at"]) if c["cad_at"] and c["source"] != "cad_email" else None,
                    "wd_text": (c["check_text"] or "").split("\n")[0],
                    "nr_text": (c["nr_text"] or "").split("\n")[0]})
    return render_template("parity.html", rows=out, counts=counts, start=start, end=end,
                           local=lambda t: local(t, tz), clock=lambda t: local(t, tz, "%H:%M:%S"), url=par.state_url(),
                           last_ok=get_setting("parity_last_ok", ""), last_error=get_setting("parity_last_error", ""))
