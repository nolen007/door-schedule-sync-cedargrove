import sqlite3

import pytest
from sqlalchemy import create_engine, inspect

from app import db as dbmod
from app import migrations
from app.db import Base


def test_fresh_database_matches_models(tmp_path):
    path = tmp_path / "fresh.db"
    engine = dbmod.init_engine(str(path))
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    for table in Base.metadata.sorted_tables:
        assert table.name in tables, f"migration is missing table {table.name}"
        db_cols = {c["name"]: c for c in insp.get_columns(table.name)}
        model_cols = {c.name: c for c in table.columns}
        assert set(db_cols) == set(model_cols), f"{table.name}: {set(db_cols) ^ set(model_cols)}"
        for name, col in model_cols.items():
            assert bool(db_cols[name]["nullable"]) == bool(col.nullable) or col.primary_key, (
                f"{table.name}.{name} nullability differs"
            )
    with engine.connect() as conn:
        assert migrations.current_version(conn) == migrations.MIGRATIONS[-1][0]


def test_migrations_are_idempotent(tmp_path):
    path = str(tmp_path / "again.db")
    dbmod.init_engine(path)
    engine = create_engine(f"sqlite:///{path}")
    assert migrations.run(engine) == migrations.MIGRATIONS[-1][0]


def test_upgrade_flags_old_managed_schedules_with_unconfirmed_writes(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'v16.db'}")
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", migrations.MIGRATIONS[:-1])
        assert migrations.run(engine) == 16
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at, managed, unlock_schedule_id) "
            "VALUES (1, 'managed', 'Managed', '{}', CURRENT_TIMESTAMP, 1, 'schedule'), "
            "(2, 'paused', 'Paused', '{}', CURRENT_TIMESTAMP, 0, NULL)"
        )
    migrations.run(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT schedule_write_attempted FROM doors ORDER BY id").all() == [(1,), (0,)]


def test_legacy_database_is_refused(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE doors (id INTEGER PRIMARY KEY, name TEXT, dynamic_schedule_name TEXT)")
    conn.commit()
    conn.close()
    with pytest.raises(migrations.LegacyDatabaseError):
        migrations.run(create_engine(f"sqlite:///{path}"))


def test_upgrade_converts_adhoc_and_encrypts_existing_feed(tmp_path, monkeypatch):
    from app import bootstrap, crypto

    path = tmp_path / "upgrade.db"
    bootstrap.init(str(path))
    engine = create_engine(f"sqlite:///{path}")
    latest = migrations.MIGRATIONS
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", latest[:6])
        migrations.run(engine)
    url = "https://calendar.test/private-feed"
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_settings (id, timezone, webhook_token) VALUES (1, ?, 'old-token')",
                             ("America/Chicago",))
        conn.exec_driver_sql("INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at) "
                             "VALUES (1, 'test-door', 'Door', '{}', CURRENT_TIMESTAMP)")
        conn.exec_driver_sql("INSERT INTO adhoc_windows (door_id, start_time, end_time, created_at) "
                             "VALUES (1, '2026-12-03 23:00:00', '2026-12-04 01:00:00', CURRENT_TIMESTAMP)")
        conn.exec_driver_sql("INSERT INTO calendar_sources (name, type, config, created_at) "
                             "VALUES ('Secret calendar', 'ics', ?, CURRENT_TIMESTAMP)",
                             ('{"url": "' + url + '"}',))
    migrations.run(engine)
    with engine.connect() as conn:
        start, end = conn.exec_driver_sql("SELECT start_time, end_time FROM adhoc_windows").one()
        assert (start, end) == ("2026-12-04 05:00:00", "2026-12-04 07:00:00")
        config, secret = conn.exec_driver_sql("SELECT config, secret_enc FROM calendar_sources").one()
        assert config == "{}" and url not in secret
        assert crypto.decrypt_json(secret) == {"url": url}


@pytest.mark.parametrize("start, end, expected", [
    # Spring-forward gap (02:00-03:00 doesn't exist on 2026-03-08): start moves later, end earlier.
    ("2026-03-08 02:30:00", "2026-03-08 04:00:00", ("2026-03-08 08:30:00", "2026-03-08 09:00:00")),
    ("2026-03-08 01:00:00", "2026-03-08 02:30:00", ("2026-03-08 07:00:00", "2026-03-08 07:30:00")),
    # Repeated hour (01:00-02:00 happens twice on 2026-11-01): start takes the second, end the first.
    ("2026-11-01 01:30:00", "2026-11-01 03:00:00", ("2026-11-01 07:30:00", "2026-11-01 09:00:00")),
    ("2026-11-01 00:30:00", "2026-11-01 01:30:00", ("2026-11-01 05:30:00", "2026-11-01 06:30:00")),
    # Entirely inside the gap: becomes an empty window.
    ("2026-03-08 02:10:00", "2026-03-08 02:50:00", ("2026-03-08 08:10:00", "2026-03-08 08:10:00")),
])
def test_legacy_adhoc_dst_times_are_normalized_toward_less_access(tmp_path, monkeypatch, start, end, expected):
    from app import bootstrap

    path = tmp_path / "dst.db"
    bootstrap.init(str(path))
    engine = create_engine(f"sqlite:///{path}")
    latest = migrations.MIGRATIONS
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", latest[:6])
        migrations.run(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_settings (id, timezone, webhook_token) VALUES (1, ?, 't')",
                             ("America/Chicago",))
        conn.exec_driver_sql("INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at) "
                             "VALUES (1, 'test-door', 'Door', '{}', CURRENT_TIMESTAMP)")
        conn.exec_driver_sql("INSERT INTO adhoc_windows (door_id, start_time, end_time, created_at) "
                             "VALUES (1, ?, ?, CURRENT_TIMESTAMP)", (start, end))
    migrations.run(engine)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT start_time, end_time FROM adhoc_windows").one() == expected


def test_migrations_13_and_14_pause_doors_flag_the_old_schedule_and_leave_it_alone(tmp_path, monkeypatch):
    """A database from the access-policy-schedule version (like the docker1
    demo: one managed door with its own DSS schedule, no policy)."""
    from app import bootstrap

    path = tmp_path / "v12.db"
    bootstrap.init(str(path))
    engine = create_engine(f"sqlite:///{path}")
    latest = migrations.MIGRATIONS
    with monkeypatch.context() as old:
        old.setattr(migrations, "MIGRATIONS", latest[:12])
        migrations.run(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO app_settings (id, timezone, webhook_token) VALUES (1, 'America/Chicago', 't')")
        conn.exec_driver_sql(
            "INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at, managed, unifi_schedule_id, "
            "unifi_schedule_name, revoke_pending, failsafe_active, source_failure_streak, last_sync_ok) VALUES "
            "(3, 'door-3', 'back door', '{}', CURRENT_TIMESTAMP, 1, '8147ea48-38d0-4155-bc1c-edaedd0d074f', "
            "'DSS - back door [08e216796d-15dd62b5]', 1, 1, 4, 1)")
        conn.exec_driver_sql(
            "INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at, managed, unifi_schedule_id, "
            "unifi_policy_id, unifi_policy_name) VALUES "
            "(4, 'door-4', 'Gym', '{\"monday\": [{\"start_time\": \"09:00:00\", \"end_time\": \"17:00:00\"}]}', "
            "CURRENT_TIMESTAMP, 1, 'sched-gym', 'pol-gym', 'Gym only')")
        conn.exec_driver_sql("INSERT INTO doors (id, unifi_door_id, unifi_name, baseline, created_at) "
                             "VALUES (5, 'door-5', 'Office', '{}', CURRENT_TIMESTAMP)")
    assert migrations.run(engine) == migrations.MIGRATIONS[-1][0]
    with engine.connect() as conn:
        rows = {r[0]: r[1:] for r in conn.exec_driver_sql(
            "SELECT id, attention, managed, unifi_schedule_id, revoke_pending, failsafe_active, "
            "source_failure_streak, unlock_hold_until, unlock_schedule_id, unlock_schedule_original FROM doors")}
    note, managed, sched, revoke, failsafe, streak, hold, unlock_id, original = rows[3]
    # Nothing is written until the admin chooses the door's unlock schedule.
    assert managed == 0 and unlock_id is None and original is None
    assert note.startswith("CHOOSE UNLOCK SCHEDULE") and "Unlock Schedule" in note
    assert "DSS - back door [08e216796d-15dd62b5]" in note and "use it as this door's unlock schedule" in note
    assert sched == "8147ea48-38d0-4155-bc1c-edaedd0d074f"  # old record kept, never written
    assert (revoke, failsafe, streak, hold) == (0, 0, 0, None)
    assert rows[4][1] == 0 and rows[4][0].startswith("CHOOSE UNLOCK SCHEDULE") and "access policy" in rows[4][0]
    assert rows[5][0] is None and rows[5][1] == 0
