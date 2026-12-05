"""Roster import from a CSV (a published Google Sheet link or an uploaded file).

Expected columns, in this order, with a header row:
  last name, first name, LOSAP, key fob code, FF (1/0), Driver (1/0), EMT (1/0), Officer (1/0), Email (optional)

One row per key fob: a member with two fobs appears on two rows with the same
LOSAP. Members are matched by LOSAP, so running the import again updates
people instead of duplicating them. Nobody is ever deleted by an import.
"""
import csv
import io
import urllib.request

FLAG_TRUE = {"1", "y", "yes", "true", "x"}


def fetch(url, timeout=20):
    if not url.startswith("https://"):
        raise ValueError("Use an https:// link.")
    req = urllib.request.Request(url, headers={"User-Agent": "watchdesk"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8-sig")


def parse(text):
    """Returns (members, problems). members: list of dicts keyed by LOSAP."""
    rows = list(csv.reader(io.StringIO(text)))
    members, problems = {}, []
    header = [h.strip().lower() for h in (rows[0] if rows else [])]
    email_col = header.index("email") if "email" in header else 8
    for n, cols in enumerate(rows[1:], start=2):
        cols = [c.strip() for c in cols] + [""] * 9
        last, first, losap, fob = cols[0], cols[1], cols[2], cols[3]
        if not any(cols[:4]):
            continue
        if not losap:
            problems.append(f"Row {n}: no LOSAP number, skipped ({first} {last})")
            continue
        flag = lambda v: v.lower() in FLAG_TRUE
        m = members.get(losap)
        if m is None:
            if not first or first == "." or not last:
                # Spare fob rows sometimes have no name; keep the fob if we know the person.
                problems.append(f"Row {n}: no name for LOSAP {losap}, skipped")
                continue
            m = members[losap] = {
                "losap": losap, "first": first, "last": last, "fobs": [],
                "is_ff": flag(cols[4]), "is_driver": flag(cols[5]),
                "is_emt": flag(cols[6]), "is_officer": flag(cols[7]),
                "email": cols[email_col] if email_col < len(cols) and "@" in cols[email_col] else "",
            }
        if fob and fob not in m["fobs"]:
            m["fobs"].append(fob)
    return list(members.values()), problems


def apply(db, members, driver_units, actor):
    """Write parsed members. driver_units: unit codes to give anyone flagged Driver
    who has no quals yet (existing quals are never changed by an import)."""
    added = updated = fobs_moved = 0
    for m in members:
        row = db.execute("SELECT id FROM members WHERE losap = ?", (m["losap"],)).fetchone()
        if row:
            mid = row["id"]
            db.execute(
                "UPDATE members SET first = ?, last = ?, is_ff = ?, is_emt = ?, email = COALESCE(NULLIF(?, ''), email) WHERE id = ?",
                (m["first"], m["last"], int(m["is_ff"]), int(m["is_emt"]), m.get("email", ""), mid),
            )
            updated += 1
        else:
            mid = db.execute(
                "INSERT INTO members (losap, first, last, is_ff, is_emt, email) VALUES (?, ?, ?, ?, ?, ?)",
                (m["losap"], m["first"], m["last"], int(m["is_ff"]), int(m["is_emt"]), m.get("email") or None),
            ).lastrowid
            added += 1
        for fob in m["fobs"]:
            owner = db.execute("SELECT member_id FROM fobs WHERE key_code = ?", (fob,)).fetchone()
            if owner and owner["member_id"] != mid:
                fobs_moved += 1
            db.execute(
                "INSERT INTO fobs (key_code, member_id) VALUES (?, ?) "
                "ON CONFLICT(key_code) DO UPDATE SET member_id = excluded.member_id",
                (fob, mid),
            )
        has_quals = db.execute("SELECT 1 FROM driver_quals WHERE member_id = ?", (mid,)).fetchone()
        if m["is_driver"] and not has_quals:
            for code in driver_units:
                db.execute(
                    "INSERT OR IGNORE INTO driver_quals (member_id, unit_code) VALUES (?, ?)",
                    (mid, code),
                )
    db.execute(
        "INSERT INTO audit_log (actor, action, detail) VALUES (?, 'roster_import', ?)",
        (actor, f"{added} added, {updated} updated, {fobs_moved} fobs reassigned"),
    )
    return added, updated, fobs_moved
