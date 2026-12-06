"""Door discovery and management against UniFi.

Managing a door means choosing the UniFi Access schedule that the door uses
as its Unlock Schedule (set in the UniFi Access app: the API can't read or
set that assignment). From then on this app owns that schedule's weekly
grid. Its hours when taken over are remembered and written back when the
app lets go of the door.
"""

from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from . import schedule_ops
from .models import Door, utcnow
from .planner import DOW_FIELDS
from .unifi_client import UnifiClient, UnifiError, valid_id

NEW = "new"


@dataclass
class DiscoveryResult:
    added: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    total: int = 0


def discover(db: Session, unifi: UnifiClient) -> DiscoveryResult:
    """Upsert every door the controller reports, keyed by its Identity ID.
    Doors that disappeared are flagged, never deleted automatically."""
    live = unifi.list_doors()
    result = DiscoveryResult(total=len(live))
    existing = {d.unifi_door_id: d for d in db.query(Door).all()}
    seen = set()
    for item in live:
        door_id = item.get("id")
        if not valid_id(door_id):
            continue
        seen.add(door_id)
        name = (item.get("name") or item.get("full_name") or door_id).strip()
        door = existing.get(door_id)
        if door is None:
            db.add(Door(unifi_door_id=door_id, unifi_name=name, alias=None, baseline={}, managed=False,
                        present_in_unifi=True))
            result.added.append(name)
        else:
            if door.unifi_name != name:
                result.renamed.append(f"{door.unifi_name} -> {name}")
                door.unifi_name = name
            door.present_in_unifi = True
    for door_id, door in existing.items():
        if door_id not in seen and door.present_in_unifi:
            door.present_in_unifi = False
            result.missing.append(door.display_name)
    db.commit()
    return result


@dataclass
class ScheduleChoice:
    id: str
    name: str
    problem: str | None = None  # why it can't be used
    owner: str | None = None  # another door in this app using it


def schedule_choices(db: Session, unifi: UnifiClient, door: Door | None = None) -> list[ScheduleChoice]:
    """Every schedule in UniFi, with the reason it can't be a door's unlock
    schedule (built-in, used by an access policy, or another door's)."""
    policies = unifi.list_policies()
    used: dict[str, list[str]] = {}
    for p in policies:
        if p.get("schedule_id"):
            used.setdefault(p["schedule_id"], []).append(str(p.get("name") or p.get("id")))
    owners = {d.unlock_schedule_id: d.display_name for d in db.query(Door).filter(Door.unlock_schedule_id.isnot(None))
              if door is None or d.id != door.id}
    out = []
    for sched in unifi.list_schedules():
        sid = sched["id"]
        problem = None
        if sched.get("is_default"):
            problem = "built-in schedule"
        elif used.get(sid):
            problem = "used by access policy " + ", ".join(repr(n) for n in used[sid]) + " (badge access)"
        owner = owners.get(sid)
        if owner and not problem:
            problem = f"already the unlock schedule of {owner} in this app"
        out.append(ScheduleChoice(sid, str(sched.get("name") or sid), problem, owner))
    out.sort(key=lambda c: (c.problem is not None, c.name.casefold()))
    return out


def default_new_name(door: Door) -> str:
    return f"{door.display_name[:50]} - Unlock"


def manage(db: Session, unifi: UnifiClient, door: Door, schedule_id: str, copy_hours: bool = True,
           new_name: str | None = None) -> list[str]:
    """Start managing a door with `schedule_id` (or NEW) as its unlock
    schedule. Only reads, except for NEW, which creates an empty schedule.
    The grid itself is written by the next sync."""
    notes: list[str] = []
    if door.managed and door.unlock_schedule_id:
        if door.unlock_schedule_id == schedule_id:
            return notes
        raise UnifiError("config", "Stop managing the door first, then choose another schedule.")
    if schedule_id == NEW:
        name = (new_name or "").strip() or default_new_name(door)
        if any(s.get("name") == name for s in unifi.list_schedules()):
            raise UnifiError("conflict", f"A schedule named '{name}' already exists in UniFi Access. Choose it from "
                                         "the list or pick another name.")
        empty = {d: [] for d in DOW_FIELDS}
        schedule_id = unifi.create_schedule(name, empty)
        schedule = schedule_ops.read_checked(unifi, schedule_id)
        notes.append(f"Created the empty schedule '{name}' in UniFi Access.")
    else:
        if not valid_id(schedule_id):
            raise UnifiError("config", "Choose a schedule.")
        other = db.query(Door).filter(Door.unlock_schedule_id == schedule_id, Door.id != door.id).first()
        if other is not None:
            raise UnifiError("conflict", f"That schedule is already the unlock schedule of {other.display_name}.")
        schedule = schedule_ops.read_checked(unifi, schedule_id)
    original = schedule_ops.read_grid(schedule)
    door.unlock_schedule_id = schedule_id
    door.unlock_schedule_name = schedule.get("name")
    door.unlock_schedule_original = original
    if copy_hours and not any((door.baseline or {}).get(d) for d in DOW_FIELDS) and any(original.values()):
        door.baseline = original
        notes.append(f"Its current hours ({schedule_ops.describe(original)}) are now this door's baseline hours.")
    door.managed = True
    door.managed_at = utcnow()
    door.source_failure_streak = 0
    door.last_pushed_week = None
    door.schedule_write_attempted = False
    door.attention = None
    db.commit()
    return notes


# --- letting go of a door ------------------------------------------------------
#
# The unlock schedule gets back the hours it had when the app took it over.
# If the controller can't be reached the operation is refused; "force"
# skips UniFi and leaves the schedule as it is (UniFi keeps repeating it
# every week until someone changes it).


def force_warning(door: Door) -> str | None:
    if not needs_unifi_to_release(door):
        return None
    if door.last_pushed_week is None:
        return (f"The unlock schedule '{door.unlock_schedule_name}' may still contain hours written by this app. "
                "UniFi repeats them every week until you change them in UniFi Access.")
    return (f"The unlock schedule '{door.unlock_schedule_name}' was left as this app last wrote it "
            f"({schedule_ops.describe(door.last_pushed_week)}); UniFi repeats it every week until you change it in "
            "UniFi Access.")


def needs_unifi_to_release(door: Door) -> bool:
    return bool(door.unlock_schedule_id) and (door.schedule_write_attempted or door.last_pushed_week is not None)


def release(db: Session, unifi: UnifiClient, door: Door) -> list[str]:
    original = door.unlock_schedule_original
    try:
        if original is None:
            schedule_ops.read_checked(unifi, door.unlock_schedule_id)
            raise UnifiError("config", "The original unlock schedule hours are missing.")
        schedule_ops.sync_schedule(unifi, door, original, db=db)
    except UnifiError as exc:
        if exc.kind == "missing":
            return [f"The unlock schedule '{door.unlock_schedule_name}' no longer exists in UniFi; nothing to set back."]
        raise
    return [f"Unlock schedule '{door.unlock_schedule_name}' set back to its original hours "
            f"({schedule_ops.describe(original)})."]


def _let_go(db: Session, unifi: UnifiClient | None, door: Door, force: bool) -> list[str]:
    notes: list[str] = []
    if force:
        warning = force_warning(door)
        notes = [warning] if warning else []
    elif needs_unifi_to_release(door):
        if unifi is None:
            raise UnifiError("config", "UniFi Access is not configured.")
        notes = release(db, unifi, door)
    door.unlock_schedule_id = None
    door.unlock_schedule_original = None
    door.last_pushed_week = None
    door.schedule_write_attempted = False
    return notes


def unmanage(db: Session, unifi: UnifiClient | None, door: Door, force: bool = False) -> list[str]:
    """Stop managing a door. Unless forced, its unlock schedule is set back first."""
    notes = _let_go(db, unifi, door, force)
    door.managed = False
    door.source_failure_streak = 0
    db.commit()
    return notes


def delete(db: Session, unifi: UnifiClient | None, door: Door, force: bool = False) -> list[str]:
    """Remove a door from the app. Unless forced, its unlock schedule is set back first."""
    notes = _let_go(db, unifi, door, force)
    db.delete(door)
    db.commit()
    return notes
