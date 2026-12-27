"""Durable Telegram notification outbox with bounded exponential retries."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, or_, select, update
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

from app.settings import get_settings
from aiogram import Bot

from app.storage.db import SessionFactory
from app.storage.models import AppSetting, OutboxNotification


def _destinations(value: str) -> list[tuple[int, int | None]]:
    result: list[tuple[int, int | None]] = []
    for raw in value.replace(";", ",").split(","):
        parts = raw.strip().split(":")
        try:
            chat_id = int(parts[0])
            thread_id = int(parts[1]) if len(parts) == 2 else None
        except (ValueError, IndexError):
            continue
        if len(parts) > 2 or chat_id == 0 or (thread_id is not None and thread_id <= 0):
            continue
        item = (chat_id, thread_id)
        if item not in result:
            result.append(item)
    return result


async def replies_configured(db) -> bool:
    """Manual drafts are private. Never route them to the general log."""
    row = await db.get(AppSetting, "log_chat_ids_replies")
    return bool(row and _destinations(row.value or ""))


async def enqueue_notification(bot: Bot | None, text: str, category: str = "main", fallback_chat_id: int = 0) -> bool:
    """Persist notification before attempting delivery. True means durably queued."""
    if bot is None:
        return False
    async with SessionFactory() as db:
        setting = await db.get(AppSetting, f"log_chat_ids_{category}")
        destinations = _destinations(setting.value) if setting and setting.value else []
        if setting is None and category == "main" and fallback_chat_id:
            destinations = [(fallback_chat_id, None)]
        if not destinations:
            return False
        for chat_id, thread_id in destinations:
            db.add(OutboxNotification(
                category=category,
                chat_id=chat_id,
                thread_id=thread_id,
                text=text[:3900],
                status="pending",
                attempts=0,
            ))
        await db.commit()
    return True


MAX_ATTEMPTS = 8
MESSAGE_TTL = timedelta(hours=24)
LEASE = timedelta(minutes=2)


async def cancel_destination(db, category: str, chat_id: int, thread_id: int | None):
    """Cancel queued deliveries in the same transaction that removes a destination."""
    await db.execute(
        update(OutboxNotification)
        .where(
            OutboxNotification.category == category,
            OutboxNotification.chat_id == chat_id,
            OutboxNotification.thread_id == thread_id,
            OutboxNotification.status.in_(("pending", "sending")),
        )
        .values(status="cancelled", text="", last_error="", next_retry_at=None)
    )


async def _claim(db, now: datetime):
    # Reserve one message at a time so the last message never waits behind a slow batch.
    row = await db.scalar(
        select(OutboxNotification)
        .where(
            OutboxNotification.status.in_(("pending", "sending")),
            or_(OutboxNotification.next_retry_at.is_(None), OutboxNotification.next_retry_at <= now),
        )
        .order_by(OutboxNotification.created_at, OutboxNotification.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if row is None:
        return None
    setting = await db.get(AppSetting, f"log_chat_ids_{row.category}")
    allowed = _destinations(setting.value) if setting else []
    if not setting and row.category == "main" and get_settings().log_chat_id:
        allowed = [(get_settings().log_chat_id, None)]
    if (row.chat_id, row.thread_id) not in allowed or row.attempts >= MAX_ATTEMPTS:
        row.status = "failed" if row.attempts >= MAX_ATTEMPTS else "cancelled"
        row.text, row.last_error, row.next_retry_at = "", "", None
        await db.commit()
        return False
    row.status = "sending"
    row.attempts += 1
    row.next_retry_at = now + LEASE
    payload = (row.id, row.chat_id, row.thread_id, row.text, row.attempts)
    await db.commit()
    return payload


async def dispatch_pending_notifications(bot: Bot | None, limit: int = 50) -> int:
    if bot is None:
        return 0
    now = datetime.now(timezone.utc)
    async with SessionFactory() as db:
        await db.execute(
            update(OutboxNotification)
            .where(
                OutboxNotification.status.in_(("pending", "sending")),
                OutboxNotification.created_at < now - MESSAGE_TTL,
            )
            .values(status="expired", text="", last_error="", next_retry_at=None)
        )
        await db.execute(delete(OutboxNotification).where(
            OutboxNotification.created_at < now - timedelta(days=30)
        ))
        await db.commit()

    delivered = 0
    for _ in range(limit):
        async with SessionFactory() as db:
            payload = await _claim(db, datetime.now(timezone.utc))
        if payload is None:
            break
        if not payload:
            continue
        row_id, chat_id, thread_id, message_text, attempts = payload
        try:
            kwargs = {"message_thread_id": thread_id} if thread_id is not None else {}
            async with asyncio.timeout(45):
                await bot.send_message(chat_id, message_text, **kwargs)
        except Exception as exc:
            permanent = isinstance(exc, (TelegramBadRequest, TelegramForbiddenError))
            failed = permanent or attempts >= MAX_ATTEMPTS
            delay = int(getattr(exc, "retry_after", 0) or 0) + 1
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=max(delay, 5 * 2 ** (attempts - 1)))
            values = dict(
                status="failed" if failed else "pending",
                next_retry_at=None if failed else retry_at,
                last_error=type(exc).__name__,
                text="" if failed else message_text,
            )
            logging.warning("Notification %s: %s (%s)", row_id, values["status"], type(exc).__name__)
        else:
            delivered += 1
            values = dict(status="sent", text="", sent_at=datetime.now(timezone.utc),
                          next_retry_at=None, last_error="")
        async with SessionFactory() as db:
            # A late acknowledgment must not revive a cancelled or re-claimed delivery.
            await db.execute(
                update(OutboxNotification)
                .where(
                    OutboxNotification.id == row_id,
                    OutboxNotification.status == "sending",
                    OutboxNotification.attempts == attempts,
                )
                .values(**values)
            )
            await db.commit()
    return delivered
