from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.services import account_policies as policies
from app.services.schedule import schedule_open
from app.storage.db import Base
from app.storage.models import (
    POLICY_FIELDS,
    Account,
    AuditEvent,
    PolicyTemplate,
    PolicyVersion,
)
from tests.fakes import FakeRedis

SHIFT = {"days": [0], "start": "22:00", "end": "06:00", "timezone": "Europe/Moscow"}


@pytest.fixture
def store():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        session.add_all(
            Account(
                id=i,
                telegram_user_id=i,
                session_path=f"private/{i}",
                persona_style_override="secret",
            )
            for i in [1, 2]
        )
        session.commit()
        db = SimpleNamespace(
            add=session.add,
            **{
                name: AsyncMock(wraps=getattr(session, name))
                for name in ("get", "delete", "flush", "scalar", "scalars", "commit")
            },
        )
        yield session, db
    engine.dispose()


@pytest.mark.parametrize(
    "hour,minute,weekday,allowed",
    [
        (18, 59, 0, False),
        (19, 0, 0, True),
        (2, 59, 1, True),
        (3, 0, 1, False),
        (2, 30, 0, False),
    ],
)
def test_local_overnight_shift(hour, minute, weekday, allowed):
    when = datetime(2026, 12, 21 + weekday, hour, minute, tzinfo=timezone.utc)
    assert schedule_open(Account(schedule=SHIFT), when) is allowed


def test_equal_boundaries_and_dst():
    # Sunday in New York. The same wall time occurs twice as DST ends.
    account = Account(
        schedule=dict(SHIFT, timezone="America/New_York", days=[6], start="01:00", end="02:00")
    )
    for hour in (5, 6):
        assert schedule_open(account, datetime(2026, 11, 1, hour, 15, tzinfo=timezone.utc))
    assert not schedule_open(account, datetime(2026, 11, 1, 7, 0, tzinfo=timezone.utc))
    account.schedule = dict(SHIFT, start="00:00", end="00:00")
    assert schedule_open(account, datetime(2026, 12, 21, 12, tzinfo=timezone.utc))
    assert not schedule_open(account, datetime(2026, 12, 22, 12, tzinfo=timezone.utc))
    account.schedule = dict(SHIFT, timezone="invalid/timezone")
    assert not schedule_open(account)
    assert schedule_open(Account())


@pytest.mark.asyncio
async def test_safe_templates_conflict_and_version_restore(store):
    session, db = store
    assert set(policies.PolicySettings.model_fields) == set(POLICY_FIELDS)
    first = await policies.get_policies(db, 1)
    assert first["settings"]["schedule"] is None
    with pytest.raises(ValueError):
        await policies.apply_policy(
            db, 1, patch={"schedule": SHIFT}, revision=first["revision"], confirm=False
        )
    planned = await policies.preview_policy(
        db, None, 1, patch={"schedule": SHIFT, "reply_mode": "automatic"}
    )
    assert not session.dirty and not session.new
    assert planned["changes"]["schedule"] == [None, SHIFT]
    await policies.apply_policy(
        db, 1, patch=planned["after"], revision=planned["revision"], confirm=True, actor_id=88
    )
    session.commit()
    assert session.scalar(select(AuditEvent)).actor_telegram_id == 88
    versions = (await policies.get_policies(db, 1))["versions"]
    assert len(versions) == 1
    with pytest.raises(policies.PolicyConflict):
        await policies.apply_policy(
            db, 1, patch={"schedule": None}, revision=planned["revision"], confirm=True
        )
    with pytest.raises(ValueError):
        await policies.preview_policy(db, None, 2, version_id=versions[0]["id"])

    template_id = await policies.save_template(db, 1, "Ночная смена")
    session.commit()
    target = session.get(Account, 2)
    target.ai_agent_id = 42
    target.session_path = "/private/second"
    session.commit()
    copy = await policies.preview_policy(db, None, 2, template_id=template_id)
    assert "secret" not in repr(copy) and "private" not in repr(copy)
    await policies.apply_policy(db, 2, patch=copy["after"], revision=copy["revision"], confirm=True)
    session.commit()
    assert target.schedule == SHIFT
    assert target.session_path == "/private/second" and target.ai_agent_id == 42
    restore = await policies.preview_policy(db, None, 1, version_id=versions[0]["id"])
    await policies.apply_policy(
        db, 1, patch=restore["after"], revision=restore["revision"], confirm=True
    )
    session.commit()
    current = await policies.get_policies(db, 1)
    assert current["settings"] == first["settings"] and current["revision"] != first["revision"]
    assert len(current["versions"]) == 2

    await policies.delete_template(db, template_id)
    session.commit()
    assert not session.scalar(select(PolicyTemplate))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"ai_agent_id": 4},
        {"api_key": "do-not-return"},
        {"enabled": False},
        {"reply_mode": "immediate"},
        {"channel_reply_probability": True},
        {"channel_min_comments": 100},
        {"reply_cooldown_seconds_override": -1},
        {"schedule": dict(SHIFT, timezone="../data")},
        {"schedule": dict(SHIFT, days=[])},
        {"schedule": dict(SHIFT, days=[7])},
        {"schedule": dict(SHIFT, end="26:00")},
        {"schedule": dict(SHIFT, token="do-not-return")},
    ],
)
async def test_reject_unsafe_policy_patch_without_mutation(store, bad):
    session, db = store
    with pytest.raises(ValueError) as error:
        await policies.preview_policy(db, FakeRedis(), 1, patch=bad)
    assert "do-not-return" not in str(error.value)
    assert not session.dirty and not session.new


@pytest.mark.asyncio
async def test_regular_orm_edits_participate_in_conflict_detection_and_rollback(store):
    session, db = store
    preview = await policies.preview_policy(db, None, 1, patch={"channel_reply_probability": 80})
    owner = session.get(Account, 1)
    owner.connection_status = "connected"
    session.commit()
    assert not session.scalar(select(PolicyVersion))
    owner.channel_reply_probability = 10
    session.flush()
    assert session.scalar(select(PolicyVersion)).settings["channel_reply_probability"] == 100
    session.rollback()
    assert not session.scalar(select(PolicyVersion))
    owner.channel_reply_probability = 20
    session.commit()
    with pytest.raises(policies.PolicyConflict):
        await policies.apply_policy(
            db, 1, patch=preview["after"], revision=preview["revision"], confirm=True
        )
