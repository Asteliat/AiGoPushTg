"""Service contracts exercised with a real in-memory SQLAlchemy schema."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.services import learning_access, notifications, secrets
from app.services.channels import ChannelDecision
from app.settings import Settings
from app.storage.db import Base
from app.storage.encrypt_agents import convert
from app.storage.models import Account, AIAgent, AppSetting, ChatBinding, OutboxNotification
from tests.fakes import FakeBot


@pytest.fixture
def database(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)

    @asynccontextmanager
    async def factory():
        with Session(engine, expire_on_commit=False) as db:
            methods = {name: AsyncMock(wraps=getattr(db, name)) for name in (
                "scalar", "scalars", "execute", "get", "commit"
            )}
            yield SimpleNamespace(add=db.add, **methods)

    monkeypatch.setattr(notifications, "SessionFactory", factory)
    yield factory
    engine.dispose()


async def test_manual_drafts_require_explicit_recipient_and_clear_content_after_delivery(database):
    bot = FakeBot()
    assert not await notifications.enqueue_notification(bot, "private", "replies", 7)
    async with database() as db:
        db.add(AppSetting(key="log_chat_ids_replies", value="42"))
        await db.commit()
    assert await notifications.enqueue_notification(bot, "draft", "replies", 7)
    assert bot.messages == []
    assert await notifications.dispatch_pending_notifications(bot) == 1
    assert bot.messages == [(42, "draft")]
    async with database() as db:
        row = await db.scalar(select(OutboxNotification))
        assert (row.status, row.attempts, row.text) == ("sent", 1, "")


async def test_cancellation_and_expiry_prevent_retry(database):
    async with database() as db:
        db.add(AppSetting(key="log_chat_ids_replies", value="42,43"))
        db.add(OutboxNotification(
            category="replies", chat_id=43, text="old",
            created_at=datetime.now(timezone.utc) - timedelta(days=2),
        ))
        db.add(OutboxNotification(category="replies", chat_id=42, text="removed"))
        await db.commit()
        await notifications.cancel_destination(db, "replies", 42, None)
        await db.commit()
    assert await notifications.dispatch_pending_notifications(FakeBot()) == 0
    async with database() as db:
        rows = (await db.scalars(select(OutboxNotification))).all()
        assert {(r.status, r.text) for r in rows} == {("cancelled", ""), ("expired", "")}


async def test_delivery_attempts_are_bounded_and_do_not_log_content(database):
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("private")))
    async with database() as db:
        db.add(AppSetting(key="log_chat_ids_replies", value="42"))
        db.add(OutboxNotification(category="replies", chat_id=42,
                                  text="private", attempts=notifications.MAX_ATTEMPTS - 1))
        await db.commit()
    await notifications.dispatch_pending_notifications(bot)
    async with database() as db:
        row = await db.scalar(select(OutboxNotification))
        assert (row.status, row.text, row.last_error) == ("failed", "", "RuntimeError")


async def test_history_requires_same_job_chats_agent_and_consent(database, monkeypatch):
    cfg = Settings(_env_file=None, history_learning_enabled=False)
    monkeypatch.setattr(learning_access, "get_settings", lambda: cfg)
    started = datetime.now(timezone.utc)
    async with database() as db:
        account = Account(id=1, telegram_user_id=1, session_path="session", ai_enabled=True,
                          ai_agent_id=2, learning_status="training", learning_agent_id=2,
                          learning_agent_url="https://one.invalid", learning_chat_ids="[42]",
                          learning_started_at=started)
        agent = AIAgent(id=2, name="demo", enabled=True, api_key="fixture",
                        base_url="https://one.invalid", model="demo")
        db.add(account)
        db.add(agent)
        db.add(ChatBinding(account_id=1, chat_id=42, enabled=True))
        db.add(AppSetting(key="ai_global_enabled", value="true"))
        await db.commit()

        async def allowed():
            return await learning_access.authorized_agent(db, account, account, started)

        with pytest.raises(learning_access.LearningRevoked):
            await allowed()
        cfg.history_learning_enabled = True
        assert await allowed() is agent
        agent.base_url = "https://two.invalid"
        with pytest.raises(learning_access.LearningRevoked):
            await allowed()
        agent.base_url = account.learning_agent_url
        db.add(ChatBinding(account_id=1, chat_id=43, enabled=True))
        await db.commit()
        with pytest.raises(learning_access.LearningRevoked):
            await allowed()


async def test_legacy_key_conversion_is_idempotent(database, monkeypatch):
    cfg = Settings(_env_file=None, app_env="production", proxy_encryption_key="")
    monkeypatch.setattr(secrets, "get_settings", lambda: cfg)
    with pytest.raises(secrets.SecretUnavailableError):
        secrets.encrypt_secret("fixture")
    cfg.proxy_encryption_key = "temporary-unit-test-key"
    async with database() as db:
        agent = AIAgent(id=1, name="demo", api_key="fixture")
        db.add(agent)
        await db.commit()
        assert await convert(db) == 1
        assert agent.api_key.startswith(secrets.PREFIX)
        assert secrets.read_api_key(agent) == "fixture"
        assert await convert(db) == 0


def test_production_validation_is_scoped_to_service():
    cfg = Settings(_env_file=None, app_env="production", bot_token="123:test",
                   telegram_api_id=1, telegram_api_hash="hash", admin_ids="123456789",
                   api_secret_key="configured", database_url="postgresql+asyncpg://user@db/demo",
                   proxy_encryption_key="")
    cfg.validate_production("api")
    cfg.validate_production("migrate")
    with pytest.raises(RuntimeError, match="ADMIN_IDS.*PROXY_ENCRYPTION_KEY"):
        cfg.validate_production("bot")


@pytest.mark.parametrize("invalid", [
    {"response": None}, {"on_topic": "false"}, {"summary": " "},
    {"should_reply": "false"}, {"response": " "},
])
def test_channel_decision_rejects_malformed_fields(invalid):
    values = dict(on_topic=True, should_reply=True, summary="ok", response="text")
    with pytest.raises(ValueError):
        ChannelDecision.model_validate({**values, **invalid})


async def test_cancel_during_summary_never_announces_or_overwrites_a_new_job(database, monkeypatch):
    from app.workers import learning

    monkeypatch.setattr(learning, "SessionFactory", database)
    started = datetime.now(timezone.utc)
    async with database() as db:
        account = Account(id=1, telegram_user_id=1, session_path="session", learning_status="training",
                          learning_started_at=started, learning_chat_ids="[42]", learning_prompt="old")
        db.add(account)
        await db.commit()
        key = learning._key(account)
    monkeypatch.setattr(learning, "_check_job", AsyncMock(return_value=(account, object())))

    async def cancel_and_restart(**kwargs):
        async with database() as db:
            current = await db.get(Account, 1)
            current.learning_started_at = started + timedelta(minutes=1)
            await db.commit()
        return "obsolete"

    monkeypatch.setattr(learning, "summarize_chat_context", cancel_and_restart)
    redis = AsyncMock()
    redis.lrange.return_value = ['{"chat_id": 42, "message_id": 1, "text": "test"}']
    log = AsyncMock()
    await learning.finalize_learning_buffer(redis=redis, send_log=log, aid=1, key=key, sample_limit=500)
    redis.delete.assert_awaited_once_with(key)
    log.assert_not_awaited()
    async with database() as db:
        current = await db.get(Account, 1)
        assert current.learning_status == "training" and current.learning_prompt == "old"
