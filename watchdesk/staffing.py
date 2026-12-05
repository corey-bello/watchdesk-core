"""Unit-aware staffing.

One set of rules, used by the status band, the unit strip, and (later) the
dispatch check and standby status. Pure functions: no database, no Flask,
so they can be tested on their own (see tests/test_staffing.py).

A unit is staffed when every *required* seat can be filled by a *different*
person from the pool:
  - a driver seat needs someone with a driver qual on that unit
  - a crew seat needs someone matching the seat's crew_roles

Filling seats with distinct people is a bipartite matching problem (seats on
one side, people on the other), solved here with simple augmenting paths.
That also answers "can E441 and S442 both go at once" exactly: put both
units' seats in one matching.
"""
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Person:
    id: int
    name: str = ""
    is_ff: bool = False
    is_emt: bool = False
    quals: frozenset = field(default_factory=frozenset)  # unit codes they can drive


@dataclass(frozen=True)
class Seat:
    name: str
    kind: str  # driver | crew
    required: bool = True
    crew_roles: str = "any"  # ff | emt | ff_or_emt | any


@dataclass(frozen=True)
class Unit:
    code: str
    seats: tuple
    primary: bool = False
    in_service: bool = True  # on duty and in station (not off duty, OOS or out on a call)
    out: str = ""            # alerted | enroute | on_scene when out on a call


def seat_ok(person, seat, unit_code):
    if seat.kind == "driver":
        return unit_code in person.quals
    roles = seat.crew_roles
    if roles == "ff":
        return person.is_ff
    if roles == "emt":
        return person.is_emt
    if roles == "ff_or_emt":
        return person.is_ff or person.is_emt
    return True


def _match(slots, people, partial=False):
    """slots: list of (unit_code, Seat). Returns {slot_index: person} or None.
    partial=True: fill as many seats as possible instead of giving up (for seat dots)."""
    owner = {}  # person.id -> slot index

    def try_slot(i, seen):
        code, seat = slots[i]
        for p in people:
            if p.id in seen or not seat_ok(p, seat, code):
                continue
            seen.add(p.id)
            if p.id not in owner or try_slot(owner[p.id], seen):
                owner[p.id] = i
                return True
        return False

    # Hardest seats first (fewest eligible people) keeps the search short.
    order = sorted(
        range(len(slots)),
        key=lambda i: sum(seat_ok(p, slots[i][1], slots[i][0]) for p in people),
    )
    for i in order:
        if not try_slot(i, set()) and not partial:
            return None
    by_id = {p.id: p for p in people}
    return {i: by_id[pid] for pid, i in owner.items()}


def required_slots(unit):
    return [(unit.code, s) for s in unit.seats if s.required]


def assign(units, people):
    """Fill the required seats of all given units at once, each person once.

    Returns {unit_code: [(seat_name, person), ...]} or None if impossible.
    """
    slots = [slot for u in units for slot in required_slots(u)]
    if not slots:
        return {u.code: [] for u in units}
    result = _match(slots, list(people))
    if result is None:
        return None
    out = {u.code: [] for u in units}
    for i, person in sorted(result.items()):
        code, seat = slots[i]
        out[code].append((seat.name, person))
    return out


def seat_dots(unit, people):
    """The unit's required seats, driver first, each marked filled if the people in station
    could sit there with this unit going alone. [{"kind": "driver"|"crew", "name", "filled"}]."""
    slots = required_slots(unit)
    filled = _match(slots, list(people), partial=True) if slots else {}
    dots = [{"kind": seat.kind, "name": seat.name, "filled": i in filled} for i, (_c, seat) in enumerate(slots)]
    return sorted(dots, key=lambda d: (d["kind"] != "driver", not d["filled"]))


def unit_state(unit, people):
    """Staffed / Needs driver / Needs crew / Needs driver and crew, for one unit alone."""
    if assign([unit], people) is not None:
        return "staffed"
    has_driver = any(unit.code in p.quals for p in people)
    crew_only = Unit(unit.code, tuple(s for s in unit.seats if s.kind == "crew"))
    crew_ok = assign([crew_only], people) is not None
    if not has_driver and crew_ok:
        return "needs_driver"
    if not has_driver:
        return "needs_driver_and_crew"
    return "needs_crew"


STATE_LABELS = {
    "staffed": "Staffed",
    "needs_driver": "Needs driver",
    "needs_crew": "Needs crew",
    "needs_driver_and_crew": "Needs driver + crew",
    "off_duty": "Off duty",
    "alerted": "Alerted",
    "enroute": "Enroute",
    "on_scene": "On scene",
}


def station_status(units, people, riding=None):
    """Status band + unit strip.

    band:  RED     nobody in station
           YELLOW  no primary unit can be staffed
           GREEN   one primary at a time ("Staffed: E441 or S442")
           BLUE    all in-service primaries at once ("Staffed: E441 and S442"), needs 2+
    """
    people = list(people)
    strip = []
    for u in units:
        state = u.out or (unit_state(u, people) if u.in_service else "off_duty")
        strip.append({"unit": u.code, "state": state, "label": STATE_LABELS[state], "primary": u.primary,
                      "seats": seat_dots(u, people) if u.in_service and not u.out else []})

    staffed = {s["unit"] for s in strip if s["state"] == "staffed"}
    primaries = [u for u in units if u.primary and u.in_service]
    staffed_primaries = [u.code for u in primaries if u.code in staffed]
    others = [u.code for u in units if not u.primary and u.code in staffed]

    if not people:
        color, text = "red", "Nobody in station"
    elif len(primaries) >= 2 and len(staffed_primaries) == len(primaries) \
            and assign(primaries, people) is not None:
        color, text = "blue", "Staffed: " + " and ".join(staffed_primaries)
    elif staffed_primaries:
        color, text = "green", "Staffed: " + " or ".join(staffed_primaries)
    else:
        color, text = "yellow", "Understaffed"
        if others:
            text += " · " + ", ".join(others) + " staffed"

    if riding:
        by_unit = {}
        for unit in riding.values():
            by_unit[unit] = by_unit.get(unit, 0) + 1
        text += " · " + ", ".join(f"{n} out on {u}" for u, n in sorted(by_unit.items()))
    return {
        "band": {"color": color, "text": text},
        "strip": strip,
        "in_station": len(people),
        "drivers": sum(1 for p in people if p.quals),
    }
