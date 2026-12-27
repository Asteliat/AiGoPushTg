"""Read-only chat gates and effective settings shared by live and simulated replies."""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.services.ai_responses import (
    global_ai_enabled,
    resolve_agent_runtime_override,
    resolve_runtime_override,
)
from app.services.secrets import PREFIX, read_api_key
from app.services.schedule import schedule_open
from app.storage.models import Account, AIAgent, AppSetting
from app.workers.send_policy import chat_reply_allowed


KEY_NOTICE = "⚠️ Зашифрованный ключ сохранён. Симулятор не проверял его содержимое."


def has_encrypted_key(agent: AIAgent | None) -> bool:
    return bool(agent and (agent.api_key or "").startswith(PREFIX))


def agent_configured(agent: AIAgent, *, encrypted_present_only: bool = False) -> bool:
    return bool(
        (agent.model or "").strip()
        and (agent.base_url or "").strip()
        and ((encrypted_present_only and has_encrypted_key(agent)) or read_api_key(agent).strip())
    )


def account_block(account: Account, *, now=None) -> str | None:
    if not account.enabled:
        return "disabled"
    if account.manual_pause:
        return "paused"
    if not schedule_open(account, now):
        return "outside_schedule"
    return None


async def ai_access(
    db,
    account: Account,
    chat_id: int,
    *,
    selected: bool,
    discussion: bool = False,
    channel_id: int | None = None,
) -> tuple[str | None, AIAgent | None]:
    """Applied after account status and the static autoresponder branch."""
    if not selected and not discussion:
        return "chat_off", None
    if not await global_ai_enabled(db):
        return "global_off", None
    if account.learning_status in {"training", "stopping"}:
        return "learning", None
    if not account.ai_agent_id:
        return "no_agent", None
    if not await chat_reply_allowed(
        db, account, chat_id, allow_unbound=discussion, channel_id=channel_id
    ):
        return ("discussion_off" if discussion else "chat_off"), None
    if account.reply_mode not in {"manual", "automatic"}:
        return "invalid_mode", None
    agent = await db.get(AIAgent, account.ai_agent_id)
    if not agent or not agent.enabled:
        return "agent_off", None
    return None, agent


def ordinary_route(*, private: bool, username: str | None, incoming: str, addressed: bool) -> str:
    if private:
        return "dm"
    name = (username or "").strip().lstrip("@")
    if addressed or (name and re.search(r"(?<!\w)@" + re.escape(name) + r"\b", incoming, re.I)):
        return "mention"
    return "proactive"


@dataclass(frozen=True, slots=True)
class OrdinaryRules:
    probability: int
    probability_source: str
    cooldown: int
    cooldown_source: str


async def ordinary_rules(db, account: Account, agent: AIAgent, route: str) -> OrdinaryRules:
    key = f"{route}_reply_probability"
    setting = await db.get(AppSetting, key)
    default = 0 if route == "proactive" else 100
    global_probability = int(setting.value) if setting and setting.value.isdigit() else default
    override = getattr(agent, key + "_override")
    probability = resolve_agent_runtime_override(override, global_probability)

    setting = await db.get(AppSetting, "reply_cooldown_seconds")
    global_cooldown = int(setting.value) if setting and setting.value.isdigit() else 0
    local = account.reply_cooldown_seconds_override
    agent_delay = agent.reply_cooldown_seconds_override
    cooldown = resolve_runtime_override(local, agent_delay, global_cooldown)
    delay_source = (
        "аккаунт" if local is not None else "агент" if agent_delay is not None else "общие"
    )
    return OrdinaryRules(
        probability=max(0, min(100, probability)),
        probability_source="агент" if override is not None else "общие",
        cooldown=max(0, cooldown),
        cooldown_source=delay_source,
    )
