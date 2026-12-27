"""No real provider, Telegram or Redis required for these job contracts."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.ai import provider
from app.services import agent_comparison as compare
from app.services.budgets import save_budget
from app.storage.models import AIAgent, AIUsage, AppSetting
from app.workers import redis_keys
from tests.fakes import FakeRedis

pytest_plugins = ("tests.budget_fixtures",)


class Queue(FakeRedis):
    async def eval(self, script, count, *args):
        if script == compare._ENQUEUE:
            nonce, key, queue, job_id, signature, raw, ttl = args
            if (previous := self.values.get(nonce)):
                return previous[:32] if previous[32:] == signature else "conflict"
            await self.set(nonce, job_id + signature, ex=ttl)
            await self.set(key, raw, ex=ttl)
            await self.rpush(queue, job_id)
            await self.expire(queue, ttl)
            return job_id
        assert script == compare._TRANSITION and count == 2
        key, nonce, old, new, ttl = args
        if await self.get(key) != old:
            return 0
        await self.set(key, new, ex=ttl)
        await self.expire(nonce, ttl)
        return 1


@pytest.fixture
async def env(metering_db, monkeypatch):
    async with metering_db() as db:
        db.add(AppSetting(key="ai_global_enabled", value="true"))
        for key in (1, 2):
            db.add(AIAgent(id=key, name=f"demo-{key}", enabled=True, api_key=f"secret-{key}"))
        await db.commit()
    monkeypatch.setattr(compare, "SessionFactory", metering_db)
    return SimpleNamespace(
        db=metering_db, redis=Queue(),
        params=dict(left_id=1, right_id=2, scenario="booking",
                    paid_consent=True, request_id=str(uuid4())),
    )


async def enqueue(env, **options):
    async with env.db() as db:
        return await compare.start_comparison(db, env.redis, **(env.params | options))


@pytest.mark.parametrize("overrides", [
    {"paid_consent": False}, {"paid_consent": "true"}, {"left_id": 2}, {"scenario": "personal text"},
    {"request_id": "bad"}, {"right_id": 44},
])
async def test_invalid_or_unconfirmed_never_enqueues(env, overrides):
    with pytest.raises(ValueError):
        await enqueue(env, **overrides)
    assert not env.redis.values and not env.redis.lists


async def test_duplicate_submit_and_delivery_cannot_repeat_payment(env, monkeypatch):
    job_id = await enqueue(env)
    assert job_id == await enqueue(env)
    with pytest.raises(ValueError, match="подтверждение|Подтверждение"):
        await enqueue(env, scenario="refund")
    assert await env.redis.lrange(redis_keys.COMPARISON_QUEUE, 0, -1) == [job_id]
    assert (await compare.get_comparison(env.redis, job_id))["status"] == "queued"
    assert "secret" not in str(env.redis.values)
    assert all(180 <= ttl <= 300 for ttl in env.redis.expires.values())
    generate = AsyncMock(return_value="fictional")
    monkeypatch.setattr(compare, "generate_reply", generate)
    await asyncio.gather(*(compare.process_comparison(env.redis, job_id) for _ in range(3)))
    await compare.process_comparison(env.redis, job_id)
    assert generate.await_count == 2
    for call in generate.await_args_list:
        assert call.kwargs["incoming_text"] == compare.SCENARIOS["booking"]
        assert call.kwargs["account_id"] is None
        assert call.kwargs["examples"] == [] and not call.kwargs["conversation_context"]
    result = await compare.get_comparison(env.redis, job_id)
    assert result["status"] == "done" and len(result["results"]) == 2
    assert "_nonce" not in result and "_snapshots" not in result
    assert all(item["text"] == "fictional" for item in result["results"])
    await env.redis.delete(redis_keys.comparison_job(job_id))
    assert await compare.get_comparison(env.redis, job_id) is None
    assert await compare.get_comparison(env.redis, "../secret") is None


async def test_configuration_rechecked_and_provider_errors_stay_private(env, monkeypatch):
    job_id = await enqueue(env)
    async with env.db() as db:
        agent = await db.get(AIAgent, 1)
        agent.base_url = "https://changed.invalid"
        await db.commit()
    generate = AsyncMock(side_effect=RuntimeError("secret-2 provider failure"))
    monkeypatch.setattr(compare, "generate_reply", generate)
    await compare.process_comparison(env.redis, job_id)
    generate.assert_awaited_once()
    assert generate.await_args.kwargs["agent"].id == 2
    result = await compare.get_comparison(env.redis, job_id)
    assert all(row["error"] and row["text"] is None for row in result["results"])
    assert "secret" not in str(env.redis.values) and "changed.invalid" not in str(env.redis.values)


async def test_agent_budget_enforced_and_real_attempt_metered_without_account(env, monkeypatch):
    async with env.db() as db:
        await save_budget(db, "agent", 1, daily_usd=0, input_per_million=1, output_per_million=3)
        await db.commit()
    job_id = await enqueue(env)
    response = SimpleNamespace(usage={"prompt_tokens": 15, "completion_tokens": 3},
                               choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))])
    create = AsyncMock(return_value=response)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                             close=AsyncMock())
    monkeypatch.setattr(provider, "AsyncOpenAI", lambda **kwargs: client)
    await compare.process_comparison(env.redis, job_id)
    create.assert_awaited_once()
    result = await compare.get_comparison(env.redis, job_id)
    assert "бюджет" in result["results"][0]["error"]
    assert result["results"][1]["text"] == "answer"
    async with env.db() as db:
        entries = (await db.scalars(select(AIUsage))).all()
        assert len(entries) == 1
        entry = entries[0]
        assert entry.agent_id == 2 and entry.account_id is None and entry.purpose == "comparison"


async def test_global_switch_blocks_both_enqueue_and_queued_comparison(env, monkeypatch):
    job_id = await enqueue(env)
    async with env.db() as db:
        enabled = await db.get(AppSetting, "ai_global_enabled")
        enabled.value = "false"
        await db.commit()
    with pytest.raises(ValueError, match="выключен"):
        await enqueue(env, request_id=str(uuid4()))
    generate = AsyncMock()
    monkeypatch.setattr(compare, "generate_reply", generate)
    await compare.process_comparison(env.redis, job_id)
    generate.assert_not_called()
