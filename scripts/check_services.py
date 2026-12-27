"""Smoke checks against the disposable PostgreSQL and Redis instances in CI."""
import asyncio
import os
from uuid import uuid4

from redis.asyncio import Redis
from sqlalchemy import text

from app.storage.db import engine
from app.workers.redis_keys import CAS_DELETE, CAS_EXPIRE


async def main():
    if os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError("Run only in the isolated CI services job")
    try:
        async with engine.connect() as db:
            await db.execute(text("SELECT activated_at, learning_agent_id FROM channel_bindings LIMIT 0"))
            await db.execute(text("SELECT learning_chat_ids FROM accounts LIMIT 0"))
            await db.execute(text("SELECT publication_context FROM channel_analyses LIMIT 0"))
            assert await db.scalar(text("SELECT value FROM app_settings WHERE key = 'ai_global_enabled'")) == "false"
    finally:
        await engine.dispose()

    key = f"ci:lease:{uuid4().hex}"
    async with Redis.from_url("redis://localhost:6379/0") as first, Redis.from_url(
        "redis://localhost:6379/0"
    ) as second:
        assert await first.set(key, "first", ex=10, nx=True)
        assert not await second.set(key, "other", ex=10, nx=True)
        assert not await second.eval(CAS_DELETE, 1, key, "other")
        assert await first.eval(CAS_EXPIRE, 1, key, "first", 10)
        assert await first.eval(CAS_DELETE, 1, key, "first")
        assert await second.set(key, "other", ex=10, nx=True)
        assert not await first.eval(CAS_EXPIRE, 1, key, "first", 10)
        assert await second.eval(CAS_DELETE, 1, key, "other")


if __name__ == "__main__":
    asyncio.run(main())
