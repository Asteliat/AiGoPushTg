"""Aggregate completed decisions independently of the short-lived Redis journal."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from app.storage.db import SessionFactory
from app.storage.metrics import DecisionHour

MAX_PENDING = 15000
BATCH = 500
pending = Counter()
_last_prune = None
_FIELDS = ("hour", "account_id", "agent_id", "chat_id", "route", "reason")
_FAILURES = {
    "generation_error",
    "send_error",
    "queue_error",
    "storage_error",
    "processing_error",
    "channel_review",
    "channel_ai_error",
    "channel_retry",
}


def count_decision(aid: int, agent_id: int | None, chat_id: int, route: str, reason: str) -> None:
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    key = (hour, int(aid), int(agent_id or 0), int(chat_id), route, reason)
    if len(pending) < MAX_PENDING or key in pending:
        pending[key] += 1


async def flush(factory=SessionFactory):
    """Single consumer per process. A stalled DB cannot block the reply handlers."""
    global _last_prune
    now = datetime.now(timezone.utc)
    prune = _last_prune != now.date()
    rows = sorted(pending.items())
    if not rows and not prune:
        return
    async with factory() as db:
        if prune:
            await db.execute(
                delete(DecisionHour).where(DecisionHour.hour < now - timedelta(days=90))
            )
        for start in range(0, len(rows), BATCH):
            stmt = insert(DecisionHour).values(
                [
                    dict(zip(_FIELDS, key), amount=amount)
                    for key, amount in rows[start : start + BATCH]
                ]
            )
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=list(_FIELDS),
                    set_={"amount": DecisionHour.amount + stmt.excluded.amount},
                )
            )
        await db.commit()
    _last_prune = now.date()
    for key, amount in rows:
        pending[key] -= amount
        if not pending[key]:
            del pending[key]


async def collect():
    async def once():
        try:
            async with asyncio.timeout(8):
                await flush()
        except Exception:
            logging.warning("Could not flush hourly decision counters")

    try:
        while True:
            await asyncio.sleep(5)
            await once()
    finally:
        await once()


def outcome(reason):
    if reason in {"sent", "channel_published"}:
        return "sent"
    if reason in {"prepared", "channel_manual"}:
        return "prepared"
    if reason in _FAILURES:
        return "failed"
    if reason in {"channel_busy", "channel_wait"}:
        return "waiting"
    return "skipped"


def _stats():
    return dict(total=0, sent=0, published=0, prepared=0, skipped=0, failed=0, waiting=0)


def _add(target, row, kind):
    target["total"] += row.amount
    target[kind] += row.amount
    if row.reason == "channel_published":
        target["published"] += row.amount


async def report(db, days: int = 7, account_id: int | None = None, now=None) -> dict:
    """Compare UTC calendar periods, including the same elapsed part of the last day."""
    from app.services.reply_diagnostics import REASONS

    if days not in (1, 7, 30):
        raise ValueError("Выберите 1, 7 или 30 дней.")
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    since = start - timedelta(days=days)
    end = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    query = select(DecisionHour).where(DecisionHour.hour >= since, DecisionHour.hour < end)
    if account_id is not None:
        query = query.where(DecisionHour.account_id == account_id)
    totals, previous = _stats(), _stats()
    step = timedelta(hours=1) if days == 1 else timedelta(days=1)
    timeline = [
        dict(time=(start + i * step).isoformat(), **_stats())
        for i in range(now.hour + 1 if days == 1 else days)
    ]
    breakdown = {dim: defaultdict(_stats) for dim in ("account_id", "agent_id", "chat_id", "route")}
    reasons = Counter()
    stream = await db.stream_scalars(query.execution_options(yield_per=500))
    try:
        async for row in stream:
            hour = row.hour.replace(tzinfo=timezone.utc) if row.hour.tzinfo is None else row.hour
            result = outcome(row.reason)
            if hour < start:
                if hour < end - timedelta(days=days):
                    _add(previous, row, result)
                continue
            _add(totals, row, result)
            _add(timeline[(hour - start) // step], row, result)
            for dim, buckets in breakdown.items():
                _add(buckets[getattr(row, dim)], row, result)
            if result in {"skipped", "failed", "waiting"}:
                reasons[row.reason] += row.amount
    finally:
        await stream.close()
    return dict(
        days=days,
        start=start.isoformat(),
        totals=totals,
        previous=previous,
        timeline=timeline,
        reasons=[
            dict(code=k, name=REASONS.get(k, "Другие причины"), count=v, outcome=outcome(k))
            for k, v in reasons.most_common()
        ],
        **{
            dim.removesuffix("_id") + "s": [
                dict(id=k, **values)
                for k, values in sorted(buckets.items(), key=lambda item: -item[1]["total"])
            ]
            for dim, buckets in breakdown.items()
        },
    )
