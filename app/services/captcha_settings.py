"""Persisted operator setting that controls captcha answering.

Button verifications follow ``challenge_mode``; this setting covers everything that
needs an answer to be typed or recognised in an image. It defaults to *notify* because
a wrong captcha answer is more dangerous than a missed button press: the account is
reported to the operator instead of answering on its own.
"""

from __future__ import annotations

from app.services.challenge_monitor import ChallengeMode, parse_challenge_mode
from app.storage.db import SessionFactory
from app.storage.models import AppSetting

MODE_SETTING_KEY = "captcha_mode"
DEFAULT_MODE = ChallengeMode.NOTIFY


async def read_captcha_mode() -> ChallengeMode:
    """Resolve the configured captcha mode, defaulting to notifications only."""
    async with SessionFactory() as db:
        setting = await db.get(AppSetting, MODE_SETTING_KEY)
    if setting is None or not setting.value.strip():
        return DEFAULT_MODE
    return parse_challenge_mode(setting.value, default=DEFAULT_MODE)


async def write_captcha_mode(mode: ChallengeMode) -> None:
    """Store the captcha mode."""
    async with SessionFactory() as db:
        setting = await db.get(AppSetting, MODE_SETTING_KEY)
        if setting is None:
            db.add(AppSetting(key=MODE_SETTING_KEY, value=mode.value))
        else:
            setting.value = mode.value
        await db.commit()
