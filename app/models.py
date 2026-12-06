"""ORM models. The schema itself is created by app/migrations.py (numbered
SQL migrations); tests/test_migrations.py checks the two stay in step."""

import enum
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class AppSettings(Base):
    """Single row (id=1) holding everything the Settings page edits."""

    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True)
    setup_complete = Column(Boolean, nullable=False, default=False)

    unifi_base_url = Column(String, nullable=True)
    unifi_api_token_enc = Column(Text, nullable=True)
    # "pin" (trust one certificate by SHA-256 fingerprint), "ca" (verify
    # against a pasted CA certificate) or "system" (normal public CA check).
    unifi_tls_mode = Column(String, nullable=False, default="pin")
    unifi_cert_sha256 = Column(String, nullable=True)
    unifi_cert_subject = Column(String, nullable=True)
    unifi_ca_pem = Column(Text, nullable=True)

    # A connection the user has tested but not yet confirmed (the
    # certificate fingerprint is shown and must be accepted first).
    pending_unifi_url = Column(String, nullable=True)
    pending_unifi_token_enc = Column(Text, nullable=True)
    pending_tls_mode = Column(String, nullable=True)
    pending_ca_pem = Column(Text, nullable=True)
    pending_cert_sha256 = Column(String, nullable=True)
    pending_cert_subject = Column(String, nullable=True)
    # The pending confirmation is bound to one browser session (the nonce
    # lives in its cookie; only its hash is stored) and expires.
    pending_nonce_hash = Column(String, nullable=True)
    pending_expires_at = Column(DateTime, nullable=True)
    # Ordering for connection tests: each test gets a sequence number
    # (pending_seq); saving only succeeds if it's newer than the one that
    # produced the saved connection, so a slow, older confirmation can't
    # overwrite a newer one.
    pending_seq = Column(Integer, nullable=True)
    unifi_saved_seq = Column(Integer, nullable=True)

    timezone = Column(String, nullable=False, default="UTC")
    sync_interval_minutes = Column(Integer, nullable=False, default=5)

    # Advanced: Google Calendar push notifications. Only used when
    # public_base_url is set.
    public_base_url = Column(String, nullable=True)
    webhook_token = Column(String, nullable=False)
    # Random per install; part of every schedule name this app creates, so
    # a schedule is only ever adopted by the install that made it.
    install_id = Column(String, nullable=False, default="")
    # Last time any door's schedule write was read back and matched.
    last_verified_push_at = Column(DateTime, nullable=True)

    updated_at = Column(DateTime, nullable=True, default=utcnow, onupdate=utcnow)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True)
    username = Column(String, nullable=False, unique=True)
    password_hash = Column(String, nullable=False)
    # Bumped on password change so existing sessions stop working.
    session_version = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, nullable=False, default=utcnow)
    last_login_at = Column(DateTime, nullable=True)


class Door(Base):
    __tablename__ = "doors"

    id = Column(Integer, primary_key=True)
    unifi_door_id = Column(String, nullable=False, unique=True)
    unifi_name = Column(String, nullable=False)
    alias = Column(String, nullable=True)
    present_in_unifi = Column(Boolean, nullable=False, default=True)
    managed = Column(Boolean, nullable=False, default=False)

    # Legacy (versions before migration 13 wrote access-policy schedules and
    # could attach them to policies). Kept only to report what was left in
    # UniFi; never used to write anything.
    unifi_schedule_name = Column(String, nullable=True)
    unifi_schedule_id = Column(String, nullable=True)
    unifi_policy_id = Column(String, nullable=True)
    unifi_policy_name = Column(String, nullable=True)
    # Result of reading the attached policy back: "verified" (it uses this
    # door's schedule) or "drift" (it doesn't any more). Null = no policy.
    policy_status = Column(String, nullable=True)
    policy_checked_at = Column(DateTime, nullable=True)
    # The schedule the policy used before this app attached the door's
    # schedule to it, so detaching can point it back.
    unifi_policy_prev_schedule_id = Column(String, nullable=True)
    # Sorted door IDs the policy reached when it was attached (groups
    # expanded). Checked before every push; a different set refuses the push.
    unifi_policy_door_ids = Column(JSON, nullable=True)
    # An ad-hoc window was cancelled or ended and the push that takes its
    # access away hasn't been verified yet; retried even while a calendar fails.
    revoke_pending = Column(Boolean, nullable=False, default=False)

    # --- the door's unlock schedule (migration 14) ---
    # The UniFi Access schedule this door uses as its Unlock Schedule (set in
    # the UniFi Access app). This app rewrites its weekly grid; nothing else.
    unlock_schedule_id = Column(String, nullable=True)
    unlock_schedule_name = Column(String, nullable=True)
    # Its weekly grid when this app took it over; written back on release.
    unlock_schedule_original = Column(JSON, nullable=True)
    # Last time the schedule was read back from the controller and matched.
    # /healthz goes "stale" when this is too old.
    last_state_check_at = Column(DateTime, nullable=True)

    # Legacy (migration 13, temporary-unlock version); unused.
    unlock_hold_until = Column(DateTime, nullable=True)
    lock_rule_type = Column(String, nullable=True)
    lock_rule_ended_at = Column(DateTime, nullable=True)

    # Weekly hours when the door is held unlocked: {"monday": [{"start_time": "09:00:00",
    # "end_time": "17:00:00"}], ...}
    baseline = Column(JSON, nullable=False, default=dict)
    lead_minutes = Column(Integer, nullable=False, default=0)
    lag_minutes = Column(Integer, nullable=False, default=0)

    last_sync_at = Column(DateTime, nullable=True)
    last_sync_ok = Column(Boolean, nullable=True)
    last_sync_message = Column(Text, nullable=True)
    # The weekly grid last written to (or confirmed in) the door's unlock
    # schedule and read back. Null = not confirmed yet.
    last_pushed_week = Column(JSON, nullable=True)
    # A PUT may have reached UniFi even if its response or read-back failed.
    schedule_write_attempted = Column(Boolean, nullable=False, default=False, server_default="0")
    # {calendar_id: [[start_utc_iso, end_utc_iso, label], ...]}: each mapped
    # calendar's widened, not-yet-ended intervals from its last good fetch.
    # The minute-by-minute door check builds the grid from these; a failing
    # calendar's ones only count for sync_service.calendar_grace().
    calendar_cache = Column(JSON, nullable=True)
    # When last_pushed_week was last confirmed.
    last_verified_push_at = Column(DateTime, nullable=True)
    managed_at = Column(DateTime, nullable=True)
    # Consecutive syncs in which one of the door's calendars failed (display).
    source_failure_streak = Column(Integer, nullable=False, default=0)
    failsafe_active = Column(Boolean, nullable=False, default=False)  # legacy; unused
    # Something the admin should look at (e.g. a schedule an earlier
    # version left in UniFi, see migration 13).
    attention = Column(Text, nullable=True)

    created_at = Column(DateTime, nullable=False, default=utcnow)

    calendar_links = relationship("DoorCalendar", back_populates="door", cascade="all, delete-orphan")
    adhoc_windows = relationship("AdHocWindow", back_populates="door", cascade="all, delete-orphan")

    @property
    def display_name(self) -> str:
        return self.alias or self.unifi_name

    @property
    def schedule_marker(self) -> str:
        """Stable, unique tail of the schedule name: door + install. (A hash
        of the full door ID: UUID prefixes can be shared between doors.)"""
        import hashlib

        from . import bootstrap

        door_hash = hashlib.sha256(self.unifi_door_id.encode()).hexdigest()[:10]
        return f"[{door_hash}-{bootstrap.state.install_id}]"

    @property
    def schedule_name(self) -> str:
        # UniFi schedule names are global and unique; the display name alone
        # could collide (two doors called "Side door", or another install).
        return self.unifi_schedule_name or f"DSS - {self.display_name[:40]} {self.schedule_marker}"


class CalendarSource(Base):
    __tablename__ = "calendar_sources"

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    type = Column(String, nullable=False)
    # Non-secret settings (e.g. Google calendar ID).
    config = Column(JSON, nullable=False, default=dict)
    # Secret settings (e.g. Google service-account key), Fernet-encrypted JSON.
    secret_enc = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    last_sync_at = Column(DateTime, nullable=True)
    last_ok_at = Column(DateTime, nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    door_links = relationship("DoorCalendar", back_populates="calendar", cascade="all, delete-orphan")


class GoogleAccount(Base):
    """A Google service-account key, uploaded once and shared by any number of
    Google calendar sources (e.g. one per Workspace door resource). The key
    itself lives Fernet-encrypted in secret_enc and is never shown again."""

    __tablename__ = "google_accounts"
    __table_args__ = {"sqlite_autoincrement": True}  # a deleted key's id is never handed out again

    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)
    client_email = Column(String, nullable=False)
    client_id = Column(String, nullable=True)  # numeric ID for domain-wide delegation
    private_key_id = Column(String, nullable=True)
    # Domain-wide delegation: the Workspace user the account acts as (optional).
    impersonate_user = Column(String, nullable=True)
    secret_enc = Column(Text, nullable=False)  # {"service_account_json": "..."}
    created_at = Column(DateTime, nullable=False, default=utcnow)


class DoorCalendar(Base):
    __tablename__ = "door_calendars"
    __table_args__ = (UniqueConstraint("door_id", "calendar_id", name="uq_door_calendar"),)

    id = Column(Integer, primary_key=True)
    door_id = Column(Integer, ForeignKey("doors.id", ondelete="CASCADE"), nullable=False)
    calendar_id = Column(Integer, ForeignKey("calendar_sources.id", ondelete="CASCADE"), nullable=False)
    # Optional: only events whose title or location contains this text
    # (case-insensitive) drive the door.
    filter_text = Column(String, nullable=True)

    door = relationship("Door", back_populates="calendar_links")
    calendar = relationship("CalendarSource", back_populates="door_links")


class AdHocStatus(str, enum.Enum):
    pending = "pending"
    applied = "applied"
    reverted = "reverted"
    cancelled = "cancelled"


class AdHocWindow(Base):
    __tablename__ = "adhoc_windows"

    id = Column(Integer, primary_key=True)
    door_id = Column(Integer, ForeignKey("doors.id", ondelete="CASCADE"), nullable=False)
    start_time = Column(DateTime, nullable=False)  # UTC, stored without a timezone offset
    end_time = Column(DateTime, nullable=False)
    label = Column(String, nullable=True)
    status = Column(String, nullable=False, default=AdHocStatus.pending.value)
    created_by = Column(String, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utcnow)

    door = relationship("Door", back_populates="adhoc_windows")


class SyncLog(Base):
    __tablename__ = "sync_logs"

    id = Column(Integer, primary_key=True)
    ran_at = Column(DateTime, nullable=False, default=utcnow)
    trigger = Column(String, nullable=True)
    success = Column(Boolean, nullable=False, default=True)
    detail = Column(Text, nullable=True)


class CalendarWatch(Base):
    """Google push-notification channel for one calendar source."""

    __tablename__ = "calendar_watches"

    id = Column(Integer, primary_key=True)
    calendar_source_id = Column(
        Integer, ForeignKey("calendar_sources.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    channel_id = Column(String, nullable=False)
    resource_id = Column(String, nullable=False)
    expiration = Column(DateTime, nullable=True)  # naive UTC
