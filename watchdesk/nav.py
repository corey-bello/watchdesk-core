"""Navigation: one place that defines the sections and their pages.

Top level (top bar on desktop, tab bar on phones): Live · Calls · People · Setup.
Each section's pages show in the side nav (desktop) or a scrolling chip row (phones).
A page belongs to the section whose item matches its endpoint (and, for Setup, its page name).
"""
from flask import request

ROLES = ["viewer", "member", "officer", "admin"]

# (group or None, label, endpoint, url kwargs, min role, extra endpoints that light this item up)
SECTIONS = [
    ("calls", "Calls", "viewer", [
        (None, "All calls", "history.page", {}, "viewer", ["history.call"]),
        (None, "Dispatch log", "manage.calls_list", {}, "viewer", []),
    ]),
    ("people", "People", "viewer", [
        (None, "On duty", "manage.staffing", {}, "viewer", []),
        (None, "Members", "manage.members", {}, "officer", ["manage.member_edit"]),
        (None, "Logins", "manage.users", {}, "admin", ["manage.users_bulk", "manage.user_slip"]),
        (None, "Ranks", "manage.ranks", {}, "admin", []),
        (None, "Import roster", "manage.roster_import", {}, "admin", []),
    ]),
    ("setup", "Setup", "officer", [
        ("Station", "Station", "manage.station_settings", {}, "admin", []),
        ("Station", "Units", "manage.units", {}, "officer", ["manage.unit_edit"]),
        ("Station", "Call types", "manage.categories_list", {}, "officer", ["manage.category_edit"]),
        ("Connections", "Gmail", "manage.setup", {"page": "gmail"}, "admin", []),
        ("Connections", "GroupMe", "manage.setup", {"page": "groupme"}, "admin", []),
        ("Connections", "Active911", "manage.setup", {"page": "active911"}, "admin", []),
        ("Connections", "Radio", "manage.setup", {"page": "radio"}, "admin", []),
        ("Connections", "Server watchdog", "manage.setup", {"page": "watchdog"}, "admin", []),
        ("Access", "Phones and screens", "manage.setup", {"page": "phones"}, "admin", []),
        ("Access", "Access keys", "manage.setup", {"page": "keys"}, "admin", []),
        ("Temporary", "Transition", "manage.setup", {"page": "transition"}, "admin", ["history.parity"]),
        ("Records", "Audit log", "manage.audit_log", {}, "admin", []),
    ]),
]


def _rank(role):
    return ROLES.index(role) if role in ROLES else -1


def build(user):
    """Nav for this user and request: top sections and the current section's items."""
    if not user:
        return {"sections": [], "current": None, "pages": []}
    ep = request.endpoint or ""
    args = request.view_args or {}
    mine = _rank(user["role"])
    sections, current, items = [], None, []
    for key, label, min_role, entries in SECTIONS:
        visible = [e for e in entries if mine >= _rank(e[4])]
        if mine < _rank(min_role) or not visible:
            continue
        rows, active = [], False
        for group, ilabel, iep, kw, _r, extra in visible:
            on = (ep == iep and all(args.get(k) == v for k, v in kw.items())) or ep in extra
            active = active or on
            rows.append({"group": group, "label": ilabel, "endpoint": iep, "kw": kw, "on": on})
        first = rows[0]
        sections.append({"key": key, "label": label, "endpoint": first["endpoint"], "kw": first["kw"], "on": active})
        if active:
            current, items = key, rows
    return {"sections": sections, "current": current, "pages": items}
