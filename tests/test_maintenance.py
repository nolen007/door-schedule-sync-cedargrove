from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import bootstrap, cli, security
from app.db import SessionLocal
from app.models import Door, User
from app.routes.adhoc import parse_window

from .conftest import add_door


@pytest.mark.parametrize(("day", "start", "end", "error"), [
    ("2026-03-08", "02:15", "03:15", "spring-forward gap"),
    ("2026-11-01", "01:15", "03:15", "repeated fall-back hour"),
    ("2026-11-01", "03:15", "03:15", "must differ"),
])
def test_adhoc_rejects_unrepresentable_times(day, start, end, error):
    with pytest.raises(ValueError, match=error):
        parse_window(day, start, end, ZoneInfo("America/Chicago"))


def test_overnight_adhoc_resolves_to_utc():
    assert parse_window("2026-12-03", "23:00", "01:00", ZoneInfo("America/Chicago")) == (
        datetime(2026, 12, 4, 5), datetime(2026, 12, 4, 7)
    )


def test_concurrent_key_creation_and_permission_fix(tmp_path):
    path = tmp_path / "key"
    with ThreadPoolExecutor(8) as executor:
        values = list(executor.map(lambda _: bootstrap._read_or_create(
                                       str(path), lambda: bootstrap.secrets.token_urlsafe(32).encode()),
                                   range(8)))
    assert len(set(values)) == 1
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    assert bootstrap._read_or_create(str(path), lambda: pytest.fail("must preserve key")) == values[0]
    assert path.stat().st_mode & 0o777 == 0o600


def test_reset_password_cli_preserves_data_and_revokes_cookie(admin, tmp_path, monkeypatch):
    door_id = add_door(managed=True, unifi_schedule_id="sched-existing")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "data" / "app.db"))
    monkeypatch.setattr("sys.argv", ["app.cli", "reset-password", "admin"])
    monkeypatch.setattr(cli, "getpass", lambda prompt: "a new test password")
    assert cli.main() == 0
    assert admin.get("/").headers["location"].startswith("/login")
    with SessionLocal() as db:
        user = db.query(User).one()
        assert user.session_version == 2
        assert security.verify_password(user.password_hash, "a new test password")
        assert db.get(Door, door_id).unifi_schedule_id == "sched-existing"


def test_release_all_cli_restores_unlock_schedules_and_nothing_else(admin, fake_unifi):
    front = "a1b2c3d4-0000-4000-8000-000000000001"
    gym = "a1b2c3d4-0000-4000-8000-000000000002"
    written = {d: [{"start_time": "09:00:00", "end_time": "12:00:00"}] for d in ("monday", "tuesday")}
    fake_unifi.add_schedule("sched-front-unlock", "Front-Door-Dynamic", written)
    original = {"sunday": [{"start_time": "07:00:00", "end_time": "08:00:00"}]}
    door_id = add_door(front, managed=True, unlock_schedule_id="sched-front-unlock",
                       unlock_schedule_name="Front-Door-Dynamic", unlock_schedule_original=original,
                       last_pushed_week=written)
    gym_id = add_door(gym, "Gym Side", managed=True)  # never written: no controller call needed
    before_staff = fake_unifi.weekly("sched-staff")
    assert cli.release_all() == 0
    weekly = fake_unifi.weekly("sched-front-unlock")
    assert weekly["sunday"] == original["sunday"] and weekly["monday"] == [] and weekly["tuesday"] == []
    assert [c[1].rsplit("/", 1)[-1] for c in fake_unifi.writes()] == ["sched-front-unlock"]
    assert fake_unifi.weekly("sched-staff") == before_staff
    with SessionLocal() as db:
        assert not db.get(Door, door_id).managed and db.get(Door, door_id).unlock_schedule_id is None
        assert not db.get(Door, gym_id).managed


@pytest.mark.parametrize("url", [
    "http://example.test", "https://example.test/foo", "https://example.test?secret",
    "https://example.test#", "https://name:secret@example.test", "https://example.test:0",
])
def test_controller_accepts_https_origins_only(url):
    from app.unifi_client import normalize_base_url

    with pytest.raises(ValueError):
        normalize_base_url(url)


def test_controller_origin_canonicalizes_default_port_and_host():
    from app.unifi_client import normalize_base_url

    assert normalize_base_url("HTTPS://Example.Test/") == "https://example.test:12445"
    assert normalize_base_url("https://[2001:db8::1]:443") == "https://[2001:db8::1]:443"
