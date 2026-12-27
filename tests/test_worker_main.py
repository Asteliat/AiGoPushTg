"""Worker readiness must reflect completed reconciliations, even after an outage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.workers import manager, redis_keys


@pytest.mark.asyncio
async def test_heartbeat_requires_a_successful_reconciliation(monkeypatch):
    beat = AsyncMock(side_effect=[ConnectionError("Redis unavailable"), True])
    worker = SimpleNamespace(redis=SimpleNamespace(set=beat))
    reconcile = AsyncMock(side_effect=[
        RuntimeError("database unavailable"), None, None, asyncio.CancelledError(),
    ])
    monkeypatch.setattr(manager, "manager_iteration", reconcile)
    monkeypatch.setattr(manager, "_MANAGER_INTERVAL", 0)

    with pytest.raises(asyncio.CancelledError):
        await manager.manager_loop(worker, object())

    assert reconcile.await_count == 4
    assert beat.await_count == 2
    beat.assert_awaited_with(redis_keys.WORKER_HEARTBEAT, "ok", ex=60)
