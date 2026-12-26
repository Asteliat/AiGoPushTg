"""Return targets for the cancel button and screen resolution."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from app.bot.core import MAIN, edit


def cancel_return_for(callback_data: str) -> str:
    if resolve_screen(callback_data):
        return callback_data
    parts = callback_data.split(":")
    if callback_data.startswith("acc:add:"):
        return "acc:add"
    if callback_data.startswith("tool:groups:"):
        return "tool:groups"
    if callback_data.startswith("tool:channels:"):
        return "tool:channels"
    if callback_data.startswith("channel:edit:") and len(parts) >= 5:
        if parts[4] in {"min_comments", "wait_seconds"}:
            return f"channel:commentpolicy:config:{parts[2]}:{parts[3]}"
        return f"channel:{'gsettings' if parts[2] == 'g' else 'csettings'}:{parts[3]}"
    if callback_data.startswith("acc:sendmessage:"):
        return f"acc:view:{parts[-1]}"
    if callback_data.startswith("acc:rt:input:"):
        return f"acc:runtime:menu:{parts[3]}"
    if callback_data.startswith("acc:context:edit:"):
        return f"acc:learnprompt:{parts[3]}"
    if callback_data.startswith("acc:personaoverride:"):
        return f"acc:menu:ai:{parts[2]}"
    if callback_data.startswith("trigger:account:"):
        return callback_data
    if callback_data.startswith("trigger:global"):
        return "trigger:global"
    if callback_data.startswith("acc:proxyset:"):
        return f"acc:proxysettings:{parts[2]}"
    if callback_data.startswith("chat:search:"):
        return "tool:groups"
    if callback_data.startswith("chat:joinlink:"):
        return f"acc:view:{parts[2]}"
    if callback_data.startswith("logs:add:"):
        return f"logs:category:{parts[2]}"
    if callback_data.startswith(("runtime:input:", "runtime:apply:")):
        return "runtime:menu"
    if callback_data.startswith(("agent:rt:input:", "agent:channelrt:input:")):
        return f"agent:runtime:menu:{parts[3]}"
    if callback_data.startswith("agent:edit:"):
        return f"agent:view:{parts[3]}"
    if callback_data.startswith("agent:"):
        return "agent:menu"
    if callback_data.startswith("persona:edit:"):
        return f"persona:view:{parts[2]}"
    if callback_data.startswith("persona:"):
        return "persona:menu"
    if callback_data.startswith("example:addacc:"):
        return f"example:account:{parts[2]}"
    if callback_data.startswith("example:add:"):
        return f"persona:view:{parts[2]}" if parts[2] != "0" else "example:menu"
    if callback_data.startswith("example:account:"):
        return callback_data
    if callback_data.startswith("example:"):
        return "example:menu"
    if callback_data.startswith("channel:"):
        return "channel:menu"
    if callback_data.startswith("acc:"):
        return f"acc:view:{parts[-1]}" if parts[-1].isdigit() else "acc:list"
    return callback_data


Screen = Callable[..., Awaitable[None]]

_SCREENS: dict[str, tuple[re.Pattern[str], Screen]] = {}


def register_screen(prefix: str, handler: Screen, suffix: str | None = None) -> None:
    """A literal route, or a route ending in ':' followed by a validated identifier."""
    if suffix is None:
        suffix = r"[0-9]+" if prefix.endswith(":") else ""
    _SCREENS[prefix] = (re.compile(re.escape(prefix) + "(?:" + suffix + ")"), handler)


def resolve_screen(callback_data: str | None) -> Screen | None:
    """Only a complete screen route can be restored, never a nested action."""
    if callback_data:
        for pattern, handler in _SCREENS.values():
            if pattern.fullmatch(callback_data):
                return handler
    return None


async def invoke_screen(handler: Screen, c: CallbackQuery, state: FSMContext | None = None) -> None:
    """Call a screen handler, passing the FSM context only when it asks for one."""
    if "state" in inspect.signature(handler).parameters:
        if state is None:
            await edit(c, "Откройте раздел заново.", MAIN)
            return
        await handler(c, state=state)
        return
    await handler(c)


async def restore_previous_screen(
    c: CallbackQuery, callback_data: str | None, state: FSMContext | None = None
) -> None:
    """Reopen the screen the user came from after an input step was cancelled."""
    handler = resolve_screen(callback_data)
    if handler is not None and callback_data:
        # Screens parse the callback they were opened with, so hand them that callback
        # instead of the cancel button that triggered this restore.
        await invoke_screen(handler, c.model_copy(update={"data": callback_data}), state)
        return
    await edit(c, "Действие отменено.", MAIN)
