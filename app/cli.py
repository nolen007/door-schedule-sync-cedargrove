"""Maintenance commands for the configured data directory."""

import argparse
from getpass import getpass
from pathlib import Path

from sqlalchemy import update

from . import bootstrap, config, db, door_service, locks
from .models import Door, User
from .security import check_new_password, hash_password
from .settings_store import get_settings
from .unifi_client import UnifiClient, UnifiError


def reset_password(username: str, password: str) -> bool:
    with db.SessionLocal() as session:
        result = session.execute(
            update(User).where(User.username == username.strip().lower()).values(
                password_hash=hash_password(password), session_version=User.session_version + 1
            )
        )
        session.commit()
        return result.rowcount == 1


def release_all() -> int:
    with db.SessionLocal() as session:
        door_ids = session.query(Door.id).filter(Door.managed.is_(True)).order_by(Door.id).all()
    failures = 0
    for (door_id,) in door_ids:
        with locks.door_lock(door_id), db.SessionLocal() as session:
            door = session.get(Door, door_id)
            try:
                if door_service.needs_unifi_to_release(door):
                    with UnifiClient.from_settings(get_settings()) as unifi:
                        notes = door_service.unmanage(session, unifi, door)
                else:
                    notes = door_service.unmanage(session, None, door)
                print(f"{door.display_name} released. {' '.join(notes)}")
            except UnifiError as exc:
                failures += 1
                print(f"{door.display_name} could not be released. {exc}")
    return int(failures > 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("release-all")
    reset = commands.add_parser("reset-password")
    reset.add_argument("user")
    args = parser.parse_args()
    path = config.database_path()
    if not Path(path).is_file():
        parser.error("DATABASE_PATH must point to an existing database.")
    state = bootstrap.init(path)
    db.init_engine(path)
    state.install_id = get_settings().install_id
    if args.command == "release-all":
        return release_all()
    password = getpass("New password: ")
    error = check_new_password(password, getpass("Confirm password: "))
    if error:
        parser.error(error)
    if not reset_password(args.user, password):
        parser.error("User not found.")
    print("Password reset. Existing sessions were revoked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
