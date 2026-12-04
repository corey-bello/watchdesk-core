"""Reads from the database into the plain objects staffing.py works on."""
from .db import get_db
from .staffing import Person, Seat, Unit


def display_name(row, ranks_by_id=None):
    """'Lt. J. Mcgillin' style name."""
    rank = ""
    if ranks_by_id and row["rank_id"] in ranks_by_id:
        rank = ranks_by_id[row["rank_id"]]["abbrev"]
    name = f"{row['first'][:1]}. {row['last']}" if row["first"] else row["last"]
    return f"{rank} {name}".strip()


def ranks_by_id():
    return {r["id"]: r for r in get_db().execute("SELECT * FROM ranks")}


def quals_by_member():
    out = {}
    for r in get_db().execute("SELECT member_id, unit_code FROM driver_quals"):
        out.setdefault(r["member_id"], set()).add(r["unit_code"])
    return out


def people(member_ids=None):
    """Person objects for the given members (default: everyone on duty)."""
    db = get_db()
    if member_ids is None:
        rows = db.execute(
            "SELECT m.* FROM members m JOIN on_duty d ON d.member_id = m.id WHERE m.active = 1"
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


def units(include_inactive=False):
    db = get_db()
    seats = {}
    for s in db.execute("SELECT * FROM unit_seats ORDER BY unit_code, seat_no"):
        seats.setdefault(s["unit_code"], []).append(
            Seat(s["name"], s["kind"], bool(s["required"]), s["crew_roles"])
        )
    q = "SELECT * FROM units" + ("" if include_inactive else " WHERE active = 1") + " ORDER BY sort, code"
    out = {r["unit"]: r["status"] for r in db.execute(
        "SELECT unit, status FROM unit_status WHERE status IN ('alerted','enroute','on_scene')")}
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
