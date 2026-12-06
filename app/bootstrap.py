"""Process-wide state created once at startup: data directory, generated
secrets (session signing key, Fernet key) and the one-time setup code.

Kept in one module-level object so tests can call `init()` again with a
fresh temporary directory.
"""

import logging
import os
import secrets
import stat
import tempfile
from dataclasses import dataclass, field

from cryptography.fernet import Fernet

log = logging.getLogger("dss")

# No 0/O, 1/I/L: the code is read off a terminal and typed by hand.
_SETUP_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


@dataclass
class State:
    data_dir: str = ""
    session_secret: str = ""
    fernet: Fernet | None = None
    setup_code: str | None = None
    install_id: str = ""
    extra: dict = field(default_factory=dict)


state = State()


def _read_or_create(path: str, factory) -> bytes:
    try:
        with open(path, "rb") as key:
            if stat.S_IMODE(os.fstat(key.fileno()).st_mode) != 0o600:
                log.warning("Correcting key permissions on %s to 0600", os.path.basename(path))
                os.fchmod(key.fileno(), 0o600)
            value = key.read().strip()
            if not value:
                raise ValueError(f"Key file {os.path.basename(path)} is empty.")
            return value
    except FileNotFoundError:
        pass

    # mkstemp uses exclusive creation and mode 0600. Link the complete
    # file into place so concurrent starts always see the same key.
    value = factory()
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".key-")
    try:
        with os.fdopen(fd, "wb") as key:
            key.write(value)
            key.flush()
            os.fsync(key.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return _read_or_create(path, factory)
        return value
    finally:
        os.unlink(temporary)


def init(database_path: str) -> State:
    data_dir = os.path.dirname(os.path.abspath(database_path)) or "."
    os.makedirs(data_dir, exist_ok=True)
    state.data_dir = data_dir
    state.session_secret = _read_or_create(
        os.path.join(data_dir, "secret_key"), lambda: secrets.token_urlsafe(48).encode()
    ).decode()
    state.fernet = Fernet(_read_or_create(os.path.join(data_dir, "fernet.key"), Fernet.generate_key))
    state.setup_code = None
    return state


def new_setup_code() -> str:
    raw = "".join(secrets.choice(_SETUP_CODE_ALPHABET) for _ in range(12))
    code = f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"
    state.setup_code = code
    return code


def announce_setup_code(code: str) -> None:
    banner = (
        "\n"
        "============================================================\n"
        "  Door Schedule Sync: first-run setup\n"
        f"  Setup code: {code}\n"
        "  Open http://127.0.0.1:8080/setup (or your HTTPS URL) and enter this code.\n"
        "  A new code is printed every time the app restarts until\n"
        "  the first admin account is created.\n"
        "============================================================\n"
    )
    print(banner, flush=True)
    log.warning("Setup code: %s", code)


def normalize_setup_code(value: str) -> str:
    cleaned = "".join(ch for ch in value.upper() if ch.isalnum())
    if len(cleaned) != 12:
        return value.strip().upper()
    return f"{cleaned[0:4]}-{cleaned[4:8]}-{cleaned[8:12]}"
