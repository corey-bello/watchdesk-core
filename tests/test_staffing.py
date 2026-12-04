"""Staffing rules, checked against the examples in the rework plan (section 6)."""
from watchdesk.staffing import Person, Seat, Unit, assign, station_status, unit_state

BIG = (
    Seat("Driver", "driver"),
    Seat("Officer's seat", "crew", crew_roles="ff"),
    Seat("FF", "crew", crew_roles="ff"),
    Seat("FF", "crew", crew_roles="ff"),
)
SMALL = (Seat("Driver", "driver"), Seat("Crew", "crew"))


def units(e441=True, s442=True):
    return [
        Unit("E441", BIG, primary=True, in_service=e441),
        Unit("S442", BIG, primary=True, in_service=s442),
        Unit("SU448", SMALL),
        Unit("TT446", SMALL),
    ]


_ids = iter(range(1, 10_000))


def ff(n):
    return [Person(next(_ids), is_ff=True) for _ in range(n)]


def drv(*codes):
    return Person(next(_ids), is_ff=True, quals=frozenset(codes))


def band(status):
    return status["band"]["color"], status["band"]["text"]


def strip(status, code):
    return next(s["state"] for s in status["strip"] if s["unit"] == code)


def test_nobody():
    assert band(station_status(units(), [])) == ("red", "Nobody in station")


def test_one_driver_both_quals_three_ff():
    s = station_status(units(), [drv("E441", "S442")] + ff(3))
    assert band(s) == ("green", "Staffed: E441 or S442")
    assert strip(s, "E441") == "staffed" and strip(s, "S442") == "staffed"


def test_two_drivers_six_ff_blue():
    s = station_status(units(), [drv("E441"), drv("S442", "TT446")] + ff(6))
    assert band(s) == ("blue", "Staffed: E441 and S442")
    assert strip(s, "TT446") == "staffed"


def test_two_drivers_three_ff_green():
    # 2 drivers + 3 FF = 5 people, both units need 8: one at a time.
    s = station_status(units(), [drv("E441"), drv("S442")] + ff(3))
    assert band(s) == ("green", "Staffed: E441 or S442")


def test_both_drivers_same_unit():
    s = station_status(units(), [drv("E441"), drv("E441")] + ff(6))
    assert band(s) == ("green", "Staffed: E441")
    assert strip(s, "S442") == "needs_driver"


def test_off_duty_unit():
    s = station_status(units(e441=False), [drv("E441", "S442")] + ff(3))
    assert band(s) == ("green", "Staffed: S442")
    assert strip(s, "E441") == "off_duty"


def test_two_people_su448_only():
    s = station_status(units(), [drv("SU448"), Person(next(_ids), is_emt=True)])
    assert band(s) == ("yellow", "Understaffed · SU448 staffed")
    assert strip(s, "SU448") == "staffed"
    assert strip(s, "E441") == "needs_driver_and_crew"


def test_driver_not_double_counted():
    # The only E441 driver can't also fill an FF seat on S442 at the same time.
    people = [drv("E441", "S442")] + ff(7)
    s = station_status(units(), people)
    assert band(s)[0] == "green"


def test_crew_role_respected():
    # EMT-only people can't sit in FF seats.
    people = [drv("E441")] + [Person(next(_ids), is_emt=True) for _ in range(3)]
    assert unit_state(units()[0], people) == "needs_crew"


def test_assign_returns_crew():
    people = [drv("E441")] + ff(3)
    crew = assign([units()[0]], people)["E441"]
    assert len(crew) == 4 and len({p.id for _, p in crew}) == 4
