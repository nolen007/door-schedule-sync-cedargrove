"""Encrypt secrets at rest with the Fernet key from the data directory."""

import json

from cryptography.fernet import InvalidToken

from . import bootstrap


class SecretUnreadable(Exception):
    """The stored value can't be decrypted -- usually because fernet.key
    was replaced or lost while app.db was kept."""


def encrypt(value: str | None) -> str | None:
    if value is None or value == "":
        return None
    return bootstrap.state.fernet.encrypt(value.encode()).decode()


def decrypt(token: str | None) -> str:
    if not token:
        return ""
    try:
        return bootstrap.state.fernet.decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise SecretUnreadable(
            "A stored secret could not be decrypted. Was fernet.key in the data directory replaced? "
            "Re-enter the secret on the Settings or Calendars page."
        ) from exc


def encrypt_json(value: dict) -> str | None:
    if not value:
        return None
    return encrypt(json.dumps(value))


def decrypt_json(token: str | None) -> dict:
    raw = decrypt(token)
    return json.loads(raw) if raw else {}
