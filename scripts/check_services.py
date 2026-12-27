"""Smoke checks against the disposable PostgreSQL and Redis instances in CI."""

import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy import text

from app.services import agent_comparison
from app.services.budgets import BudgetExceeded, budget_report, metered_request, save_budget
from app.services.notifications import _claim, cancel_destination
from app.services.reply_diagnostics import MAX_EVENTS, DecisionTrace, journal_page, record_decision
from app.services.reply_simulator import simulate
from app.storage.db import SessionFactory, engine
from app.storage.models import Account, AIAgent, AppSetting, ChatBinding, OutboxNotification
from app.workers.redis_keys import (
    CAS_DELETE, CAS_EXPIRE, COMPARISON_QUEUE, comparison_job, reply_cooldown, reply_decisions,
)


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


async def check_ai_accounting():
    """Race real reservations and Redis job claims with no external provider."""
    async with SessionFactory.begin() as db:
        left, right = [
            AIAgent(name=f"ci-{side}", api_key="fixture", base_url="https://invalid.example")
            for side in ("left", "right")
        ]
        db.add_all([left, right])
        await db.flush()
        await save_budget(db, "agent", left.id, daily_usd=10,
                          input_per_million=0, output_per_million=1_000_000)

    async def provider(**kwargs):
        await asyncio.sleep(0.1)
        return SimpleNamespace(usage={"prompt_tokens": 1, "completion_tokens": 8})

    async def attempt():
        return await metered_request(
            provider, agent_id=left.id, account_id=None, purpose="comparison",
            messages=[], max_tokens=8,
        )

    outcomes = await asyncio.gather(attempt(), attempt(), return_exceptions=True)
    assert sum(isinstance(item, BudgetExceeded) for item in outcomes) == 1
    async with SessionFactory() as db:
        report = await budget_report(db)
        stats = next(row for row in report["agents"] if row["id"] == left.id)
        assert stats["calls"] == 1 and stats["cost_usd"] == "8" and stats["held_usd"] == "0"

    async with Redis.from_url("redis://localhost:6379/1", decode_responses=True) as redis:
        nonce = str(uuid4())

        async def submit():
            async with SessionFactory() as db:
                return await agent_comparison.start_comparison(
                    db, redis, left_id=left.id, right_id=right.id, scenario="booking",
                    paid_consent=True, request_id=nonce,
                )

        first, second = await asyncio.gather(submit(), submit())
        assert first == second and await redis.lpop(COMPARISON_QUEUE) == first
        assert not await redis.llen(COMPARISON_QUEUE)
        generate = AsyncMock(return_value="synthetic result")
        with patch.object(agent_comparison, "generate_reply", generate):
            await asyncio.gather(*(agent_comparison.process_comparison(redis, first) for _ in range(2)))
        assert generate.await_count == 2
        result = await agent_comparison.get_comparison(redis, first)
        assert result["status"] == "done" and len(result["results"]) == 2
        assert 0 < await redis.ttl(comparison_job(first)) <= 300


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
        await check_ai_accounting()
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
