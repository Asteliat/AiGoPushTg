"""Private admin flow through aiogram and real SQLAlchemy sessions."""

import pytest

from app.bot.core import NAV_BACK, NAV_CANCEL
from app.bot.screens import policies
from app.storage.models import Account

pytest_plugins = ("tests.test_bot_flows",)
pytestmark = pytest.mark.asyncio


async def test_schedule_editor_version_restore_and_confirmation(panel):
    await panel.press("acc:list", "acc:view:1", "policy:home:1", "policy:hours:1", NAV_CANCEL)
    assert "policy:hours:1" in panel.buttons
    await panel.press("policy:hours:1")
    await panel.enter("Europe/Moscow 1,2,3 22:00-06:00")
    assert "22:00–06:00" in panel.text
    async with policies.SessionFactory() as db:
        assert (await db.get(Account, 1)).schedule is None
    apply = next(k for k in panel.buttons if k.startswith("policy:apply:"))
    await panel.press(apply)
    async with policies.SessionFactory() as db:
        assert (await db.get(Account, 1)).schedule["days"] == [0, 1, 2]
    await panel.press(NAV_BACK, "policy:versions:1:0", "policy:trial:1:versions:1")
    assert "круглосуточно" in panel.text
    await panel.press(next(k for k in panel.buttons if k.startswith("policy:apply:")))
    async with policies.SessionFactory() as db:
        assert (await db.get(Account, 1)).schedule is None


async def test_template_saves_only_after_name_and_does_not_apply_on_open(panel):
    await panel.press("acc:list", "acc:view:1", "policy:home:1", "policy:save:1")
    await panel.enter("Личная переписка")
    await panel.press("policy:templates:1:0", "policy:trial:1:templates:1")
    assert "Настройки совпадают" in panel.text
    assert not any(key.startswith("policy:apply:") for key in panel.buttons)
    await panel.press(NAV_BACK)
    assert "policy:trial:1:templates:1" in panel.buttons


async def test_simulator_can_compare_without_persisting_the_proposal_or_case_text(panel):
    await panel.press("acc:list", "acc:view:1", "diag:sim:1", "policy:home:1", "policy:hours:1")
    await panel.enter("UTC 1 11:00-17:00")
    original = next(button for button in panel.buttons if button.startswith("policy:apply:"))
    await panel.press(next(button for button in panel.buttons if button.startswith("policy:sets:")))
    await panel.press(next(button for button in panel.buttons if button.startswith("policy:test:")))
    assert "До\n" in panel.text and "После\n" in panel.text
    assert "Добрый день!" not in panel.text
    assert "Добрый день!" not in str(await panel.state.get_data())
    await panel.press(
        next(button for button in panel.buttons if button.startswith("policy:review:"))
    )
    assert "11:00–17:00" in panel.text
    assert original not in panel.buttons
    async with policies.SessionFactory() as db:
        assert (await db.get(Account, 1)).schedule is None
