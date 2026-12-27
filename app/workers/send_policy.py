"""Re-check the original destination and settings before delivering a draft."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from sqlalchemy import or_, select

from app.services.ai_responses import global_ai_enabled
from app.services.channels import effective_channel_chat_replies_enabled
from app.services.notifications import replies_configured
from app.services.triggers import select_matching_trigger
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent, ChannelBinding, ChatBinding, TriggerRule
from app.workers import redis_keys


async def cooldown_state(redis, *keys: str) -> tuple[bool | None, int | None]:
    """Read-only snapshot. An unknown duration never implies permission to send."""
    remaining = 0
    try:
        async with asyncio.timeout(1):
            for key in keys:
                if not await redis.exists(key):
                    continue
                ttl = await redis.ttl(key)
                if ttl == -2:  # expired between EXISTS and TTL
                    continue
                if ttl == -1:  # present without an expiry
                    return True, None
                remaining = max(remaining, ttl, 1)
    except Exception:
        return None, None
    return bool(remaining), remaining or None


async def cooldown_remaining(redis, *keys: str) -> int | None:
    """Best-effort timing for diagnostics after an actual cooldown rejection."""
    return (await cooldown_state(redis, *keys))[1]


@dataclass(frozen=True, slots=True)
class TriggerMatch:
    """Immutable selection used across the AI request and any Telegram retry."""

    rule_id: int
    term: str
    instructions: str
    cooldown_seconds: int
    message_cooldown_seconds: int
    scope: str

    def cooldowns(self, account_id: int) -> dict[str, int]:
        # A previous rule can block this one even when our own global interval is zero.
        timers = {
            redis_keys.trigger_message_cooldown(account_id): self.message_cooldown_seconds,
        }
        if self.cooldown_seconds > 0:
            timers[redis_keys.trigger_cooldown(account_id, self.rule_id)] = self.cooldown_seconds
        return timers


async def matching_trigger(db, account_id: int, incoming: str) -> TriggerMatch | None:
    rules = (await db.scalars(
        select(TriggerRule).where(
            or_(TriggerRule.account_id == account_id, TriggerRule.account_id.is_(None))
        ).order_by(TriggerRule.id)
    )).all()
    local = [r for r in rules if r.account_id == account_id]
    rule, term = select_matching_trigger(
        [r for r in local if r.enabled],
        [r for r in rules if r.account_id is None and r.enabled],
        incoming,
        has_local_rules=bool(local),
    )
    if not rule or not term:
        return None
    return TriggerMatch(
        rule.id, term, rule.response_instructions,
        max(0, int(rule.cooldown_seconds or 0)), max(0, int(rule.message_cooldown_seconds or 0)),
        "local" if rule.account_id is not None else rule.apply_mode,
    )


async def chat_reply_allowed(
    db, account: Account, chat_id: int, *, allow_unbound: bool = False, channel_id: int | None = None,
) -> bool:
    """A cached dialog label alone never authorizes processing a message."""
    if allow_unbound:
        if channel_id is None:
            return False
        channel = await db.scalar(select(ChannelBinding).where(
            ChannelBinding.account_id == account.id,
            ChannelBinding.channel_id == channel_id,
        ))
        # Discussion replies have a separate switch from new post comments.
        return bool(
            channel
            and channel.discussion_group_id in (None, chat_id)
            and effective_channel_chat_replies_enabled(account, channel)
        )
    binding = await db.scalar(select(ChatBinding).where(
        ChatBinding.account_id == account.id,
        ChatBinding.chat_id == chat_id,
    ))
    if not binding or not binding.enabled:
        return False
    if chat_id < 0:
        linked = await db.scalar(select(ChannelBinding.id).where(
            ChannelBinding.account_id == account.id,
            ChannelBinding.discussion_group_id == chat_id,
        ).limit(1))
        if linked:
            return False
    return True


async def reply_allowed(
    account_id: int,
    chat_id: int,
    expected_agent_id: int,
    *,
    expected_mode: str,
    allow_unbound: bool = False,
    channel_id: int | None = None,
    trigger: TriggerMatch | None = None,
    incoming: str = "",
    session_factory=None,
) -> bool:
    """Read fresh rows, including trigger precedence, after generation and each wait."""
    async with (session_factory or SessionFactory)() as db:
        account = await db.get(Account, account_id)
        if (
            not account
            or not account.enabled
            or account.manual_pause
            or not account.ai_enabled
            or expected_mode not in {"manual", "automatic"}
            or account.reply_mode != expected_mode
            or account.learning_status in {"training", "stopping"}
            or not expected_agent_id
            or account.ai_agent_id != expected_agent_id
            or not await global_ai_enabled(db)
            or (expected_mode == "manual" and not await replies_configured(db))
        ):
            return False
        agent = await db.get(AIAgent, expected_agent_id)
        if not agent or not agent.enabled:
            return False
        if not await chat_reply_allowed(
            db, account, chat_id, allow_unbound=allow_unbound, channel_id=channel_id
        ):
            return False
        return trigger is None or trigger == await matching_trigger(db, account_id, incoming)


async def automatic_send_allowed(
    account_id: int, chat_id: int, expected_agent_id: int, **kwargs
) -> bool:
    return await reply_allowed(
        account_id, chat_id, expected_agent_id, expected_mode="automatic", **kwargs
    )
