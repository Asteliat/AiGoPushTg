"""Persisted captcha mode: default, parsing and writing."""

import pytest

from app.services import captcha_settings
from app.services.challenge_monitor import ChallengeMode
from app.storage.models import AppSetting
from tests.fakes import FakeSessionFactory


def _factory(value: str | None) -> FakeSessionFactory:
    objects = {}
    if value is not None:
        objects[("AppSetting", captcha_settings.MODE_SETTING_KEY)] = AppSetting(
            key=captcha_settings.MODE_SETTING_KEY, value=value
        )
    return FakeSessionFactory(objects=objects)


async def test_default_mode_is_notify(monkeypatch) -> None:
    monkeypatch.setattr(captcha_settings, "SessionFactory", _factory(None))

    assert await captcha_settings.read_captcha_mode() is ChallengeMode.NOTIFY


async def test_stored_mode_is_used(monkeypatch) -> None:
    monkeypatch.setattr(captcha_settings, "SessionFactory", _factory("auto"))

    assert await captcha_settings.read_captcha_mode() is ChallengeMode.AUTO


async def test_blank_value_falls_back_to_notify(monkeypatch) -> None:
    monkeypatch.setattr(captcha_settings, "SessionFactory", _factory("   "))

    assert await captcha_settings.read_captcha_mode() is ChallengeMode.NOTIFY


async def test_write_creates_missing_setting(monkeypatch) -> None:
    factory = _factory(None)
    monkeypatch.setattr(captcha_settings, "SessionFactory", factory)

    await captcha_settings.write_captcha_mode(ChallengeMode.AUTO)

    assert [setting.value for setting in factory.added] == ["auto"]
    assert factory.commits == 1


async def test_write_updates_existing_setting(monkeypatch) -> None:
    factory = _factory("notify")
    monkeypatch.setattr(captcha_settings, "SessionFactory", factory)

    await captcha_settings.write_captcha_mode(ChallengeMode.OFF)

    setting = factory.objects[("AppSetting", captcha_settings.MODE_SETTING_KEY)]
    assert setting.value == "off"
    assert factory.added == []
    assert factory.commits == 1


@pytest.mark.parametrize("stored", ["auto", "AUTO", " on "])
async def test_legacy_truthy_values_enable_auto(monkeypatch, stored: str) -> None:
    monkeypatch.setattr(captcha_settings, "SessionFactory", _factory(stored))

    assert await captcha_settings.read_captcha_mode() is ChallengeMode.AUTO
