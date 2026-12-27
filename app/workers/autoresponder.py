"""Static private-chat autoresponder used while the account's AI is disabled."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from app.services.schedule import schedule_open

from app.storage.db import SessionFactory
from app.storage.models import Account, AppSetting
from app.workers import redis_keys
from app.workers.send_policy import cooldown_remaining

_MESSAGE_DEDUPE_TTL = 30 * 24 * 3600
_TRUTHY = frozenset({"1", "true", "yes", "on"})


@dataclass(frozen=True, slots=True)
class StaticReply:
    """One immutable snapshot, shared by the real responder and preview."""

    enabled: bool
    response: str = field(repr=False)
    terms: tuple[str, ...] = field(repr=False)
    cooldown: int

    def skip_reason(self, incoming: str) -> str | None:
        if not self.enabled:
            return "ai_disabled"
        if not self.response:
            return "static_empty"
        folded = incoming.casefold()
        if self.terms and not any(term in folded for term in self.terms):
            return "static_miss"
        return None


async def static_reply_settings(db, account_id: int) -> StaticReply:
    prefix = f"autoresponder.{account_id}."
    keys = [prefix + key for key in ("enabled", "keywords", "response", "cooldown_seconds")]
    rows = (await db.scalars(select(AppSetting).where(AppSetting.key.in_(keys)))).all()
    values = {row.key.removeprefix(prefix): row.value or "" for row in rows}
    try:
        cooldown = max(0, min(86400, int(values.get("cooldown_seconds") or 0)))
    except ValueError:
        cooldown = 0
    return StaticReply(
        enabled=values.get("enabled", "").lower() in _TRUTHY,
        response=values.get("response", "").strip(),
        terms=tuple(
            item.strip().casefold()
            for item in re.split(r"[,;\n]", values.get("keywords", ""))
            if item.strip()
        ),
        cooldown=cooldown,
    )


async def process_static_autoresponder(
    event,
    *,
    db,
    account,
    incoming: str,
    sender_id: int,
    redis,
    session_factory=SessionFactory,
    trace=None,
) -> bool:
    """Private-chat autoresponder, strictly disabled whenever account AI is enabled."""
    reason = "storage_error"
    wait = None
    try:
        if not event.is_private or event.message.out or not incoming.strip():
            reason = "ai_disabled"
            return False
        aid = int(account.id)
        if not schedule_open(account):
            reason = "outside_schedule"
            return False
        settings = await static_reply_settings(db, aid)
        skip = settings.skip_reason(incoming)
        if skip:
            reason = skip
            return False

        # Release the read connection before doing Redis and Telegram I/O.
        await db.commit()
        dedupe_key = redis_keys.autoresponder_message(aid, int(event.chat_id), int(event.message.id))
        if not await redis.set(dedupe_key, "1", nx=True, ex=_MESSAGE_DEDUPE_TTL):
            reason = "duplicate"
            return True

        if settings.cooldown:
            cooldown_key = redis_keys.autoresponder_cooldown(aid, sender_id)
            if not await redis.set(cooldown_key, "1", nx=True, ex=settings.cooldown):
                reason = "cooldown"
                if trace is not None:
                    wait = await cooldown_remaining(redis, cooldown_key)
                return True
        async with session_factory() as check_db:
            fresh = await check_db.get(Account, aid)
            latest = await static_reply_settings(check_db, aid)
        if not fresh or not fresh.enabled or fresh.manual_pause or fresh.ai_enabled or latest != settings or not schedule_open(fresh):
            await redis.delete(dedupe_key)
            reason = "changed"
            return False
        try:
            await event.client.send_message(
                int(event.chat_id), settings.response[:4096], reply_to=int(event.message.id)
            )
            reason = "sent"
        except Exception as exc:
            # Do not retry an ambiguous Telegram result, nor log the request body.
            reason = "send_error"
            logging.error("Static autoresponder failed: account=%s error=%s", aid, type(exc).__name__)
        return True
    finally:
        if trace is not None:
            trace.set(reason, route="static", wait=wait)
