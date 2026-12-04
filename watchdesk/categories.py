"""Call categories: which units make us direct on a call type, and with how big a crew.

Rules (decision log 2026-12-03):
  - Only units actually alerted are checked, plus substitutes the category allows
    (e.g. SU448 may go in place of an alerted E441 on a medical).
  - Order: listed units in the category's order, then other alerted units in the
    order the alert names them, then substitutes.
  - Crew: unit override on the category, else the category's default crew size,
    else the unit's standard crew (its required seats).
"""
from dataclasses import replace

from .db import get_db
from .staffing import Seat


def match(code):
    """Category row for a call type code: exact code, else longest prefix, else Default."""
    db = get_db()
    code = (code or "").upper()
    row = db.execute(
        "SELECT c.* FROM category_codes cc JOIN categories c ON c.id = cc.category_id "
        "WHERE cc.code = ? AND c.active = 1", (code,)).fetchone()
    if row:
        return row, "code"
    best = None
    for p in db.execute("SELECT p.prefix, c.* FROM category_prefixes p JOIN categories c "
                        "ON c.id = p.category_id WHERE c.active = 1"):
        if code.startswith(p["prefix"].upper()) and (best is None or len(p["prefix"]) > len(best["prefix"])):
            best = p
    if best:
        return best, "prefix"
    return db.execute("SELECT * FROM categories WHERE is_default = 1 AND active = 1 LIMIT 1").fetchone(), "default"


def crew_seats(size):
    size = max(1, int(size))
    return (Seat("Driver", "driver"),) + tuple(Seat("Crew", "crew", True, "any") for _ in range(size - 1))


def plan(category, alerted, units):
    """Ordered list of (Unit with the crew for this call, crew_size or None, why)."""
    by_code = {u.code: u for u in units}
    listed = []
    if category is not None:
        listed = get_db().execute(
            "SELECT * FROM category_units WHERE category_id = ? ORDER BY rank_order, unit_code",
            (category["id"],)).fetchall()
    default_crew = category["default_crew"] if category is not None else None

    def with_crew(code, size):
        u = by_code[code]
        return (replace(u, seats=crew_seats(size)), size) if size else (u, None)

    out, seen = [], set()
    for row in listed:  # listed units that were alerted, in category order
        c = row["unit_code"]
        if c in alerted and c in by_code and c not in seen:
            out.append(with_crew(c, row["crew_size"] or default_crew) + ("alerted",))
            seen.add(c)
    for c in alerted:  # other alerted units, in alert order
        if c in by_code and c not in seen:
            out.append(with_crew(c, default_crew) + ("alerted",))
            seen.add(c)
    for row in listed:  # substitutes, only if something was alerted
        c = row["unit_code"]
        if alerted and row["substitute"] and c in by_code and c not in seen:
            out.append(with_crew(c, row["crew_size"] or default_crew) + ("substitute",))
            seen.add(c)
    return out


def unassigned_codes():
    """Call type codes seen on calls that only reach the Default category."""
    db = get_db()
    codes = [r["code"] for r in db.execute(
        "SELECT code, COUNT(*) n FROM calls WHERE code != '' GROUP BY code ORDER BY n DESC")]
    return [c for c in codes if match(c)[1] == "default"]
