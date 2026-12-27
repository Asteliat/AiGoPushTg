"""An account's local quiet hours apply to each outgoing route, including retries."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.reply_simulator import simulate
from app.workers import channel_monitor
from tests.test_channel_post_flow import Harness, analysis_result
from tests.test_worker_autoresponder import run as run_static
from tests.test_worker_autoresponder import setup as static_env
from tests.test_worker_pipeline import Env as ChatEnv
from tests.test_worker_triggers import Env as TriggerEnv


def closed():
    day = datetime.now(timezone.utc).weekday()
    return {"timezone": "UTC", "days": [(day - 3) % 7], "start": "00:00", "end": "00:00"}


@pytest.mark.asyncio
async def test_quiet_hours_apply_to_chats_triggers_static_and_simulation():
    chat = ChatEnv()
    chat.account.schedule = closed()
    await chat.run()
    assert not chat.generated and not chat.event.replies
    result = await simulate(
        chat.factory(), chat.redis, aid=1, kind="private", binding_id=0, incoming="вопрос"
    )
    assert "нерабочее время" in result
    trigger = TriggerEnv(reply_mode="automatic")
    trigger.account.schedule = closed()
    await trigger.run()
    assert not trigger.generated and not trigger.event.replies
    static = static_env()
    static.account.schedule = closed()
    assert not await run_static(static)
    assert not static.client.sent


@pytest.mark.asyncio
async def test_recheck_after_generation_and_before_sending():
    for env in (ChatEnv(), TriggerEnv(reply_mode="automatic")):

        async def generate(*args, **kwargs):
            env.account.schedule = closed()
            return SimpleNamespace(proposed_text="Не отправлять")

        env.generate = generate
        await env.run()
        assert env.account.schedule and not env.event.replies and not env.client.sent


@pytest.mark.asyncio
async def test_static_rechecks_fresh_schedule():
    env = static_env()
    original_set = env.redis.set

    async def close_shift(*args, **kwargs):
        env.account.schedule = closed()
        return await original_set(*args, **kwargs)

    env.redis.set = close_shift
    await run_static(env)
    assert not env.client.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["closed", "after_generation", "old_post"])
async def test_channel_quiet_hours_before_during_and_after(monkeypatch, stage):
    h = Harness()
    result = analysis_result()
    h.patch_world(monkeypatch, analysis_result=result)
    now = datetime.now(timezone.utc)
    if stage == "closed":
        h.account.schedule = closed()
    elif stage == "old_post":
        h.account.schedule = dict(closed(), days=[now.weekday()])

    async def generate(*args, **kwargs):
        h.account.schedule = closed()
        return result

    provider = AsyncMock(side_effect=generate)
    monkeypatch.setattr(channel_monitor, "analyze_channel_post", provider)
    message = SimpleNamespace(date=now - timedelta(days=int(stage == "old_post")))
    await h.monitor.process_post(SimpleNamespace(id=500), 500, 42, "Пост", "Канал", message)
    assert provider.await_count == int(stage == "after_generation")
    assert not h.sent_messages
