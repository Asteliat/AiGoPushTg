"""Проверки симулятора и фактических решений триггеров и автоответчика."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError
from telethon.errors import FloodWaitError

from app.services.reply_diagnostics import DecisionTrace
from app.workers import redis_keys
from app.workers.autoresponder import process_static_autoresponder
from app.workers.send_policy import cooldown_state
from app.workers.special_simulation import simulate_static, simulate_trigger
from app.workers.trigger_replies import process_trigger_message
from tests.test_worker_autoresponder import setup as static_env
from tests.test_worker_triggers import Env, make_rule


async def run_trigger(env, trace):
    return await process_trigger_message(
        env.event,
        db=env.db,
        account=env.account,
        label="Чат",
        incoming=env.event.message.message,
        sender_id=5,
        worker=env.worker,
        generate=env.generate,
        send_allowed=env.send_allowed,
        session_factory=env.factory,
        trace=trace,
    )


async def run_static(env, trace):
    return await process_static_autoresponder(
        env.event,
        db=env.db,
        account=env.account,
        incoming=env.event.message.message,
        sender_id=5,
        redis=env.redis,
        session_factory=env.factory,
        trace=trace,
    )


def assert_read_only(env, before):
    assert vars(env.redis) == before
    assert not env.factory.added and not env.factory.deleted and not env.factory.commits
    assert not env.client.sent and not env.event.replies


async def test_local_rule_wins_without_exposing_text_or_consuming_anything():
    env = Env(rules=[make_rule(id=1, account_id=None), make_rule(id=7, cooldown_seconds=450)])
    before = deepcopy(vars(env.redis))
    result = await simulate_trigger(env.db, env.redis, env.account, env.event.message.message)
    assert "Локальный триггер #7" in result and "450 с" in result
    assert "черновик" in result and "Приоритет" in result
    assert "цена" not in result and "вежливо" not in result
    assert_read_only(env, before)


async def test_global_rule_without_local_rules_and_fallback_on_miss():
    env = Env(rules=[make_rule(account_id=None, apply_mode="empty_only")], reply_mode="automatic")
    result = await simulate_trigger(env.db, env.redis, env.account, "Цена?")
    assert "Глобальный" in result and "без локальных" in result and "#11" in result
    assert "отправить" in result
    # Даже отключённое локальное правило исключает глобальное с режимом empty_only.
    env.factory.scalar_rows.append(make_rule(id=15, enabled=False))
    assert await simulate_trigger(env.db, env.redis, env.account, "Цена?") is None
    trace = DecisionTrace(route="dm")
    assert not await run_trigger(env, trace)
    assert trace == DecisionTrace(route="dm")


@pytest.mark.parametrize("per_rule,expected", [(8, 41), (65, 65)])
async def test_preview_and_worker_observe_the_longer_pause_even_from_a_previous_rule(
    per_rule, expected
):
    env = Env(rules=[make_rule(cooldown_seconds=90, message_cooldown_seconds=0)])
    await env.redis.set(redis_keys.trigger_cooldown(1, 11), "1", ex=per_rule)
    await env.redis.set(redis_keys.trigger_message_cooldown(1), "1", ex=41)
    before = deepcopy(vars(env.redis))
    result = await simulate_trigger(env.db, env.redis, env.account, "Цена?")
    assert f"Осталось {expected} с" in result
    assert_read_only(env, before)
    trace = DecisionTrace()
    assert await run_trigger(env, trace)
    assert trace == DecisionTrace(reason="cooldown", route="trigger", rule_id=11, wait=expected)
    assert not env.generated


async def test_preview_does_not_acquire_an_existing_lock():
    env = Env()
    await env.redis.set(redis_keys.trigger_lock(1), "owner", ex=33)
    await env.redis.set(redis_keys.trigger_message_cooldown(1), "1", ex=2)
    before = deepcopy(vars(env.redis))
    result = await simulate_trigger(env.db, env.redis, env.account, "Цена?")
    assert "ещё обрабатывается" in result
    assert_read_only(env, before)


@pytest.mark.parametrize(
    "reason",
    [
        "prepared",
        "sent",
        "notification_unavailable",
        "generation_error",
        "send_error",
        "duplicate",
        "changed",
        "storage_error",
    ],
)
async def test_trigger_diagnostics_record_only_outcome_and_rule(monkeypatch, reason):
    mode = "automatic" if reason in {"sent", "send_error"} else "manual"
    env = Env(reply_mode=mode, allowed=reason != "changed")
    enqueue = AsyncMock(return_value=reason != "notification_unavailable")
    monkeypatch.setattr("app.workers.state.enqueue_notification", enqueue)
    failure = RuntimeError("Конфиденциальное сообщение")
    if reason == "sent":
        # Сбой необязательного уведомления не отменяет отправку в Telegram.
        enqueue.side_effect = failure
    elif reason == "duplicate":
        env.factory.commit_errors = [IntegrityError("insert", {}, Exception("duplicate"))]
    elif reason == "storage_error":
        env.redis.exists = AsyncMock(side_effect=failure)
    elif reason == "generation_error":
        env.generate = AsyncMock(side_effect=failure)
    elif reason == "send_error":
        env.event.reply = AsyncMock(side_effect=failure)

    trace = DecisionTrace()
    assert await run_trigger(env, trace)
    expected = "prepared" if reason == "notification_unavailable" else reason
    assert trace == DecisionTrace(reason=expected, route="trigger", rule_id=11)
    assert redis_keys.trigger_lock(1) not in env.redis.values
    assert "Конфиденциальное" not in str(env.factory.added[0].error)
    if reason == "notification_unavailable":
        # Уведомление необязательно. Черновик уже в очереди на проверку.
        assert env.factory.added[0].status == "prepared"
        assert env.factory.added[-1].status == "pending"
        assert env.factory.added[-1].text == env.draft_text
        assert not env.event.replies
    if reason == "sent":
        assert len(env.event.replies) == 1


@pytest.mark.parametrize(
    "after_wait,reason",
    [
        (False, "changed"),
        (RuntimeError("недоступно"), "storage_error"),
        (True, "sent"),
    ],
)
async def test_trigger_rechecks_after_flood_wait_and_reports_the_last_decision(
    monkeypatch,
    after_wait,
    reason,
):
    env = Env(reply_mode="automatic")
    monkeypatch.setattr("app.workers.state.enqueue_notification", AsyncMock(return_value=True))
    monkeypatch.setattr("app.workers.trigger_replies.asyncio.sleep", AsyncMock())
    env.send_allowed = AsyncMock(side_effect=[True, True, after_wait])
    env.event.reply = AsyncMock(side_effect=[FloodWaitError(request=None, capture=1), None])
    trace = DecisionTrace()
    assert await run_trigger(env, trace)
    assert trace == DecisionTrace(reason=reason, route="trigger", rule_id=11)
    assert env.event.reply.await_count == (2 if after_wait is True else 1)
    assert redis_keys.trigger_lock(1) not in env.redis.values


@pytest.mark.parametrize(
    "options,reason,description",
    [
        ({"enabled": "false"}, "ai_disabled", "выключены"),
        ({"response": "  "}, "static_empty", "не задан"),
        ({"keywords": "секрет"}, "static_miss", "не совпали"),
        ({"keywords": ""}, "sent", "любой текст"),
    ],
)
async def test_static_preview_and_worker_share_matching_rules(options, reason, description):
    env = static_env(**options)
    before = deepcopy(vars(env.redis))
    result = await simulate_static(env.db, env.redis, env.account, env.event.message.message, 5)
    assert description in result
    assert "секрет" not in result and "сколько" not in result and "Здравствуйте" not in result
    assert_read_only(env, before)
    trace = DecisionTrace()
    await run_static(env, trace)
    assert trace == DecisionTrace(reason=reason, route="static")


async def test_static_cooldown_depends_on_sender_and_never_uses_an_unknown_id():
    env = static_env(cooldown="90000")
    await env.redis.set(redis_keys.autoresponder_cooldown(1, 5), "1", ex=27)
    before = deepcopy(vars(env.redis))
    result = await simulate_static(env.db, env.redis, env.account, "сколько?", 5)
    assert "86400 с" in result and "Осталось 27 с" in result
    assert "отправить" in await simulate_static(env.db, env.redis, env.account, "сколько?", 6)
    assert_read_only(env, before)
    trace = DecisionTrace()
    await run_static(env, trace)
    assert trace == DecisionTrace(reason="cooldown", route="static", wait=27)
    env.redis.exists = AsyncMock()
    result = await simulate_static(env.db, env.redis, env.account, "сколько?", 0)
    assert "Собеседник не выбран" in result
    env.redis.exists.assert_not_called()


async def test_static_error_and_duplicate_are_distinguishable():
    env = static_env()
    env.client.send_message = AsyncMock(side_effect=RuntimeError("секрет"))
    trace = DecisionTrace()
    assert await run_static(env, trace)
    assert trace == DecisionTrace(reason="send_error", route="static")
    assert await run_static(env, trace)
    assert trace == DecisionTrace(reason="duplicate", route="static")
    env.client.send_message.assert_awaited_once()


async def test_both_previews_explicitly_report_unknown_redis_state():
    trigger, static = Env(), static_env(cooldown="23")
    for env in trigger, static:
        env.redis.exists = AsyncMock(side_effect=ConnectionError("секрет"))
    for result in (
        await simulate_trigger(trigger.db, trigger.redis, trigger.account, "Цена?"),
        await simulate_static(static.db, static.redis, static.account, "Цена?", 5),
    ):
        assert "неизвестен" in result and "Redis" in result
        assert "секрет" not in result and "отправить" not in result


@pytest.mark.parametrize("ttl,expected", [(-2, (False, None)), (-1, (True, None)), (0, (True, 1))])
async def test_cooldown_probe_handles_expiring_and_permanent_keys(ttl, expected):
    redis = Env().redis
    await redis.set("key", "1")
    redis.ttl = AsyncMock(return_value=ttl)
    assert await cooldown_state(redis, "key") == expected
