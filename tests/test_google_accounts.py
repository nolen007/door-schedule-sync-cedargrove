"""In-app Google service-account flow: key upload, test, Workspace resources,
door mapping, shared key, wizard. Google itself is faked."""

import json
import sqlite3

import httpx
import pytest
from sqlalchemy import create_engine

from app import calendars, crypto, google_accounts, migrations, sync_service
from app.calendars.base import CalendarError
from app.calendars.google_sa import API_BASE, DIRECTORY_BASE, DIRECTORY_SCOPES, GoogleServiceAccountProvider
from app.db import SessionLocal
from app.models import CalendarSource, Door, DoorCalendar, GoogleAccount
from app.settings_store import update_settings

from .conftest import add_door, configure, csrf_from, login
from .test_schedule_sync import page_csrf

SECRET = "-----BEGIN PRIVATE KEY-----SECRETSTUFF-----END PRIVATE KEY-----"
ADMIN = "admin@church.org"


def key_json(email="svc@proj.iam.gserviceaccount.com", **over):
    key = {"type": "service_account", "client_email": email, "private_key": SECRET,
           "private_key_id": "abcdef1234567890", "client_id": "112233445566778899",
           "token_uri": "https://oauth2.googleapis.com/token"}
    key.update(over)
    return json.dumps(key).encode()


RESOURCES = [
    {"resourceEmail": "c_back@resource.calendar.google.com", "resourceName": "Back Door", "buildingId": "Main"},
    {"resourceEmail": "c_front@resource.calendar.google.com", "resourceName": "Front Entrance"},
    {"resourceEmail": "c_misc@resource.calendar.google.com", "resourceName": "Projector"},
]


class FakeGoogle:
    """Answers Google's HTTP APIs and replaces the OAuth token call."""

    def __init__(self, web, monkeypatch):
        self.directory_ok = True
        self.token_error = None
        self.tokens = []  # (impersonate_user, scopes)
        self.events = {}  # calendar id -> list of event dicts
        self.pages = False
        web.add(f"{DIRECTORY_BASE}/customer/my_customer/resources/calendars", self.resources_handler)
        web.add(f"{API_BASE}/users/me/calendarList", lambda r: httpx.Response(200, json={"items": [
            {"id": "primary@church.org", "summary": "Staff"}]}))
        fake = self

        def fake_token(provider, scopes=None):
            scopes = scopes or ["cal"]
            fake.tokens.append((provider.config.get("impersonate_user"), scopes))
            if fake.token_error:
                raise CalendarError(fake.token_error)
            if scopes == DIRECTORY_SCOPES and not fake.directory_ok:
                raise CalendarError("Google says domain-wide delegation isn't set up for the directory scope.")
            return "tok"

        monkeypatch.setattr(GoogleServiceAccountProvider, "_token", fake_token)
        self.web = web

    def resources_handler(self, request):
        if self.pages and not request.url.params.get("pageToken"):
            return httpx.Response(200, json={"items": RESOURCES[:2], "nextPageToken": "p2"})
        if self.pages:
            return httpx.Response(200, json={"items": RESOURCES[2:]})
        return httpx.Response(200, json={"items": RESOURCES})

    def add_events(self, calendar_id, *events):
        url = f"{API_BASE}/calendars/{calendar_id.replace('@', '%40')}/events"
        self.web.add(url, lambda r: httpx.Response(200, json={"kind": "calendar#events", "items": list(events)}))


@pytest.fixture
def google(web, monkeypatch):
    return FakeGoogle(web, monkeypatch)


def upload(client, key=None, name="Church", user=ADMIN, base="/google", csrf_path=None, filename="key.json"):
    token = csrf_from(client.get(csrf_path or base).text)
    files = {"key_file": (filename, key if key is not None else key_json(), "application/json")}
    return client.post(f"{base}/new", data={"csrf_token": token, "name": name, "impersonate_user": user}, files=files)


def account_id(response) -> int:
    return int(response.headers["location"].split("?")[0].rstrip("/").split("/")[-1])


def doors():
    return add_door(name="Back Door"), add_door("a1b2c3d4-0000-4000-8000-000000000002", "Front Entrance")


# --- why it was missing: the UI now offers it -------------------------------


def test_calendars_page_and_wizard_offer_google(admin):
    page = admin.get("/calendars").text
    assert 'href="/google"' in page and "Google Calendar (service account)" in page
    assert "<details>\n    <summary>Advanced" not in page


def test_google_pages_need_a_login(client, app):
    configure(app)
    r = client.get("/google")
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


# --- key upload -----------------------------------------------------------


def test_upload_key_stores_it_encrypted_and_never_shows_it(admin, tmp_path):
    r = upload(admin)
    assert r.status_code == 303
    acct = account_id(r)
    page = admin.get(f"/google/{acct}").text
    assert "svc@proj.iam.gserviceaccount.com" in page and "112233445566778899" in page and "abcdef123456" in page
    assert "SECRETSTUFF" not in page and "SECRETSTUFF" not in admin.get("/google").text
    db_file = tmp_path / "data" / "app.db"
    raw = sqlite3.connect(db_file).execute("SELECT secret_enc, client_email, impersonate_user FROM google_accounts").fetchone()
    assert "SECRETSTUFF" not in raw[0] and raw[1] == "svc@proj.iam.gserviceaccount.com" and raw[2] == ADMIN
    with SessionLocal() as db:
        stored = crypto.decrypt_json(db.get(GoogleAccount, acct).secret_enc)["service_account_json"]
    assert "SECRETSTUFF" in stored
    # the same encrypted-at-rest guarantee as the other secrets: key files are private to the app user
    assert (tmp_path / "data" / "fernet.key").stat().st_mode & 0o077 == 0


def test_upload_accepts_pasted_json(admin):
    token = csrf_from(admin.get("/google").text)
    r = admin.post("/google/new", data={"csrf_token": token, "key_text": key_json().decode()})
    assert r.status_code == 303


@pytest.mark.parametrize("payload,message", [
    (b"", "Choose the service account"),
    (b"not json at all", "valid JSON"),
    (json.dumps({"type": "authorized_user", "client_email": "a@b.c", "private_key": "x"}).encode(), "service-account key"),
    (key_json(token_uri="https://evil.example/token"), "OAuth token endpoint"),
    (b"x" * 40000, "too large"),
])
def test_upload_rejects_things_that_are_not_service_account_keys(admin, payload, message):
    token = csrf_from(admin.get("/google").text)
    files = {"key_file": ("key.json", payload, "application/json")} if payload else None
    r = admin.post("/google/new", data={"csrf_token": token}, files=files)
    assert r.status_code == 400 and message in r.text
    with SessionLocal() as db:
        assert db.query(GoogleAccount).count() == 0


def test_bad_act_as_email_and_duplicate_key_are_rejected(admin):
    r = upload(admin, user="not an email")
    assert r.status_code == 400 and "email address" in r.text
    assert upload(admin).status_code == 303
    r = upload(admin)
    assert r.status_code == 400 and "already uploaded" in r.text


def test_upload_needs_csrf(admin):
    r = admin.post("/google/new", files={"key_file": ("k.json", key_json(), "application/json")})
    assert r.status_code == 403


# --- test button ----------------------------------------------------------


def test_test_button_reports_every_step(admin, google):
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/test", data={"csrf_token": csrf_from(page)})
    assert r.status_code == 200
    assert "Google accepted the key" in r.text and "1 calendar(s) visible" in r.text
    assert "3 resource calendar(s) found" in r.text and "Back Door" in r.text and "Staff" in r.text
    assert any(user == ADMIN for user, _ in google.tokens)
    assert "SECRETSTUFF" not in r.text


def test_test_button_explains_missing_directory_delegation(admin, google):
    google.directory_ok = False
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/test", data={"csrf_token": csrf_from(page)})
    assert "Google accepted the key" in r.text
    assert "directory scope" in r.text and "&#10007;" in r.text


def test_test_button_can_read_a_specific_calendar(admin, google):
    google.add_events("c_back@resource.calendar.google.com", {
        "id": "e1", "summary": "Men's group", "start": {"dateTime": "2099-01-01T10:00:00-06:00"},
        "end": {"dateTime": "2099-01-01T11:00:00-06:00"}})
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/test", data={"csrf_token": csrf_from(page),
                                                 "calendar_id": "c_back@resource.calendar.google.com"})
    assert "Read events from c_back@resource.calendar.google.com" in r.text


def test_test_button_surfaces_token_failure(admin, google):
    google.token_error = "Google rejected the \"Act as\" user admin@church.org."
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/test", data={"csrf_token": csrf_from(page)})
    assert "Act as" in r.text and r.text.count("&#10007;") >= 1


# --- resources -> calendars -> doors ----------------------------------------


def test_resources_page_suggests_doors_by_name(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}/resources").text
    assert "Back Door" in page and "Front Entrance" in page and "Projector" in page
    assert "c_back@resource.calendar.google.com" in page
    # Back Door resource preselected to Back Door; Projector has no suggestion and isn't ticked
    assert f'<option value="{back}" selected>' in page and f'<option value="{front}" selected>' in page
    assert page.count("checked") == 2 and "SECRETSTUFF" not in page


def test_resources_paginate(admin, google):
    google.pages = True
    acct = account_id(upload(admin))
    assert "Projector" in admin.get(f"/google/{acct}/resources").text


def test_adding_resources_creates_one_calendar_per_door_with_one_shared_key(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}/resources").text
    r = admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(page), "count": "3",
        "pick_0": "on", "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back),
        "pick_1": "on", "cal_1": "c_front@resource.calendar.google.com", "name_1": "Front Entrance", "door_1": str(front),
        "cal_2": "c_misc@resource.calendar.google.com", "name_2": "Projector", "door_2": "",
    })
    assert r.status_code == 303 and r.headers["location"].startswith("/calendars?msg=")
    with SessionLocal() as db:
        sources = db.query(CalendarSource).order_by(CalendarSource.id).all()
        assert [s.type for s in sources] == ["google_sa", "google_sa"]
        assert {s.config["account_id"] for s in sources} == {acct}
        assert all(s.secret_enc is None for s in sources), "no per-calendar copy of the key"
        links = {(l.door_id, db.get(CalendarSource, l.calendar_id).config["calendar_id"]) for l in db.query(DoorCalendar)}
    assert links == {(back, "c_back@resource.calendar.google.com"), (front, "c_front@resource.calendar.google.com")}
    # Adding the same resources again changes nothing
    r = admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "1",
        "pick_0": "on", "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back)})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 2 and db.query(DoorCalendar).count() == 2
    assert "already added" in admin.get(f"/google/{acct}/resources").text


def test_resource_calendar_events_are_read_acting_as_the_admin(admin, google):
    back, _ = doors()
    google.add_events("c_back@resource.calendar.google.com", {
        "id": "e1", "summary": "Men's group", "start": {"dateTime": "2099-01-01T10:00:00-06:00"},
        "end": {"dateTime": "2099-01-01T11:00:00-06:00"}})
    acct = account_id(upload(admin))
    admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "1", "pick_0": "on",
        "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back)})
    from datetime import datetime
    from zoneinfo import ZoneInfo
    chi = ZoneInfo("America/Chicago")
    with SessionLocal() as db:
        source = db.query(CalendarSource).one()
        google.tokens.clear()
        events = calendars.build_provider(source, chi).list_events(datetime(2098, 12, 31, tzinfo=chi),
                                                                   datetime(2099, 1, 3, tzinfo=chi))
    assert [e.title for e in events] == ["Men's group"]
    assert google.tokens and google.tokens[0][0] == ADMIN


def test_changing_the_act_as_user_applies_to_every_calendar(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "1", "pick_0": "on",
        "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back)})
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/settings", data={"csrf_token": csrf_from(page), "name": "Church 2",
                                                     "impersonate_user": "boss@church.org"},
                   files={"key_file": ("", b"", "application/octet-stream")})
    assert r.status_code == 303
    from zoneinfo import ZoneInfo
    with SessionLocal() as db:
        assert db.get(GoogleAccount, acct).name == "Church 2"
        provider = calendars.build_provider(db.query(CalendarSource).one(), ZoneInfo("UTC"))
    assert provider.config["impersonate_user"] == "boss@church.org"


def test_replacing_the_key_validates_and_keeps_calendars(admin, google):
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    bad = admin.post(f"/google/{acct}/settings", data={"csrf_token": csrf_from(page), "name": "x"},
                     files={"key_file": ("k.json", b"{}", "application/json")})
    assert bad.status_code == 400 and "service-account key" in bad.text
    ok = admin.post(f"/google/{acct}/settings", data={"csrf_token": csrf_from(page), "name": "x"},
                    files={"key_file": ("k.json", key_json("new@proj.iam.gserviceaccount.com"), "application/json")})
    assert ok.status_code == 303
    assert "new@proj.iam.gserviceaccount.com" in admin.get(f"/google/{acct}").text


def test_resource_list_failure_still_allows_typing_a_calendar_id(admin, google):
    google.directory_ok = False
    back, _ = doors()
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}/resources").text
    assert "directory scope" in page and "typing its calendar ID" in page
    r = admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(page), "count": "0", "manual_cal": "c_back@resource.calendar.google.com",
        "manual_name": "Back door", "manual_door": str(back)})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(CalendarSource).one().config["calendar_id"] == "c_back@resource.calendar.google.com"
        assert db.query(DoorCalendar).one().door_id == back


def test_nothing_selected_and_bad_ids_are_errors(admin, google):
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}/resources").text
    r = admin.post(f"/google/{acct}/resources", data={"csrf_token": csrf_from(page), "count": "0"})
    assert r.status_code == 400 and "Tick at least one" in r.text
    r = admin.post(f"/google/{acct}/resources", data={"csrf_token": csrf_from(page), "count": "0",
                                                      "manual_cal": "has space@x"})
    assert r.status_code == 400 and "valid calendar ID" in r.text
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 0


# --- bulk picker: one door per resource, one resource per door --------------


BACK = "c_back@resource.calendar.google.com"
FRONT = "c_front@resource.calendar.google.com"


def bulk(client, acct, *rows, **extra):
    """Submit ticked rows [(calendar id, door id or "")] to the bulk picker."""
    data = {"csrf_token": page_csrf(client, f"/google/{acct}/resources"), **extra}
    for i, (cal, door) in enumerate(rows):
        data |= {f"pick_{i}": "on", f"cal_{i}": cal, f"name_{i}": cal.split("@")[0], f"door_{i}": str(door)}
    return client.post(f"/google/{acct}/resources", data=data)


def mappings() -> set:
    """{(door id, source id)}"""
    with SessionLocal() as db:
        return {(link.door_id, link.calendar_id) for link in db.query(DoorCalendar)}


def add_source(cal=BACK, account=None, enabled=True, kind="google_sa", door=None, filter_text=None) -> int:
    with SessionLocal() as db:
        config = {"account_id": account, "calendar_id": cal} if kind == "google_sa" else {}
        src = CalendarSource(name=f"{kind} {account} {enabled}", type=kind, config=config, enabled=enabled,
                             secret_enc=None if kind == "google_sa" else crypto.encrypt_json({}))
        db.add(src)
        db.flush()
        if door:
            db.add(DoorCalendar(door_id=door, calendar_id=src.id, filter_text=filter_text))
        db.commit()
        return src.id


def source_for(cal) -> int:
    with SessionLocal() as db:
        return next(s.id for s in db.query(CalendarSource) if (s.config or {}).get("calendar_id") == cal)


def test_bulk_picker_moves_a_resource_and_replaces_the_doors_old_one(admin, google, monkeypatch):
    back, front = doors()
    acct = account_id(upload(admin))
    assert bulk(admin, acct, (BACK, back), (FRONT, front)).status_code == 303
    back_src, front_src = source_for(BACK), source_for(FRONT)
    ics_back = add_source(kind="ics", door=back)
    ics_front = add_source(kind="ics", door=front)
    synced = []
    monkeypatch.setattr(sync_service, "run_in_background", lambda trigger, ids=None: synced.append(ids))
    # Move the Back resource to the Front door: Back loses it, Front loses its old one.
    r = bulk(admin, acct, (BACK, front))
    assert r.status_code == 303 and "Unlinked 1 door" in r.headers["location"].replace("%20", " ")
    assert mappings() == {(front, back_src), (back, ics_back), (front, ics_front)}
    assert synced == [sorted([back, front])]


def test_bulk_picker_unlinks_a_resource_held_through_another_key_or_a_disabled_source(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    other = account_id(upload(admin, key=key_json("two@proj.iam.gserviceaccount.com")))
    add_source(account=other, door=back)
    add_source(account=acct, enabled=False, door=back)
    assert bulk(admin, acct, (BACK, front)).status_code == 303
    with SessionLocal() as db:
        link = db.query(DoorCalendar).one()
        assert link.door_id == front and link.calendar.enabled and link.calendar.config["account_id"] == acct


def test_bulk_picker_can_swap_two_doors(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    bulk(admin, acct, (BACK, back), (FRONT, front))
    assert bulk(admin, acct, (BACK, front), (FRONT, back)).status_code == 303
    assert mappings() == {(front, source_for(BACK)), (back, source_for(FRONT))}


def test_bulk_picker_without_a_door_leaves_mappings_alone(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    bulk(admin, acct, (BACK, back))
    before = mappings()
    assert bulk(admin, acct, (BACK, "")).status_code == 303
    assert mappings() == before


@pytest.mark.parametrize("case,message", [("resource", "more than one door"), ("door", "more than one resource")])
def test_bulk_picker_rejects_a_contradictory_submission(admin, google, case, message):
    back, front = doors()
    acct = account_id(upload(admin))
    rows = [(BACK, back), (BACK, front)] if case == "resource" else [(BACK, back), (FRONT, back)]
    r = bulk(admin, acct, *rows)
    assert r.status_code == 400 and message in r.text
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 0


def test_resources_page_does_not_preselect_a_replacement(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    add_source(cal="mine@resource.calendar.google.com", account=acct, door=back)
    page = admin.get(f"/google/{acct}/resources").text
    # only the Front Entrance row is ticked: ticking Back Door too would replace the Back door's resource
    assert page.count("checked") == 1


def many_resources(google, count):
    items = [{"resourceEmail": f"r{i:04}@resource.calendar.google.com", "resourceName": f"Room {i:04}"}
             for i in range(count)]
    google.web.add(f"{DIRECTORY_BASE}/customer/my_customer/resources/calendars",
                   lambda r: httpx.Response(200, json={"items": items}))
    return items


def test_every_listed_row_can_be_submitted_and_truncation_is_announced(admin, google):
    from app.routes.google import MAX_ROWS

    items = many_resources(google, MAX_ROWS + 30)
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}/resources").text
    assert f"shows the first {MAX_ROWS} of {MAX_ROWS + 30} resources" in page
    assert page.count('name="pick_') == MAX_ROWS
    # the whole list ticked, plus the typed row, fits within the form parser's limit
    r = bulk(admin, acct, *[(item["resourceEmail"], "") for item in items[:MAX_ROWS]],
             manual_cal="typed@resource.calendar.google.com", manual_name="Typed", manual_door="")
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == MAX_ROWS + 1


def test_a_short_list_is_not_reported_as_truncated(admin, google):
    acct = account_id(upload(admin))
    assert "cut off" not in admin.get(f"/google/{acct}/resources").text


def test_submitted_rows_beyond_the_listed_range_are_not_dropped(admin, google):
    acct = account_id(upload(admin))
    r = admin.post(f"/google/{acct}/resources", data={
        "csrf_token": page_csrf(admin, f"/google/{acct}/resources"), "count": "1",
        "pick_700": "on", "cal_700": BACK, "name_700": "Back", "door_700": ""})
    assert r.status_code == 303
    assert source_for(BACK)


# --- which source gets reused -----------------------------------------------


def test_only_an_enabled_source_on_the_same_key_is_reused(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    other = account_id(upload(admin, key=key_json("two@proj.iam.gserviceaccount.com")))
    unusable = {add_source(account=acct, enabled=False), add_source(account=other)}
    with SessionLocal() as db:
        assert google_accounts.existing_google_source(db, BACK, acct) is None
        source, created = google_accounts.set_door_resource(db, db.get(Door, back), db.get(GoogleAccount, acct), BACK)
        db.commit()
        assert created and source.id not in unusable and source.enabled and source.config["account_id"] == acct
        assert google_accounts.existing_google_source(db, BACK, acct).id == source.id
    assert mappings() == {(back, source.id)}


# --- the single-calendar form ---------------------------------------------


def test_calendar_form_without_a_key_points_to_the_upload(admin):
    page = admin.get("/calendars/new?type=google_sa").text
    assert "Upload a service account key" in page


def test_calendar_form_picks_a_resource_from_a_dropdown(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    page = admin.get(f"/calendars/new?type=google_sa&account={acct}&load=1").text
    assert 'name="resource_pick"' in page and "c_back@resource.calendar.google.com" in page
    r = admin.post("/calendars/new", data={
        "csrf_token": csrf_from(page), "type": "google_sa", "name": "Back door", "enabled": "on",
        "account_id": str(acct), "cfg_calendar_id": "", "resource_pick": "c_back@resource.calendar.google.com",
        f"door_{back}": "on"})
    assert r.status_code == 303
    with SessionLocal() as db:
        src = db.query(CalendarSource).one()
        assert src.config == {"account_id": acct, "calendar_id": "c_back@resource.calendar.google.com"}
        assert src.secret_enc is None
    # a manual ID wins over the dropdown, and the edit page renders
    page = admin.get(f"/calendars/{src.id}").text
    assert "c_back@resource.calendar.google.com" in page and "SECRETSTUFF" not in page


def test_calendar_form_requires_an_id(admin):
    acct = account_id(upload(admin))
    page = admin.get("/calendars/new?type=google_sa").text
    r = admin.post("/calendars/new", data={"csrf_token": csrf_from(page), "type": "google_sa", "name": "X",
                                           "account_id": str(acct), "cfg_calendar_id": ""})
    assert r.status_code == 400 and "calendar ID" in r.text


def test_resource_load_error_is_shown_in_the_form(admin, google):
    google.directory_ok = False
    acct = account_id(upload(admin))
    page = admin.get(f"/calendars/new?type=google_sa&account={acct}&load=1").text
    assert "directory scope" in page


def new_calendar(client, acct, *door_ids, name="Again", **extra):
    data = {"csrf_token": page_csrf(client, "/calendars/new?type=google_sa"), "type": "google_sa", "name": name,
            "enabled": "on", "account_id": str(acct), "cfg_calendar_id": BACK, **extra}
    data |= {f"door_{d}": "on" for d in door_ids}
    return client.post("/calendars/new", data=data)


def test_calendar_form_reuses_the_source_for_the_same_key_and_calendar(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    existing = add_source(account=acct, door=back, filter_text="Gym")
    r = new_calendar(admin, acct, back, front)
    assert r.status_code == 303 and r.headers["location"].startswith(f"/calendars/{existing}?msg=")
    assert "already added" in admin.get(r.headers["location"]).text
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 1
        # the earlier link keeps its filter when the new form leaves it blank
        assert {(l.door_id, l.filter_text) for l in db.query(DoorCalendar)} == {(back, "Gym"), (front, None)}
    # linking one door doesn't unlink the others
    assert new_calendar(admin, acct, front, **{f"filter_{front}": "Choir"}).status_code == 303
    with SessionLocal() as db:
        assert {(l.door_id, l.filter_text) for l in db.query(DoorCalendar)} == {(back, "Gym"), (front, "Choir")}


def test_calendar_form_does_not_reuse_a_disabled_or_other_key_source(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    other = account_id(upload(admin, key=key_json("two@proj.iam.gserviceaccount.com")))
    unusable = {add_source(account=acct, enabled=False), add_source(account=other)}
    r = new_calendar(admin, acct, back)
    assert r.status_code == 303
    (door_id, source_id), = mappings()
    assert door_id == back and source_id not in unusable


def two_keys(admin):
    return (account_id(upload(admin, name="Alpha")),
            account_id(upload(admin, name="Beta", key=key_json("two@proj.iam.gserviceaccount.com"))))


def hidden_account(page) -> str:
    return page.split('name="account_id" value="')[1].split('"')[0]


def test_editing_honors_the_key_selected_in_the_query_string(admin, google):
    first, second = two_keys(admin)
    source = add_source(account=first)
    assert hidden_account(admin.get(f"/calendars/{source}").text) == str(first)
    page = admin.get(f"/calendars/{source}?account={second}&load=1").text
    assert hidden_account(page) == str(second) and f'<option value="{second}" selected>' in page
    assert hidden_account(admin.get(f"/calendars/{source}?account={second}").text) == str(second)
    # an unknown key in the query string falls back to the saved one
    assert hidden_account(admin.get(f"/calendars/{source}?account=999&load=1").text) == str(first)
    r = admin.post(f"/calendars/{source}", data={"csrf_token": csrf_from(page), "name": "Moved", "enabled": "on",
                                                 "account_id": hidden_account(page), "cfg_calendar_id": BACK})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.get(CalendarSource, source).config == {"account_id": second, "calendar_id": BACK}


def test_a_failed_save_keeps_the_selected_key(admin, google):
    first, second = two_keys(admin)
    source = add_source(account=first)
    r = admin.post(f"/calendars/{source}", data={
        "csrf_token": page_csrf(admin, f"/calendars/{source}"), "name": "x", "account_id": str(second),
        "cfg_calendar_id": "has space@x"})
    assert r.status_code == 400 and hidden_account(r.text) == str(second) and "has space@x" in r.text
    with SessionLocal() as db:
        assert db.get(CalendarSource, source).config["account_id"] == first


# --- replacing a key with junk ----------------------------------------------


@pytest.mark.parametrize("junk", ["", "garbage", "-----BEGIN PRIVATE KEY-----"])
def test_junk_cannot_overwrite_a_working_key(admin, junk):
    acct = account_id(upload(admin))
    with SessionLocal() as db:
        before = db.get(GoogleAccount, acct).secret_enc
    r = admin.post(f"/google/{acct}/settings", data={"csrf_token": page_csrf(admin, f"/google/{acct}"), "name": "x"},
                   files={"key_file": ("k.json", key_json(private_key=junk), "application/json")})
    assert r.status_code == 400 and "PEM private key" in r.text
    with SessionLocal() as db:
        account = db.get(GoogleAccount, acct)
        assert account.secret_enc == before and account.name == "Church"


# --- migration 16: ids are never reused -------------------------------------


def test_a_deleted_keys_id_is_not_reused(admin):
    first = account_id(upload(admin))
    admin.post(f"/google/{first}/delete", data={"csrf_token": page_csrf(admin, f"/google/{first}")})
    assert account_id(upload(admin)) > first


@pytest.mark.parametrize("orphan,next_id", [(None, 8), (12, 13)])
def test_upgrade_from_15_keeps_accounts_calendars_and_mappings(tmp_path, monkeypatch, orphan, next_id):
    engine = create_engine(f"sqlite:///{tmp_path / 'v15.db'}")
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", [m for m in migrations.MIGRATIONS if m[0] <= 15])
        assert migrations.run(engine) == 15
    insert = ("INSERT INTO google_accounts (name, client_email, secret_enc, created_at) "
              "VALUES ('new', 'n@x', 's', CURRENT_TIMESTAMP)")
    with engine.begin() as conn:
        for acct in (3, 7):
            conn.exec_driver_sql("INSERT INTO google_accounts VALUES (?, 'k', 'k@x', 'cid', 'pk', 'a@x', 'enc', "
                                 "'2026-01-01 00:00:00')", (acct,))
        conn.exec_driver_sql("INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at) "
                             "VALUES (1, 'd', 'Door', '{}', CURRENT_TIMESTAMP)")
        for source_id, acct in enumerate([7, orphan], start=1):
            if acct:
                conn.exec_driver_sql("INSERT INTO calendar_sources (id, name, type, config, created_at) "
                                     "VALUES (?, 'c', 'google_sa', ?, CURRENT_TIMESTAMP)",
                                     (source_id, json.dumps({"account_id": acct, "calendar_id": "x"})))
        conn.exec_driver_sql("INSERT INTO door_calendars (door_id, calendar_id) VALUES (1, 1)")
        accounts = conn.exec_driver_sql("SELECT * FROM google_accounts ORDER BY id").fetchall()
        sources = conn.exec_driver_sql("SELECT * FROM calendar_sources ORDER BY id").fetchall()
    assert migrations.run(engine) == migrations.MIGRATIONS[-1][0]
    with engine.begin() as conn:
        assert conn.exec_driver_sql("SELECT * FROM google_accounts ORDER BY id").fetchall() == accounts
        assert conn.exec_driver_sql("SELECT * FROM calendar_sources ORDER BY id").fetchall() == sources
        assert conn.exec_driver_sql("SELECT door_id, calendar_id FROM door_calendars").fetchall() == [(1, 1)]
        assert conn.exec_driver_sql(insert).lastrowid == next_id
        conn.exec_driver_sql("DELETE FROM google_accounts WHERE id = ?", (next_id,))
        assert conn.exec_driver_sql(insert).lastrowid == next_id + 1


def test_upgrade_from_15_with_no_accounts(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", [m for m in migrations.MIGRATIONS if m[0] <= 15])
        migrations.run(engine)
    migrations.run(engine)
    with engine.begin() as conn:
        assert conn.exec_driver_sql("INSERT INTO google_accounts (name, client_email, secret_enc, created_at) "
                                    "VALUES ('n', 'n@x', 's', CURRENT_TIMESTAMP)").lastrowid == 1


# --- deleting keys ---------------------------------------------------------


def test_a_key_in_use_cannot_be_deleted_but_an_unused_one_can(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "0",
        "manual_cal": "c_back@resource.calendar.google.com", "manual_name": "Back", "manual_door": str(back)})
    page = admin.get(f"/google/{acct}").text
    r = admin.post(f"/google/{acct}/delete", data={"csrf_token": csrf_from(page)})
    assert r.status_code == 400 and "use this key" in r.text
    with SessionLocal() as db:
        db.query(CalendarSource).delete()
        db.commit()
    r = admin.post(f"/google/{acct}/delete", data={"csrf_token": csrf_from(page)})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(GoogleAccount).count() == 0


def test_calendar_whose_key_was_removed_fails_cleanly(admin):
    from zoneinfo import ZoneInfo
    with SessionLocal() as db:
        src = CalendarSource(name="Orphan", type="google_sa", config={"account_id": 99, "calendar_id": "x"},
                             enabled=True)
        db.add(src)
        db.commit()
        with pytest.raises(CalendarError, match="removed"):
            calendars.build_provider(src, ZoneInfo("UTC"))


# --- wizard ----------------------------------------------------------------


def test_wizard_google_flow(app, client, google):
    configure(app)
    update_settings(setup_complete=False)
    login(client)
    back, front = doors()
    with SessionLocal() as db:
        db.query(Door).update({"managed": True})
        db.commit()
    page = client.get("/setup/calendar").text
    assert 'href="/setup/google"' in page and "Set up Google Calendar" in page
    r = upload(client, base="/setup/google")
    assert r.status_code == 303 and r.headers["location"].startswith("/setup/google/")
    acct = account_id(r)
    detail = client.get(f"/setup/google/{acct}").text
    assert "112233445566778899" in detail and "Back to" in detail and "SECRETSTUFF" not in detail
    resources = client.get(f"/setup/google/{acct}/resources")
    assert resources.status_code == 200 and "Back Door" in resources.text
    r = client.post(f"/setup/google/{acct}/resources", data={
        "csrf_token": csrf_from(resources.text), "count": "1", "pick_0": "on",
        "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back)})
    assert r.status_code == 303 and r.headers["location"] == "/setup/finish"
    google.add_events("c_back@resource.calendar.google.com", {
        "id": "e1", "summary": "Men's group", "start": {"dateTime": "2099-01-01T10:00:00-06:00"},
        "end": {"dateTime": "2099-01-01T11:00:00-06:00"}})
    finish = client.get("/setup/finish")
    assert finish.status_code == 200 and "Back Door" in finish.text and "SECRETSTUFF" not in finish.text
    # the wizard page after setup is closed to /setup
    assert "Google" in client.get("/setup/calendar").text


# --- helpers ---------------------------------------------------------------


class _D:
    def __init__(self, id, name):
        self.id, self.display_name, self.unifi_name = id, name, name


@pytest.mark.parametrize("resource,expected", [
    ("Back Door", 1), ("back door", 1), ("Front Entrance - Main", 2), ("Gym", 3),
    ("Projector", None), ("Door", None),
])
def test_suggest_door(resource, expected):
    ds = [_D(1, "Back Door"), _D(2, "Front Entrance"), _D(3, "Gym Side")]
    assert google_accounts.suggest_door(resource, ds) == expected


def test_suggest_door_ignores_ambiguous_matches():
    ds = [_D(1, "Gym North"), _D(2, "Gym South")]
    assert google_accounts.suggest_door("Gym", ds) is None
    assert google_accounts.suggest_door("Gym North", ds) == 1


# --- per-door Calendar resource picker --------------------------------------


def test_door_page_shows_picker_and_current_mapping(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "1", "pick_0": "on",
        "cal_0": "c_back@resource.calendar.google.com", "name_0": "Back Door", "door_0": str(back)})
    page = admin.get(f"/doors/{back}").text
    assert "Calendar resource" in page
    assert "c_back@resource.calendar.google.com" in page and "Back Door" in page
    assert 'name="resource_pick"' in page and "Front Entrance" in page
    assert "Pick from Workspace resources" in page
    assert "SECRETSTUFF" not in page
    # the other door has no mapping yet and is suggested Front Entrance
    other = admin.get(f"/doors/{front}").text
    assert "No Google resource is mapped" in other
    assert 'value="c_front@resource.calendar.google.com"' in other and "selected" in other


def test_door_page_sets_resource_and_reuses_existing_source(admin, google):
    back, front = doors()
    acct = account_id(upload(admin))
    # Pre-create a source for the front resource with no door
    admin.post(f"/google/{acct}/resources", data={
        "csrf_token": csrf_from(admin.get(f"/google/{acct}/resources").text), "count": "1", "pick_0": "on",
        "cal_0": "c_front@resource.calendar.google.com", "name_0": "Front Entrance", "door_0": ""})
    with SessionLocal() as db:
        existing = db.query(CalendarSource).one().id
    page = admin.get(f"/doors/{front}").text
    r = admin.post(f"/doors/{front}/calendar-resource", data={
        "csrf_token": csrf_from(page), "account_id": str(acct),
        "resource_pick": "c_front@resource.calendar.google.com", "resource_name": "Front Entrance"})
    assert r.status_code == 303
    with SessionLocal() as db:
        sources = db.query(CalendarSource).all()
        assert len(sources) == 1 and sources[0].id == existing
        assert db.query(DoorCalendar).filter(DoorCalendar.door_id == front, DoorCalendar.calendar_id == existing).one()
    # Setting the same resource again is a no-op (still one source, one link)
    admin.post(f"/doors/{front}/calendar-resource", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{front}").text), "account_id": str(acct),
        "resource_pick": "c_front@resource.calendar.google.com"})
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 1
        assert db.query(DoorCalendar).count() == 1


def test_changing_a_door_resource_unlinks_the_old_one_and_keeps_ics(admin, google):
    from app import crypto
    back, front = doors()
    acct = account_id(upload(admin))
    admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{back}").text), "account_id": str(acct),
        "calendar_id": "c_back@resource.calendar.google.com", "resource_name": "Back Door"})
    with SessionLocal() as db:
        ics = CalendarSource(name="Building ICS", type="ics", config={"url": "https://cal.example.org/x.ics"},
                             secret_enc=crypto.encrypt_json({}), enabled=True)
        db.add(ics)
        db.flush()
        db.add(DoorCalendar(door_id=back, calendar_id=ics.id, filter_text=None))
        db.commit()
        ics_id = ics.id
    r = admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{back}").text), "account_id": str(acct),
        "calendar_id": "c_front@resource.calendar.google.com", "resource_name": "Front Entrance"})
    assert r.status_code == 303
    with SessionLocal() as db:
        links = db.query(DoorCalendar).filter(DoorCalendar.door_id == back).all()
        cals = {db.get(CalendarSource, link.calendar_id).type: db.get(CalendarSource, link.calendar_id).config
                for link in links}
        assert set(cals) == {"google_sa", "ics"}
        assert cals["google_sa"]["calendar_id"] == "c_front@resource.calendar.google.com"
        assert any(link.calendar_id == ics_id for link in links)
        # old google source remains (not deleted), just unmapped from this door
        assert db.query(CalendarSource).filter(CalendarSource.name == "Back Door").count() == 1


def test_remove_mapping_leaves_the_source(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{back}").text), "account_id": str(acct),
        "calendar_id": "c_back@resource.calendar.google.com", "resource_name": "Back Door"})
    with SessionLocal() as db:
        source_id = db.query(CalendarSource).one().id
    r = admin.post(f"/doors/{back}/calendar-resource/remove", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{back}").text), "source_id": str(source_id)})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(DoorCalendar).count() == 0
        assert db.query(CalendarSource).count() == 1
    assert "No Google resource is mapped" in admin.get(f"/doors/{back}").text


def test_door_picker_accepts_a_typed_id_when_the_list_fails(admin, google):
    google.directory_ok = False
    back, _ = doors()
    acct = account_id(upload(admin))
    page = admin.get(f"/doors/{back}").text
    assert "directory scope" in page and "calendar_id" in page
    r = admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(page), "account_id": str(acct),
        "calendar_id": "c_back@resource.calendar.google.com", "resource_name": "Back Door"})
    assert r.status_code == 303
    with SessionLocal() as db:
        assert db.query(CalendarSource).one().config["calendar_id"] == "c_back@resource.calendar.google.com"


def test_door_picker_without_a_key_points_to_upload(admin):
    back, _ = doors()
    page = admin.get(f"/doors/{back}").text
    assert "Upload a service account key" in page
    r = admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(page), "calendar_id": "c_back@resource.calendar.google.com"})
    assert r.status_code == 303 and "error=" in r.headers["location"]


def test_door_picker_needs_csrf_and_rejects_bad_ids(admin, google):
    back, _ = doors()
    acct = account_id(upload(admin))
    r = admin.post(f"/doors/{back}/calendar-resource", data={"account_id": str(acct), "calendar_id": "x@y"})
    assert r.status_code == 403
    r = admin.post(f"/doors/{back}/calendar-resource", data={
        "csrf_token": csrf_from(admin.get(f"/doors/{back}").text), "account_id": str(acct),
        "calendar_id": "has space@x"})
    assert r.status_code == 303 and "error=" in r.headers["location"]
    with SessionLocal() as db:
        assert db.query(CalendarSource).count() == 0


def test_google_page_explains_one_resource_per_door(admin, google):
    acct = account_id(upload(admin))
    page = admin.get(f"/google/{acct}").text
    assert "Pick from Workspace resources" in page
    assert "its own" in page.lower() or "one go" in page
    assert 'href="/google/%d/resources"' % acct in page or f"/google/{acct}/resources" in page
