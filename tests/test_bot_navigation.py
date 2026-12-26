"""Universal navigation: one «Назад»/«Меню» row, history and safe cancel returns."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.bot import navigation, screens  # noqa: F401 (register routes for isolated test runs)
from app.bot.core import (
    CANCEL,
    HOME_LABEL,
    NAV_BACK,
    NAV_CANCEL,
    NAV_HOME,
    kb,
    mark_anchored,
    nav_row,
    pop_previous_screen,
    previous_screen,
    remember_screen,
    reset_history,
    screen_title,
    with_nav,
)


class FakeCallback:
    """Minimal stand-in for a callback query in navigation tests."""

    def __init__(self, data: str) -> None:
        self.data = data
        self.message = None
        self.from_user = SimpleNamespace(id=1)

    def model_copy(self, update: dict) -> "FakeCallback":
        return FakeCallback(update.get("data", self.data))


def _callbacks(keyboard) -> list[str]:
    return [button.callback_data for row in keyboard.inline_keyboard for button in row]


def _labels(keyboard) -> list[str]:
    return [button.text for row in keyboard.inline_keyboard for button in row]


def test_screen_title_is_the_first_line() -> None:
    assert screen_title("⚙️ Настройки\n\nПояснение") == "⚙️ Настройки"
    assert screen_title("   \n\n") == ""
    assert screen_title("x" * 40).endswith("…")


def test_with_nav_replaces_hand_written_home_buttons() -> None:
    keyboard = kb([[("Действие", "do:x")], [("⬅️ Главное меню", NAV_HOME)]])
    result = with_nav(keyboard, None)
    assert NAV_HOME in _callbacks(result)
    assert "⬅️ Главное меню" not in _labels(result)
    assert HOME_LABEL in _labels(result)


def test_with_nav_keeps_input_screens_on_their_cancel_button() -> None:
    assert _callbacks(with_nav(CANCEL, 1)) == [NAV_CANCEL]


def test_history_offers_back_to_the_previous_screen() -> None:
    key = 4242
    reset_history(key)
    remember_screen(key, "acc:list", "👤 Аккаунты · 2")
    remember_screen(key, "agent:menu", "🤖 ИИ-агенты")
    assert previous_screen(key) == ("acc:list", "👤 Аккаунты · 2")
    assert [button.callback_data for button in nav_row(key)] == [NAV_BACK, NAV_HOME]
    assert nav_row(key)[0].text == "◀️ 👤 Аккаунты · 2"
    assert pop_previous_screen(key) == ("acc:list", "👤 Аккаунты · 2")
    assert previous_screen(key) is None


def test_reopening_the_same_screen_does_not_grow_the_history() -> None:
    key = 5151
    reset_history(key)
    remember_screen(key, "acc:list", "👤 Аккаунты")
    remember_screen(key, "acc:list", "👤 Аккаунты · 3")
    assert previous_screen(key) is None


def test_action_callbacks_are_never_remembered() -> None:
    key = 6161
    reset_history(key)
    remember_screen(key, "acc:pause:1", "👤 Аккаунты → Вася")
    assert previous_screen(key) is None


def test_anchored_screen_returns_to_the_screen_that_started_the_input() -> None:
    key = 7373
    reset_history(key)
    remember_screen(key, "acc:list", "👤 Аккаунты")
    mark_anchored(key)
    assert previous_screen(key) == ("acc:list", "👤 Аккаунты")
    assert pop_previous_screen(key) == ("acc:list", "👤 Аккаунты")


def test_nested_screen_is_not_swallowed_by_its_parent() -> None:
    parent = navigation.resolve_screen("tool:account-settings")
    nested = navigation.resolve_screen("tool:account-settings:menu")
    assert parent is not None and nested is not None and parent is not nested


def test_cancel_reopens_the_screen_with_its_own_callback() -> None:
    seen: list[str] = []

    async def handler(c) -> None:
        seen.append(c.data)

    navigation.register_screen("test:screen:", handler)
    try:
        asyncio.run(navigation.restore_previous_screen(FakeCallback("nav:cancel"), "test:screen:9"))
    finally:
        navigation._SCREENS.pop("test:screen:", None)
    assert seen == ["test:screen:9"]


def test_actions_are_not_destinations_even_with_a_known_screen_prefix():
    for action in (
        "tool:account-settings:all",
        "tool:account-settings:toggle:2",
        "tool:channels:account:1",
        "acc:add:direct",
        "agent:assignall:3",
        "agent:globalconfirm:1",
        "trigger:global:allconfirm",
        "channel:reply:1",
        "channel:open:2",
        "channel:account:1:0:invalid",
        "acc:view:delete",
    ):
        assert navigation.resolve_screen(action) is None


def test_separate_panels_in_same_chat_keep_independent_histories():
    one, two = (599, 1), (599, 2)
    remember_screen(one, "acc:list", "Аккаунты")
    remember_screen(one, "acc:view:1", "Анна")
    remember_screen(two, "nav:settings", "Настройки")
    remember_screen(two, "logs:menu", "Логи")
    assert pop_previous_screen(one) == ("acc:list", "Аккаунты")
    assert pop_previous_screen(two) == ("nav:settings", "Настройки")
    reset_history(one)
    reset_history(two)
