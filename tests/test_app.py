"""End-to-end: first-run setup, login, units preset, member + quals, import, staffing, API."""
import re

import pytest

from watchdesk import create_app

CSV = """Last,First,LOSAP,Key,FF,Driver,EMT,Officer
Campion,Ryan,1001,K1,1,1,0,0
Campion,Ryan,1001,K2,1,1,0,0
Lang,Greg,1002,K3,1,0,1,0
Hammond,Jake,1003,K4,1,0,1,0
Tiffe,Alex,1004,K5,1,0,0,1
Spare,.,1005,K6,0,0,0,0
"""


@pytest.fixture()
def client(tmp_path):
    app = create_app({"DATA_DIR": str(tmp_path), "TESTING": True})
    return app.test_client()


def csrf(client, path):
    html = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def login(client, username, password):
    """Sign in; returns the session's CSRF token, or None if the login failed."""
    tok = csrf(client, "/login")
    r = client.post("/login", data={"csrf": tok, "username": username, "password": password})
    return csrf(client, "/me/notifications") if r.status_code == 302 else None


def setup_admin(client):
    tok = csrf(client, "/setup")
    r = client.post("/setup", data={
        "csrf": tok, "station_name": "Hereford VFC", "short_name": "Station 44",
        "timezone": "America/New_York", "username": "corey",
        "password": "correct horse 1", "password2": "correct horse 1"})
    assert r.status_code == 302
    return csrf(client, "/manage/units")  # session is new after setup


def test_redirects_to_setup_first(client):
    r = client.get("/manage/members")
    assert r.status_code == 302 and "/setup" in r.headers["Location"]


def test_post_without_csrf_rejected(client):
    r = client.post("/setup", data={"station_name": "x"})
    assert r.status_code == 400


def test_full_flow(client):
    tok = setup_admin(client)
    # Preset units + ranks.
    r = client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    assert r.status_code == 302
    page = client.get("/manage/units").get_data(as_text=True)
    assert "E441" in page and "TT446" in page and "Primary" in page

    # Import roster (file upload), drivers get everything except TT446.
    from io import BytesIO
    units = ["E441", "S442", "B443", "TSU444", "SU448", "U449", "ATV44"]
    r = client.post("/manage/import", data={
        "csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "roster.csv"), "driver_units": units},
        content_type="multipart/form-data")
    assert r.status_code == 302, r.get_data(as_text=True)[:500]
    page = client.get("/manage/members").get_data(as_text=True)
    assert "Ryan Campion" in page and "Spare" not in page
    rc = re.search(r'href="(/manage/members/\d+)"[^>]*>Ryan Campion', page).group(1)
    assert "K1, K2" in client.get(rc).get_data(as_text=True)          # fobs live on the person's page

    # Driver quals are edited on the person's page (Save), not from the list.
    r = client.post(rc, data={"csrf": tok, "first": "Ryan", "last": "Campion", "losap": "1001", "fobs": "K1, K2",
                              "is_ff": "1", "active": "1", "qual_E441": "1", "qual_S442": "1", "qual_TT446": "1"})
    assert r.status_code == 302
    assert "E441 · S442 · TT446" in client.get("/manage/members").get_data(as_text=True)

    # Crew rules test (Setup → Units): everyone imported = 1 driver + 3 FF -> GREEN E441 or S442.
    ids = re.findall(r'class="rowlink" href="/manage/members/(\d+)"', client.get("/manage/members").get_data(as_text=True))
    page = client.get("/manage/units/test?" + "&".join(f"m={i}" for i in ids)).get_data(as_text=True)
    assert "Staffed: E441 or S442" in page
    assert "What if" not in client.get("/staffing").get_data(as_text=True)    # On duty is live status only

    # API needs a login; works with the session.
    assert client.get("/api/staffing").status_code == 200
    assert client.get("/api/health").get_json()["ok"] is True

    # Re-import updates, doesn't duplicate.
    r = client.post("/manage/import", data={
        "csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "roster.csv")}, content_type="multipart/form-data")
    page = client.get("/manage/members").get_data(as_text=True)
    assert page.count(">Ryan Campion</a>") == 1

    # Add a user, temp password shown once, must change at first login.
    r = client.post("/manage/users", data={"csrf": tok, "action": "add", "username": "lt", "role": "officer"})
    temp = re.search(r'class="secret"[^>]*>([^<]+)<', r.get_data(as_text=True)).group(1)
    client.post("/logout", data={"csrf": tok})
    tok2 = csrf(client, "/login")
    r = client.post("/login", data={"csrf": tok2, "username": "lt", "password": temp})
    assert r.status_code == 302
    assert "/account/password" in client.get("/manage/members").headers["Location"]

    # Audit log recorded things.
    client.post("/logout", data={"csrf": csrf(client, "/account/password")})
    tok3 = csrf(client, "/login")
    client.post("/login", data={"csrf": tok3, "username": "corey", "password": "correct horse 1"})
    tok3 = csrf(client, "/manage/units")
    page = client.get("/manage/audit").get_data(as_text=True)
    assert "roster import" in page.lower() and "member updated" in page.lower()


def test_api_requires_login(client):
    setup_admin(client)
    client.post("/logout", data={"csrf": csrf(client, "/manage/units")})
    assert client.get("/api/staffing").status_code == 401


def test_integrations_and_duty_message(client, monkeypatch):
    sent = []
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append((bot, text)) or 202)
    tok = setup_admin(client)
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    r = client.post("/manage/integrations", data={
        "csrf": tok, "groupme_enabled": "1", "groupme_staffing_bot": "S1",
        "groupme_incident_bot": "I1", "groupme_prefix": "[TEST]", "action": "test_incident"},
        follow_redirects=True)
    assert "Sent." in r.get_data(as_text=True)
    assert sent[-1][0] == "I1" and sent[-1][1].startswith("[TEST] ")
    client.post("/manage/units/E441/duty", data={"csrf": tok, "status": "off_duty"})
    import time; time.sleep(0.2)
    assert sent[-1][0] == "S1" and "E441 OFF DUTY" in sent[-1][1]


def test_mirror_sync(client, monkeypatch):
    import watchdesk.mirror as mi
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"), "driver_units": ["E441", "S442"]},
        content_type="multipart/form-data")
    remote = {"K2": {"id": "K2", "displayName": "R. Campion"}, "K3": {"id": "K3"},
              "K4": {"id": "K4"}, "K5": {"id": "K5"}, "ZZZ": {"id": "ZZZ", "displayName": "Ghost"}}
    monkeypatch.setattr(mi, "fetch", lambda url, timeout=8, **kw: remote)
    r = client.post("/manage/integrations", data={"csrf": tok, "mirror_url": "http://x/roster",
        "mirror_interval": "15", "action": "mirror_now"}, follow_redirects=True)
    page = r.get_data(as_text=True)
    assert "In: Ryan Campion" in page and "Ghost (fob ZZZ)" in page
    assert client.get("/api/staffing").get_json()["band"]["text"] == "Staffed: E441 or S442"
    del remote["K5"]
    client.post("/manage/integrations", data={"csrf": tok, "mirror_url": "http://x/roster",
        "mirror_interval": "15", "action": "mirror_now"})
    assert client.get("/api/staffing").get_json()["band"]["color"] == "yellow"


def test_push_roster_with_token(client):
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"), "driver_units": ["E441", "S442"]},
        content_type="multipart/form-data")
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new",
                                                     "token_name": "Node-RED feed"}).get_data(as_text=True)
    raw = re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)
    body = {"roster": [{"id": "K1"}, {"id": "K3"}, {"id": "K4"}, {"id": "K5"}]}
    assert client.post("/api/in/roster", json=body).status_code == 401
    r = client.post("/api/in/roster", json=body, headers={"Authorization": "Bearer " + raw})
    assert r.get_json()["band"]["text"] == "Staffed: E441 or S442"
    assert client.post("/api/in/roster", json=body, headers={"Authorization": "Bearer wd_wrong"}).status_code == 401


def test_active911_copy(client, monkeypatch):
    sent = []
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"), "driver_units": ["E441", "S442", "SU448"]},
        content_type="multipart/form-data")
    client.post("/manage/integrations", data={"csrf": tok, "groupme_enabled": "1",
        "groupme_staffing_bot": "S", "groupme_incident_bot": "I", "action": "save"})
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    raw = re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)
    H = {"Authorization": "Bearer " + raw}
    client.post("/api/in/roster", json={"roster": [{"id": "K1"}, {"id": "K3"}]}, headers=H)
    alert = {"alert": {"id": 991, "normalized_message": {
        "description": "TRBRD - TROUBLE BREATHING - ALS", "map_code": "044-09",
        "address": "2029 MONKTON RD", "city": "MONKTON", "units": "E441,SU448,MD45",
        "lat": "39.6", "lon": "-76.6", "received": "2026-12-03T19:50:12Z"}}}
    r = client.post("/api/in/active911", json=alert, headers=H).get_json()
    # 2 people: one of E441 / SU448 can go -> direct, no unit named
    assert r["posted"].startswith("🟢 Hereford's Direct")
    assert client.post("/api/in/active911", json=alert, headers=H).get_json()["new"] is False
    import time; time.sleep(0.2)
    assert any(t.startswith("🟢 Hereford's Direct") for t in sent)
    page = client.get("/calls").get_data(as_text=True)
    assert "TRBRD" in page and "E441, SU448" in page


def _setup_calls(client, monkeypatch):
    sent = []
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/categories/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"),
        "driver_units": ["E441", "S442", "B443", "SU448", "ATV44"]},
        content_type="multipart/form-data")
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    n_ = iter(range(1000, 2000))

    def call(desc, units, fobs, keep_previous=False):
        if not keep_previous:  # each check starts with every unit home
            from watchdesk.db import connect
            import os
            d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
            d.execute("UPDATE calls SET received_at = datetime('now', '-2 days')")
            d.execute("DELETE FROM assignments")
            d.execute("UPDATE unit_runs SET ended_at = datetime('now') WHERE ended_at IS NULL")
            d.commit()
            d.close()
        client.post("/api/in/roster", json={"roster": [{"id": f} for f in fobs]}, headers=H)
        body = {"alert": {"id": next(n_), "normalized_message": {"description": desc, "units": units}}}
        return client.post("/api/in/active911", json=body, headers=H).get_json()["posted"]
    return tok, call


def test_categories_rules(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    two = ["K1", "K3"]          # driver (E441,S442,B443,SU448,ATV44) + 1 FF/EMT
    four = ["K1", "K3", "K4", "K5"]
    # Medical: any unit with 2
    assert "Hereford's Direct" in call("TRBRD - TROUBLE BREATHING", "E441", two)
    # Cardiac arrest: SU448 needs 4; with 2 nobody is direct
    assert "received" in call("CARREST - CARDIAC ARREST", "E441", two)
    # with 4: E441 standard crew is driver + 3 FF -> E441 first
    assert "Hereford's Direct" in call("CARREST - CARDIAC ARREST", "E441", four)
    # Brush with only B443 requested: direct on B443 with 2
    assert "Hereford's Direct" in call("BRUSHS - BRUSH FIRE", "B443", two)
    # Brush with E441 alerted and 2 people: B443 is not a stand-in -> received
    assert "received" in call("BRUSHS - BRUSH FIRE", "E441", two)
    # Unknown code -> Default -> listed as unassigned
    call("ZZNEW - SOMETHING NEW", "E441", two)
    page = client.get("/manage/categories").get_data(as_text=True)
    assert "ZZNEW" in page and "New call types" in page
    # Test-a-code box: exact beats prefix
    page = client.get("/manage/categories?code=FALLASSIST").get_data(as_text=True)
    assert "Assist / service" in page
    page = client.get("/manage/categories?code=MVCNEWTHING").get_data(as_text=True)
    assert "MVC / rescue" in page and "by prefix" in page


def test_category_edit_roundtrip(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.get("/manage/categories").get_data(as_text=True)
    cid = re.search(r'/manage/categories/(\d+)">Edit</a>', page).group(1)
    r = client.post(f"/manage/categories/{cid}", data={"csrf": tok, "name": "Renamed", "sort": "5",
        "default_crew": "", "active": "1", "codes": "AAA, bbb", "prefixes": "ZZ*",
        "use_E441": "1", "order_E441": "1", "crew_E441": "3", "sub_E441": "1"}, follow_redirects=True)
    assert "Saved Renamed" in r.get_data(as_text=True)
    page = client.get("/manage/categories?code=ZZTOP").get_data(as_text=True)
    assert "Renamed" in page


def test_clear_times(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    call("FIREARESD - FIRE ALARM", "E441,S442", ["K1", "K3"])

    def clear(unit, e, c):
        a = "17:08:00" if e != "00:00:00" else "00:00:00"
        body = f"CodeMessaging message: call 1 unit {unit} loc X d 17:00:00 e {e} a {a} t 00:00:00 h 00:00:00 c {c} title FIRE ALARM"
        return client.post("/api/in/cleartimes", json={"body": body}, headers=H).get_json()

    assert "S442 cleared without responding" in clear("S442", "00:00:00", "17:10:00")["result"]
    assert "E441 clear" in clear("E441", "17:02:00", "17:30:00")["result"]
    page = client.get("/calls").get_data(as_text=True)
    assert "oc-responded\">E441<" in page and "S442 cxl" in page   # E441 went, so S442 becomes cxl
    assert "duplicate" in clear("E441", "17:02:00", "17:30:00")["result"]
    # Nobody went, cleared within 3 min -> Cancelled
    call("FIREARESD - FIRE ALARM", "E441", ["K1"])
    assert "E441 cancelled" in clear("E441", "00:00:00", "17:02:00")["result"]
    assert "ignored" in client.post("/api/in/cleartimes", json={"body": "hello"}, headers=H).get_json()["result"]


def test_su448_takes_e441_call(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    posted = call("TRBRD - TROUBLE BREATHING", "E441", ["K1", "K3"])
    assert "Hereford's Direct" in posted   # medical: E441 or SU448 with 2

    def clear(unit, e, c):
        a = "17:08:00" if e != "00:00:00" else "00:00:00"
        body = f"CodeMessaging message: unit {unit} d 17:00:00 e {e} a {a} t 00:00:00 h 00:00:00 c {c} title X"
        return client.post("/api/in/cleartimes", json={"body": body}, headers=H).get_json()["result"]

    clear("E441", "00:00:00", "17:05:00")
    clear("SU448", "17:01:00", "17:40:00")
    page = client.get("/calls").get_data(as_text=True)
    assert "oc-responded\">SU448<" in page and "E441 cxl" in page


def test_clear_matches_by_cad(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    call("ELEVMALF - ELEVATOR MALFUNCTION - PERSONS INSIDE", "E441", ["K1"])
    real = ("CodeMessaging Message: b 039-25 cc# F1203-263370085 unit E441 l 201 INTERNATIONAL CIR # g "
            "39.49608384,-76.66026025 d 07:58:57 e 00:00:00 a 00:00:00 t 00:00:00 h 00:00:00 c 08:03:23 "
            "title ELEVMALF - ELEVATOR MALFUNCTION - PERSONS INSIDE")
    r = client.post("/api/in/cleartimes", json={"body": real}, headers=H).get_json()
    assert "E441" in r["result"] and "ELEVMALF" in r["result"]
    # A newer, unrelated call comes in; SU448's clear for the elevator call must still match by CAD.
    call("TRBRD - TROUBLE BREATHING", "E441", ["K1"])
    su = real.replace("unit E441", "unit SU448").replace("e 00:00:00 a 00:00:00", "e 08:00:10 a 08:06:00")
    r = client.post("/api/in/cleartimes", json={"body": su}, headers=H).get_json()
    assert "ELEVMALF" in r["result"] and "SU448 clear" in r["result"]
    page = client.get("/calls").get_data(as_text=True)
    assert "oc-responded\">SU448<" in page and "E441 cxl" in page


def test_alert_cad_and_time_from_email_text(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    email = ("BOX: 060-17\nCALL: BACKD - BACK PAIN - NOT ALERT/ASHEN - ALS\nADDR:1 MUSKET CT\n"
             "UNIT: A855 E441 STA85A\nDATE: 12-01-26\nTIME: 10:05:52\nID: F1201-263350132")
    body = {"alert": {"id": 664000001, "normalized_message": {"description": "BACKD - BACK PAIN",
            "units": "A855 E441 STA85A", "map_code": "060-17", "details": email}}}
    client.post("/api/in/active911", json=body, headers=H)
    from watchdesk.db import connect
    import os
    db = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    row = db.execute("SELECT cad, dispatched, our_units FROM calls ORDER BY id DESC LIMIT 1").fetchone()
    assert row["cad"] == "263350132" and row["dispatched"] == "2026-12-01 10:05:52"
    assert row["our_units"] == '["E441"]'
    from watchdesk.calls import our_units_in
    codes = ["E441", "S442", "SU448", "ATV44"]
    assert our_units_in("STA44A A855, Engine 441 / SU448", codes) == ["E441", "SU448"]


def test_radio_status(client, monkeypatch):
    sent = []
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    client.post("/manage/integrations", data={"csrf": tok, "groupme_enabled": "1",
        "groupme_staffing_bot": "S", "groupme_incident_bot": "I", "action": "save"})
    call("TRBRD - TROUBLE BREATHING", "E441", ["K1", "K3", "K4", "K5"])
    from watchdesk import radio
    with client.application.app_context():
        from watchdesk.db import set_setting, get_db
        set_setting("radio_enabled", "1")
        get_db().commit()
        board = [{"unit": "E441", "status": "clear", "updated_at": "t0"}]
        radio.apply(board)
        board = [{"unit": "E441", "status": "enroute", "updated_at": "t1"}]
        assert radio.apply(board) == [("E441", "clear", "enroute")]
    import time; time.sleep(0.2)
    assert any("E441 enroute · TRBRD" in t for t in sent)
    st = client.get("/api/staffing").get_json()
    e441 = next(s for s in st["strip"] if s["unit"] == "E441")
    assert e441["state"] == "enroute"
    assert "E441" not in st["band"]["text"].split(" · ")[0]



def test_cancelled_enroute(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    call("FIREARESD - FIRE ALARM", "E441", ["K1"])
    body = "CodeMessaging message: unit E441 d 17:00:00 e 17:02:00 a 00:00:00 t 00:00:00 h 00:00:00 c 17:06:00 title X"
    r = client.post("/api/in/cleartimes", json={"body": body}, headers=H).get_json()
    assert "E441 cancelled enroute" in r["result"]
    assert "cxl enroute" in client.get("/calls").get_data(as_text=True)


def test_cad_email_dispatch_then_active911(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    client.post("/api/in/roster", json={"roster": [{"id": "K1"}, {"id": "K3"}]}, headers=H)
    email = ("BOX: 044-07 CALL: LIFTAST1 - LIFT ASSIST ADDR:6 PATCHWORK CT UNIT: E441 STA44A "
             "INFO: CLRS SON NEEDS LIFT ASSIST DATE: 08-12-26 TIME: 23:50:24 GPS: 39.6 , -76.6 ID: F0812-262000111")
    r = client.post("/api/in/cleartimes", json={"body": email}, headers=H).get_json()
    assert r["new"] is True and "dispatch:" in r["result"]
    # Active911 later sends the same call: matched by CAD, not posted again.
    a911 = {"alert": {"id": 777, "normalized_message": {"description": "LIFTAST1 - LIFT ASSIST",
            "units": "E441 STA44A", "details": email}}}
    r2 = client.post("/api/in/active911", json=a911, headers=H).get_json()
    assert r2["new"] is False and r2["call_id"] == r["call_id"]
    page = client.get("/calls").get_data(as_text=True)
    assert "LIFTAST1" in page and "6 PATCHWORK CT" in page and page.count("<b>LIFTAST1</b>") == 1
    # Timing: first source + when each arrived
    with client.application.app_context():
        from watchdesk.db import get_db
        c = get_db().execute("SELECT source, cad_at, a911_at, received_at FROM calls WHERE id = ?", (r["call_id"],)).fetchone()
        assert c["source"] == "cad_email" and c["cad_at"] == c["received_at"] and c["a911_at"]
        # Node-RED's KGC post time comes from the GroupMe feed
        import time as _t
        from watchdesk.parity import apply_feed
        assert apply_feed([{"sender_type": "bot", "created_at": int(_t.time()) + 3,
                            "text": "🟢 Hereford is Direct on the Call. KGC ⚡ 672\n\n🚨 LIFTAST1 - LIFT ASSIST"}]) == 1
        assert get_db().execute("SELECT nr_at FROM calls WHERE id = ?", (r["call_id"],)).fetchone()["nr_at"]
    page = client.get("/parity").get_data(as_text=True)
    assert "WD got it" in page and "NR posted" in page and "Active911 +" in page
    # G + our code is a ghost tone (our unit off duty in CAD, first due), not an alert; other companies' ghosts don't count
    from watchdesk.calls import our_units_in, ghost_units_in
    assert our_units_in("GM535 E17 GE441 GE494 M60", ["E441", "S442"]) == []
    assert ghost_units_in("GM535 E17 GE441 GE494 M60", ["E441", "S442"]) == ["E441"]


def test_ghost_tone(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    client.post("/api/in/roster", json={"roster": [{"id": "K1"}, {"id": "K3"}, {"id": "K4"}, {"id": "K5"}]}, headers=H)
    a911 = {"alert": {"id": 9911, "normalized_message": {"description": "SFLRESDR - STRUC FIRE MULTI FAM - RESCUE",
            "units": "BC62 GE391 GS442 E10 EMS1", "address": "1 MISTY WOOD CIR"}}}
    r = client.post("/api/in/active911", json=a911, headers=H).get_json()
    assert r["new"] and r["posted"].startswith("👻 Ghost tone · S442 first due (off duty in CAD)")
    with client.application.app_context():
        from watchdesk.db import get_db
        c = get_db().execute("SELECT our_units, ghost_units FROM calls WHERE id = ?", (r["call_id"],)).fetchone()
        assert c["our_units"] == "[]" and c["ghost_units"] == '["S442"]'   # no response check for a ghost
    assert "👻 S442" in client.get("/calls").get_data(as_text=True)
    # The crew takes it anyway: radio hears S442 enroute -> it's on the ghost call
    with client.application.app_context():
        from watchdesk import crews
        crews.start("S442", None, "radio")
        run = get_db().execute("SELECT call_id FROM unit_runs WHERE unit = 'S442' AND ended_at IS NULL").fetchone()
        assert run["call_id"] == r["call_id"]


def test_second_call_uses_people_left(client, monkeypatch):
    sent = []
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    client.post("/manage/integrations", data={"csrf": tok, "groupme_enabled": "1",
        "groupme_staffing_bot": "S", "groupme_incident_bot": "I", "action": "save"})
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    four = ["K1", "K3", "K4", "K5"]
    # Call 1: structure fire, E441 with driver + 3 -> direct; the crew is reserved.
    assert "Hereford's Direct" in call("SFRESD - STRUC FIRE", "E441", four)
    st = client.get("/api/staffing").get_json()
    # Nobody has left yet (4 in station) but all 4 are held for the structure fire.
    assert st["in_station"] == 4 and st["band"]["color"] == "red" and st["band"]["text"] == "Nobody left in station"
    import time; time.sleep(0.2)
    assert not any("Standby" in t for t in sent)          # nothing has left yet: no standby
    d = client.get("/api/live").get_json()
    assert d["standby"]["status"] == "none"
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": d["calls"][0]["id"]}, headers={"X-CSRF": tok})
    time.sleep(0.2)
    assert not any("Standby" in t for t in sent)          # waits for the crew count (or 2 minutes)
    assert client.get("/api/live").get_json()["standby"]["status"] == "waiting"
    client.post("/api/run/count", json={"unit": "E441", "count": 4}, headers={"X-CSRF": tok})
    time.sleep(0.2)
    assert any("Standby crew pending" in t for t in sent)  # E441 out with 4: nobody left
    assert client.get("/api/staffing").get_json()["in_station"] == 0
    # Call 2 while E441 is out: S442 has nobody left -> received, not direct.
    posted = call("TRBRD - TROUBLE BREATHING", "S442", four, keep_previous=True)
    assert "received" in posted, posted
    # E441 clears -> crew back in station, all units available.
    body = ("CodeMessaging message: unit E441 d 17:00:00 e 17:01:00 a 17:08:00 t 00:00:00 h 00:00:00 "
            "c 17:40:00 title SFRESD")
    client.post("/api/in/cleartimes", json={"body": body}, headers=H)
    time.sleep(0.2)
    # S442's call still holds a crew until its own clear (nobody went yet).
    body2 = body.replace("unit E441", "unit S442").replace("e 17:01:00 a 17:08:00", "e 00:00:00 a 00:00:00")
    client.post("/api/in/cleartimes", json={"body": body2}, headers=H)
    time.sleep(0.2)
    st = client.get("/api/staffing").get_json()
    assert st["in_station"] == 4
    assert any("All Hereford units available" in t for t in sent)


def test_delete_member_and_user(client):
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"), "driver_units": ["E441"]}, content_type="multipart/form-data")
    page = client.get("/manage/members").get_data(as_text=True)
    mid = re.search(r'class="rowlink" href="/manage/members/(\d+)"', page).group(1)
    r = client.post(f"/manage/members/{mid}", data={"csrf": tok, "action": "delete"}, follow_redirects=True)
    assert "Deleted" in r.get_data(as_text=True)
    client.post("/manage/users", data={"csrf": tok, "action": "add", "username": "tmp", "role": "viewer"})
    page = client.get("/manage/members").get_data(as_text=True)      # logins without a member are listed there
    uid = re.findall(r'name="uid" value="(\d+)"', page)[-1]
    r = client.post("/manage/users", data={"csrf": tok, "action": "delete", "uid": uid}, follow_redirects=True)
    assert "<b>tmp</b>" not in r.get_data(as_text=True)


def test_live_screen_and_actions(client, monkeypatch):
    sent = []
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    client.post("/manage/integrations", data={"csrf": tok, "groupme_enabled": "1",
        "groupme_staffing_bot": "S", "groupme_incident_bot": "I", "action": "save"})
    assert client.get("/live").status_code == 200
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new", "scope": "kiosk"}).get_data(as_text=True)
    k = re.search(r'live\?k=(wd_[A-Za-z0-9_\-]+)', page).group(1)
    # Call mode: waiting for a unit to go, nobody assumed on anything
    call("SFRESD - STRUC FIRE", "E441", ["K1", "K3", "K4", "K5"])
    d = client.get("/api/live").get_json()
    c = d["calls"][0]
    assert len(d["calls"]) == 1 and c["waiting"] and c["options"] == ["E441"] and d["riding"] == {}
    assert len(d["in_station"]) == 4 and d["me"]["can_report"] is True   # officer
    # Response check fires once after 3:00 while nothing went
    import time
    from watchdesk.calls import response_checks
    with client.application.app_context():
        assert response_checks(now=time.time() + 200) == 1
        assert response_checks(now=time.time() + 210) == 0
    # The radio missed it: tap "E441 enroute", then the crew count
    H = {"X-CSRF": tok}
    assert client.post("/api/run/enroute", json={"unit": "E441", "call_id": c["id"]}, headers=H).get_json()["ok"]
    d = client.get("/api/live").get_json()
    run = d["calls"][0]["units"][0]
    assert run["unit"] == "E441" and run["status"] == "enroute" and run["count"] is None and run["needed"] == 4
    r = client.post("/api/run/count", json={"unit": "E441", "count": 3}, headers=H).get_json()
    assert r["ok"] and "short with 3 (needs 4)" in r["detail"]
    r = client.post("/api/run/count", json={"unit": "E441", "count": 4}, headers=H).get_json()
    assert "now full with 4" in r["detail"]
    time.sleep(0.2)
    enr = [t for t in sent if "E441 enroute" in t]
    assert enr and "crew count" not in enr[0]                       # enroute = full crew, nothing to ask
    assert any("E441 enroute · short with 3 (needs 4)" in t for t in sent)
    assert any("E441 now full with 4" in t for t in sent)          # short -> full is worth a message
    # Officer puts a named rider on E441 -> leaves the in-station list
    mid = d["in_station"][0]["id"]
    assert client.post("/api/run/rider", json={"unit": "E441", "member_id": mid}, headers=H).get_json()["ok"]
    d = client.get("/api/live").get_json()
    assert [p["id"] for p in d["riding"]["E441"]] == [mid] and mid not in [p["id"] for p in d["in_station"]]
    # Kiosk view: read-only
    client.post("/logout", data={"csrf": tok})
    assert client.get("/api/live").status_code == 401
    d = client.get(f"/api/live?k={k}").get_json()
    assert d["can_edit"] is False and len(d["calls"]) == 1 and d["me"]["can_report"] is False


def test_test_call_button(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    with client.application.app_context():
        from watchdesk.db import set_setting, get_db
        set_setting("radio_enabled", "1")   # live server has the radio board on
        get_db().commit()
    r = client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"], "address": "X"}, follow_redirects=True)
    assert "Test call sent" in r.get_data(as_text=True)
    d = client.get("/api/live").get_json()
    assert len(d["calls"]) == 1
    r = client.post("/calls/test", data={"csrf": tok, "action": "clear"}, follow_redirects=True)
    assert "Cleared 1 test call" in r.get_data(as_text=True)
    assert client.get("/api/live").get_json()["calls"] == []


def test_two_test_calls_split_and_timer(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"]})
    client.post("/calls/test", data={"csrf": tok, "code": "SFRESD", "units": ["S442"]})
    d = client.get("/api/live").get_json()
    assert len(d["calls"]) == 2
    assert all(c["elapsed"] < 30 for c in d["calls"])   # dispatch time is station local, not UTC
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"]})
    assert len(client.get("/api/live").get_json()["calls"]) == 3


def test_dismissed_id_reuse(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"]})
    cid = client.get("/api/live").get_json()["calls"][0]["id"]
    client.post(f"/api/calls/{cid}/dismiss", headers={"X-CSRF": tok})
    assert client.get("/api/live").get_json()["calls"] == []
    client.post("/calls/test", data={"csrf": tok, "action": "clear"})
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"]})
    assert len(client.get("/api/live").get_json()["calls"]) == 1


def test_history_riders_overrides_csv(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    call("TRBRD - TROUBLE BREATHING", "E441", ["K1", "K3"])
    from watchdesk.db import connect
    import os
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    cid = d.execute("SELECT id FROM calls ORDER BY id DESC").fetchone()["id"]
    assert d.execute("SELECT COUNT(*) n FROM call_riders WHERE call_id = ?", (cid,)).fetchone()["n"] == 0  # nobody assumed
    ryan = d.execute("SELECT id FROM members WHERE losap = '1001'").fetchone()["id"]
    greg = d.execute("SELECT id FROM members WHERE losap = '1002'").fetchone()["id"]
    d.close()
    X = {"X-CSRF": tok}
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": cid}, headers=X)
    client.post("/api/run/rider", json={"unit": "E441", "member_id": ryan}, headers=X)
    client.post("/api/run/rider", json={"unit": "E441", "member_id": greg}, headers=X)
    body = "CodeMessaging message: unit E441 d 17:00:00 e 17:01:00 a 17:08:00 t 00:00:00 h 00:00:00 c 17:30:00 title X"
    client.post("/api/in/cleartimes", json={"body": body}, headers=H)
    page = client.get("/history").get_data(as_text=True)
    assert "E441 · Responded" in page and "Ryan Campion" in page and "100%" in page and "full crew" in page
    # Riders stay after the unit is back
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    assert d.execute("SELECT COUNT(*) n FROM call_riders WHERE call_id = ?", (cid,)).fetchone()["n"] == 2
    d.close()
    # Officer correction
    client.post(f"/history/{cid}", data={"csrf": tok, "unit": "E441", "action": "outcome",
                                          "override": "no_response", "note": "wrong clear"})
    p = client.get(f"/history/{cid}").get_data(as_text=True)
    assert "No response" in p and "wrong clear" in p and "system said Responded" in p
    client.post(f"/history/{cid}", data={"csrf": tok, "unit": "E441", "action": "outcome", "override": ""})
    client.post(f"/history/{cid}", data={"csrf": tok, "unit": "E441", "action": "rider_remove", "member_id": ryan})
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    left = d.execute("SELECT member_id FROM call_riders WHERE call_id = ?", (cid,)).fetchall()
    d.close()
    assert [r["member_id"] for r in left] == [greg]
    csv_text = client.get("/history.csv").get_data(as_text=True)
    assert csv_text.startswith("date,time,cad") and "E441,Responded" in csv_text
    # A call where a unit went but nobody entered a crew
    call("TRBRD - TROUBLE BREATHING", "S442", ["K1", "K3"])
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    cid2 = d.execute("SELECT id FROM calls ORDER BY id DESC").fetchone()["id"]
    d.close()
    client.post(f"/history/{cid2}", data={"csrf": tok, "unit": "S442", "action": "outcome", "override": "cancelled"})
    assert "S442 · Cancelled" in client.get("/history").get_data(as_text=True)


def test_no_assumptions_standin_reassign_roster(client, monkeypatch):
    sent = []
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    monkeypatch.setattr(n, "_post", lambda bot, text: sent.append(text) or 202)
    client.post("/manage/integrations", data={"csrf": tok, "groupme_enabled": "1",
        "groupme_staffing_bot": "S", "groupme_incident_bot": "I", "action": "save"})
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    X = {"X-CSRF": tok}
    four = ["K1", "K3", "K4", "K5"]
    # Medical paged to E441 only: E441 or SU448 (stand-in) can take it -> direct, nothing assumed
    assert "Hereford's Direct" in call("TRBRD - TROUBLE BREATHING", "E441", four)
    from watchdesk.db import connect
    import os, time
    path = os.path.join(client.application.config["DATA_DIR"], "watchdesk.db")
    d = connect(path); cid = d.execute("SELECT id FROM calls ORDER BY id DESC").fetchone()["id"]; d.close()
    live = client.get("/api/live").get_json()
    assert set(live["calls"][0]["options"]) >= {"E441", "SU448"} and live["riding"] == {}
    # The radio hears SU448 enroute with no call id: matched to this call (it can stand in)
    from watchdesk import radio
    with client.application.app_context():
        radio.apply([{"unit": "SU448", "status": "clear", "updated_at": "1"}], announce=False)
        radio.apply([{"unit": "SU448", "status": "enroute", "updated_at": "2"}])
    live = client.get("/api/live").get_json()
    u = {x["unit"]: x for x in live["calls"][0]["units"]}
    assert u["SU448"]["status"] == "enroute" and u["SU448"]["needed"] == 2
    # Crew count 2 -> full for a medical: recorded silently (enroute already said full)
    client.post("/api/run/count", json={"unit": "SU448", "count": 2}, headers=X)
    time.sleep(0.2)
    assert not any("full with 2" in t for t in sent)
    assert any(t.startswith("🟡 Standby crew pending") for t in sent)   # posted once the count is in (2 left: not enough for E441/S442)
    st = client.get("/api/staffing").get_json()
    assert st["band"]["text"].endswith("2 out on SU448")
    # SU448 is picked up for a cardiac arrest (needs 4) -> short with 2, needs 2 more
    call("CARREST - CARDIAC ARREST", "SU448", four, keep_previous=True)
    time.sleep(0.2)
    assert any("SU448 now on CARREST · short with 2 · needs 2 more" in t for t in sent), sent[-3:]
    # A self-reported count can't override an officer's; an officer can correct anything
    with client.application.app_context():
        from watchdesk import crews
        ok, _t = crews.set_count("SU448", 3, "radio", "radio")
    assert ok is False
    # Reverse: confirm who's still in station -> everyone else is SU448's crew
    live = client.get("/api/live").get_json()
    present = [p["id"] for p in live["in_station"]][:2]
    r = client.post("/api/standby/roster", json={"present": present}, headers=X).get_json()
    assert "SU448: 2 on board" in r["detail"]
    live = client.get("/api/live").get_json()
    assert len(live["riding"]["SU448"]) == 2 and sorted(p["id"] for p in live["in_station"]) == sorted(present)
    # Back in station by tap -> all units available
    assert client.post("/api/run/back", json={"unit": "SU448"}, headers=X).get_json()["ok"]
    d = connect(path)
    d.execute("INSERT INTO unit_clears (call_id, unit, raw) SELECT id, 'E441', '' FROM calls")
    d.commit(); d.close()
    with client.application.app_context():
        crews.recompute()
    time.sleep(0.2)
    assert any("All Hereford units available" in t for t in sent)


def test_phone_app_and_push(client, monkeypatch):
    tok = setup_admin(client)
    m = client.get("/manifest.webmanifest").get_json()
    assert m["start_url"] == "/live" and m["display"] == "standalone"
    assert client.get("/sw.js").status_code == 200 and b"showNotification" in client.get("/sw.js").data
    png = client.get("/icon-192.png")
    assert png.status_code == 200 and png.data[:4] == b"\x89PNG"
    page = client.get("/me/notifications").get_data(as_text=True)
    assert "Turn on notifications" in page
    key = re.search(r'const KEY = "([^"]+)"', page).group(1)
    import base64
    assert len(base64.urlsafe_b64decode(key + "==")) == 65     # uncompressed P-256 public key
    # subscribe (needs CSRF)
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": "x", "auth": "y"}}
    assert client.post("/api/push/subscribe", json={"subscription": sub}).status_code == 400
    r = client.post("/api/push/subscribe", json={"subscription": sub, "label": "Android"}, headers={"X-CSRF": tok})
    assert r.get_json()["ok"]
    sent = []
    import watchdesk.push as P
    monkeypatch.setattr(P, "_deliver", lambda subs, payload, ttl, urg, pem, contact, res:
                        [sent.append((s["endpoint"], payload)) or res.append((s["id"], "ok", "", "2026-01-01 00:00:00", 120)) for s in subs])
    t = client.post("/api/push/test", json={}, headers={"X-CSRF": tok}).get_json()
    assert t["ok"] and sent[-1][1]["title"].endswith("Test")
    # prefs: dispatch on by default, clear off; notifier routes to push even with GroupMe off
    from watchdesk import notify
    with client.application.app_context():
        sent.clear()
        notify.send("dispatch", "🟢 Hereford direct with E441")
        notify.send("clear", "E441 clear")
        import time; time.sleep(0.3)
    assert [p["body"] for _e, p in sent] == ["🟢 Hereford direct with E441"]
    # turning dispatch off
    client.post("/me/notifications", data={"csrf": tok, "clear": "1"})
    with client.application.app_context():
        sent.clear()
        notify.send("dispatch", "x"); notify.send("clear", "E441 clear")
        time.sleep(0.3)
    assert [p["body"] for _e, p in sent] == ["E441 clear"]
    # tunnel: real IP + https only when the request comes from cloudflared on localhost
    r = client.get("/login", headers={"X-Forwarded-Proto": "https"}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert "Strict-Transport-Security" in r.headers
    r = client.get("/login", headers={"X-Forwarded-Proto": "https"}, environ_base={"REMOTE_ADDR": "192.168.1.50"})
    assert "Strict-Transport-Security" not in r.headers
    # QR on Integrations
    client.post("/manage/integrations", data={"csrf": tok, "action": "public_url", "public_url": "https://desk.example.org"})
    assert "<svg" in client.get("/manage/setup/phones").get_data(as_text=True)


def test_radio_health(client, monkeypatch):
    tok = setup_admin(client)
    import time
    from watchdesk import radio, notify
    sent = []
    monkeypatch.setattr(notify, "send", lambda kind, text, **kw: sent.append((kind, text)) or (True, ""))
    with client.application.app_context():
        from watchdesk.db import set_setting, get_db
        assert radio.health()["state"] == "off"
        set_setting("radio_enabled", "1"); set_setting("radio_url", "http://x")
        now = time.time()
        set_setting("radio_last_ok", str(now - 5))
        assert radio.health(now)["state"] == "ok"
        set_setting("radio_last_ok", str(now - 400))
        h = radio.health(now)
        assert h["state"] == "down" and "6 min" in h["text"]
        radio.check_alert(now)
        radio.check_alert(now)
        assert [k for k, _ in sent] == ["system"] and "offline" in sent[0][1]
        set_setting("radio_last_ok", str(now))
        radio.heard(now - 3 * 3600)
        assert radio.health(now)["state"] == "quiet"
        radio.heard(now)
        radio.check_alert(now)
        assert "back" in sent[-1][1]
        get_db().commit()
    d = client.get("/api/live").get_json()
    assert d["radio"]["state"] in ("ok", "down")
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    assert client.post("/api/in/radio_heartbeat", json={}, headers=H).get_json()["ok"]
    assert client.post("/api/in/radio_heartbeat", json={}).status_code == 401


def test_bulk_logins(client, monkeypatch):
    tok = setup_admin(client)
    from io import BytesIO
    client.post("/manage/units/preset", data={"csrf": tok, "preset": "hereford"})
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv"), "driver_units": ["E441"]}, content_type="multipart/form-data")
    page = client.get("/manage/users/bulk").get_data(as_text=True)
    ids = re.findall(r'name="member_id" value="(\d+)"', page)
    assert ids and "1001" in page
    keep = ids[1:]                       # leave the first one out
    slips = client.post("/manage/users/bulk", data={"csrf": tok, "member_id": keep}).get_data(as_text=True)
    pws = re.findall(r"Temp password: <b>([a-z0-9-]+)</b>", slips)
    users = re.findall(r"User: <b>(\w+)</b>", slips)
    assert len(pws) == len(keep) and "<svg" in slips
    assert all(len(p) == 14 and not set(p) & set("lio01") for p in pws)
    # second run only offers the one left out
    assert len(re.findall(r'name="member_id" value="(\d+)"', client.get("/manage/users/bulk").get_data(as_text=True))) == 1
    # a member logs in with LOSAP + temp, must change, then lands on notifications
    client.post("/logout", data={"csrf": tok})
    t = csrf(client, "/login")
    client.post("/login", data={"csrf": t, "username": users[0], "password": pws[0]})
    r = client.get("/live")
    assert r.status_code == 302 and "/password" in r.headers["Location"]
    t = csrf(client, "/account/password")
    r = client.post("/account/password", data={"csrf": t, "current": pws[0], "password": "my own pass 1", "password2": "my own pass 1"})
    assert "/me/notifications" in r.headers["Location"]
    assert client.get("/manage/users").status_code == 403    # member, not admin
    # deactivating the member blocks the login
    from watchdesk.db import connect
    import os
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    d.execute("UPDATE members SET active = 0 WHERE losap = ?", (users[0],)); d.commit(); d.close()
    assert client.get("/live").status_code == 302


def test_phase1_timeclock_clock_compare_parity(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    from watchdesk.clock import parse_timeclock
    p = parse_timeclock("INOUT:frrio_us_md_bco_hereford:K3:IN\nNAME: x\nDT: 2026-12-03 15:07:45\n")
    assert p == {"station": "frrio_us_md_bco_hereford", "fob": "K3", "direction": "in", "local_time": "2026-12-03 15:07:45"}
    body = {"body": "INOUT:hereford:K3:IN\nDT: 2026-12-03 15:07:45"}
    # mirror mode: seen, not applied; clock buttons refused
    r = client.post("/api/in/timeclock", json=body, headers=H).get_json()
    assert "follows Node-RED" in r["result"] and r["mode"] == "mirror"
    assert client.post("/api/clock", json={"member_id": 1, "direction": "in"}, headers={"X-CSRF": tok}).get_json()["ok"] is False
    assert client.get("/api/live").get_json()["clock"] is None
    # switch to own roster
    client.post("/manage/integrations", data={"csrf": tok, "action": "roster_source", "roster_source": "own"})
    client.post("/api/in/roster", json={"roster": [{"id": "K1"}]}, headers=H)   # own mode: compared, not applied
    assert client.get("/api/live").get_json()["in_station"] == []
    r = client.post("/api/in/timeclock", json=body, headers=H).get_json()
    assert r["result"] == "Greg Lang clocked in"
    assert client.post("/api/in/timeclock", json={"body": "INOUT:h:ZZZ:IN"}, headers=H).get_json()["result"] == "fob ZZZ not in the roster"
    live = client.get("/api/live").get_json()
    assert [p["name"] for p in live["in_station"]] == ["G. Lang"] and live["clock"]["others"]
    # officer (admin) clocks Ryan in from the station screen, then out
    from watchdesk.db import connect
    import os
    d = connect(os.path.join(client.application.config["DATA_DIR"], "watchdesk.db"))
    ryan = d.execute("SELECT id FROM members WHERE losap = '1001'").fetchone()["id"]
    d.close()
    assert any(c["id"] == ryan for c in live["clock"]["candidates"])
    assert client.post("/api/clock", json={"member_id": ryan, "direction": "in"}, headers={"X-CSRF": tok}).get_json()["ok"]
    assert len(client.get("/api/live").get_json()["in_station"]) == 2
    assert client.post("/api/clock", json={"member_id": ryan, "direction": "out"}, headers={"X-CSRF": tok}).get_json()["ok"]
    assert client.post("/api/clock", json={"member_id": ryan, "direction": "in"}).status_code == 400   # no CSRF
    # compare with Node-RED: Node-RED says K1 (Ryan) is on, Watch Desk has Greg
    from watchdesk import mirror
    with client.application.app_context():
        from watchdesk.db import get_db
        diff = mirror.compare(get_db(), {"K1": {"displayName": "R. Campion"}})
    assert diff["only_node_red"] == ["Ryan Campion"] and diff["only_watch_desk"] == ["Greg Lang"]
    page = client.get("/manage/setup/transition").get_data(as_text=True)
    assert "Only in Node-RED" in page and "Ryan Campion" in page
    # parity: Node-RED's KGC post matched to the call by code + time
    call("TRBRD - TROUBLE BREATHING", "E441", ["K1", "K3"])
    import time as _t
    from watchdesk import parity
    with client.application.app_context():
        n = parity.apply_feed([{"sender_type": "bot", "created_at": int(_t.time()),
                                "text": "🟡 Hereford's received, waiting on a driver. KGC ⚡ 672\n\n🚨 TRBRD - TROUBLE BREATHING"}])
    assert n == 1
    pg = client.get("/parity").get_data(as_text=True)
    assert "Hereford&#39;s received" in pg and ("differ" in pg or "same" in pg)


def test_watchdog_alert(client, monkeypatch):
    tok = setup_admin(client)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    sub = {"endpoint": "https://fcm.googleapis.com/fcm/send/x", "keys": {"p256dh": "x", "auth": "y"}}
    client.post("/api/push/subscribe", json={"subscription": sub}, headers={"X-CSRF": tok})
    sent = []
    import watchdesk.push as P
    monkeypatch.setattr(P, "_deliver", lambda subs, payload, ttl, urg, pem, contact, res:
                        [sent.append(payload) or res.append((s["id"], "ok", "", "2026-01-01 00:00:00", 120)) for s in subs])
    assert client.post("/api/in/alert", json={"msg": "x"}).status_code == 401
    kuma = {"heartbeat": {"status": 0, "msg": "connect ECONNREFUSED"}, "monitor": {"name": "Node-RED"}, "msg": "[Node-RED] [🔴 Down]"}
    assert client.post("/api/in/alert", json=kuma, headers=H).get_json()["sent_to"] == 0   # off by default
    client.post("/me/notifications", data={"csrf": tok, "watchdog": "1"})
    client.post("/manage/integrations", data={"csrf": tok, "action": "save", "watchdog_url": "http://192.168.1.133:3001",
                                              "radio_url": "", "mirror_url": ""})
    import time
    client.post("/api/in/alert", json=kuma, headers=H); time.sleep(0.3)
    assert sent[-1]["body"] == "🔴 Node-RED DOWN · connect ECONNREFUSED" and sent[-1]["url"] == "http://192.168.1.133:3001"
    kuma["heartbeat"]["status"] = 1
    client.post("/api/in/alert", json=kuma, headers=H); time.sleep(0.3)
    assert sent[-1]["body"] == "✅ Node-RED back up"
    assert "✅ Node-RED back up" in client.get("/manage/setup/watchdog").get_data(as_text=True)


def test_crew_checklist_and_member_naming(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    client.post("/manage/integrations", data={"csrf": tok, "action": "roster_source", "roster_source": "own"})
    from watchdesk.db import connect
    import os
    path = os.path.join(client.application.config["DATA_DIR"], "watchdesk.db")
    d = connect(path)
    ids = {r["losap"]: r["id"] for r in d.execute("SELECT id, losap FROM members")}
    for l in ("1001", "1002", "1003", "1004"):
        d.execute("INSERT INTO on_duty (member_id, source) VALUES (?, 'x')", (ids[l],))
    d.commit(); d.close()
    call("TRBRD - TROUBLE BREATHING", "E441", [], keep_previous=True)
    d = connect(path); cid = d.execute("SELECT id FROM calls ORDER BY id DESC").fetchone()["id"]; d.close()
    X = {"X-CSRF": tok}
    client.post("/api/run/enroute", json={"unit": "SU448", "call_id": cid}, headers=X)
    # Checklist: exactly these two -> names + count, full for a medical
    r = client.post("/api/run/crew", json={"unit": "SU448", "member_ids": [ids["1001"], ids["1002"]]}, headers=X).get_json()
    assert r["ok"] and "full with 2" in r["detail"]
    live = client.get("/api/live").get_json()
    assert sorted(p["id"] for p in live["riding"]["SU448"]) == sorted([ids["1001"], ids["1002"]])
    assert len(live["in_station"]) == 2
    # Change it: swap one person -> still 2, names replaced
    client.post("/api/run/crew", json={"unit": "SU448", "member_ids": [ids["1001"], ids["1003"]]}, headers=X)
    live = client.get("/api/live").get_json()
    assert sorted(p["id"] for p in live["riding"]["SU448"]) == sorted([ids["1001"], ids["1003"]])
    # A member who isn't clocked in can't report; one who is can name others
    client.post("/manage/users", data={"csrf": tok, "action": "add", "username": "m1", "role": "member", "member_id": ids["1004"]})
    d = connect(path)
    from werkzeug.security import generate_password_hash
    d.execute("UPDATE users SET password_hash = ?, must_change_pw = 0 WHERE username = 'm1'", (generate_password_hash("member pass 1"),))
    d.commit(); d.close()
    client.post("/logout", data={"csrf": tok})
    t = csrf(client, "/login")
    client.post("/login", data={"csrf": t, "username": "m1", "password": "member pass 1"})
    t = re.search(r'name="csrf" content="([^"]+)"', client.get("/live").get_data(as_text=True)).group(1)
    r = client.post("/api/run/rider", json={"unit": "SU448", "member_id": ids["1002"]}, headers={"X-CSRF": t}).get_json()
    assert r["ok"]                                       # member 1004 is clocked in -> may name 1002
    assert client.get("/api/live").get_json()["me"]["can_report"] is True
    d = connect(path); d.execute("DELETE FROM on_duty WHERE member_id = ?", (ids["1004"],)); d.commit(); d.close()
    assert client.post("/api/run/count", json={"unit": "SU448", "count": 4}, headers={"X-CSRF": t}).status_code == 403


def test_live_reports_version_for_reload(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    from watchdesk import __version__
    assert client.get("/api/live").get_json()["version"] == __version__
    assert f'const BUILD = "{__version__}"' in client.get("/live").get_data(as_text=True)


def test_roster_everyone_present_sets_no_zero_count(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    call("SFRESD - STRUC FIRE", "E441", ["K1", "K3", "K4", "K5"])
    H = {"X-CSRF": tok}
    c = client.get("/api/live").get_json()["calls"][0]
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": c["id"]}, headers=H)
    d = client.get("/api/live").get_json()
    present = [p["id"] for p in d["in_station"]]
    assert client.post("/api/standby/roster", json={"present": present}, headers=H).get_json()["ok"]
    run = client.get("/api/live").get_json()["calls"][0]["units"][0]
    assert run["count"] is None     # nobody left and nobody named: not "short with 0"


def test_last_unit_clear_is_one_message(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    sent = []
    monkeypatch.setattr(n, "send", lambda kind, text, wait=False: sent.append((kind, text)) or (True, "x"))
    import watchdesk.crews as cr, watchdesk.clears as cl
    monkeypatch.setattr(cr, "notify", n); monkeypatch.setattr(cl, "notify", n)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    call("FIREARESD - FIRE ALARM", "E441", ["K1", "K3", "K4", "K5"])
    c = client.get("/api/live").get_json()["calls"][0]
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": c["id"]}, headers={"X-CSRF": tok})
    client.post("/api/run/count", json={"unit": "E441", "count": 4}, headers={"X-CSRF": tok})
    sent.clear()
    body = "CodeMessaging message: call 1 unit E441 loc X d 17:00:00 e 17:02:00 a 17:08:00 t 00:00:00 h 00:00:00 c 17:30:00 title FIRE ALARM"
    client.post("/api/in/cleartimes", json={"body": body}, headers=H)
    assert len(sent) == 1, sent
    kind, text = sent[0]
    assert kind == "standby" and "E441 clear" in text and "All" in text and "units available" in text


def test_gmail_direct(client, monkeypatch):
    """Watch Desk reads Gmail itself: routes by mailbox, tracks UIDs (catch-up after a drop), never marks read."""
    tok, call = _setup_calls(client, monkeypatch)
    from email.message import EmailMessage
    from watchdesk import gmail

    def mail(text, html=False):
        m = EmailMessage(); m["Subject"] = "x"; m["From"] = "a@b"; m["To"] = "c@d"
        if html:
            m.set_content("<html><body><p>" + text.replace("\n", "<br>") + "</p></body></html>", subtype="html")
        else:
            m.set_content(text)
        return m.as_bytes()

    class Fake:
        def __init__(self, msgs): self.msgs = msgs; self.flagged = False
        def search(self, crit):
            lo = int(crit[1].split(":")[0]); hi = max(self.msgs)
            return [u for u in self.msgs if u >= lo] or [hi]   # IMAP '*' always returns the newest
        def fetch(self, uids, parts): return {u: {b"BODY[]": self.msgs[u]} for u in uids}
        def add_flags(self, *a): self.flagged = True

    cad = ("BOX: 044-07 CALL: LIFTAST1 - LIFT ASSIST ADDR:6 PATCHWORK CT UNIT: E441 STA44A "
           "INFO: X DATE: 08-12-26 TIME: 23:50:24 GPS: 39.6 , -76.6 ID: F0812-262000222")
    f = Fake({10: mail("old mail"), 11: mail(cad, html=True)})
    app = client.application
    with app.app_context():
        from watchdesk.db import set_setting, get_db
        set_setting("gmail_last_clears", "10"); get_db().commit()
    assert gmail._process_new(app, f, "clears") == 1           # only UID 11 (10 already handled)
    assert gmail._process_new(app, f, "clears") == 0           # nothing new: '*' returns 11, filtered out
    with app.app_context():
        assert gmail.status()["clears"]["last_result"].startswith("dispatch:")
        assert get_db().execute("SELECT source FROM calls WHERE cad = '262000222'").fetchone()["source"] == "cad_email"
    # Two emails arrive while disconnected: both handled on the next pass, in order
    f.msgs[12] = mail("CodeMessaging message: call 1 unit E441 loc X d 17:00:00 e 17:02:00 a 17:08:00 t 00:00:00 h 00:00:00 c 17:30:00 title X")
    f.msgs[13] = mail("hello")
    assert gmail._process_new(app, f, "clears") == 2
    with app.app_context():
        from watchdesk.db import get_setting
        assert get_setting("gmail_last_clears") == "13"
    assert f.flagged is False                                   # read-only: never marks anything read
    # Timeclock mailbox routes to the clock
    t = Fake({5: mail("INOUT:44:12345:IN\nDT: 2026-12-04 18:00:00")})
    with app.app_context():
        set_setting("gmail_last_times", "4"); get_db().commit()
    assert gmail._process_new(app, t, "times") == 1
    with app.app_context():
        assert get_setting("timeclock_last")                    # recorded (acts only in Watch Desk mode)
    # Settings page saves without echoing the password back
    r = client.post("/manage/integrations", data={"csrf": tok, "action": "gmail", "gmail_enabled": "1",
                    "gmail_user": "station@example.com", "gmail_password": "abcd efgh ijkl mnop"}, follow_redirects=True)
    page = r.get_data(as_text=True)
    assert "Gmail settings saved" in page and "abcdefghijklmnop" not in page and "abcd efgh" not in page
    with app.app_context():
        assert get_setting("gmail_password") == "abcdefghijklmnop"


def test_signup_email_links(client):
    """Signup files a request; approving makes the login and emails a one-time set-password link."""
    tok = setup_admin(client)
    from io import BytesIO
    from watchdesk import mailer
    mailer._sent.clear()
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv")}, content_type="multipart/form-data")
    client.post("/logout", data={"csrf": tok})

    # Public pages work signed out
    page = client.get("/signup").get_data(as_text=True)
    assert "Request access" in page and "Forgot password" in client.get("/forgot").get_data(as_text=True)
    stok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    # Roster member (LOSAP + last name match) and a brand-new person
    r = client.post("/signup", data={"csrf": stok, "first": "Greg", "last": "lang", "losap": "1002", "email": "greg@example.com"})
    assert "Request sent" in r.get_data(as_text=True)
    r = client.post("/signup", data={"csrf": stok, "first": "Nora", "last": "New", "losap": "", "email": "nora@example.com"})
    assert "Request sent" in r.get_data(as_text=True)
    assert "Already requested" in client.post("/signup", data={"csrf": stok, "first": "Nora", "last": "New", "email": "nora@example.com"}).get_data(as_text=True)

    # Admin sees both, with a count in the nav
    tok = login(client, "corey", "correct horse 1")
    page = client.get("/manage/members").get_data(as_text=True)
    assert "Asking for access" in page and "Matched" in page and "Not on the roster yet" in page and 'class="count">2<' in page
    rids = re.findall(r'/manage/members/requests/(\d+)', page)
    r = client.post(f"/manage/members/requests/{rids[0]}", data={"csrf": tok, "action": "approve"}, follow_redirects=True)
    assert "Approved Greg Lang" in r.get_data(as_text=True)
    mail = mailer._sent[-1]
    assert mail["to"] == "greg@example.com" and "Sign in with: 1002 or greg@example.com" in mail["text"] and "Add to Home Screen" in mail["text"]
    link = re.search(r'(/welcome/[A-Za-z0-9_\-]+)', mail["text"]).group(1)
    # New person: approving adds a member and opens their page
    r = client.post(f"/manage/members/requests/{rids[1]}", data={"csrf": tok, "action": "approve"})
    assert "/manage/members/" in r.headers["Location"]
    assert "Nora" in client.get(r.headers["Location"]).get_data(as_text=True)

    # The emailed link sets a password once, then signs in
    client.post("/logout", data={"csrf": tok})
    page = client.get(link).get_data(as_text=True)
    assert "Welcome" in page and "1002" in page
    wtok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = client.post(link, data={"csrf": wtok, "password": "greg password 1", "password2": "greg password 1"})
    assert r.status_code == 302 and "/me/notifications" in r.headers["Location"]
    assert client.get(link).status_code == 410                     # used once
    client.post("/logout", data={"csrf": wtok})
    assert login(client, "1002", "greg password 1")
    client.post("/logout", data={"csrf": wtok})
    assert login(client, "Greg@Example.com", "greg password 1")      # email works too, any case
    client.post("/logout", data={"csrf": wtok})
    assert login(client, "greg@example.com", "wrong password") is None

    # Forgot password: same answer whether or not the login exists; real one gets a reset link
    client.post("/logout", data={"csrf": wtok})
    ftok = re.search(r'name="csrf" value="([^"]+)"', client.get("/forgot").get_data(as_text=True)).group(1)
    n = len(mailer._sent)
    assert "Check your email" in client.post("/forgot", data={"csrf": ftok, "who": "nobody"}).get_data(as_text=True)
    assert len(mailer._sent) == n
    client.post("/forgot", data={"csrf": ftok, "who": "greg@example.com"})
    assert len(mailer._sent) == n + 1 and "Reset your Watch Desk password" in mailer._sent[-1]["subject"]


def test_member_login_by_email(client):
    tok = setup_admin(client)
    from io import BytesIO
    from watchdesk import mailer
    mailer._sent.clear()
    client.post("/manage/import", data={"csrf": tok, "step": "apply", "url": "",
        "file": (BytesIO(CSV.encode()), "r.csv")}, content_type="multipart/form-data")
    page = client.get("/manage/members").get_data(as_text=True)
    mid = re.search(r'href="/manage/members/(\d+)"[^>]*>Jake Hammond', page).group(1)
    client.post(f"/manage/members/{mid}", data={"csrf": tok, "first": "Jake", "last": "Hammond", "losap": "1003",
                                               "fobs": "K4", "is_ff": "1", "is_emt": "1", "active": "1", "email": "jake@example.com"})
    r = client.post(f"/manage/members/{mid}/login", data={"csrf": tok, "username": "1003", "role": "member", "delivery": "email"},
                    follow_redirects=True)
    assert "Sign-in email sent to jake@example.com" in r.get_data(as_text=True)
    assert mailer._sent[-1]["to"] == "jake@example.com"
    r = client.post(f"/manage/members/{mid}/email-link", data={"csrf": tok}, follow_redirects=True)
    assert "Sign-in email sent" in r.get_data(as_text=True) and len(mailer._sent) == 2


def test_shared_email_cannot_sign_in(client):
    """Two members with the same email: email sign-in matches neither; LOSAP still works."""
    tok = setup_admin(client)
    from werkzeug.security import generate_password_hash
    with client.application.app_context():
        from watchdesk.db import get_db
        db = get_db()
        for losap, first in (("5001", "Ann"), ("5002", "Bob")):
            mid = db.execute("INSERT INTO members (losap, first, last, email) VALUES (?,?,'Shared','home@example.com')", (losap, first)).lastrowid
            db.execute("INSERT INTO users (username, password_hash, role, member_id) VALUES (?,?,'member',?)",
                       (losap, generate_password_hash("same password 1"), mid))
        db.commit()
    client.post("/logout", data={"csrf": tok})
    assert login(client, "home@example.com", "same password 1") is None
    assert login(client, "5001", "same password 1")


def test_test_call_never_blocks_a_real_call(client, monkeypatch):
    """Dec 5: E441 tapped enroute on a test call stayed 'out'; the real page said 'waiting on E441 (on another call)'."""
    tok, call = _setup_calls(client, monkeypatch)
    import watchdesk.notify as n
    sent = []
    monkeypatch.setattr(n, "send", lambda kind, text, wait=False: sent.append((kind, text)) or (True, "x"))
    import watchdesk.crews as cr, watchdesk.calls as ca
    monkeypatch.setattr(cr, "notify", n); monkeypatch.setattr(ca, "notify", n)
    page = client.post("/manage/integrations", data={"csrf": tok, "action": "token_new"}).get_data(as_text=True)
    H = {"Authorization": "Bearer " + re.search(r'(wd_[A-Za-z0-9_\-]+)', page).group(1)}
    client.post("/api/in/roster", json={"roster": [{"id": "K1"}, {"id": "K3"}, {"id": "K4"}, {"id": "K5"}]}, headers=H)
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"], "address": "X"})
    c = client.get("/api/live").get_json()["calls"][0]
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": c["id"]}, headers={"X-CSRF": tok})
    sent.clear()
    a911 = {"alert": {"id": 5512, "normalized_message": {"description": "GASRESD - RESIDENTIAL GAS LEAK",
            "units": "HAE1013 E441 zSTA45", "address": "20626 WEST LIBERTY RD"}}}
    r = client.post("/api/in/active911", json=a911, headers=H).get_json()
    assert "Direct" in r["posted"] and "another call" not in r["posted"]
    with client.application.app_context():
        from watchdesk.db import get_db
        db = get_db()
        assert db.execute("SELECT end_reason FROM unit_runs WHERE call_id = ?", (c["id"],)).fetchone()["end_reason"] == "replaced by a real call"
        # The crew going now starts a fresh run on the real call: no "now on" move message
        from watchdesk import crews
        crews.start("E441", None, "radio")
        assert not any("now on" in t for _k, t in sent)
        assert db.execute("SELECT call_id FROM unit_runs WHERE unit = 'E441' AND ended_at IS NULL").fetchone()["call_id"] == r["call_id"]


def test_runs_expire(client, monkeypatch):
    tok, call = _setup_calls(client, monkeypatch)
    client.post("/calls/test", data={"csrf": tok, "code": "TRBRD", "units": ["E441"], "address": "X"})
    c = client.get("/api/live").get_json()["calls"][0]
    client.post("/api/run/enroute", json={"unit": "E441", "call_id": c["id"]}, headers={"X-CSRF": tok})
    with client.application.app_context():
        from watchdesk.db import get_db
        from watchdesk import crews
        db = get_db()
        assert len(crews.active_runs(db)) == 1
        db.execute("UPDATE unit_runs SET started_at = datetime('now', '-16 minutes')"); db.commit()
        assert crews.active_runs(db) == []                                      # test run: over after 15 min
        db.execute("INSERT INTO unit_runs (unit, status, source, started_at) VALUES ('S442', 'on_scene', 'radio', datetime('now', '-5 hours'))")
        db.commit()
        assert len(crews.active_runs(db)) == 1                                  # long real call: still out at 5 h
        db.execute("UPDATE unit_runs SET started_at = datetime('now', '-7 hours') WHERE unit = 'S442'"); db.commit()
        assert crews.active_runs(db) == []
        assert db.execute("SELECT end_reason FROM unit_runs WHERE unit = 'S442'").fetchone()[0] == "ended automatically, no clear"
