"""A small numbered migration runner (SQLite).

Each migration is (version, description, list of steps); a step is an SQL
string or a callable(conn) for data migrations. The
current version lives in the one-row `schema_version` table. To change the
schema, append a new migration -- never edit an old one -- and update
app/models.py to match; tests/test_migrations.py fails if they disagree.
"""

import json
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import Connection, text

from . import crypto

log = logging.getLogger("dss.migrations")


def local_to_utc(value: datetime, tz: ZoneInfo, role: str) -> datetime:
    """Naive wall time -> naive UTC, normalizing DST edge cases toward less
    access: a start in the spring-forward gap or the repeated fall-back hour
    takes the later instant, an end takes the earlier one."""
    candidates = {value.replace(tzinfo=tz, fold=fold).astimezone(timezone.utc) for fold in (0, 1)}
    pick = max(candidates) if role == "start" else min(candidates)
    return pick.replace(tzinfo=None)


def _adhoc_to_utc(conn):
    zone = conn.execute(text("SELECT timezone FROM app_settings WHERE id = 1")).scalar() or "UTC"
    tz = ZoneInfo(zone)

    for row in conn.execute(text("SELECT id, start_time, end_time FROM adhoc_windows")).all():
        start = local_to_utc(datetime.fromisoformat(row.start_time), tz, "start")
        end = local_to_utc(datetime.fromisoformat(row.end_time), tz, "end")
        if end < start:
            log.warning("ad-hoc window %s lay entirely inside a DST change and is now empty", row.id)
            end = start  # empty: grants nothing
        conn.execute(text("UPDATE adhoc_windows SET start_time=:start, end_time=:end WHERE id=:id"),
                     {"start": start.isoformat(sep=" "), "end": end.isoformat(sep=" "), "id": row.id})


def _encrypt_ics_urls(conn):
    conn.exec_driver_sql("PRAGMA secure_delete=ON")
    rows = conn.execute(text("SELECT id, config, secret_enc FROM calendar_sources WHERE type='ics'")).all()
    for row in rows:
        config = json.loads(row.config)
        url = config.pop("url", None)
        if url:
            secret = crypto.decrypt_json(row.secret_enc)
            secret.setdefault("url", url)
            conn.execute(text("UPDATE calendar_sources SET config=:config, secret_enc=:secret WHERE id=:id"),
                         {"config": json.dumps(config), "secret": crypto.encrypt_json(secret), "id": row.id})


MIGRATIONS: list[tuple[int, str, list[str | Callable[[Connection], object]]]] = [
    (
        1,
        "initial schema",
        [
            """
            CREATE TABLE app_settings (
                id INTEGER NOT NULL PRIMARY KEY,
                setup_complete BOOLEAN NOT NULL DEFAULT 0,
                unifi_base_url VARCHAR,
                unifi_api_token_enc TEXT,
                unifi_tls_mode VARCHAR NOT NULL DEFAULT 'pin',
                unifi_cert_sha256 VARCHAR,
                unifi_cert_subject VARCHAR,
                unifi_ca_pem TEXT,
                pending_unifi_url VARCHAR,
                pending_unifi_token_enc TEXT,
                pending_tls_mode VARCHAR,
                pending_ca_pem TEXT,
                pending_cert_sha256 VARCHAR,
                pending_cert_subject VARCHAR,
                timezone VARCHAR NOT NULL DEFAULT 'UTC',
                sync_interval_minutes INTEGER NOT NULL DEFAULT 5,
                public_base_url VARCHAR,
                webhook_token VARCHAR NOT NULL,
                updated_at DATETIME
            )
            """,
            """
            CREATE TABLE users (
                id INTEGER NOT NULL PRIMARY KEY,
                username VARCHAR NOT NULL UNIQUE,
                password_hash VARCHAR NOT NULL,
                session_version INTEGER NOT NULL DEFAULT 1,
                created_at DATETIME NOT NULL,
                last_login_at DATETIME
            )
            """,
            """
            CREATE TABLE doors (
                id INTEGER NOT NULL PRIMARY KEY,
                unifi_door_id VARCHAR NOT NULL UNIQUE,
                unifi_name VARCHAR NOT NULL,
                alias VARCHAR,
                present_in_unifi BOOLEAN NOT NULL DEFAULT 1,
                managed BOOLEAN NOT NULL DEFAULT 0,
                unifi_schedule_id VARCHAR,
                unifi_policy_id VARCHAR,
                unifi_policy_name VARCHAR,
                baseline JSON NOT NULL,
                lead_minutes INTEGER NOT NULL DEFAULT 0,
                lag_minutes INTEGER NOT NULL DEFAULT 0,
                last_sync_at DATETIME,
                last_sync_ok BOOLEAN,
                last_sync_message TEXT,
                last_pushed_week JSON,
                attention TEXT,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE TABLE calendar_sources (
                id INTEGER NOT NULL PRIMARY KEY,
                name VARCHAR NOT NULL,
                type VARCHAR NOT NULL,
                config JSON NOT NULL,
                secret_enc TEXT,
                enabled BOOLEAN NOT NULL DEFAULT 1,
                last_sync_at DATETIME,
                last_ok_at DATETIME,
                last_error TEXT,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE TABLE door_calendars (
                id INTEGER NOT NULL PRIMARY KEY,
                door_id INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
                calendar_id INTEGER NOT NULL REFERENCES calendar_sources(id) ON DELETE CASCADE,
                filter_text VARCHAR,
                CONSTRAINT uq_door_calendar UNIQUE (door_id, calendar_id)
            )
            """,
            """
            CREATE TABLE adhoc_windows (
                id INTEGER NOT NULL PRIMARY KEY,
                door_id INTEGER NOT NULL REFERENCES doors(id) ON DELETE CASCADE,
                start_time DATETIME NOT NULL,
                end_time DATETIME NOT NULL,
                label VARCHAR,
                status VARCHAR NOT NULL DEFAULT 'pending',
                created_by VARCHAR,
                created_at DATETIME NOT NULL
            )
            """,
            """
            CREATE TABLE sync_logs (
                id INTEGER NOT NULL PRIMARY KEY,
                ran_at DATETIME NOT NULL,
                "trigger" VARCHAR,
                success BOOLEAN NOT NULL DEFAULT 1,
                detail TEXT
            )
            """,
            """
            CREATE TABLE calendar_watches (
                id INTEGER NOT NULL PRIMARY KEY,
                calendar_source_id INTEGER NOT NULL UNIQUE
                    REFERENCES calendar_sources(id) ON DELETE CASCADE,
                channel_id VARCHAR NOT NULL,
                resource_id VARCHAR NOT NULL,
                expiration DATETIME
            )
            """,
            "CREATE INDEX ix_sync_logs_ran_at ON sync_logs (ran_at)",
            "CREATE INDEX ix_adhoc_windows_door ON adhoc_windows (door_id, status)",
        ],
    ),
    (
        2,
        "track whether an attached access policy still uses the door's schedule",
        [
            "ALTER TABLE doors ADD COLUMN policy_status VARCHAR",
            "ALTER TABLE doors ADD COLUMN policy_checked_at DATETIME",
        ],
    ),
    (
        3,
        "remember the schedule an access policy used before it was attached",
        [
            "ALTER TABLE doors ADD COLUMN unifi_policy_prev_schedule_id VARCHAR",
        ],
    ),
    (
        4,
        "per-install id, part of every schedule name the app creates",
        [
            "ALTER TABLE app_settings ADD COLUMN install_id VARCHAR NOT NULL DEFAULT ''",
            lambda conn: conn.execute(
                text("UPDATE app_settings SET install_id = :v WHERE install_id = ''"), {"v": secrets.token_hex(4)}
            ),
        ],
    ),
    (
        5,
        "push freshness and fail-safe bookkeeping",
        [
            "ALTER TABLE doors ADD COLUMN last_verified_push_at DATETIME",
            "ALTER TABLE doors ADD COLUMN managed_at DATETIME",
            "ALTER TABLE doors ADD COLUMN source_failure_streak INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE doors ADD COLUMN failsafe_active BOOLEAN NOT NULL DEFAULT 0",
            "ALTER TABLE app_settings ADD COLUMN last_verified_push_at DATETIME",
            # Existing managed doors get a grace period from the upgrade.
            "UPDATE doors SET managed_at = CURRENT_TIMESTAMP WHERE managed = 1",
        ],
    ),
    (
        6,
        "bind a pending certificate confirmation to a session and an expiry",
        [
            "ALTER TABLE app_settings ADD COLUMN pending_nonce_hash VARCHAR",
            "ALTER TABLE app_settings ADD COLUMN pending_expires_at DATETIME",
            # Pending tests from before this change can't be confirmed safely.
            "UPDATE app_settings SET pending_unifi_url = NULL, pending_unifi_token_enc = NULL, "
            "pending_cert_sha256 = NULL, pending_cert_subject = NULL, pending_tls_mode = NULL, "
            "pending_ca_pem = NULL",
        ],
    ),
    (7, "store ad-hoc windows as UTC instants", [_adhoc_to_utc]),
    (8, "encrypt private ICS links", [_encrypt_ics_urls]),
    (9, "persist the name used to create each UniFi schedule",
     ["ALTER TABLE doors ADD COLUMN unifi_schedule_name VARCHAR"]),
    (10, "cache each door's last known calendar intervals",
     ["ALTER TABLE doors ADD COLUMN calendar_cache JSON"]),
    (11, "order UniFi connection tests so an older one can't overwrite a newer one",
     ["ALTER TABLE app_settings ADD COLUMN pending_seq INTEGER",
      "ALTER TABLE app_settings ADD COLUMN unifi_saved_seq INTEGER"]),
    (12, "remember the doors an attached policy covered, and unconfirmed revocations",
     ["ALTER TABLE doors ADD COLUMN unifi_policy_door_ids JSON",
      "ALTER TABLE doors ADD COLUMN revoke_pending BOOLEAN NOT NULL DEFAULT 0"]),
    (13, "switch from access-policy schedules to temporary door unlocks; flag what the old version left in UniFi",
     ["ALTER TABLE doors ADD COLUMN unlock_hold_until DATETIME",
      "ALTER TABLE doors ADD COLUMN lock_rule_type VARCHAR",
      "ALTER TABLE doors ADD COLUMN lock_rule_ended_at DATETIME",
      "ALTER TABLE doors ADD COLUMN last_state_check_at DATETIME",
      lambda conn: _flag_legacy_schedules(conn)]),
    (14, "back to writing each door's unlock schedule (as the original app did): choose it per door",
     ["ALTER TABLE doors ADD COLUMN unlock_schedule_id VARCHAR",
      "ALTER TABLE doors ADD COLUMN unlock_schedule_name VARCHAR",
      "ALTER TABLE doors ADD COLUMN unlock_schedule_original JSON",
      lambda conn: _ask_for_unlock_schedules(conn)]),
    (15, "Google service-account keys uploaded once and shared by many calendars",
     ["""
      CREATE TABLE google_accounts (
          id INTEGER NOT NULL PRIMARY KEY,
          name VARCHAR NOT NULL,
          client_email VARCHAR NOT NULL,
          client_id VARCHAR,
          private_key_id VARCHAR,
          impersonate_user VARCHAR,
          secret_enc TEXT NOT NULL,
          created_at DATETIME NOT NULL
      )
      """]),
    (16, "never reuse the id of a deleted Google account (calendars refer to keys by id)",
     [lambda conn: _autoincrement_google_accounts(conn)]),
    (17, "remember schedule writes even if read-back failed",
     ["ALTER TABLE doors ADD COLUMN schedule_write_attempted BOOLEAN NOT NULL DEFAULT 0",
      "UPDATE doors SET schedule_write_attempted = 1 WHERE managed AND unlock_schedule_id IS NOT NULL"]),
]


LEGACY_NOTE = "LEFTOVER"


def _flag_legacy_schedules(conn: Connection) -> None:
    """Earlier versions wrote an access-policy schedule per door (and could
    point an access policy at it). This version never touches schedules or
    policies, so those stay in UniFi exactly as they are. Say so on each
    affected door, so the admin can remove them in UniFi Access if they
    like; and clear the old version's sync state."""
    rows = conn.exec_driver_sql(
        "SELECT id, unifi_schedule_id, unifi_schedule_name, unifi_policy_id, unifi_policy_name FROM doors "
        "WHERE unifi_schedule_id IS NOT NULL OR unifi_policy_id IS NOT NULL"
    ).fetchall()
    for door_id, sched_id, sched_name, pol_id, pol_name in rows:
        # Hours that used to mean "badges allowed" would now hold the door
        # UNLOCKED. Never unlock anything just because of an upgrade: such a
        # door is unmanaged until the admin has checked it.
        baseline_raw, managed = conn.exec_driver_sql(
            "SELECT baseline, managed FROM doors WHERE id = ?", (door_id,)).one()
        try:
            baseline = json.loads(baseline_raw) if isinstance(baseline_raw, str) else (baseline_raw or {})
        except ValueError:
            baseline = {"unreadable": [1]}
        has_hours = any(v for v in (baseline or {}).values()) if isinstance(baseline, dict) else True
        has_calendars = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM door_calendars WHERE door_id = ?", (door_id,)).scalar()
        has_adhoc = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM adhoc_windows WHERE door_id = ? AND status IN ('pending', 'applied')",
            (door_id,)).scalar()
        paused = bool(managed) and bool(has_hours or has_calendars or has_adhoc)
        parts = [f"{LEGACY_NOTE}: an earlier version of this app created the UniFi Access schedule "
                 f"'{sched_name or sched_id}' for this door. This version only controls when the door is held "
                 "unlocked and never changes schedules or access policies, so it has left that schedule alone."]
        if pol_id:
            parts.append(f"The access policy '{pol_name or pol_id}' was pointed at it; check that policy's schedule "
                         "in UniFi Access and set it back to what you want.")
        else:
            parts.append("No access policy uses it, so it does nothing; you can delete it in UniFi Access "
                         "(Settings > Schedules).")
        if paused:
            parts.insert(0, "PAUSED: this version holds doors UNLOCKED during baseline hours, calendar events and "
                            "ad-hoc windows (earlier versions only allowed badge entry then). Check this door's "
                            "hours and calendars, then choose Manage this door again.")
            conn.execute(text("UPDATE doors SET managed = 0 WHERE id = :id"), {"id": door_id})
        conn.execute(text("UPDATE doors SET attention = :note WHERE id = :id"),
                     {"note": " ".join(parts), "id": door_id})
    conn.exec_driver_sql("UPDATE doors SET revoke_pending = 0, failsafe_active = 0, source_failure_streak = 0, "
                         "policy_status = NULL, last_sync_message = NULL, last_sync_ok = NULL")


CHOOSE_NOTE = "CHOOSE UNLOCK SCHEDULE"


def _ask_for_unlock_schedules(conn: Connection) -> None:
    """This version writes the weekly grid of each door's Unlock Schedule in
    UniFi Access. Which schedule that is must be chosen by the admin, so
    every managed door is paused (nothing is written to UniFi) with a note
    saying what to do. The temporary-unlock state of version 13 is cleared
    (it never wrote anything on an upgraded install unless a window was
    active; any such unlock ended by itself)."""
    rows = conn.exec_driver_sql("SELECT id, managed, unifi_schedule_id, unifi_schedule_name, unifi_policy_id, "
                                "attention FROM doors").fetchall()
    for door_id, managed, sched_id, sched_name, pol_id, attention in rows:
        paused_by_13 = bool(attention) and attention.startswith("PAUSED")
        if not managed and not sched_id:
            continue
        parts = []
        if managed or paused_by_13:
            parts.append(f"{CHOOSE_NOTE}: this version updates the door's Unlock Schedule in UniFi Access (the "
                         "schedule the door uses for its unlock times), like the original app did. Badge access is "
                         "never changed. Choose that schedule with 'Manage this door'; until then nothing is "
                         "written for this door.")
        if sched_id:
            if pol_id:
                parts.append(f"An earlier version created the schedule '{sched_name or sched_id}' and pointed an "
                             "access policy at it; check that policy in UniFi Access.")
            else:
                parts.append(f"An earlier version created the schedule '{sched_name or sched_id}'. If no access "
                             "policy uses it, you can use it as this door's unlock schedule (set it as the door's "
                             "Unlock Schedule in UniFi Access first), or delete it in UniFi Access.")
        conn.execute(text("UPDATE doors SET managed = 0, attention = :note WHERE id = :id"),
                     {"note": " ".join(parts), "id": door_id})
    conn.exec_driver_sql("UPDATE doors SET unlock_hold_until = NULL, lock_rule_type = NULL, lock_rule_ended_at = NULL, "
                         "last_pushed_week = NULL, last_sync_message = NULL, last_sync_ok = NULL")


def _autoincrement_google_accounts(conn: Connection) -> None:
    """SQLite can't add AUTOINCREMENT in place: rebuild the table, keeping every
    row and id. Nothing has a foreign key to it."""
    columns = ("id, name, client_email, client_id, private_key_id, impersonate_user, secret_enc, created_at")
    conn.exec_driver_sql("""
        CREATE TABLE google_accounts_new (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
            name VARCHAR NOT NULL,
            client_email VARCHAR NOT NULL,
            client_id VARCHAR,
            private_key_id VARCHAR,
            impersonate_user VARCHAR,
            secret_enc TEXT NOT NULL,
            created_at DATETIME NOT NULL
        )
    """)
    conn.exec_driver_sql(f"INSERT INTO google_accounts_new ({columns}) SELECT {columns} FROM google_accounts")
    conn.exec_driver_sql("DROP TABLE google_accounts")
    conn.exec_driver_sql("ALTER TABLE google_accounts_new RENAME TO google_accounts")
    # Start after the highest id in use, including one a calendar still names
    # although its key is gone.
    used = [conn.exec_driver_sql("SELECT MAX(id) FROM google_accounts").scalar() or 0]
    for (raw,) in conn.exec_driver_sql("SELECT config FROM calendar_sources WHERE type = 'google_sa'").fetchall():
        try:
            account_id = json.loads(raw).get("account_id")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(account_id, int):
            used.append(account_id)
    conn.exec_driver_sql("DELETE FROM sqlite_sequence WHERE name = 'google_accounts'")
    conn.exec_driver_sql("INSERT INTO sqlite_sequence (name, seq) VALUES ('google_accounts', ?)", (max(used),))


class LegacyDatabaseError(RuntimeError):
    pass


def current_version(conn) -> int:
    tables = {r[0] for r in conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='table'")}
    if "schema_version" not in tables:
        if "doors" in tables:
            raise LegacyDatabaseError(
                "This database was created by an older, pre-release version of Door Schedule Sync "
                "and can't be upgraded. Point DATABASE_PATH at a new file (or empty the data "
                "directory) and run the setup wizard again."
            )
        return 0
    row = conn.exec_driver_sql("SELECT version FROM schema_version").first()
    return row[0] if row else 0


def run(engine) -> int:
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        version = current_version(conn)
        if version == 0:
            conn.exec_driver_sql("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            conn.exec_driver_sql("DELETE FROM schema_version")
            conn.exec_driver_sql("INSERT INTO schema_version (version) VALUES (0)")
        for number, description, statements in MIGRATIONS:
            if number <= version:
                continue
            log.info("Applying migration %s: %s", number, description)
            for stmt in statements:
                if callable(stmt):
                    stmt(conn)  # data migration written in Python
                else:
                    conn.exec_driver_sql(stmt)
            conn.execute(text("UPDATE schema_version SET version = :v"), {"v": number})
            version = number
    return version
