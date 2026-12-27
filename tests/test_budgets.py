"""Accounting and Telegram behavior against real SQLAlchemy models and fake HTTP calls."""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.ai import provider
from app.bot.screens import budgets as screen
from app.services import budgets, channels
from app.services.budgets import BudgetExceeded, budget_report, metered_request, save_budget
from app.storage.models import Account, AIAgent, AIUsage, AppSetting, OutboxNotification

pytest_plugins = ("tests.budget_fixtures",)


@pytest.fixture
async def configured(metering_db):
    async with metering_db() as db:
        db.add(AIAgent(id=3, name="demo", enabled=True, api_key="fixture"))
        db.add(Account(id=8, telegram_user_id=88, display_name="Test", session_path="demo"))
        db.add(AppSetting(key="log_chat_ids_main", value="42:7,42:7"))
        await db.commit()
    return metering_db


async def limits(factory, scope="global", **kwargs):
    async with factory() as db:
        await save_budget(db, scope, {"global": 0, "agent": 3, "account": 8}[scope], **kwargs)
        await db.commit()


async def attempt(create, *, account=8, max_tokens=8):
    return await metered_request(
        create, agent_id=3, account_id=account, purpose="chat", max_tokens=max_tokens,
        messages=[{"role": "user", "content": "NEVER-STORE"}],
    )


def reply(n=8):
    return SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=21, completion_tokens=n),
        choices=[SimpleNamespace(message=SimpleNamespace(content="response"))],
    )


@pytest.mark.parametrize("scope", ["global", "agent", "account"])
@pytest.mark.parametrize("window", ["daily_usd", "monthly_usd"])
async def test_warning_is_atomic_and_once_per_window_and_scope(configured, scope, window):
    tariff = {"input_per_million": 0, "output_per_million": 1_000_000}
    await limits(configured, "agent", **tariff)
    await limits(configured, scope, **{window: 10}, **(tariff if scope == "agent" else {}))
    create = AsyncMock(side_effect=[reply(8), reply(2)])
    await attempt(create)
    await attempt(create, max_tokens=2)
    with pytest.raises(BudgetExceeded):
        await attempt(create)
    assert create.await_count == 2
    async with configured() as db:
        entries = (await db.scalars(select(OutboxNotification))).all()
        assert len(entries) == 1
        assert entries[0].thread_id == 7 and "80%" in entries[0].text
        assert "NEVER-STORE" not in entries[0].text
        result = await budget_report(db)
        assert result["totals"]["cost_usd"] == "10"
        assert result["totals"]["held_usd"] == "0"
        assert result["totals"]["calls"] == 2
        assert result["agents"][0]["id"] == 3
        assert result["accounts"][0]["id"] == 8
        assert result["accounts"][0]["input_tokens"] == 42


async def test_inflight_reservation_blocks_second_worker_without_holding_db(configured):
    await limits(configured, "agent", input_per_million=0, output_per_million=1_000_000)
    await limits(configured, daily_usd=10)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        entered.set()
        await release.wait()
        return reply(1)

    task = asyncio.create_task(attempt(delayed))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with configured() as db:
            stats = (await budget_report(db))["totals"]
            assert stats["held_usd"] == "8" and stats["cost_usd"] is None
        blocked = AsyncMock()
        with pytest.raises(BudgetExceeded):
            await attempt(blocked)
        blocked.assert_not_awaited()
    finally:
        release.set()
        await task
    await attempt(AsyncMock(return_value=reply(1)))


async def test_missing_prices_and_missing_usage_are_not_zero(configured):
    await attempt(AsyncMock(return_value=reply()))
    async with configured() as db:
        stats = (await budget_report(db))["totals"]
        assert stats["unknown_cost"] == 1 and stats["cost_usd"] is None
        assert stats["unknown_usage"] == 0
    await limits(configured, monthly_usd=8)
    with pytest.raises(BudgetExceeded, match="тариф"):
        await attempt(AsyncMock())
    await limits(configured, "agent", input_per_million=0, output_per_million=1_000_000)
    await attempt(AsyncMock(return_value=SimpleNamespace(usage=None)))
    async with configured() as db:
        stats = (await budget_report(db))["totals"]
        assert stats["unknown_cost"] == 2 and stats["cost_usd"] is None
        assert stats["unknown_usage"] == 1 and stats["held_usd"] == "8"
    with pytest.raises(BudgetExceeded):
        await attempt(AsyncMock())


async def test_no_account_still_respects_global_and_agent_limits(configured):
    await limits(configured, "agent", input_per_million="0.5", output_per_million="1.25")
    await limits(configured, "account", daily_usd="0")
    await attempt(AsyncMock(return_value=reply()), account=None)
    await limits(configured, "agent", input_per_million="1", output_per_million="5")
    async with configured() as db:
        report = await budget_report(db, "30d")
        assert report["accounts"][0]["id"] is None
        assert report["totals"]["cost_usd"] == "0.0000205"
    await limits(configured, daily_usd="0")
    with pytest.raises(BudgetExceeded):
        await attempt(AsyncMock(), account=None)


@pytest.mark.parametrize("value", ["-1", "NaN", "inf", "0.0000001", "1000000001", "test"])
async def test_invalid_budget_is_rejected(configured, value):
    with pytest.raises(ValueError):
        await limits(configured, daily_usd=value)


async def test_periods_use_utc_and_exclude_old_usage(configured):
    now = datetime.now(timezone.utc)
    async with configured() as db:
        for days in (0, 6, 8, 31):
            db.add(AIUsage(created_at=now - timedelta(days=days), status="ok", purpose="chat",
                           input_tokens=2, output_tokens=3, cost_usd=Decimal("3"), agent_id=3))
        await db.commit()
        for period, count in (("day", 1), ("7d", 2), ("30d", 3)):
            result = await budget_report(db, period)
            assert result["totals"]["calls"] == count
        assert budgets._start(now, "month").day == 1


async def test_successful_provider_response_is_not_retried_on_settlement_timeout(configured, monkeypatch):
    create = AsyncMock(return_value=reply())
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(budgets, "_settle", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(RuntimeError, match="расход"):
        await provider.chat_completion_with_retry(
            client, agent_id=3, account_id=8, purpose="chat", messages=[]
        )
    create.assert_awaited_once()


async def test_batch_summary_and_fallback_record_separate_attempts(configured, monkeypatch):
    rejected = RuntimeError("messages[1].content must be a string")
    rejected.status_code = 400
    create = AsyncMock(side_effect=[reply(), reply(), reply(), rejected, reply()])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
                             close=AsyncMock())
    monkeypatch.setattr(provider, "AsyncOpenAI", lambda **kwargs: client)
    async with configured() as db:
        agent = await db.get(AIAgent, 3)
    await provider.summarize_chat_context(agent=agent, account_id=8, messages=[{"text": "a"}] * 21)
    await channels.request_channel_analysis_completion(
        client, agent_id=3, account_id=8, model="test", prompt="test",
        user_content=[{"type": "image_url", "image_url": {"url": "private"}}],
        image_fallback_text="text",
    )
    async with configured() as db:
        rows = (await db.scalars(select(AIUsage).order_by(AIUsage.id))).all()
        assert [x.purpose for x in rows] == ["chat_summary"] * 3 + ["channel_analysis"] * 2
        assert all(x.agent_id == 3 and x.account_id == 8 for x in rows)
        assert rows[3].status == "failed" and rows[4].status == "ok"


async def test_telegram_budget_form_and_report(configured, monkeypatch):
    monkeypatch.setattr(screen, "SessionFactory", configured)
    for check in ("check_msg", "check_cb"):
        monkeypatch.setattr(screen, check, AsyncMock(return_value=True))
    edit, finish = AsyncMock(), AsyncMock()
    monkeypatch.setattr(screen, "edit", edit)
    monkeypatch.setattr(screen, "finish_prompt", finish)
    state = SimpleNamespace(get_data=AsyncMock(return_value={"scope": "agent", "target_id": 3}))
    await screen.save(SimpleNamespace(text="0,5 - 1.25 2.5"), state)
    finish.assert_awaited_once()
    await screen.view(SimpleNamespace(data="budget:view:agent:3"))
    assert "0.5 USD" in edit.await_args.args[1] and "1.25" in edit.await_args.args[1]
    await screen.report(SimpleNamespace(data="budget:report:day:agent:0"))
    assert "demo" in edit.await_args.args[1]
