"""Encrypted secrets in the database: round trip, legacy rows and missing keys."""

from types import SimpleNamespace

import pytest

from app.services import secrets
from app.services.secrets import (
    PREFIX,
    SecretUnavailableError,
    decrypt_secret,
    encrypt_secret,
    encryption_available,
    read_api_key,
)


def _settings(monkeypatch, key: str) -> None:
    monkeypatch.setattr(secrets, "get_settings", lambda: SimpleNamespace(proxy_encryption_key=key))


def test_round_trip_hides_the_value(monkeypatch) -> None:
    _settings(monkeypatch, "test-secret-key")

    token = encrypt_secret("sk-123")

    assert token.startswith(PREFIX)
    assert "sk-123" not in token
    assert decrypt_secret(token) == "sk-123"
    assert encryption_available() is True


def test_legacy_plain_text_row_stays_readable(monkeypatch) -> None:
    _settings(monkeypatch, "test-secret-key")

    assert decrypt_secret("sk-legacy") == "sk-legacy"


def test_without_a_key_values_stay_plain(monkeypatch) -> None:
    _settings(monkeypatch, "")

    assert encryption_available() is False
    assert encrypt_secret("sk-123") == "sk-123"
    assert decrypt_secret("sk-123") == "sk-123"


def test_empty_values_are_untouched(monkeypatch) -> None:
    _settings(monkeypatch, "k")

    assert encrypt_secret("") == ""
    assert encrypt_secret(None) is None
    assert decrypt_secret("") == ""
    assert decrypt_secret(None) == ""


def test_encrypted_value_is_not_encrypted_twice(monkeypatch) -> None:
    _settings(monkeypatch, "k")

    token = encrypt_secret("sk-123")

    assert encrypt_secret(token) == token


def test_wrong_key_is_reported(monkeypatch) -> None:
    _settings(monkeypatch, "right")
    token = encrypt_secret("sk-123")

    _settings(monkeypatch, "wrong")

    with pytest.raises(SecretUnavailableError):
        decrypt_secret(token)


def test_missing_key_for_an_encrypted_value_is_reported(monkeypatch) -> None:
    _settings(monkeypatch, "right")
    token = encrypt_secret("sk-123")

    _settings(monkeypatch, "")

    with pytest.raises(SecretUnavailableError):
        decrypt_secret(token)


def test_read_api_key_returns_the_plain_key(monkeypatch) -> None:
    _settings(monkeypatch, "k")
    agent = SimpleNamespace(id=1, api_key=encrypt_secret("sk-123"))

    assert read_api_key(agent) == "sk-123"


def test_read_api_key_is_empty_when_the_key_does_not_fit(monkeypatch) -> None:
    _settings(monkeypatch, "right")
    agent = SimpleNamespace(id=1, api_key=encrypt_secret("sk-123"))

    _settings(monkeypatch, "wrong")

    assert read_api_key(agent) == ""


def test_read_api_key_handles_a_missing_attribute(monkeypatch) -> None:
    _settings(monkeypatch, "k")

    assert read_api_key(SimpleNamespace(id=2)) == ""
