from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import analytics as stats


async def test_time_windows_and_grouping():
    today = datetime(2026, 8, 2, 13, tzinfo=timezone.utc)

    def event(offset, reason, total):
        return SimpleNamespace(
            hour=today + timedelta(days=offset),
            reason=reason,
            amount=total,
            route="channel",
            account_id=3,
            chat_id=-5,
            agent_id=8,
        )

    rows = MagicMock()
    rows.__aiter__.return_value = [
        event(-7, "sent", 3),
        event(-1, "channel_manual", 11),
        event(0, "channel_published", 8),
        event(0, "channel_review", 2),
        event(0, "cooldown", 7),
    ]
    rows.close = AsyncMock()
    db = SimpleNamespace(stream_scalars=AsyncMock(return_value=rows))
    data = await stats.report(db, 7, account_id=3, now=today)
    assert data["totals"]["total"] == 28 and data["previous"]["sent"] == 3
    assert len(data["timeline"]) == 7 and data["timeline"][-1]["published"] == 8
    assert data["timeline"][-1]["sent"] == 8 and data["agents"][0]["id"] == 8
    assert data["accounts"][0]["failed"] == 2 and data["chats"][0]["skipped"] == 7
    assert data["reasons"][0]["code"] == "cooldown"
    rows.close.assert_awaited_once()
    with pytest.raises(ValueError):
        await stats.report(db, 2)


async def test_flush_preserves_concurrent_updates_and_does_not_store_text(monkeypatch):
    from collections import Counter

    monkeypatch.setattr(stats, "pending", Counter())
    monkeypatch.setattr(stats, "_last_prune", None)

    def event():
        stats.count_decision(42, None, -10, "dm", "sent")

    event()
    factory = MagicMock()
    db = factory.return_value.__aenter__.return_value
    db.commit.side_effect = RuntimeError()
    with pytest.raises(RuntimeError):
        await stats.flush(factory)
    assert sum(stats.pending.values()) == 1
    db.commit.side_effect = event
    await stats.flush(factory)
    assert sum(stats.pending.values()) == 1
    db.commit.side_effect = None
    await stats.flush(factory)
    assert not stats.pending
    assert "ON CONFLICT" in str(db.execute.await_args.args[0])
