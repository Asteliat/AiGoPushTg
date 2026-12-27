"""Preview/live parity on the same fixtures, including reads of real configured timers."""

from unittest.mock import AsyncMock, Mock

import pytest

from app.services.reply_diagnostics import REASONS
from app.services.reply_simulator import simulate
from app.storage.models import ChannelBinding, ChatBinding
from app.workers import redis_keys, state
from tests.test_worker_pipeline import Env
from tests.test_worker_triggers import make_rule


def configured(*, private=False, **kwargs):
    env = Env(is_group=not private, is_private=private, **kwargs)
    agent = env.factory.objects["AIAgent", 2]
    agent.api_key = "private-credential"
    agent.model = "demo-model"
    agent.base_url = "https://provider.invalid"
    if private:
        env.event.chat_id = 5
        env.labels = {5: "private-name"}
    binding = ChatBinding(id=7, chat_id=env.event.chat_id, account_id=1, enabled=True)
    env.factory.objects["ChatBinding", binding.id] = binding
    env.factory.scalars_by_entity["ChatBinding"] = binding
    return env


async def preview(env, **kwargs):
    options = dict(aid=1, kind="chat", binding_id=7, incoming=env.event.message.message)
    options.update(kwargs)
    async with env.factory() as db:
        return await simulate(db, env.redis, **options)


@pytest.mark.parametrize(
    "private,text,reply,expected",
    [
        (True, "test-input", False, "личка"),
        (False, "test-input @ACCOUNT1!", False, "обращение"),
        (False, "test-input @account12", False, "инициатива"),
        (False, "test-input x@account1", False, "инициатива"),
        (False, "test-input", True, "обращение"),
    ],
)
async def test_route_prediction_is_deterministic_and_leaves_no_state(
    monkeypatch, private, text, reply, expected
):
    env = configured(private=private, text=text, proactive_probability="19")
    env.account.reply_cooldown_seconds_override = 50
    monkeypatch.setattr("random.randint", Mock(side_effect=AssertionError("random draw")))
    first = await preview(env, reply_to_me=reply)
    second = await preview(env, reply_to_me=reply)
    assert first == second and expected in first and "50 с · аккаунт" in first
    assert ("19%" if expected == "инициатива" else "100%") in first
    assert not any(
        word in first for word in ("test-input", "private-credential", "provider.invalid")
    )
    assert not env.redis.values and not env.redis.lists and not env.redis.streams
    assert not env.factory.commits and not env.factory.added
    assert not env.generated and not env.event.replies and not env.client.sent


async def test_probability_sources_and_explicit_zero_override_are_shared():
    env = configured(mention_probability="80")
    agent = env.factory.objects["AIAgent", 2]
    agent.mention_reply_probability_override = 0
    agent.reply_cooldown_seconds_override = 30
    env.factory.objects["AppSetting", "reply_cooldown_seconds"].value = "60"
    result = await preview(env)
    assert "0% · агент" in result and "30 с · агент" in result
    assert "Ответа не будет" in result
    await env.run()
    assert not env.generated
    agent.mention_reply_probability_override = None
    env.account.reply_cooldown_seconds_override = 0
    result = await preview(env)
    assert "80% · общие" in result and "0 с · аккаунт" in result
    assert "Если сообщение пройдёт отбор" in result
    env.account.reply_cooldown_seconds_override = None
    agent.reply_cooldown_seconds_override = None
    assert "60 с · общие" in await preview(env)


async def test_wait_time_from_existing_timer_is_read_only():
    env = configured()
    key = redis_keys.reply_cooldown(1, -100)
    await env.redis.set(key, "untouched", ex=38)
    env.account.reply_cooldown_seconds_override = 120
    assert "Осталось 38 с" in await preview(env)
    assert env.redis.values == {key: "untouched"} and env.redis.expires == {key: 38}
    assert not env.redis.streams
    await env.run()
    assert not env.generated and await env.redis.ttl(key) == 38


async def test_unknown_redis_state_does_not_predict_a_send():
    env = configured()
    env.account.reply_cooldown_seconds_override = 120
    env.redis.exists = AsyncMock(side_effect=TimeoutError("secret"))
    result = await preview(env)
    assert "Redis недоступен" in result and "отправить" not in result and "secret" not in result


@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "paused",
        "ai_disabled",
        "global_off",
        "learning",
        "no_agent",
        "agent_off",
        "agent_setup",
        "manual_route",
        "chat_off",
    ],
)
async def test_actual_blockers_are_visible_to_operator(reason):
    env = configured()
    if reason == "global_off":
        env.factory.objects["AppSetting", "ai_global_enabled"].value = "false"
    elif reason == "manual_route":
        env.account.reply_mode = "manual"
        env.factory.objects.pop(("AppSetting", "log_chat_ids_replies"))
    elif reason == "chat_off":
        env.factory.objects["ChatBinding", 7].enabled = False
    elif reason == "agent_off":
        env.factory.objects["AIAgent", 2].enabled = False
    elif reason == "agent_setup":
        env.factory.objects["AIAgent", 2].api_key = ""
    else:
        attr, value = {
            "disabled": ("enabled", False),
            "paused": ("manual_pause", True),
            "ai_disabled": ("ai_enabled", False),
            "no_agent": ("ai_agent_id", None),
            "learning": ("learning_status", "stopping"),
        }[reason]
        setattr(env.account, attr, value)
    assert REASONS[reason] in await preview(env)


async def test_trigger_preempts_zero_probability_without_reserving_message(monkeypatch):
    env = configured(text="закрытыйтекст", proactive_probability="0")
    env.factory.scalar_rows = [make_rule(terms="закрытыйтекст", cooldown_seconds=40)]
    before = await preview(env)
    assert "Локальный триггер #11" in before and "закрытыйтекст" not in before
    assert not env.factory.added and not env.redis.values and not env.redis.streams
    monkeypatch.setattr(state, "enqueue_notification", AsyncMock(return_value=True))
    await env.run()
    assert env.event.replies == ["Ответ ИИ"]
    assert "Осталось 40 с" in await preview(env)


async def test_manual_mode_predicts_draft_without_enqueuing():
    env = configured(reply_mode="manual")
    result = await preview(env)
    assert "ручной" in result and "черновик" in result
    assert not env.factory.added and not env.factory.commits


async def test_cannot_preview_another_accounts_bindings_or_missing_chat():
    env = configured()
    env.factory.objects["ChatBinding", 7].account_id = 3
    env.factory.objects["ChannelBinding", 7] = ChannelBinding(id=7, account_id=3, channel_id=-77)
    for kind in ("chat", "channel"):
        assert "Привязка не найдена" in await preview(env, kind=kind)
    assert "Привязка не найдена" in await preview(env, binding_id=123)
    assert "Выберите сценарий" in await preview(env, kind="private")
    assert "Выберите сценарий" in await preview(env, kind="unknown")
    assert "Аккаунт удалён" in await preview(env, aid=5)


@pytest.mark.parametrize("text", ["", "  ", "x" * 4097])
async def test_invalid_input_never_reaches_classifier(text):
    assert "4096" in await preview(configured(), incoming=text)


async def test_missing_credential_does_not_hide_an_earlier_probability_or_trigger_decision():
    env = configured(text="цена", proactive_probability="0")
    env.factory.objects["AIAgent", 2].api_key = ""
    assert "0% · общие" in await preview(env)
    env.factory.scalar_rows = [make_rule(terms="цена")]
    result = await preview(env)
    assert "Локальный триггер #11" in result and REASONS["agent_setup"] in result
    assert "попробует отправить" not in result
