"""Compare synthetic account policies without writing to the live account or Redis."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.services import account_policies as policies
from app.services.reply_simulator import simulate
from app.storage.models import (
    Account,
    AIAgent,
    AppSetting,
    ChatBinding,
    ChannelBinding,
    ScenarioSuite,
    PolicyVersion,
)
from app.workers.redis_keys import reply_cooldown
from tests.fakes import FakeRedis

pytest_plugins = ("tests.test_account_policies",)
pytestmark = pytest.mark.asyncio

CASES = [
    {
        "name": "Упоминание",
        "kind": "chat",
        "binding_id": 11,
        "incoming": "Вымышленный вопрос",
        "reply_to_me": True,
    },
    {"name": "Пост", "kind": "channel", "binding_id": 15},
]


@pytest.fixture
def ready(store):
    session, db = store
    owner = session.get(Account, 1)
    owner.ai_agent_id = 7
    owner.ai_enabled = True
    owner.reply_cooldown_seconds_override = 60
    owner.reply_mode = "automatic"
    owner.channel_reply_mode = "automatic"
    owner.channel_reply_probability = 50
    session.add_all(
        [
            AIAgent(id=7, name="Test", api_key="enc:v1:private-record"),
            ChatBinding(id=11, account_id=1, chat_id=-200, title="Group", enabled=True),
            ChatBinding(id=12, account_id=2, chat_id=-201, title="Foreign", enabled=True),
            ChannelBinding(
                id=15, account_id=1, channel_id=-300, title="News", enabled=True, reply_enabled=True
            ),
            AppSetting(key="ai_global_enabled", value="true"),
            AppSetting(key="log_chat_ids_replies", value="7"),
        ]
    )
    session.commit()
    return session, db, FakeRedis()


async def test_two_scenarios_use_identical_timer_sample_and_never_mutate_live_state(ready):
    session, db, redis = ready
    existing = session.scalars(select(PolicyVersion)).all()
    key = reply_cooldown(1, -200)
    await redis.set(key, "marker", ex=42)
    redis.ttl = AsyncMock(side_effect=[42])
    result = await policies.preview_policy(
        db,
        redis,
        1,
        cases=CASES,
        patch={"reply_cooldown_seconds_override": 120, "channel_reply_probability": 0},
        encrypted_present_only=True,
    )
    chat, channel = result["results"]
    assert "60 с" in chat["before"] and "120 с" in chat["after"]
    assert "42 с" in chat["before"] and "42 с" in chat["after"]
    redis.ttl.assert_awaited_once_with(key)
    assert "50%" in channel["before"] and "только анализ" in channel["after"]
    for entry in result["results"]:
        assert "Зашифрованный ключ" in entry["before"]
        assert "private-record" not in repr(entry) and "Вымышленный вопрос" not in repr(entry)

    assert not session.dirty and not session.new
    assert session.scalars(select(PolicyVersion)).all() == existing
    assert not session.scalar(select(ScenarioSuite))
    assert session.get(Account, 1).reply_cooldown_seconds_override == 60
    assert redis.values == {key: "marker"} and not redis.streams and not redis.evals


async def test_comparison_supports_explicit_time_without_replaying_live_messages(ready):
    _, db, redis = ready
    cases = [
        dict(CASES[1], at="2026-12-28T22:30:00+03:00"),
        dict(CASES[1], at="2026-12-29T02:30:00+03:00"),
        dict(CASES[1], at="2026-12-29T06:00:00+03:00"),
    ]
    preview = await policies.preview_policy(
        db,
        redis,
        1,
        cases=cases,
        encrypted_present_only=True,
        patch={
            "schedule": {"timezone": "Europe/Moscow", "days": [0], "start": "22:00", "end": "06:00"}
        },
    )
    first, second, outside = preview["results"]
    assert "автопубликация" in first["after"] and "автопубликация" in second["after"]
    assert "автопубликация" in outside["before"] and "нерабочее время" in outside["after"]


async def test_encrypted_presence_is_a_preview_only_option(ready):
    _, db, redis = ready
    options = dict(aid=1, kind="channel", binding_id=15)
    assert "не настроен" in await simulate(db, redis, **options)
    output = await simulate(db, redis, **options, encrypted_present_only=True)
    assert "Зашифрованный ключ" in output and "автопубликация" in output


async def test_unavailable_redis_yields_one_consistent_failure_for_a_whole_suite(ready):
    _, db, redis = ready
    redis.exists = AsyncMock(side_effect=ConnectionError("private diagnostic detail"))
    plan = await policies.preview_policy(
        db,
        redis,
        1,
        cases=[CASES[0]] * 3,
        encrypted_present_only=True,
        patch={"reply_cooldown_seconds_override": 20},
    )
    assert redis.exists.await_count == 1
    assert "private diagnostic detail" not in repr(plan)
    for row in plan["results"]:
        assert "Redis недоступен" in row["before"] and "Redis недоступен" in row["after"]


async def test_suite_storage_requires_explicit_consent_and_is_scoped_to_account(ready):
    session, db, redis = ready
    with pytest.raises(ValueError):
        await policies.save_suite(db, 1, "Набор", CASES, confirm=False)
    assert not session.scalar(select(ScenarioSuite))
    sid = await policies.save_suite(db, 1, "Набор", CASES, confirm=True)
    session.commit()
    catalog = await policies.get_policies(db, 1)
    assert catalog["suites"] == [{"id": sid, "name": "Набор", "count": 2}]
    assert (await policies.get_policies(db, 2))["suites"] == []
    with pytest.raises(ValueError):
        await policies.preview_policy(db, redis, 2, suite_id=sid)
    with pytest.raises(ValueError):
        await policies.delete_suite(db, 2, sid)
    preview = await policies.preview_policy(db, redis, 1, suite_id=sid, encrypted_present_only=True)
    assert len(preview["results"]) == 2
    assert not preview["changes"]
    await policies.delete_suite(db, 1, sid)
    session.commit()
    assert not session.scalar(select(ScenarioSuite))


@pytest.mark.parametrize(
    "cases",
    [
        [],
        [CASES[0]] * 21,
        [dict(CASES[0], binding_id=12)],
        [dict(CASES[0], at="2025-01-01")],
        [dict(CASES[0], account_id=2)],
        [dict(CASES[0], incoming=" ")],
        [dict(CASES[1], incoming="Это нельзя сохранять")],
        [{"name": "x", "kind": "private", "binding_id": 11, "incoming": "test"}],
    ],
)
async def test_reject_unsafe_or_cross_account_cases_without_leaking_input(ready, cases):
    session, db, _ = ready
    with pytest.raises(ValueError) as error:
        await policies.save_suite(db, 1, "Вопросы", cases, confirm=True)
    assert "Это нельзя сохранять" not in str(error.value)
    assert not session.scalar(select(ScenarioSuite))
