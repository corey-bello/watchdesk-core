"""Active911 alerts in, dispatch check out (message 1; the math lives in crews.py)."""
import json
import time
import re

from . import notify, repo
from .db import get_db
from .staffing import assign, unit_state

STATE_WAIT = {
    "needs_driver": "a driver for {u}",
    "needs_crew": "crew for {u}",
    "needs_driver_and_crew": "a driver and crew for {u}",
    "off_duty": "{u} (off duty)",
    "alerted": "{u} (on another call)",
    "enroute": "{u} (on another call)",
    "on_scene": "{u} (on another call)",
}


def parse_alert(body):
    """Pull the fields we use out of an Active911 webhook body."""
    alert = (body or {}).get("alert") or {}
    nm = alert.get("normalized_message") or {}
    desc = (nm.get("description") or "").strip()
    box = nm.get("map_code") or None
    if not box:
        m = re.search(r"\b(\d{1,3}-\d{1,3})\b", desc)
        box = m.group(1) if m else None

    def num(v):
        try:
            f = float(v)
            return f if f != 0 else None
        except (TypeError, ValueError):
            return None

    # The dispatch email Active911 parses carries the CAD ID ("ID: F1201-263350132") and the
    # dispatch time ("DATE: 12-01-26" / "TIME: 10:05:52"). Find them anywhere in the payload.
    blob = json.dumps(body or {})
    cad = re.search(r"\b[A-Z]\d{4}-(\d{6,})\b", blob)
    t = re.search(r"TIME:\s*(\d{1,2}:\d{2}:\d{2})", blob)
    dte = re.search(r"DATE:\s*(\d{1,2})-(\d{1,2})-(\d{2})", blob)
    dispatched = nm.get("received") or None
    if t and dte:
        mo, dy, yr = dte.groups()
        dispatched = f"20{yr}-{int(mo):02d}-{int(dy):02d} {t.group(1)}"
    return {
        "cad": cad.group(1) if cad else None,
        "a911_id": str(alert.get("id") or ""),
        "description": desc,
        "code": re.split(r"[\s\-]+", desc, maxsplit=1)[0].upper() if desc else "",
        "box": box,
        "address": nm.get("address") or "",
        "city": nm.get("city") or "",
        "lat": num(nm.get("lat")),
        "lon": num(nm.get("lon")),
        "units_raw": nm.get("units") or "",
        "dispatched": dispatched,
    }


def our_units_in(units_raw, codes):
    """Match the alert's units text against our unit codes.

    Accepts exact codes ("E441", "ATV44") and bare numbers ("441", or "Engine 441").
    Station tones like "STA44A" and other companies' units ("A855") never match.
    """
    found = []
    by_digits = {}
    for c in codes:
        d = re.sub(r"\D", "", c)
        if d:
            by_digits.setdefault(d, []).append(c)
    for token in re.split(r"[\s,/;]+", str(units_raw or "")):
        t = token.strip().upper()
        if not t:
            continue
        match = None
        if t in codes:
            match = t
        elif t.isdigit() and len(by_digits.get(t, [])) == 1:
            match = by_digits[t][0]
        if match and match not in found:
            found.append(match)
    return found


def ghost_units_in(units_raw, codes):
    """Ghost tones: "G" + one of our exact codes ("GS442") means that unit is off duty in CAD but
    this is its first-due call. Other companies' ghosts (GE494) don't match."""
    found = []
    for token in re.split(r"[\s,/;]+", str(units_raw or "")):
        t = token.strip().upper()
        if len(t) > 1 and t[0] == "G" and t[1:] in codes and t[1:] not in found:
            found.append(t[1:])
    return found


def dispatch_check(alerted, units=None, people=None, short_name="Station", category=None, code=""):
    """Message 1 (see crews.dispatch_check): "Hereford's Direct" / "Hereford's received · waiting on …"."""
    from . import crews
    return crews.dispatch_check(get_db(), {"code": code}, alerted, short_name)


def handle(body, source="active911"):
    """Store the call, run the dispatch check, post to the incident group.
    source: active911 | cad_email | test (timing only). Returns (call_id, created, text)."""
    db = get_db()
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    at_col = {"active911": "a911_at", "cad_email": "cad_at"}.get(source)
    a = parse_alert(body)
    if not a["description"]:
        return None, False, "no description (not a call)"
    if a["a911_id"]:
        row = db.execute("SELECT id, check_text FROM calls WHERE a911_id = ?", (a["a911_id"],)).fetchone()
        if row:
            return row["id"], False, row["check_text"]  # Active911 resends; only act once
    if a["cad"]:
        # Same call already in from the other source (CAD email vs Active911): only act once.
        row = db.execute("SELECT * FROM calls WHERE cad = ? "
                         "AND received_at > datetime('now', '-1 day')", (a["cad"],)).fetchone()
        if row:
            if a["a911_id"] and not row["a911_id"]:
                db.execute("UPDATE calls SET a911_id = ? WHERE id = ?", (a["a911_id"], row["id"]))
            if at_col and not row[at_col]:
                db.execute(f"UPDATE calls SET {at_col} = ? WHERE id = ?", (now, row["id"]))
            db.commit()
            return row["id"], False, row["check_text"]

    codes = [u.code for u in repo.units(raw=True)]
    alerted = our_units_in(a["units_raw"], codes)
    ghosts = [g for g in ghost_units_in(a["units_raw"], codes) if g not in alerted]
    if source != "test" and (alerted or ghosts):
        from . import crews as _crews
        _crews.end_test_runs(db, alerted + ghosts, "replaced by a real call")   # a real page beats a test call
    station = db.execute("SELECT name, short_name FROM station WHERE id = 1").fetchone()
    short = (station["name"].split()[0] if station and station["name"] else "Station")
    from . import categories, crews
    category, _how = categories.match(a["code"])
    where = " · ".join(x for x in (a["box"] and f"Box {a['box']}", a["description"], a["address"]) if x)
    if alerted:
        check, text = crews.dispatch_check(db, {"code": a["code"]}, alerted, short)
        if ghosts:
            text += " · 👻 " + ", ".join(ghosts) + " ghost toned"
        text = f"{text}\n{where}"
    elif ghosts:
        # First due but off duty in CAD: could the people in station put it in service and take it?
        check, _t = crews.dispatch_check(db, {"code": a["code"]}, ghosts, short, ignore_duty=True)
        check["ghost"] = ghosts
        g = ", ".join(ghosts)
        text = (f"👻 Ghost tone · {g} first due (off duty in CAD) · "
                + ("we can staff it" if check["direct"] else f"can't staff it · {crews.left_in_station(crews.snapshot(db))} in station"))
        text = f"{text}\n{where}"
    else:
        check, text = {"direct": None, "results": []}, ""

    cid = db.execute(
        "INSERT INTO calls (a911_id, dispatched, code, description, box, address, city, lat, lon, "
        "units_raw, our_units, check_text, check_json, raw, category_id, cad, source, received_at, ghost_units) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (a["a911_id"] or None, a["dispatched"], a["code"], a["description"], a["box"], a["address"],
         a["city"], a["lat"], a["lon"], a["units_raw"], json.dumps(alerted), text,
         json.dumps(check), json.dumps(body)[:200000],
         category["id"] if category is not None else None, a["cad"], source, now, json.dumps(ghosts))).lastrowid
    if at_col:
        db.execute(f"UPDATE calls SET {at_col} = ? WHERE id = ?", (now, cid))
    db.execute("INSERT INTO events (type, payload) VALUES ('call', ?)",
               (json.dumps({"call_id": cid, "units": alerted, "ghost": ghosts, "direct": check.get("direct")}),))
    if text:
        notify.send("dispatch", text)
    db.commit()
    if alerted:
        # A unit already out that this page names has been picked up for this call.
        call = db.execute("SELECT * FROM calls WHERE id = ?", (cid,)).fetchone()
        for u in alerted:
            if crews.run_for(db, u) is not None:
                crews.start(u, call, "system")
        crews.recompute()
    return cid, True, text


def from_cad_email(text):
    """Turn a CAD page email ("BOX: ... CALL: ... UNIT: ... ID: F1201-263350132")
    into the same shape as an Active911 body, so both sources share one path."""
    def grab(label):
        m = re.search(rf"(?:^|\s){label}:\s*(.*?)(?=\s+[A-Z]{{2,5}}:|$)", text, re.S)
        return m.group(1).strip() if m else ""
    gps = re.search(r"GPS:\s*([-\d.]+)\s*,\s*([-\d.]+)", text)
    addr = re.sub(r"^Addr:", "", grab("ADDR")).strip()
    return {"source": "cad_email", "alert": {"normalized_message": {
        "description": grab("CALL"),
        "map_code": grab("BOX") or None,
        "address": addr,
        "units": grab("UNIT"),
        "lat": gps.group(1) if gps else None,
        "lon": gps.group(2) if gps else None,
        "details": text,
    }}}


def response_checks(now=None):
    """Post a response check for each alerted unit that hasn't gone enroute by
    3:00 after dispatch (time on the page). Once per unit per call."""
    import time as _time
    from .live import dispatch_epoch
    from .db import get_setting
    db = get_db()
    now = now or _time.time()
    secs = int(get_setting("response_check_seconds", "180") or 180)
    st = db.execute("SELECT timezone FROM station WHERE id = 1").fetchone()
    tz = st["timezone"] if st else "America/New_York"
    posted = 0
    for c in db.execute("SELECT * FROM calls WHERE our_units != '[]' AND received_at > datetime('now', '-30 minutes')"):
        t0 = dispatch_epoch(c, tz)
        if now - t0 < secs or now - t0 > secs + 600:
            continue
        if db.execute("SELECT 1 FROM unit_runs WHERE call_id = ?", (c["id"],)).fetchone():
            continue   # a unit went on this call (it may not be the one alerted)
        for u in json.loads(c["our_units"] or "[]"):
            done = db.execute("SELECT 1 FROM events WHERE type = 'response_check' AND payload = ?",
                              (json.dumps({"call_id": c["id"], "unit": u}),)).fetchone()
            went = db.execute("SELECT 1 FROM unit_events WHERE unit = ? AND status IN ('enroute','on_scene') "
                              "AND (call_id = ? OR ts >= ?)", (u, c["id"], c["received_at"])).fetchone()
            cleared = db.execute("SELECT 1 FROM unit_clears WHERE call_id = ? AND unit = ?", (c["id"], u)).fetchone()
            if done or went or cleared:
                continue
            db.execute("INSERT INTO events (type, payload) VALUES ('response_check', ?)",
                       (json.dumps({"call_id": c["id"], "unit": u}),))
            where = " · ".join(x for x in (c["code"], c["address"]) if x)
            m, s = divmod(secs, 60)
            notify.send("response_check", f"⏱ Response check · {u} not enroute · {m}:{s:02d} since dispatch · {where}")
            posted += 1
    db.commit()
    return posted
