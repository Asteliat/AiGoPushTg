from unittest.mock import AsyncMock

from app.services.operations import alert_once, redis_state, snapshot
from tests.fakes import FakeRedis
from tests.test_operator_controls import database  # noqa: F401


async def test_error_dedupe_never_caches_message_text_or_suppresses_failed_enqueue():
    redis = FakeRedis()
    sender = AsyncMock(side_effect=[False, True])
    for expected in [False, True, False]:
        assert await alert_once(redis, sender, "secret text") is expected
    assert sender.await_count == 2 and "secret" not in repr(redis.values)
    assert list(redis.expires.values()) == [900]


async def test_unreachable_redis_keeps_db_status_available(database):  # noqa: F811
    redis = AsyncMock()
    redis.ping.side_effect = TimeoutError()
    async with database() as db:
        state = await snapshot(db, redis)
    assert state["worker"] is None and not state["redis"] and state["postgres"]
    assert state["queue"]["count"] == 0 and state["backups"]["database"] is None


async def test_heartbeats_report_multiple_workers_and_missing_bot():
    async def scan(**kwargs):
        for key in ["w1", "w2"]:
            yield key

    client = AsyncMock()
    client.mget.return_value = ["ok", None]
    client.scan_iter = scan
    state = await redis_state(client)
    assert state["workers"] == 2 and state["api"] and not state["bot"]
