"""Account context learning: collect a buffer, then summarise it with the AI agent."""
from __future__ import annotations

import asyncio
import heapq
import json
import logging
from datetime import datetime, timezone

from telethon import events

from app.ai.provider import summarize_chat_context
from app.services.learning_access import LearningRevoked, authorized_agent, reset_learning
from app.storage.db import SessionFactory
from app.storage.models import Account
from app.workers import redis_keys


def _key(account):
    if account and account.learning_started_at:
        return redis_keys.learning_buffer(account.id, int(account.learning_started_at.timestamp() * 1_000_000))
    return None


async def _check_job(aid, key):
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        if _key(account) != key:
            raise LearningRevoked("Задание отменено.")
        agent = await authorized_agent(db, account, account, account.learning_started_at)
        return account, agent


async def _finish(aid, key, summary=None):
    async with SessionFactory() as db:
        account = await db.get(Account, aid, with_for_update=True)
        if not account or _key(account) != key:
            return False
        if summary:
            await authorized_agent(db, account, account, account.learning_started_at)
            account.learning_prompt = summary
            account.learning_completed_at = datetime.now(timezone.utc)
        reset_learning(account)
        await db.commit()
        return True


async def finalize_learning_buffer(*, redis, send_log, aid: int, key: str, sample_limit: int) -> None:
    async def verify():
        await _check_job(aid, key)

    try:
        account, agent = await _check_job(aid, key)
        permitted = set(json.loads(account.learning_chat_ids))
        unique = {}
        for raw in await redis.lrange(key, 0, sample_limit - 1):
            try:
                item = json.loads(raw)
                if item["chat_id"] in permitted:
                    unique[(item["chat_id"], item["message_id"])] = item
            except (TypeError, KeyError, ValueError):
                continue
        samples = sorted(unique.values(), key=lambda item: item.get("date", ""))
        summary = await summarize_chat_context(
            agent=agent, account_id=aid, messages=samples, before_request=verify
        ) if samples else None
        applied = await _finish(aid, key, summary)
        status = "Сводка сохранена." if summary else "Нет подходящих сообщений."
    except LearningRevoked:
        applied = await _finish(aid, key)
        status = "Разрешение изменилось, буфер удалён."
    except Exception:
        logging.exception("Could not finalize learning for account %s", aid)
        applied = await _finish(aid, key)
        status = "Не удалось создать сводку."
    await redis.delete(key)
    if applied:
        await send_log(f"🧠 Обучение аккаунта #{aid}. {status}", category="learning")


async def run_learning(*, redis, send_log, aid: int, client) -> None:
    async with SessionFactory() as db:
        account = await db.get(Account, aid)
        key = _key(account)
        if not key or account.learning_status not in {"training", "stopping"}:
            return
        sample_limit = min(1000, max(500, account.learning_limit))
    try:
        current, _ = await _check_job(aid, key)
        if current.learning_status == "training":
            chat_ids = json.loads(current.learning_chat_ids)
            await _collect(redis, client, aid, key, chat_ids, sample_limit)
    except LearningRevoked:
        await _finish(aid, key)
        await redis.delete(key)
        return
    except Exception:
        logging.exception("Learning failed for account %s", aid)
        await _finish(aid, key)
        await redis.delete(key)
        return
    await finalize_learning_buffer(
        redis=redis, send_log=send_log, aid=aid, key=key, sample_limit=sample_limit
    )


async def _collect(redis, client, aid, key, chat_ids, sample_limit):
    async def active():
        account, _ = await _check_job(aid, key)
        expires = account.learning_ends_at
        if expires and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return account.learning_status == "training" and expires and datetime.now(timezone.utc) < expires

    if not await active():
        return
    labels = {chat_id: f"Чат {i}" for i, chat_id in enumerate(chat_ids, 1)}
    had_buffer = bool(await redis.exists(key))
    accepting = True
    write_lock = asyncio.Lock()

    async def capture_training_message(event):
        message = event.message
        body = (message.message or "").strip()
        if not body or not accepting or event.chat_id not in labels:
            return
        try:
            if not await active() or not accepting:
                return
        except LearningRevoked:
            return
        item = {
            "chat_id": int(event.chat_id), "message_id": int(message.id),
            "chat": labels[event.chat_id], "text": body[:450],
            "outgoing": bool(message.out), "date": message.date.isoformat() if message.date else "",
        }
        async with write_lock:
            if not accepting:
                return
            async with redis.pipeline() as pipe:
                pipe.lpush(key, json.dumps(item, ensure_ascii=False))
                pipe.ltrim(key, 0, sample_limit - 1)
                pipe.expire(key, 7 * 24 * 3600)
                await pipe.execute()

    client.add_event_handler(capture_training_message, events.NewMessage(chats=chat_ids))
    try:
        if not had_buffer:
            history_heap = []
            for chat_id in chat_ids:
                if not await active():
                    return
                scanned = 0
                async for message in client.iter_messages(chat_id, limit=sample_limit):
                    scanned += 1
                    if scanned % 100 == 0 and not await active():
                        return
                    body = (message.message or "").strip()
                    if not body:
                        continue
                    item = {
                        "chat_id": chat_id, "message_id": int(message.id), "chat": labels[chat_id],
                        "text": body[:450], "outgoing": bool(message.out),
                        "date": message.date.isoformat() if message.date else "",
                    }
                    entry = (message.date.timestamp() if message.date else 0, chat_id, int(message.id), item)
                    if len(history_heap) < sample_limit:
                        heapq.heappush(history_heap, entry)
                    elif entry[:3] > history_heap[0][:3]:
                        heapq.heapreplace(history_heap, entry)
            if history_heap and await active():
                history = [json.dumps(entry[3], ensure_ascii=False) for entry in sorted(history_heap, reverse=True)]
                async with redis.pipeline() as pipe:
                    pipe.rpush(key, *history)
                    pipe.ltrim(key, 0, sample_limit - 1)
                    pipe.expire(key, 7 * 24 * 3600)
                    await pipe.execute()
        while await active():
            await asyncio.sleep(10)
    finally:
        accepting = False
        client.remove_event_handler(capture_training_message)
        # Drain any callback already writing before the caller deletes the buffer.
        async with write_lock:
            pass
