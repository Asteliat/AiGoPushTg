"""Smoke checks against the disposable PostgreSQL and Redis instances in CI."""

import asyncio
import os
from datetime import datetime, timezone
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy import text

from app.services.notifications import _claim, cancel_destination
from app.services.reply_diagnostics import MAX_EVENTS, DecisionTrace, journal_page, record_decision
from app.services.reply_simulator import simulate
from app.storage.db import SessionFactory, engine
from app.storage.models import Account, AIAgent, AppSetting, ChatBinding, OutboxNotification
from app.workers.redis_keys import CAS_DELETE, CAS_EXPIRE, reply_cooldown, reply_decisions


async def check_outbox():
    """Two dispatchers must not take the same row, even across a restart."""
    async with SessionFactory() as setup:
        await setup.merge(AppSetting(key="log_chat_ids_replies", value="42"))
        row = OutboxNotification(category="replies", chat_id=42, text="synthetic draft")
        setup.add(row)
        await setup.commit()
    now = datetime.now(timezone.utc)
    async with SessionFactory() as first, SessionFactory() as other:
        await first.get(OutboxNotification, row.id, with_for_update=True)
        async with asyncio.timeout(5):
            assert await _claim(other, now) is None
        await first.rollback()
        claimed = await _claim(other, now)
        assert claimed[0] == row.id and claimed[-1] == 1
    async with SessionFactory() as restarted:
        assert await _claim(restarted, now) is None
        await cancel_destination(restarted, "replies", 42, None)
        await restarted.commit()
    async with SessionFactory() as verify:
        cancelled = await verify.get(OutboxNotification, row.id)
        assert cancelled.status == "cancelled" and cancelled.text == ""


async def check_reply_tools():
    """Exercise the actual stream transaction and run the simulator against a read-only DB."""
    async with SessionFactory.begin() as db:
        agent = AIAgent(name="preview", api_key="fixture", base_url="https://invalid.example")
        db.add(agent)
        await db.flush()
        account = Account(
            telegram_user_id=500,
            session_path="demo.session",
            ai_enabled=True,
            ai_agent_id=agent.id,
            reply_mode="automatic",
            username="demo",
            reply_cooldown_seconds_override=120,
        )
        db.add(account)
        await db.flush()
        chat = ChatBinding(account_id=account.id, chat_id=-5, enabled=True)
        db.add(chat)
        await db.merge(AppSetting(key="ai_global_enabled", value="true"))

    aid = account.id
    journal = reply_decisions(aid)
    timer = reply_cooldown(aid, chat.chat_id)
    async with Redis.from_url("redis://localhost:6379/0", decode_responses=True) as redis:
        for i in range(MAX_EVENTS + 1):
            await record_decision(redis, aid, chat.chat_id, i + 1, DecisionTrace("sent"))
        assert await redis.xlen(journal) == MAX_EVENTS and 0 < await redis.ttl(journal) <= 86400
        page, more = await journal_page(redis, aid)
        assert f"сообщение #{MAX_EVENTS + 1}" in page and more
        await redis.set(timer, "unchanged", ex=60)
        async with SessionFactory() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            result = await simulate(
                db,
                redis,
                aid=aid,
                kind="chat",
                binding_id=chat.id,
                incoming="@demo synthetic-private-text",
            )
            assert "Осталось" in result and "synthetic-private-text" not in result
        assert await redis.get(timer) == "unchanged" and 0 < await redis.ttl(timer) <= 60
        assert await journal_page(redis, aid) == (page, more)


async def main():
    if os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Run only in the isolated CI services job")
    try:
        async with engine.connect() as db:
            await db.execute(
                text("SELECT activated_at, learning_agent_id FROM channel_bindings LIMIT 0")
            )
            await db.execute(text("SELECT learning_chat_ids FROM accounts LIMIT 0"))
            await db.execute(text("SELECT publication_context FROM channel_analyses LIMIT 0"))
            assert (
                await db.scalar(
                    text("SELECT value FROM app_settings WHERE key = 'ai_global_enabled'")
                )
                == "false"
            )
        await check_outbox()
        await check_reply_tools()
    finally:
        await engine.dispose()

    key = f"ci:lease:{uuid4().hex}"
    async with (
        Redis.from_url("redis://localhost:6379/0") as first,
        Redis.from_url("redis://localhost:6379/0") as second,
    ):
        assert await first.set(key, "first", ex=10, nx=True)
        assert not await second.set(key, "other", ex=10, nx=True)
        assert not await second.eval(CAS_DELETE, 1, key, "other")
        assert await first.eval(CAS_EXPIRE, 1, key, "first", 10)
        assert await first.eval(CAS_DELETE, 1, key, "first")
        assert await second.set(key, "other", ex=10, nx=True)
        assert not await first.eval(CAS_EXPIRE, 1, key, "first", 10)
        assert await second.eval(CAS_DELETE, 1, key, "other")


if __name__ == "__main__":
    asyncio.run(main())
