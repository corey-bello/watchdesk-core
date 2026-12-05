"""Management pages: staffing check, members & driver quals, units & seats,
ranks, station, users, roster import, audit log."""
import json
import os
import secrets

from flask import (Blueprint, abort, flash, g, jsonify, redirect, render_template,
                   request, url_for)
from werkzeug.security import generate_password_hash

from . import importer, mirror, notify, repo
from .auth import ROLES, actor, login_required, password_problem, role_at_least, temp_password
from .db import audit, event, get_db, get_setting, set_setting
from .staffing import STATE_LABELS, station_status

bp = Blueprint("manage", __name__)

PRESET_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "presets")


def _flag(name):
    return 1 if request.form.get(name) in ("1", "on", "yes", "true") else 0


# ---------------------------------------------------------------- staffing

@bp.route("/staffing")
@login_required("viewer")
def staffing():
    """Live staffing from who's on duty, plus a 'what if' check with any members."""
    db = get_db()
    units = repo.units()
    from . import crews as crews_mod
    live = crews_mod.station()
    snap = live.pop("snap")
    ranks = repo.ranks_by_id()
    riding = {}
    for ri in snap["runs"]:
        r = ri["run"]
        names = []
        for n in ri["names"]:
            m = db.execute("SELECT * FROM members WHERE id = ?", (n["member_id"],)).fetchone()
            if m:
                names.append(repo.display_name(m, ranks))
        riding[r["unit"]] = {"status": r["status"], "words": crews_mod.crew_words(r["crew_count"], r["needed"]),
                             "names": names}
    in_station = repo.people()
    standby = {"status": get_setting("standby_status", "none"), "text": get_setting("standby_text", "")}
    return render_template(
        "manage/staffing.html",
        riding=riding, in_station=in_station, standby=standby, live=live, units=units,
    )


@bp.route("/manage/units/test")
@login_required("officer")
def crew_test():
    """Test crew rules: pick people, see what they could staff. Nothing is saved."""
    db = get_db()
    units = repo.units()
    ranks = repo.ranks_by_id()
    quals = repo.quals_by_member()
    members = [{"id": m["id"], "name": repo.display_name(m, ranks),
                "tags": " · ".join(x for x in ("FF" if m["is_ff"] else "", "EMT" if m["is_emt"] else "",
                                                ("drives " + ", ".join(sorted(quals.get(m["id"], ())))) if quals.get(m["id"]) else "") if x)}
               for m in db.execute("SELECT * FROM members WHERE active = 1 ORDER BY last, first")]
    picked = [int(x) for x in request.args.getlist("m") if x.isdigit()]
    if request.args.get("from") == "duty":
        picked = [r["member_id"] for r in db.execute("SELECT member_id FROM on_duty")]
    result = station_status(units, repo.people([str(x) for x in picked])) if picked else None
    return render_template("manage/crew_test.html", members=members, picked=picked, result=result, units=units)


# ---------------------------------------------------------------- calls

@bp.route("/calls/test", methods=["POST"])
@login_required("officer")
def test_call():
    """Send a test call through the real path (dispatch check, GroupMe test bot, crews, call mode)."""
    import time as _t
    from . import calls as calls_mod, crews as crews_mod
    db = get_db()
    f = request.form
    if f.get("action") == "clear":
        ids = [r["id"] for r in db.execute("SELECT id FROM calls WHERE a911_id LIKE 'test-%'")]
        for cid in ids:
            db.execute("DELETE FROM unit_clears WHERE call_id = ?", (cid,))
            db.execute("DELETE FROM assignments WHERE call_id = ?", (cid,))
            db.execute("DELETE FROM unit_runs WHERE call_id = ?", (cid,))
            db.execute("DELETE FROM call_riders WHERE call_id = ?", (cid,))
            db.execute("DELETE FROM calls WHERE id = ?", (cid,))
        db.execute("DELETE FROM assignments WHERE unit_code = '_station'")
        set_setting("dismissed_calls", "[]")
        audit(actor(), "test_calls_cleared", str(len(ids)))
        db.commit()
        crews_mod.recompute()
        flash(f"Cleared {len(ids)} test call(s). Crews are back in station.")
        return redirect(url_for("manage.calls_list"))
    units = " ".join(f.getlist("units")) or "E441"
    code = (f.get("code") or "TRBRD").strip().upper()
    desc = f"{code} - TEST CALL"
    from datetime import datetime
    from zoneinfo import ZoneInfo
    lat, lon = f.get("lat") or "", f.get("lon") or ""
    if not lat and f.get("address"):
        # Real calls carry GPS from the page; a test call looks its address up (OpenStreetMap).
        try:
            import urllib.parse, urllib.request
            q = urllib.parse.urlencode({"q": f["address"] + ", " + (f.get("town") or "Baltimore County, MD"),
                                        "format": "json", "limit": 1, "countrycodes": "us"})
            req = urllib.request.Request("https://nominatim.openstreetmap.org/search?" + q,
                                         headers={"User-Agent": "watchdesk-test-call"})
            hit = json.loads(urllib.request.urlopen(req, timeout=6).read().decode())
            if hit:
                lat, lon = hit[0]["lat"], hit[0]["lon"]
        except Exception:
            pass
    tzname = (db.execute("SELECT timezone FROM station WHERE id = 1").fetchone() or {"timezone": "America/New_York"})["timezone"]
    now = datetime.now(ZoneInfo(tzname)).timetuple()   # the page's DATE/TIME are station local time
    body = {"alert": {"id": f"test-{int(_t.time() * 1000)}", "normalized_message": {
        "description": desc, "units": units, "map_code": "044-09",
        "address": f.get("address") or "TEST ADDRESS", "city": "HEREFORD",
        "lat": lat, "lon": lon,
        "details": f"DATE: {_t.strftime('%m-%d-%y', now)} TIME: {_t.strftime('%H:%M:%S', now)}"}}}
    cid, created, text = calls_mod.handle(body, source="test")
    audit(actor(), "test_call", f"{code} {units}")
    flash(f"Test call sent: {text.splitlines()[0] if text else 'not ours (no unit matched)'}. "
          + ("Map: found the address. " if lat else "Map: address not found, so no pin. ")
          + "Open the station screen to see call mode.")
    return redirect(url_for("manage.calls_list"))


@bp.route("/calls")
@login_required("viewer")
def calls_list():
    from .clears import responded_summary
    rows = get_db().execute("SELECT * FROM calls ORDER BY id DESC LIMIT 100").fetchall()
    responded = {r["id"]: responded_summary(r["id"]) for r in rows}
    units = repo.units(raw=True)
    st = db_station = get_db().execute("SELECT lat, lon FROM station WHERE id = 1").fetchone()
    has_tests = get_db().execute("SELECT 1 FROM calls WHERE a911_id LIKE 'test-%' LIMIT 1").fetchone() is not None
    return render_template("manage/calls.html", rows=rows, loads=json.loads, responded=responded,
                           units=units, has_tests=has_tests)


# ---------------------------------------------------------------- call categories

CAT_PRESET_DIR = os.path.join(PRESET_DIR, "categories")


def _codes(text):
    import re as _re
    return sorted({c.strip().upper().rstrip("*") for c in _re.split(r"[\s,;]+", text or "") if c.strip()})


@bp.route("/manage/categories")
@login_required("officer")
def categories_list():
    from . import categories as cat
    db = get_db()
    rows = db.execute("SELECT * FROM categories ORDER BY is_default, sort, name").fetchall()
    info = {}
    for c in rows:
        info[c["id"]] = {
            "codes": [r["code"] for r in db.execute("SELECT code FROM category_codes WHERE category_id = ? ORDER BY code", (c["id"],))],
            "prefixes": [r["prefix"] for r in db.execute("SELECT prefix FROM category_prefixes WHERE category_id = ? ORDER BY prefix", (c["id"],))],
            "units": db.execute("SELECT * FROM category_units WHERE category_id = ? ORDER BY rank_order", (c["id"],)).fetchall(),
            "calls": db.execute("SELECT COUNT(*) n FROM calls WHERE category_id = ?", (c["id"],)).fetchone()["n"],
        }
    test_code = request.args.get("code", "").strip().upper()
    test = None
    if test_code:
        row, how = cat.match(test_code)
        test = (test_code, row["name"] if row else "nothing (no Default category)", how)
    presets = sorted(p[:-5] for p in os.listdir(CAT_PRESET_DIR) if p.endswith(".json")) if os.path.isdir(CAT_PRESET_DIR) else []
    return render_template("manage/categories.html", rows=rows, info=info, test=test,
                           unassigned=cat.unassigned_codes(), presets=presets)


@bp.route("/manage/categories/file", methods=["POST"])
@login_required("admin")
def category_file_code():
    db = get_db()
    code = request.form.get("code", "").strip().upper()
    cid = request.form.get("category_id")
    if code and cid:
        db.execute("INSERT INTO category_codes (code, category_id) VALUES (?, ?) "
                   "ON CONFLICT(code) DO UPDATE SET category_id = excluded.category_id", (code, cid))
        name = db.execute("SELECT name FROM categories WHERE id = ?", (cid,)).fetchone()
        audit(actor(), "call_type_filed", f"{code} → {name['name'] if name else cid}")
        db.commit()
        flash(f"{code} filed.")
    return redirect(url_for("manage.categories_list"))


@bp.route("/manage/categories/preset", methods=["POST"])
@login_required("admin")
def categories_preset():
    db = get_db()
    name = request.form.get("preset", "")
    if name not in {p[:-5] for p in os.listdir(CAT_PRESET_DIR) if p.endswith(".json")}:
        abort(400)
    if db.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
        flash("Categories already exist; the example is only for an empty system.")
        return redirect(url_for("manage.categories_list"))
    with open(os.path.join(CAT_PRESET_DIR, name + ".json"), encoding="utf-8") as fh:
        p = json.load(fh)
    known = {r["code"] for r in db.execute("SELECT code FROM units")}
    skipped = set()
    for i, c in enumerate(p["categories"], start=1):
        cid = db.execute("INSERT INTO categories (name, sort, default_crew, is_default) VALUES (?,?,?,?)",
                         (c["name"], i * 10, c.get("default_crew"), c.get("is_default", 0))).lastrowid
        for code in c.get("codes", []):
            db.execute("INSERT OR REPLACE INTO category_codes (code, category_id) VALUES (?, ?)", (code, cid))
        for pre in c.get("prefixes", []):
            db.execute("INSERT OR REPLACE INTO category_prefixes (prefix, category_id) VALUES (?, ?)", (pre, cid))
        for j, u in enumerate(c.get("units", []), start=1):
            if u["unit"] not in known:
                skipped.add(u["unit"])
                continue
            db.execute("INSERT INTO category_units (category_id, unit_code, rank_order, crew_size, substitute) "
                       "VALUES (?,?,?,?,?)", (cid, u["unit"], j, u.get("crew"), u.get("substitute", 0)))
    audit(actor(), "preset_loaded", p["name"])
    db.commit()
    flash(f"Loaded {len(p['categories'])} categories." + (f" Skipped units that don't exist here: {', '.join(sorted(skipped))}." if skipped else ""))
    return redirect(url_for("manage.categories_list"))


@bp.route("/manage/categories/new", methods=["GET", "POST"])
@bp.route("/manage/categories/<int:cid>", methods=["GET", "POST"])
@login_required("admin")
def category_edit(cid=None):
    db = get_db()
    cat_row = None
    if cid:
        cat_row = db.execute("SELECT * FROM categories WHERE id = ?", (cid,)).fetchone()
        if not cat_row:
            abort(404)
    units = repo.units(include_inactive=True)
    error = None
    if request.method == "POST":
        f = request.form
        if f.get("action") == "delete" and cat_row and not cat_row["is_default"]:
            db.execute("DELETE FROM categories WHERE id = ?", (cid,))
            audit(actor(), "category_deleted", cat_row["name"])
            db.commit()
            flash(f"Deleted {cat_row['name']}. Its call types now use Default.")
            return redirect(url_for("manage.categories_list"))
        name = f.get("name", "").strip()
        dc = f.get("default_crew", "").strip()
        codes, prefixes = _codes(f.get("codes")), _codes(f.get("prefixes"))
        if not name:
            error = "Name is required."
        else:
            marks = ",".join("?" * len(codes))
            taken = [r["code"] for r in db.execute(
                f"SELECT code FROM category_codes WHERE category_id IS NOT ? AND code IN ({marks})",
                [cid] + codes)] if codes else []
            if taken:
                error = "Already in another category: " + ", ".join(taken) + ". Remove them there first."
        if not error:
            vals = (name, int(f.get("sort") or 0), int(dc) if dc.isdigit() else None, _flag("active") if cat_row else 1)
            if cat_row:
                db.execute("UPDATE categories SET name=?, sort=?, default_crew=?, active=? WHERE id=?", vals + (cid,))
            else:
                cid = db.execute("INSERT INTO categories (name, sort, default_crew, active) VALUES (?,?,?,?)", vals).lastrowid
            if _flag("is_default"):
                db.execute("UPDATE categories SET is_default = (id = ?)", (cid,))
            db.execute("DELETE FROM category_codes WHERE category_id = ?", (cid,))
            for c in codes:
                db.execute("INSERT INTO category_codes (code, category_id) VALUES (?, ?)", (c, cid))
            db.execute("DELETE FROM category_prefixes WHERE category_id = ?", (cid,))
            for pfx in prefixes:
                db.execute("INSERT INTO category_prefixes (prefix, category_id) VALUES (?, ?) "
                           "ON CONFLICT(prefix) DO UPDATE SET category_id = excluded.category_id", (pfx, cid))
            db.execute("DELETE FROM category_units WHERE category_id = ?", (cid,))
            for u in units:
                if f.get("use_" + u.code):
                    crew = f.get("crew_" + u.code, "").strip()
                    db.execute("INSERT INTO category_units (category_id, unit_code, rank_order, crew_size, substitute) "
                               "VALUES (?,?,?,?,?)", (cid, u.code, int(f.get("order_" + u.code) or 0),
                                                      int(crew) if crew.isdigit() else None, _flag("sub_" + u.code)))
            audit(actor(), "category_saved", name)
            db.commit()
            flash(f"Saved {name}.")
            return redirect(url_for("manage.categories_list"))
    cu = {}
    codes = prefixes = []
    if cid:
        cu = {r["unit_code"]: r for r in db.execute("SELECT * FROM category_units WHERE category_id = ?", (cid,))}
        codes = [r["code"] for r in db.execute("SELECT code FROM category_codes WHERE category_id = ? ORDER BY code", (cid,))]
        prefixes = [r["prefix"] for r in db.execute("SELECT prefix FROM category_prefixes WHERE category_id = ? ORDER BY prefix", (cid,))]
    return render_template("manage/category_edit.html", cat=cat_row, units=units, cu=cu,
                           codes=codes, prefixes=prefixes, error=error)


# ---------------------------------------------------------------- members

@bp.route("/manage/members")
@login_required("officer")
def members():
    db = get_db()
    show = request.args.get("show", "active")
    q = "SELECT * FROM members" + (" WHERE active = 1" if show == "active" else "") + " ORDER BY last, first"
    rows = db.execute(q).fetchall()
    return render_template("manage/members.html", **_members_ctx(rows, show))


def _members_ctx(rows, show, temp=None):
    """Members list: one row per person, their sign-in included. Logins with no member listed apart."""
    db = get_db()
    fobs = {}
    for f in db.execute("SELECT * FROM fobs"):
        fobs.setdefault(f["member_id"], []).append(f["key_code"])
    logins = {u["member_id"]: u for u in db.execute("SELECT * FROM users WHERE member_id IS NOT NULL")}
    orphans = db.execute("SELECT * FROM users WHERE member_id IS NULL ORDER BY username").fetchall()
    all_members = db.execute("SELECT id, first, last FROM members WHERE active = 1 ORDER BY last, first").fetchall()
    from . import accounts
    return dict(rows=rows, units=repo.units(), quals=repo.quals_by_member(), ranks=repo.ranks_by_id(), fobs=fobs,
                requests=accounts.pending() if role_at_least("admin") else [],
                show=show, display_name=repo.display_name, logins=logins, orphans=orphans, roles=ROLES,
                all_members=all_members, temp=temp, can_logins=role_at_least("admin"))


@bp.route("/manage/members/new", methods=["GET", "POST"])
@bp.route("/manage/members/<int:mid>", methods=["GET", "POST"])
@login_required("officer")
def member_edit(mid=None):
    db = get_db()
    member = None
    if mid is not None:
        member = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
        if not member:
            abort(404)
    units = repo.units(include_inactive=True)
    error = None
    if request.method == "POST" and request.form.get("action") == "delete" and member:
        if g.user["role"] != "admin":
            abort(403)
        db.execute("DELETE FROM members WHERE id = ?", (mid,))  # fobs, quals, on duty, crews go with it
        db.execute("DELETE FROM users WHERE member_id = ? AND id != ?", (mid, g.user["id"]))   # same person: login goes too
        db.execute("UPDATE users SET member_id = NULL WHERE member_id = ?", (mid,))            # your own login stays
        audit(actor(), "member_deleted", f"{member['first']} {member['last']} (LOSAP {member['losap'] or '-'})")
        db.commit()
        flash(f"Deleted {member['first']} {member['last']}.")
        return redirect(url_for("manage.members"))
    if request.method == "POST":
        f = request.form
        first, last = f.get("first", "").strip(), f.get("last", "").strip()
        losap = f.get("losap", "").strip() or None
        rank_id = f.get("rank_id") or None
        fob_list = [x.strip() for x in f.get("fobs", "").replace("\n", ",").split(",") if x.strip()]
        if not first or not last:
            error = "First and last name are required."
        elif losap and db.execute(
            "SELECT 1 FROM members WHERE losap = ? AND id IS NOT ?", (losap, mid)
        ).fetchone():
            error = f"LOSAP {losap} already belongs to someone else."
        else:
            for fob in fob_list:
                owner = db.execute(
                    "SELECT m.first, m.last FROM fobs f JOIN members m ON m.id = f.member_id "
                    "WHERE f.key_code = ? AND f.member_id IS NOT ?", (fob, mid)).fetchone()
                if owner:
                    error = f"Fob {fob} belongs to {owner['first']} {owner['last']}."
                    break
        if not error:
            vals = (first, last, losap, rank_id, _flag("is_ff"), _flag("is_emt"),
                    f.get("groupme_user_id", "").strip() or None,
                    f.get("email", "").strip() or None,
                    _flag("active") if mid else 1, f.get("notes", "").strip())
            if mid:
                db.execute(
                    "UPDATE members SET first=?, last=?, losap=?, rank_id=?, is_ff=?, is_emt=?, "
                    "groupme_user_id=?, email=?, active=?, notes=? WHERE id=?", vals + (mid,))
                action = "member_updated"
            else:
                mid = db.execute(
                    "INSERT INTO members (first, last, losap, rank_id, is_ff, is_emt, "
                    "groupme_user_id, email, active, notes) VALUES (?,?,?,?,?,?,?,?,?,?)", vals).lastrowid
                action = "member_added"
            db.execute("DELETE FROM fobs WHERE member_id = ?", (mid,))
            for fob in fob_list:
                db.execute("INSERT INTO fobs (key_code, member_id) VALUES (?, ?)", (fob, mid))
            before = {r["unit_code"] for r in db.execute("SELECT unit_code FROM driver_quals WHERE member_id = ?", (mid,))}
            db.execute("DELETE FROM driver_quals WHERE member_id = ?", (mid,))
            after = set()
            for u in units:
                if request.form.get("qual_" + u.code):
                    db.execute("INSERT INTO driver_quals (member_id, unit_code) VALUES (?, ?)", (mid, u.code))
                    after.add(u.code)
            qual_note = " ".join([f"+{c}" for c in sorted(after - before)] + [f"−{c}" for c in sorted(before - after)])
            if not _flag("active") and action == "member_updated":
                db.execute("DELETE FROM on_duty WHERE member_id = ?", (mid,))
            audit(actor(), action, f"{first} {last}" + (f" · drives {qual_note}" if qual_note and action == "member_updated" else ""))
            event("member_changed", {"member_id": mid})
            db.commit()
            flash(f"Saved {first} {last}.")
            return redirect(url_for("manage.members"))
    fobs = [r["key_code"] for r in db.execute("SELECT key_code FROM fobs WHERE member_id = ?", (mid,))] if mid else []
    quals = repo.quals_by_member().get(mid, set()) if mid else set()
    ranks = db.execute("SELECT * FROM ranks ORDER BY sort, id").fetchall()
    login = db.execute("SELECT * FROM users WHERE member_id = ?", (mid,)).fetchone() if mid else None
    suggest = {"username": (member["losap"] or "").strip() if member else "",
               "role": "officer" if member and member["rank_id"] and (db.execute(
                   "SELECT is_officer FROM ranks WHERE id = ?", (member["rank_id"],)).fetchone() or {"is_officer": 0})["is_officer"] else "member"}
    return render_template("manage/member_edit.html", member=member, units=units, login=login, roles=ROLES,
                           suggest=suggest, can_logins=role_at_least("admin"),
                           fobs=fobs, quals=quals, ranks=ranks, error=error, form=request.form)


# ---------------------------------------------------------------- units

@bp.route("/manage/units")
@login_required("officer")
def units():
    db = get_db()
    rows = db.execute("SELECT * FROM units ORDER BY sort, code").fetchall()
    seats = {}
    for s in db.execute("SELECT * FROM unit_seats ORDER BY seat_no"):
        seats.setdefault(s["unit_code"], []).append(s)
    drivers = {}
    for r in db.execute(
        "SELECT q.unit_code, COUNT(*) n FROM driver_quals q JOIN members m ON m.id = q.member_id "
        "WHERE m.active = 1 GROUP BY q.unit_code"):
        drivers[r["unit_code"]] = r["n"]
    presets = sorted(p[:-5] for p in os.listdir(PRESET_DIR) if p.endswith(".json"))
    return render_template("manage/units.html", rows=rows, seats=seats, drivers=drivers, presets=presets)


@bp.route("/manage/units/<code>/duty", methods=["POST"])
@login_required("officer")
def unit_duty(code):
    db = get_db()
    status = request.form.get("status")
    if status not in ("on_duty", "off_duty", "oos"):
        abort(400)
    unit = db.execute("SELECT * FROM units WHERE code = ?", (code,)).fetchone()
    if not unit:
        abort(404)
    db.execute(
        "UPDATE units SET duty_status = ?, duty_changed_at = datetime('now'), duty_changed_by = ? "
        "WHERE code = ?", (status, actor(), code))
    audit(actor(), "unit_duty", f"{code}: {unit['duty_status']} → {status}")
    event("unit_duty", {"unit": code, "status": status})
    from . import crews
    crews.recompute()
    band = crews.station()["band"]["text"]
    words = {"on_duty": "ON DUTY", "off_duty": "OFF DUTY", "oos": "OUT OF SERVICE"}[status]
    icon = "🟢" if status == "on_duty" else "⚪"
    notify.send("unit_duty", f"{icon} {code} {words} · {band}")
    db.commit()
    return redirect(request.referrer or url_for("manage.units"))


@bp.route("/manage/units/new", methods=["GET", "POST"])
@bp.route("/manage/units/<code>/edit", methods=["GET", "POST"])
@login_required("admin")
def unit_edit(code=None):
    db = get_db()
    unit = None
    if code:
        unit = db.execute("SELECT * FROM units WHERE code = ?", (code,)).fetchone()
        if not unit:
            abort(404)
    error = None
    if request.method == "POST":
        f = request.form
        new_code = (f.get("code", "") if not unit else unit["code"]).strip().upper()
        names = f.getlist("seat_name")
        kinds = f.getlist("seat_kind")
        reqs = f.getlist("seat_required")
        roles = f.getlist("seat_roles")
        seats = [
            (n.strip(), k, int(r == "1"), ro)
            for n, k, r, ro in zip(names, kinds, reqs, roles) if n.strip()
        ]
        if not new_code:
            error = "Unit code is required (e.g. E441)."
        elif not unit and db.execute("SELECT 1 FROM units WHERE code = ?", (new_code,)).fetchone():
            error = f"{new_code} already exists."
        elif not any(k == "driver" and r for _, k, r, _ in seats):
            error = "Add a required Driver seat."
        if not error:
            vals = (f.get("label", "").strip(), _flag("primary_for_status"),
                    _flag("has_duty_toggle"), int(f.get("sort") or 0), _flag("active") if unit else 1)
            if unit:
                db.execute("UPDATE units SET label=?, primary_for_status=?, has_duty_toggle=?, sort=?, "
                           "active=? WHERE code=?", vals + (new_code,))
            else:
                db.execute("INSERT INTO units (label, primary_for_status, has_duty_toggle, sort, active, code) "
                           "VALUES (?,?,?,?,?,?)", vals + (new_code,))
            db.execute("DELETE FROM unit_seats WHERE unit_code = ?", (new_code,))
            for i, (n, k, r, ro) in enumerate(seats, start=1):
                db.execute("INSERT INTO unit_seats (unit_code, seat_no, name, kind, required, crew_roles) "
                           "VALUES (?,?,?,?,?,?)", (new_code, i, n, k, r, ro))
            audit(actor(), "unit_saved", f"{new_code}: " + ", ".join(
                f"{n}{'' if r else ' (optional)'}" for n, _, r, _ in seats))
            event("unit_changed", {"unit": new_code})
            db.commit()
            flash(f"Saved {new_code}.")
            return redirect(url_for("manage.units"))
    seats = db.execute("SELECT * FROM unit_seats WHERE unit_code = ? ORDER BY seat_no",
                       (code,)).fetchall() if code else []
    return render_template("manage/unit_edit.html", unit=unit, seats=seats, error=error)


@bp.route("/manage/units/preset", methods=["POST"])
@login_required("admin")
def load_preset():
    db = get_db()
    name = request.form.get("preset", "")
    if name not in {p[:-5] for p in os.listdir(PRESET_DIR) if p.endswith(".json")}:
        abort(400)
    if db.execute("SELECT 1 FROM units LIMIT 1").fetchone():
        flash("Units already exist; the example is only for an empty system.")
        return redirect(url_for("manage.units"))
    with open(os.path.join(PRESET_DIR, name + ".json"), encoding="utf-8") as fh:
        p = json.load(fh)
    if not db.execute("SELECT 1 FROM ranks LIMIT 1").fetchone():
        for i, r in enumerate(p.get("ranks", []), start=1):
            db.execute("INSERT INTO ranks (name, abbrev, sort, is_officer) VALUES (?,?,?,?)",
                       (r["name"], r["abbrev"], i, r.get("is_officer", 0)))
    for i, u in enumerate(p["units"], start=1):
        db.execute("INSERT INTO units (code, label, primary_for_status, has_duty_toggle, sort) "
                   "VALUES (?,?,?,?,?)", (u["code"], u["label"], u.get("primary", 0),
                                          u.get("duty_toggle", 0), i * 10))
        for j, s in enumerate(p["seat_sets"][u["seats"]], start=1):
            db.execute("INSERT INTO unit_seats (unit_code, seat_no, name, kind, required, crew_roles) "
                       "VALUES (?,?,?,?,?,?)", (u["code"], j, s["name"], s["kind"], s["required"],
                                                s["crew_roles"]))
    audit(actor(), "preset_loaded", p["name"])
    db.commit()
    flash(f"Loaded {p['name']}: {len(p['units'])} units. Check each one's seats.")
    return redirect(url_for("manage.units"))


# ---------------------------------------------------------------- ranks

@bp.route("/manage/ranks", methods=["GET", "POST"])
@login_required("admin")
def ranks():
    db = get_db()
    if request.method == "POST":
        f = request.form
        ids, names, abbrevs, sorts = (f.getlist(k) for k in ("id", "name", "abbrev", "sort"))
        officer_ids = set(f.getlist("is_officer"))
        delete_ids = set(f.getlist("delete"))
        for rid, n, a, s in zip(ids, names, abbrevs, sorts):
            n = n.strip()
            if rid == "new":
                if n:
                    db.execute("INSERT INTO ranks (name, abbrev, sort, is_officer) VALUES (?,?,?,?)",
                               (n, a.strip(), int(s or 0), int("new" in officer_ids)))
            elif rid in delete_ids:
                db.execute("DELETE FROM ranks WHERE id = ?", (rid,))
            elif n:
                db.execute("UPDATE ranks SET name=?, abbrev=?, sort=?, is_officer=? WHERE id=?",
                           (n, a.strip(), int(s or 0), int(rid in officer_ids), rid))
        audit(actor(), "ranks_saved")
        db.commit()
        flash("Ranks saved.")
        return redirect(url_for("manage.ranks"))
    rows = db.execute("SELECT r.*, (SELECT COUNT(*) FROM members m WHERE m.rank_id = r.id) n "
                      "FROM ranks r ORDER BY sort, id").fetchall()
    return render_template("manage/ranks.html", rows=rows)


# ---------------------------------------------------------------- station

@bp.route("/manage/station", methods=["GET", "POST"])
@login_required("admin")
def station_settings():
    db = get_db()
    if request.method == "POST":
        f = request.form

        def num(k):
            try:
                return float(f.get(k))
            except (TypeError, ValueError):
                return None

        db.execute("UPDATE station SET name=?, short_name=?, timezone=?, lat=?, lon=?, "
                   "color_primary=?, color_accent=? WHERE id = 1",
                   (f.get("name", "").strip() or "Station", f.get("short_name", "").strip(),
                    f.get("timezone", "America/New_York").strip(), num("lat"), num("lon"),
                    f.get("color_primary", "#0b2545"), f.get("color_accent", "#d4a017")))
        audit(actor(), "station_saved")
        db.commit()
        flash("Station settings saved.")
        return redirect(url_for("manage.station_settings"))
    return render_template("manage/station.html")


# ---------------------------------------------------------------- users

@bp.route("/manage/users", methods=["GET", "POST"])
@login_required("admin")
def users():
    db = get_db()
    temp = None
    if request.method == "POST":
        f = request.form
        action = f.get("action")
        if action == "add":
            username = f.get("username", "").strip()
            role = f.get("role")
            if not username or role not in ROLES:
                flash("Enter a username and pick a role.")
            elif db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                flash(f"{username} already exists.")
            else:
                temp = temp_password()
                db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) "
                           "VALUES (?,?,?,?,1)", (username, generate_password_hash(temp), role,
                                                  f.get("member_id") or None))
                audit(actor(), "user_added", f"{username} ({role})")
                db.commit()
                temp = (username, temp)
        else:
            uid = int(f.get("uid", 0))
            target = db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if not target:
                abort(404)
            if target["id"] == g.user["id"] and action in ("role", "disable"):
                flash("You can't change your own role or disable yourself.")
            elif action == "role" and f.get("role") in ROLES:
                db.execute("UPDATE users SET role = ? WHERE id = ?", (f["role"], uid))
                audit(actor(), "user_role", f"{target['username']} → {f['role']}")
                flash(f"{target['username']} is now {f['role']}.")
            elif action == "member":
                db.execute("UPDATE users SET member_id = ? WHERE id = ?", (f.get("member_id") or None, uid))
                audit(actor(), "user_member_link", target["username"])
                flash(f"Saved {target['username']}'s member link.")
            elif action == "delete" and target["id"] != g.user["id"]:
                db.execute("DELETE FROM users WHERE id = ?", (uid,))
                audit(actor(), "user_deleted", target["username"])
                flash(f"Deleted login {target['username']}.")
            elif action in ("disable", "enable"):
                db.execute("UPDATE users SET active = ? WHERE id = ?", (int(action == "enable"), uid))
                audit(actor(), "user_" + action + "d", target["username"])
                flash(f"{target['username']} {'can log in again' if action == 'enable' else 'can no longer log in'}.")
            elif action == "reset":
                pw = temp_password()
                db.execute("UPDATE users SET password_hash = ?, must_change_pw = 1 WHERE id = ?",
                           (generate_password_hash(pw), uid))
                audit(actor(), "user_password_reset", target["username"])
                temp = (target["username"], pw)
            db.commit()
            if not temp:
                return redirect(_back(url_for("manage.members")))
    elif request.method == "GET":
        return redirect(url_for("manage.members"))
    if temp and _back(None):
        flash(f"Temporary password for {temp[0]}: {temp[1]} (shown once)")
        return redirect(_back(None))
    rows = db.execute("SELECT * FROM members WHERE active = 1 ORDER BY last, first").fetchall()
    return render_template("manage/members.html", **_members_ctx(rows, "active", temp=temp))


def _back(default):
    """Where a form came from (only our own member pages / Members list)."""
    nxt = request.form.get("next", "")
    return nxt if nxt.startswith("/manage/members") else default


def _no_login_members(db):
    """Active members with no login yet: (ready, skipped). Username = LOSAP number."""
    ranks = repo.ranks_by_id()
    taken = {r["username"].lower() for r in db.execute("SELECT username FROM users")}
    linked = {r["member_id"] for r in db.execute("SELECT member_id FROM users WHERE member_id IS NOT NULL")}
    ready, skipped = [], []
    for m in db.execute("SELECT * FROM members WHERE active = 1 ORDER BY last, first"):
        if m["id"] in linked:
            continue
        losap = (m["losap"] or "").strip()
        officer = bool(m["rank_id"] in ranks and ranks[m["rank_id"]]["is_officer"])
        row = {"id": m["id"], "name": repo.display_name(m, ranks), "losap": losap, "first": m["first"],
               "email": (m["email"] or "").strip(), "role": "officer" if officer else "member"}
        if not losap:
            skipped.append({**row, "why": "no LOSAP number"})
        elif losap.lower() in taken:
            skipped.append({**row, "why": f"username {losap} already used"})
        else:
            ready.append(row)
    return ready, skipped


@bp.route("/manage/users/bulk", methods=["GET", "POST"])
@login_required("admin")
def users_bulk():
    """Create a login for each picked member (username = LOSAP number, temporary password),
    then show printable slips. Passwords are shown only on that page, never stored readable."""
    db = get_db()
    ready, skipped = _no_login_members(db)
    if request.method == "POST":
        picked = {int(x) for x in request.form.getlist("member_id")}
        made, emailed, failed = [], 0, []
        by_email = request.form.get("delivery") == "email"
        from . import accounts
        for m in ready:
            if m["id"] not in picked:
                continue
            if by_email and m.get("email"):
                uid = db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) VALUES (?,?,?,?,0)",
                                 (m["losap"], generate_password_hash(secrets.token_urlsafe(24)), m["role"], m["id"])).lastrowid
                db.commit()
                ok, detail = accounts.send_link(db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone(),
                                                m["email"], m["first"])
                emailed += ok
                if not ok:
                    failed.append(f"{m['name']} ({detail})")
                continue
            pw = temp_password()
            db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) VALUES (?,?,?,?,1)",
                       (m["losap"], generate_password_hash(pw), m["role"], m["id"]))
            made.append({**m, "password": pw})
        audit(actor(), "users_bulk_created", f"{len(made) + emailed + len(failed)} logins ({emailed} emailed)")
        db.commit()
        if by_email:
            flash(f"Emailed {emailed} sign-in link{'' if emailed == 1 else 's'}."
                  + (f" Failed: {'; '.join(failed)}." if failed else "")
                  + (f" {len(made)} without an email address get a printed slip." if made else ""))
            if not made:
                return redirect(url_for("manage.members"))
        url = get_setting("public_url", "") or request.host_url.rstrip("/")
        return render_template("manage/user_slips.html", made=made, url=url, qr=_qr_svg(url + "/login"),
                               back=url_for("manage.members"))
    from . import mailer
    return render_template("manage/users_bulk.html", ready=ready, skipped=skipped, can_email=mailer.ready()[0],
                           with_email=sum(1 for m in ready if m["email"]))


@bp.route("/manage/members/<int:mid>/email-link", methods=["POST"])
@login_required("admin")
def member_email_link(mid):
    """Email this member a one-time link to set their password, plus phone setup steps."""
    from . import accounts
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    u = db.execute("SELECT * FROM users WHERE member_id = ?", (mid,)).fetchone()
    if not m or not u:
        abort(404)
    if not m["email"]:
        flash(f"Add {m['first']}'s email address first.")
    else:
        ok, detail = accounts.send_link(u, m["email"], m["first"], "welcome")
        flash(f"Sign-in email {detail.lower()}." if ok else detail)
    return redirect(url_for("manage.member_edit", mid=mid))


@bp.route("/manage/members/requests/<int:rid>", methods=["POST"])
@login_required("admin")
def signup_decide(rid):
    from . import accounts
    db = get_db()
    r = db.execute("SELECT member_id FROM signup_requests WHERE id = ?", (rid,)).fetchone()
    if request.form.get("action") == "approve":
        was_on_roster = bool(r and r["member_id"])
        flash(accounts.approve(rid))
        if r and not was_on_roster:   # new member: fill in certs, quals and fobs next
            new = db.execute("SELECT member_id FROM signup_requests WHERE id = ?", (rid,)).fetchone()
            flash("New member added. Fill in their certifications, driver quals and fobs.")
            return redirect(url_for("manage.member_edit", mid=new["member_id"]))
    else:
        flash(accounts.decline(rid))
    return redirect(url_for("manage.members"))


@bp.route("/manage/members/<int:mid>/login", methods=["POST"])
@login_required("admin")
def member_login_create(mid):
    """Give this member a login: temporary password, printable slip."""
    db = get_db()
    m = db.execute("SELECT * FROM members WHERE id = ?", (mid,)).fetchone()
    if not m:
        abort(404)
    username = request.form.get("username", "").strip()
    role = request.form.get("role")
    if db.execute("SELECT 1 FROM users WHERE member_id = ?", (mid,)).fetchone():
        flash(f"{m['first']} already has a login.")
        return redirect(url_for("manage.member_edit", mid=mid))
    if not username or role not in ROLES:
        flash("Enter a username and pick a role.")
        return redirect(url_for("manage.member_edit", mid=mid))
    if db.execute("SELECT 1 FROM users WHERE lower(username) = lower(?)", (username,)).fetchone():
        flash(f"The username {username} is already taken.")
        return redirect(url_for("manage.member_edit", mid=mid))
    if request.form.get("delivery") == "email":
        if not m["email"]:
            flash(f"Add {m['first']}'s email address first (Details), or print a slip instead.")
            return redirect(url_for("manage.member_edit", mid=mid))
        uid = db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) VALUES (?,?,?,?,0)",
                         (username, generate_password_hash(secrets.token_urlsafe(24)), role, mid)).lastrowid
        audit(actor(), "user_added", f"{username} ({role}) for {m['first']} {m['last']}")
        db.commit()
        from . import accounts
        ok, detail = accounts.send_link(db.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone(), m["email"], m["first"])
        flash(f"Login created. Sign-in email {detail.lower()}." if ok else f"Login created, but the email failed: {detail}")
        return redirect(url_for("manage.member_edit", mid=mid))
    pw = temp_password()
    db.execute("INSERT INTO users (username, password_hash, role, member_id, must_change_pw) VALUES (?,?,?,?,1)",
               (username, generate_password_hash(pw), role, mid))
    audit(actor(), "user_added", f"{username} ({role}) for {m['first']} {m['last']}")
    db.commit()
    url = get_setting("public_url", "") or request.host_url.rstrip("/")
    return render_template("manage/user_slips.html", url=url, qr=_qr_svg(url + "/login"),
                           back=url_for("manage.member_edit", mid=mid),
                           made=[{"name": repo.display_name(m, repo.ranks_by_id()), "losap": username, "role": role, "password": pw}])


@bp.route("/manage/users/<int:uid>/slip", methods=["POST"])
@login_required("admin")
def user_slip(uid):
    """Reset one person's password and print their slip."""
    db = get_db()
    u = db.execute("SELECT u.*, m.first, m.last, m.rank_id FROM users u LEFT JOIN members m ON m.id = u.member_id "
                   "WHERE u.id = ?", (uid,)).fetchone()
    if not u or u["id"] == g.user["id"]:
        abort(400)
    pw = temp_password()
    db.execute("UPDATE users SET password_hash = ?, must_change_pw = 1 WHERE id = ?", (generate_password_hash(pw), uid))
    audit(actor(), "user_password_reset", u["username"])
    db.commit()
    name = repo.display_name(u, repo.ranks_by_id()) if u["first"] else u["username"]
    url = get_setting("public_url", "") or request.host_url.rstrip("/")
    return render_template("manage/user_slips.html", url=url, qr=_qr_svg(url + "/login"),
                           back=url_for("manage.member_edit", mid=u["member_id"]) if u["member_id"] else url_for("manage.members"),
                           made=[{"name": name, "losap": u["username"], "role": u["role"], "password": pw}])


def _qr_svg(text):
    import io
    import qrcode
    import qrcode.image.svg
    buf = io.BytesIO()
    qrcode.make(text, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=1).save(buf)
    svg = buf.getvalue().decode()
    return svg[svg.find("<svg"):].replace("<svg ", '<svg style="width:100%;height:100%" ', 1)


# ---------------------------------------------------------------- import

@bp.route("/manage/import", methods=["GET", "POST"])
@login_required("admin")
def roster_import():
    db = get_db()
    url = get_setting("roster_csv_url", "")
    preview = problems = None
    units = repo.units(include_inactive=True)
    if request.method == "POST":
        f = request.form
        url = f.get("url", "").strip()
        upload = request.files.get("file")
        try:
            if upload and upload.filename:
                text = upload.read().decode("utf-8-sig")
            elif url:
                text = importer.fetch(url)
                set_setting("roster_csv_url", url)
            else:
                raise ValueError("Paste a CSV link or choose a file.")
            preview, problems = importer.parse(text)
        except Exception as e:  # network errors, bad files: show them, don't crash
            flash(f"Couldn't read the roster: {e}")
            preview = None
        if preview is not None and f.get("step") == "apply":
            added, updated, moved = importer.apply(db, preview, f.getlist("driver_units"), actor())
            event("roster_imported", {"added": added, "updated": updated})
            db.commit()
            flash(f"Import done: {added} added, {updated} updated"
                  + (f", {moved} fobs moved to a different member" if moved else "") + ".")
            return redirect(url_for("manage.members"))
        db.commit()
    existing = {r["losap"] for r in db.execute("SELECT losap FROM members WHERE losap IS NOT NULL")}
    return render_template("manage/import.html", url=url, preview=preview, problems=problems,
                           units=units, existing=existing)


# ---------------------------------------------------------------- setup: connections and access
# Each Setup page saves only its own settings. Feature on/off switches save on their own (settings_switch).

SETUP_PAGES = ("gmail", "groupme", "active911", "radio", "watchdog", "phones", "keys", "transition")
SWITCHES = {   # setting -> (label for the toast, audit action)
    "gmail_enabled": "Reading Gmail",
    "groupme_enabled": "Sending to GroupMe",
    "radio_enabled": "Reading unit status from the radio",
    "mirror_enabled": "Copying Node-RED's on-duty list",
}


@bp.route("/manage/settings/switch", methods=["POST"])
@login_required("admin")
def settings_switch():
    from .auth import check_csrf
    check_csrf()
    data = request.get_json(silent=True) or {}
    key = data.get("key")
    if key not in SWITCHES:
        abort(400)
    on = bool(data.get("on"))
    set_setting(key, "1" if on else "0")
    audit(actor(), "switch", f"{key} {'on' if on else 'off'}")
    get_db().commit()
    return jsonify(ok=True, detail=f"{SWITCHES[key]}: {'on' if on else 'off'}")


def _new_key(scope, name):
    from .api import hash_token
    db = get_db()
    raw = "wd_" + secrets.token_urlsafe(32)
    name = name.strip() or ("Station screen" if scope == "kiosk" else "Input key")
    db.execute("INSERT INTO api_tokens (name, token_hash, scope, created_by) VALUES (?,?,?,?)",
               (name, hash_token(raw), scope, actor()))
    audit(actor(), "token_created", name)
    db.commit()
    return (name, raw, scope)


def _save_setup(page, f):
    """Apply one Setup page's form. Returns (flash text, new key or None)."""
    db = get_db()
    action = f.get("action", "save")
    if action == "key_new":
        scope = "kiosk" if f.get("scope") == "kiosk" else "input"
        return None, _new_key(scope, f.get("token_name", ""))
    if action == "key_revoke":
        db.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ?", (int(f.get("tid", 0)),))
        audit(actor(), "token_revoked", f.get("tid", ""))
        db.commit()
        return "Revoked. Anything using it stops working now.", None
    if page == "gmail":
        set_setting("gmail_user", f.get("gmail_user", "").strip())
        set_setting("gmail_times_box", f.get("gmail_times_box", "").strip() or "Times")
        set_setting("gmail_clears_box", f.get("gmail_clears_box", "").strip() or "ClearTimesfromCM")
        if f.get("gmail_password", "").strip():
            set_setting("gmail_password", f["gmail_password"].replace(" ", "").strip())   # app passwords show with spaces
        if "gmail_enabled" in f:   # first-time setup form turns it on in the same step
            set_setting("gmail_enabled", "1")
        audit(actor(), "gmail_saved", f.get("gmail_user", ""))
        db.commit()
        return "Gmail settings saved. Watch Desk connects within 15 seconds.", None
    if page == "groupme":
        if "groupme_enabled" in f:
            set_setting("groupme_enabled", "1" if f.get("groupme_enabled") else "0")
        for k in ("groupme_staffing_bot", "groupme_incident_bot", "groupme_prefix"):
            if k in f:
                set_setting(k, f.get(k, "").strip())
        audit(actor(), "groupme_saved", "")
        db.commit()
        if action in ("test_staffing", "test_incident"):
            kind = "test" if action == "test_staffing" else "test_incident"
            group = "staffing" if kind == "test" else "incident"
            ok, detail = notify.send(kind, f"Watch Desk test message to the {group} group (sent by {actor()}). Ignore.", wait=True)
            return ("Sent. Check GroupMe. " if ok else "Not sent: ") + detail, None
        return "Saved.", None
    if page == "radio":
        set_setting("radio_url", f.get("radio_url", "").strip())
        set_setting("radio_quiet_min", str(max(10, int(f.get("radio_quiet_min") or 60))))
        audit(actor(), "radio_saved", "")
        db.commit()
        return "Saved.", None
    if page == "watchdog":
        set_setting("watchdog_url", f.get("watchdog_url", "").strip())
        audit(actor(), "watchdog_saved", "")
        db.commit()
        return "Saved.", None
    if page == "phones":
        url = f.get("public_url", "").strip().rstrip("/")
        if url and not url.startswith("https://"):
            return "The public address must start with https://", None
        set_setting("public_url", url)
        audit(actor(), "public_url_set", url or "(none)")
        db.commit()
        return "Saved.", None
    if page == "transition":
        if action == "roster_source":
            val = "own" if f.get("roster_source") == "own" else "mirror"
            set_setting("roster_source", val)
            audit(actor(), "roster_source", val)
            db.commit()
            return ("Watch Desk now keeps its own on-duty list. Node-RED's is only compared." if val == "own"
                    else "Watch Desk copies Node-RED's on-duty list again."), None
        set_setting("mirror_url", f.get("mirror_url", "").strip())
        set_setting("mirror_interval", str(max(5, int(f.get("mirror_interval") or 15))))
        set_setting("mirror_user", f.get("mirror_user", "").strip())
        if f.get("mirror_password"):  # blank = keep the saved one
            set_setting("mirror_password", f["mirror_password"])
        audit(actor(), "mirror_saved", "")
        db.commit()
        if action == "mirror_now":
            try:
                url = f.get("mirror_url", "").strip()
                changes = mirror.sync(db, url) if url else None
                db.commit()
                if changes is None:
                    return "Enter Node-RED's roster address first.", None
                return (f"Copied: {changes['on_duty']} on duty in Node-RED. In: {', '.join(changes['in']) or 'none'}. "
                        f"Out: {', '.join(changes['out']) or 'none'}."
                        + (f" Fob not on the roster: {', '.join(changes['unknown'])}." if changes['unknown'] else "")), None
            except Exception as e:
                return f"Couldn't reach Node-RED: {e}", None
        return "Saved.", None
    return "Saved.", None


@bp.route("/manage/setup/<page>", methods=["GET", "POST"])
@login_required("admin")
def setup(page):
    if page not in SETUP_PAGES:
        abort(404)
    new_key = None
    if request.method == "POST":
        text, new_key = _save_setup(page, request.form)
        if new_key is None:
            if text:
                flash(text)
            return redirect(url_for("manage.setup", page=page))
    return render_template(f"manage/setup_{page}.html", page=page, new_key=new_key, **_setup_ctx())


@bp.route("/manage/integrations", methods=["GET", "POST"])
@login_required("admin")
def integrations():
    """Old address. GET goes to Setup; POST still accepts the old all-in-one form (scripts, tests)."""
    if request.method == "GET":
        return redirect(url_for("manage.setup", page="gmail"))
    f = request.form
    action = f.get("action", "save")
    if action == "token_new":
        key = _new_key("kiosk" if f.get("scope") == "kiosk" else "input", f.get("token_name", ""))
        return render_template("manage/setup_keys.html", page="keys", new_key=key, **_setup_ctx())
    if action == "token_revoke":
        _save_setup("keys", {"action": "key_revoke", "tid": f.get("tid", 0)})
        return redirect(url_for("manage.setup", page="keys"))
    if action == "gmail":
        set_setting("gmail_enabled", "1" if f.get("gmail_enabled") else "0")
        flash(_save_setup("gmail", {k: v for k, v in f.items() if k != "gmail_enabled"})[0])
        return redirect(url_for("manage.setup", page="gmail"))
    if action == "roster_source":
        flash(_save_setup("transition", f)[0])
        return redirect(url_for("manage.setup", page="transition"))
    if action == "public_url":
        flash(_save_setup("phones", f)[0])
        return redirect(url_for("manage.setup", page="phones"))
    # The old single form: GroupMe + Node-RED roster + radio + watchdog together.
    set_setting("groupme_enabled", "1" if f.get("groupme_enabled") else "0")
    set_setting("mirror_enabled", "1" if f.get("mirror_enabled") else "0")
    set_setting("radio_enabled", "1" if f.get("radio_enabled") else "0")
    _save_setup("groupme", {k: f.get(k, "") for k in ("groupme_staffing_bot", "groupme_incident_bot", "groupme_prefix")})
    if "radio_url" in f:
        _save_setup("radio", f)
    if "watchdog_url" in f:
        _save_setup("watchdog", f)
    text, _ = _save_setup("transition", {**f, "action": "mirror_now" if action == "mirror_now" else "save"}) \
        if "mirror_url" in f else ("Saved.", None)
    if action in ("test_staffing", "test_incident"):
        text, _ = _save_setup("groupme", {"action": action})
    flash(text)
    return redirect(url_for("manage.setup", page="groupme"))


def _setup_ctx():
    from . import radio as radio_mod, clock as clock_mod, gmail as gmail_mod
    import time as _time
    g = lambda k, d="": get_setting(k, d)
    heard = float(g("radio_last_heard", "0") or 0)
    wl = get_db().execute("SELECT ts, payload FROM events WHERE type = 'watchdog' ORDER BY id DESC LIMIT 1").fetchone()
    a911 = get_db().execute("SELECT MAX(a911_at) t, COUNT(*) n FROM calls WHERE a911_at IS NOT NULL "
                            "AND a911_at > datetime('now', '-30 days')").fetchone()
    cad = get_db().execute("SELECT MAX(cad_at) t, COUNT(*) n FROM calls WHERE cad_at IS NOT NULL "
                           "AND cad_at > datetime('now', '-30 days')").fetchone()
    tokens = get_db().execute("SELECT * FROM api_tokens WHERE revoked = 0 ORDER BY id").fetchall()
    d = get_db().execute("SELECT COUNT(*) n, COUNT(DISTINCT user_id) u FROM devices").fetchone()
    url = g("public_url")
    pushes = []
    for e in get_db().execute("SELECT e.payload, u.username, d.label FROM events e "
                              "LEFT JOIN devices d ON d.id = json_extract(e.payload, '$.device_id') "
                              "LEFT JOIN users u ON u.id = d.user_id WHERE e.type = 'push' ORDER BY e.id DESC LIMIT 25"):
        p = json.loads(e["payload"])
        pushes.append({**p, "who": e["username"] or "removed phone", "phone": e["label"] or ""})
    return {
        "pushes": pushes,
        "gmail": {**gmail_mod.config(), "status": gmail_mod.status()},
        "gm": notify.groupme_config(),
        "radio": {"enabled": g("radio_enabled", "0") == "1", "url": g("radio_url", "http://192.168.1.111:5050/api/unit_status"),
                  "quiet_min": g("radio_quiet_min", "60"), "error": g("radio_last_error"), "health": radio_mod.health(),
                  "heard": f"{int((_time.time() - heard) // 60)} min ago" if heard else ""},
        "watchdog": {"url": g("watchdog_url"),
                     "last": {"ts": wl["ts"], "text": json.loads(wl["payload"]).get("text", "")} if wl else None},
        "a911": {"last": a911["t"], "n": a911["n"], "cad_last": cad["t"], "cad_n": cad["n"]},
        "phone": {"public_url": url, "qr": _qr_svg(url + "/me/notifications") if url else "",
                  "signup_qr": _qr_svg(url + "/signup") if url else "", "devices": d["n"], "users": d["u"]},
        "input_keys": [t for t in tokens if t["scope"] != "kiosk"],
        "kiosk_keys": [t for t in tokens if t["scope"] == "kiosk"],
        "roster": {"mode": clock_mod.mode(), "timeclock": json.loads(g("timeclock_last") or "null"),
                   "diff": json.loads(g("mirror_diff") or "null")},
        "mir": {"enabled": g("mirror_enabled", "0") == "1", "url": g("mirror_url", "http://192.168.1.130:1880/api/ops/roster"),
                "interval": g("mirror_interval", "15"), "user": g("mirror_user"), "has_password": bool(g("mirror_password")),
                "last_ok": g("mirror_last_ok"), "last_error": g("mirror_last_error"), "push_last": g("push_last")},
    }


# ---------------------------------------------------------------- audit

@bp.route("/manage/audit")
@login_required("admin")
def audit_log():
    rows = get_db().execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300").fetchall()
    return render_template("manage/audit.html", rows=rows)


@bp.app_template_filter("state_label")
def state_label(state):
    return STATE_LABELS.get(state, state)
