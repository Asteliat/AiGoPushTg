"""Encrypted storage for secrets that live in the database.

Values are stored as ``enc:v1:<fernet token>``. Rows written before encryption existed
stay readable as plain text, so no data migration is needed: the next save encrypts
them. Encryption needs ``PROXY_ENCRYPTION_KEY``; production refuses unencrypted writes.
"""

from __future__ import annotations

import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from app.settings import get_settings

PREFIX = "enc:v1:"

_logger = logging.getLogger(__name__)


class SecretUnavailableError(RuntimeError):
    """A stored secret cannot be read with the configured key."""


def fernet_for(secret: str) -> Fernet:
    """Fernet built from an operator-provided secret of any length."""
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)


def encryption_available() -> bool:
    """True when a key is configured and secrets are encrypted at rest."""
    return bool(get_settings().proxy_encryption_key.strip())


def encrypt_secret(value: str | None) -> str | None:
    """Encrypt a secret for storage; the value is kept as is when there is no key."""
    if not value or value.startswith(PREFIX):
        return value
    secret = get_settings().proxy_encryption_key.strip()
    if not secret:
        if getattr(get_settings(), "app_env", "").strip().casefold() == "production":
            raise SecretUnavailableError("Для записи ключа нужен PROXY_ENCRYPTION_KEY.")
        return value
    token = fernet_for(secret).encrypt(value.encode("utf-8")).decode("ascii")
    return PREFIX + token


def decrypt_secret(value: str | None) -> str:
    """Read a stored secret, handling encrypted and legacy plain-text rows."""
    if not value:
        return ""
    if not value.startswith(PREFIX):
        return value
    secret = get_settings().proxy_encryption_key.strip()
    if not secret:
        raise SecretUnavailableError(
            "Ключ шифрования не задан: расшифровать сохранённый секрет нельзя."
        )
    try:
        token = value[len(PREFIX) :].encode("ascii")
        return fernet_for(secret).decrypt(token).decode("utf-8")
    except (InvalidToken, ValueError, TypeError, UnicodeError) as exc:
        raise SecretUnavailableError(
            "Не удалось расшифровать секрет. Проверьте PROXY_ENCRYPTION_KEY в .env."
        ) from exc


def read_api_key(agent) -> str:
    """Plain API key of an agent; empty when it is missing or cannot be decrypted."""
    try:
        return decrypt_secret(getattr(agent, "api_key", ""))
    except SecretUnavailableError as exc:
        _logger.error("Agent %s: %s", getattr(agent, "id", "?"), exc)
        return ""
