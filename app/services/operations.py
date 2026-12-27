"""Component heartbeats, backup freshness, queue lag and bounded alerting."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import datetime, timezone, timedelta

from redis.asyncio import Redis
from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert

from app.settings import get_settings
from app.storage.models import Account, AppSetting, OutboxNotification
from app.storage.db import SessionFactory, engine


def redis_client():
    return Redis.from_url(
        get_settings().redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
    )


async def mark_session_backup():
    try:
        async with SessionFactory.begin() as db:
            stmt = insert(AppSetting).values(
                key="ops_backup_sessions", value=str(int(datetime.now(timezone.utc).timestamp()))
            )
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["key"], set_={"value": stmt.excluded.value}
                )
            )
    finally:
        await engine.dispose()


async def service_heartbeat(component: str):
    async with redis_client() as redis:
        while True:
            try:
                await redis.set(f"aigopushtg:ops:{component}", "ok", ex=75)
            except Exception:
                logging.warning("Could not publish %s heartbeat", component)
            await asyncio.sleep(20)


async def alert_once(redis, send, text: str, *, seconds=900):
    """Deduplicate identical errors without keeping their text in Redis."""
    key = "aigopushtg:alert:" + hashlib.sha256(text.encode()).hexdigest()
    try:
        reserved = await redis.set(key, "1", nx=True, ex=seconds)
        if not reserved:
            return False
    except Exception:
        reserved = False
    ok = False
    try:
        ok = await send()
        return ok
    finally:
        if not ok and reserved:
            try:
                await redis.delete(key)
            except Exception:
                pass


async def redis_state(redis):
    try:
        async with asyncio.timeout(3):
            await redis.ping()
            api, bot = await redis.mget("aigopushtg:ops:api", "aigopushtg:ops:bot")
            workers = sum(
                [1 async for _ in redis.scan_iter(match="aigopushtg:worker:last_seen:*", count=200)]
            )
        return {
            "redis": True,
            "worker": workers > 0,
            "workers": workers,
            "bot": bool(bot),
            "api": bool(api),
        }
    except Exception:
        return {"redis": False, "worker": None, "workers": None, "bot": None, "api": None}


async def snapshot(db, redis):
    now = datetime.now(timezone.utc)
    state = await redis_state(redis)
    state["postgres"] = True
    statuses = list(
        (
            await db.execute(
                select(
                    Account.enabled, Account.manual_pause, Account.connection_status, func.count()
                ).group_by(Account.enabled, Account.manual_pause, Account.connection_status)
            )
        ).all()
    )
    total, paused, online = 0, 0, 0
    for enabled, manual_pause, status, count in statuses:
        total += count
        if not enabled or manual_pause:
            paused += count
        elif status == "connected":
            online += count
    state["accounts"] = {
        "total": total,
        "paused": paused,
        "online": online,
        "problem": total - paused - online,
    }
    outbox = OutboxNotification
    count, oldest = (
        await db.execute(
            select(func.count(outbox.id), func.min(outbox.created_at)).where(
                outbox.status.in_(("pending", "sending"))
            )
        )
    ).one()
    age = (now - oldest.replace(tzinfo=timezone.utc)).total_seconds() if oldest else 0
    state["queue"] = {"count": count, "age": max(0, int(age))}
    rows = (
        await db.execute(
            select(outbox.category, outbox.status, outbox.created_at)
            .where(
                outbox.status.in_(("failed", "expired")),
                outbox.created_at >= now - timedelta(days=1),
            )
            .order_by(outbox.created_at.desc())
            .limit(10)
        )
    ).all()
    state["errors"] = [
        {"category": r.category, "status": r.status, "time": r.created_at.isoformat()} for r in rows
    ]
    backup_rows = dict(
        (
            await db.execute(
                select(AppSetting.key, AppSetting.value).where(
                    AppSetting.key.in_(["ops_backup_database", "ops_backup_sessions"])
                )
            )
        ).all()
    )
    state["backups"] = {}
    issues = []
    for field, name in {"redis": "Redis", "api": "API", "worker": "воркера", "bot": "бота"}.items():
        if state[field] is False:
            issues.append("Нет сигнала от " + name)
    for field, name in {"database": "БД", "sessions": "сессий"}.items():
        stamp = backup_rows.get("ops_backup_" + field)
        age = int(now.timestamp()) - int(stamp) if stamp and stamp.isdigit() else None
        state["backups"][field] = age
        if age is None or age > 26 * 3600:
            issues.append("Нет свежей отметки о копии " + name)
    if state["queue"]["age"] > 600:
        issues.append("Очередь старше 10 минут")
    if state["accounts"]["problem"]:
        issues.append("Есть включённые аккаунты без подключения")
    state["issues"] = issues
    return state


async def monitor(worker):
    await asyncio.sleep(180)
    while True:
        try:
            async with SessionFactory() as db:
                state = await snapshot(db, worker.redis)
            for problem in state["issues"]:
                await worker.send_log("⚠️ Состояние системы\n" + problem, category="errors")
        except Exception:
            logging.warning("Operations poll failed")
        await asyncio.sleep(300)
