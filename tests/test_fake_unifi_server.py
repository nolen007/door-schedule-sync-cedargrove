"""Standalone fake UniFi Access server used for hardware-free demos."""

import json
from pathlib import Path

import httpx
import pytest

from app import tls
from tests.fakes import GOOD_TOKEN
from tools.fake_unifi.server import (
    DEFAULT_TOKEN,
    FELLOWSHIP,
    FRONT_OFFICE,
    GYM,
    YOUTH_ROOM,
    demo_controller,
    door_states,
    ensure_cert,
    inspect_html,
    inventory,
    load_state,
    save_state,
    serve,
)


AUTH = {"Authorization": f"Bearer {DEFAULT_TOKEN}", "Content-Type": "application/json"}


def _api(unifi, method, path, body=None):
    content = json.dumps(body) if body is not None else None
    return unifi.handle(httpx.Request(method, f"https://fake/api/v1/developer{path}", headers=AUTH, content=content))


def test_demo_controller_has_four_locked_doors_two_schedules_assigned():
    unifi = demo_controller()
    assert {d["name"] for d in unifi.doors} == {"Front Office", "Fellowship Hall", "Youth Room", "Gym"}
    assert unifi.token == DEFAULT_TOKEN
    states = {s["name"]: s for s in door_states(unifi)}
    assert all(s["lock"] == "locked" for s in states.values())
    assert states["Gym"]["unlock_schedule"] == "Gym-Door-Dynamic" and states["Youth Room"]["unlock_schedule"] is None


def test_demo_token_is_required_and_doors_are_listed():
    unifi = demo_controller()
    denied = unifi.handle(httpx.Request("GET", "https://fake/api/v1/developer/doors"))
    assert denied.status_code == 401
    still_default = httpx.Request("GET", "https://fake/api/v1/developer/doors",
                                  headers={"Authorization": f"Bearer {GOOD_TOKEN}"})
    assert unifi.handle(still_default).status_code == 401
    ok = unifi.handle(httpx.Request("GET", "https://fake/api/v1/developer/doors", headers=AUTH))
    assert ok.status_code == 200
    assert {d["id"] for d in ok.json()["data"]} == {FRONT_OFFICE, FELLOWSHIP, YOUTH_ROOM, GYM}
    assert {d["door_lock_relay_status"] for d in ok.json()["data"]} == {"lock"}


def test_door_unlocks_during_its_assigned_schedules_hours():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    unifi = demo_controller()
    chi = ZoneInfo("America/Chicago")
    noon = datetime(2030, 1, 9, 12, 0, tzinfo=chi)  # a Wednesday
    unifi.clock = lambda: noon.timestamp()
    assert not unifi.unlocked(GYM)
    week = {d: [] for d in ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")}
    week["wednesday"] = [{"start_time": "11:00:00", "end_time": "13:00:00"}]
    assert _api(unifi, "PUT", "/access_policies/schedules/sched-gym-unlock",
                {"name": "Gym-Door-Dynamic", "week_schedule": week}).status_code == 200
    assert unifi.unlocked(GYM) and not unifi.unlocked(FRONT_OFFICE) and not unifi.unlocked(YOUTH_ROOM)
    assert _api(unifi, "GET", "/doors").json()["data"][3]["door_lock_relay_status"] == "unlock"
    unifi.clock = lambda: datetime(2030, 1, 9, 13, 30, tzinfo=chi).timestamp()
    assert not unifi.unlocked(GYM)
    # Updates validate like the reference: all-day names must be unique and times well formed.
    assert _api(unifi, "PUT", "/access_policies/schedules/sched-gym-unlock",
                {"name": "Building Hours", "week_schedule": week}).status_code == 400
    assert _api(unifi, "PUT", "/access_policies/schedules/sched-gym-unlock",
                {"week_schedule": {"monday": [{"start_time": "9:00", "end_time": "10:00:00"}]}}).status_code == 400


def test_state_round_trip_keeps_schedules_and_assignments(tmp_path):
    unifi = demo_controller()
    week = {d: [] for d in ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")}
    week["monday"] = [{"start_time": "09:00:00", "end_time": "10:00:00"}]
    _api(unifi, "PUT", "/access_policies/schedules/sched-front-office-unlock",
         {"name": "Front-Office-Door-Dynamic", "week_schedule": week})
    unifi.door_unlock_schedule[YOUTH_ROOM] = "sched-building"
    path = tmp_path / "state.json"
    save_state(unifi, path)
    fresh = demo_controller()
    assert load_state(fresh, path)
    assert fresh.weekly("sched-front-office-unlock")["monday"] == week["monday"]
    assert fresh.door_unlock_schedule[YOUTH_ROOM] == "sched-building"
    page = inspect_html(fresh)
    assert "Front-Office-Door-Dynamic" in page and "Mon 09:00-10:00" in page and "Assign as Unlock Schedule" in page
    assert "used by access policy" in page and "no access-policy, user, credential or holiday changes" in page
    assert inventory(fresh)["doors"][0]["unlock_schedule"] == "Front-Office-Door-Dynamic"


def test_old_state_files_without_assignments_are_reseeded(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"token": "x", "doors": [dict(d) for d in demo_controller().doors],
                                "schedules": {"old": {"id": "old", "name": "Old"}}, "lock_rules": {}}))
    fresh = demo_controller()
    assert load_state(fresh, path)
    assert "sched-gym-unlock" in fresh.schedules and fresh.door_unlock_schedule[GYM] == "sched-gym-unlock"


def test_unexpected_writes_are_flagged():
    unifi = demo_controller()
    _api(unifi, "PUT", "/access_policies/pol-staff", {"schedule_id": "sched-always"})
    assert inventory(unifi)["unexpected_writes"]
    assert "Unexpected writes received" in inspect_html(unifi)


def test_https_server_serves_inspect_page_and_developer_api(tmp_path):
    cert, key = ensure_cert(tmp_path / "certs", ["127.0.0.1", "localhost"])
    assert cert.is_file() and key.is_file()
    # Reuse the same cert on a second call.
    assert ensure_cert(tmp_path / "certs", ["127.0.0.1"]) == (cert, key)

    httpd = serve("127.0.0.1", 0, tmp_path / "data", DEFAULT_TOKEN, ["127.0.0.1"])
    port = httpd.server_address[1]
    import threading
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        ctx = httpx.create_ssl_context()
        ctx.check_hostname = False
        ctx.verify_mode = 0
        with httpx.Client(verify=False, timeout=5) as client:
            home = client.get(f"https://127.0.0.1:{port}/")
            assert home.status_code == 200 and "Front Office" in home.text
            state = client.get(f"https://127.0.0.1:{port}/state")
            assert state.status_code == 200 and state.json()["doors"][0]["lock"] == "locked"
            week = {d: [] for d in ("sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday")}
            week["monday"] = [{"start_time": "09:00:00", "end_time": "10:00:00"}]
            put = client.put(f"https://127.0.0.1:{port}/api/v1/developer/access_policies/schedules/sched-gym-unlock",
                             headers={"Authorization": f"Bearer {DEFAULT_TOKEN}"},
                             json={"name": "Gym-Door-Dynamic", "week_schedule": week})
            assert put.status_code == 200
            assert "Gym-Door-Dynamic: weekly grid set to Mon 09:00-10:00 - ok" in client.get(f"https://127.0.0.1:{port}/").text
            assigned = client.post(f"https://127.0.0.1:{port}/demo/assign", data={"door": YOUTH_ROOM,
                                                                                "schedule": "sched-gym-unlock"},
                                   follow_redirects=False)
            assert assigned.status_code == 303
            assert client.get(f"https://127.0.0.1:{port}/state").json()["doors"][2]["unlock_schedule"] == "Gym-Door-Dynamic"
            listed = client.get(
                f"https://127.0.0.1:{port}/api/v1/developer/doors",
                headers={"Authorization": f"Bearer {DEFAULT_TOKEN}"},
            )
            assert listed.status_code == 200
            assert {d["name"] for d in listed.json()["data"]} == {
                "Front Office", "Fellowship Hall", "Youth Room", "Gym",
            }
        info = tls.fetch_leaf_certificate("127.0.0.1", port)
        assert info.self_signed and info.sha256
    finally:
        httpd.shutdown()
        httpd.server_close()
