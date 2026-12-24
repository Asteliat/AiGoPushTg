"""Worker entry point: a failing dependency must not take the process down."""

import asyncio

import pytest

from app.workers import main as worker_main


class FlakyRedis:
    def __init__(self) -> None:
        self.calls = 0

    async def set(self, key, value, ex=None):
        self.calls += 1
        if self.calls == 1:
            raise ConnectionError("redis is down")
        return True


async def test_heartbeat_survives_a_redis_failure(monkeypatch) -> None:
    monkeypatch.setattr(worker_main, "_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    redis = FlakyRedis()

    task = asyncio.create_task(worker_main.heartbeat(redis))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert redis.calls >= 2, "the loop must keep beating after a failure"
