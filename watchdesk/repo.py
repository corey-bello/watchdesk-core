"""Reads from the database into the plain objects staffing.py works on."""
from .db import get_db
from .staffing import Person, Seat, Unit


def display_name(row, ranks_by_id=None, short=False):
    """'Lt. John Mcgillin' (full, used everywhere) or 'Lt. J. Mcgillin' (short)."""
    rank = ""
    if ranks_by_id and row["rank_id"] in ranks_by_id:
        rank = ranks_by_id[row["rank_id"]]["abbrev"]
    first, last = (row["first"] or "").strip(), (row["last"] or "").strip()
    if short and first:
        name = f"{first[:1]}. {last}"
    else:
        name = f"{first} {last}".strip()
    return f"{rank} {name}".strip()


def short_names(rows, ranks_by_id=None):
    """Dashboard names: 'F. Last', but when two people on screen would look the same,
    use two letters of the first name ('Ch. Lang' / 'Ge. Lang'), then the full first name."""
    def key(r, n):
        f = (r["first"] or "").strip()
        return (f[:n].lower() if n else f.lower(), (r["last"] or "").strip().lower())
    out = {}
    for r in rows:
        f, last = (r["first"] or "").strip(), (r["last"] or "").strip()
        n1 = [x for x in rows if key(x, 1) == key(r, 1)]
        if len(n1) <= 1 or not f:
            name = f"{f[:1]}. {last}" if f else last
        elif len([x for x in rows if key(x, 2) == key(r, 2)]) <= 1:
            name = f"{f[:2]}. {last}"
        else:
            name = f"{f} {last}"
        rank = ranks_by_id[r["rank_id"]]["abbrev"] if ranks_by_id and r["rank_id"] in ranks_by_id else ""
        out[r["id"]] = f"{rank} {name}".strip()
    return out


def ranks_by_id():
    return {r["id"]: r for r in get_db().execute("SELECT * FROM ranks")}


def quals_by_member():
    out = {}
    for r in get_db().execute("SELECT member_id, unit_code FROM driver_quals"):
        out.setdefault(r["member_id"], set()).add(r["unit_code"])
    return out


def people(member_ids=None, keep_riders_of=()):
    """Person objects for the given members (default: everyone on duty and in station,
    i.e. not riding a unit). keep_riders_of: units whose riders still count (a new call's own units)."""
    db = get_db()
    if member_ids is None:
        marks = ",".join("?" * len(keep_riders_of)) if keep_riders_of else "''"
        rows = db.execute(
            "SELECT m.* FROM members m JOIN on_duty d ON d.member_id = m.id WHERE m.active = 1 "
            f"AND m.id NOT IN (SELECT member_id FROM assignments WHERE unit_code != '_station' AND unit_code NOT IN ({marks}))",
            list(keep_riders_of)
        ).fetchall()
    else:
        ids = [int(i) for i in member_ids]
        if not ids:
            return []
        rows = db.execute(
            f"SELECT * FROM members WHERE id IN ({','.join('?' * len(ids))})", ids
        ).fetchall()
    quals = quals_by_member()
    ranks = ranks_by_id()
    return [
        Person(
            id=r["id"],
            name=display_name(r, ranks),
            is_ff=bool(r["is_ff"]),
            is_emt=bool(r["is_emt"]),
            quals=frozenset(quals.get(r["id"], ())),
        )
        for r in rows
    ]


def units(include_inactive=False, raw=False, this_call_a911=None):
    """raw=True: duty status only (ignores units out on calls)."""
    db = get_db()
    seats = {}
    for s in db.execute("SELECT * FROM unit_seats ORDER BY unit_code, seat_no"):
        seats.setdefault(s["unit_code"], []).append(
            Seat(s["name"], s["kind"], bool(s["required"]), s["crew_roles"])
        )
    q = "SELECT * FROM units" + ("" if include_inactive else " WHERE active = 1") + " ORDER BY sort, code"
    out = {}
    if not raw:
        from .crews import units_out
        out = {u: st for u, st, _c, _k in units_out(db, this_call_a911)}
    return [
        Unit(
            code=u["code"],
            seats=tuple(seats.get(u["code"], ())),
            primary=bool(u["primary_for_status"]),
            in_service=u["duty_status"] == "on_duty" and u["code"] not in out,
            out=out.get(u["code"], ""),
        )
        for u in db.execute(q)
    ]


def unit_status_map():
    return {r["unit"]: r["status"] for r in get_db().execute("SELECT unit, status FROM unit_status")}


def riding():
    """{member_id: unit_code} for everyone committed to a unit that's out."""
    return {r["member_id"]: r["unit_code"] for r in get_db().execute(
        "SELECT member_id, unit_code FROM assignments WHERE unit_code != '_station'")}
