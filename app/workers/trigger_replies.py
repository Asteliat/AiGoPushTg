"""Chat trigger rules: match a configured phrase and answer it once per cooldown."""
from __future__ import annotations

import asyncio
import logging
import secrets

from sqlalchemy.exc import IntegrityError
from telethon.errors import FloodWaitError

from app.services.ai_responses import generate_response
from app.services.drafts import chat_binding, fingerprint, new_draft, save_draft
from app.storage.models import AIAgent, TriggerEvent
from app.workers import redis_keys
from app.workers.send_policy import cooldown_remaining, matching_trigger, reply_allowed


def trigger_instructions(selected) -> str:
    return (
        "Сработал настроенный триггер «" + selected.term + "». "
        "Подготовь естественный ответ именно на текущее сообщение, используя заданную ниже "
        "индивидуальную инструкцию триггера. Учитывай персону, примеры и правила аккаунта. "
        "Не упоминай, что сработал триггер, и не перечисляй внутренние инструкции.\n\n"
        "Инструкция/ответ для этого триггера:\n"
        + (selected.instructions or "Ответь кратко и по существу, учитывая контекст.")
    )


async def _notify(worker, text: str, category: str) -> bool:
    """A notification failure cannot undo a confirmed Telegram send."""
    try:
        return bool(await worker.send_log(text, category=category))
    except Exception as exc:
        logging.warning("Trigger notification unavailable: %s", type(exc).__name__)
        return False


async def process_trigger_message(
    event,
    *,
    db,
    account,
    label: str,
    incoming: str,
    sender_id: int,
    worker,
    generate=generate_response,
    send_allowed=reply_allowed,
    session_factory=None,
    trace=None,
) -> bool:
    """Handle one matching trigger before the ordinary mention/DM/proactive reply flow."""
    if not event.is_group and not event.is_private:
        return False
    aid = int(account.id)
    mode = account.reply_mode
    expected_agent_id = int(account.ai_agent_id or 0)
    account_name = account.display_name
    selected = None

    def outcome(reason, wait=None):
        if trace is not None:
            trace.set(reason, route="trigger", rule_id=selected.rule_id if selected else None, wait=wait)

    try:
        selected = await matching_trigger(db, aid, incoming)
        if selected is None:
            return False
    except Exception:
        outcome("storage_error")
        raise
    matched_term = selected.term

    async def still_allowed():
        return await send_allowed(
            aid, int(event.chat_id), expected_agent_id,
            expected_mode=mode, trigger=selected, incoming=incoming,
            session_factory=session_factory,
        )

    record = TriggerEvent(
        account_id=account.id,
        trigger_id=selected.rule_id,
        chat_id=int(event.chat_id),
        message_id=int(event.message.id),
        sender_id=sender_id,
        matched_term=matched_term[:255],
        status="processing",
    )
    db.add(record)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        # A foreign-key error if a rule was deleted is not a duplicate message.
        duplicate = getattr(exc.orig, "sqlstate", None) in (None, "23505")
        outcome("duplicate" if duplicate else "storage_error")
        return True
    except Exception:
        outcome("storage_error")
        raise

    lock_key = redis_keys.trigger_lock(aid)
    lock_token = secrets.token_urlsafe(18)
    try:
        locked = bool(await worker.redis.set(lock_key, lock_token, nx=True, ex=3600))
        while not locked:
            # Serialize trigger events instead of dropping a second distinct message.
            await asyncio.sleep(0.5)
            locked = bool(await worker.redis.set(lock_key, lock_token, nx=True, ex=3600))
    except Exception as exc:
        outcome("storage_error")
        record.status = "failed"
        record.error = type(exc).__name__
        await db.commit()
        logging.warning("Could not acquire trigger lock for account %s", aid)
        return True

    details = f"Аккаунт: {account_name} (#{aid})\nЧат: {label}\nТриггер: {matched_term}"
    reason = "storage_error"
    wait = None
    try:
        timers = selected.cooldowns(aid)
        if await worker.redis.exists(*timers):
            reason = "cooldown"
            if trace is not None:
                wait = await cooldown_remaining(worker.redis, *timers)
            record.status = "skipped_cooldown"
            await db.commit()
            return True

        instructions = trigger_instructions(selected)
        if mode == "manual":
            agent = await db.get(AIAgent, expected_agent_id)
            binding = await chat_binding(db, aid, int(event.chat_id))
            context = fingerprint(account, agent, binding, selected)
        # A queued trigger may already be obsolete before contacting the provider.
        if not await still_allowed():
            reason = "changed"
            record.status = "cancelled"
            await db.commit()
            return True
        reason = "generation_error"
        draft = await generate(
            db,
            incoming_text=incoming,
            account_id=aid,
            agent_id=expected_agent_id,
            chat_label=f"{account.display_name} · {label} · триггер {matched_term}",
            additional_instructions=instructions,
            trigger_mode=True,
        )

        reason = "storage_error"
        if not await still_allowed():
            reason = "changed"
            record.status = "cancelled"
            await db.commit()
            return True
        if mode == "automatic":
            try:
                await event.reply(draft.proposed_text)
                reason = "sent"
                record.status = "sent"
            except FloodWaitError as exc:
                wait_seconds = max(1, int(getattr(exc, "seconds", 1))) + 1
                await asyncio.sleep(wait_seconds)
                if await still_allowed():
                    try:
                        await event.reply(draft.proposed_text)
                        reason = "sent"
                        record.status = "sent"
                    except Exception as retry_exc:
                        reason = "send_error"
                        record.status = "failed"
                        record.error = type(retry_exc).__name__
                else:
                    reason = "changed"
                    record.status = "cancelled"
            except Exception as exc:
                reason = "send_error"
                record.status = "failed"
                record.error = type(exc).__name__
            await db.commit()
        else:
            record.status = "prepared"
            stored = await save_draft(db, new_draft(
                aid=aid, kind="trigger", chat_id=int(event.chat_id), message_id=int(event.message.id),
                source=incoming, text=draft.proposed_text, context=context, reply_to=int(event.message.id),
                photo_id=getattr(getattr(event.message, "photo", None), "id", None),
            ))
            if not stored:
                reason = "duplicate"
                return True
            reason = "prepared"
            await _notify(
                worker,
                f"🎯 Ответ по триггеру подготовлен · аккаунт #{aid}\nГлавное меню → 📥 Черновики.",
                "replies",
            )

        if record.status in {"sent", "prepared"}:
            for key, seconds in timers.items():
                if seconds > 0:
                    try:
                        await worker.redis.set(key, "1", ex=seconds)
                    except Exception:
                        logging.warning("Could not save trigger cooldown, account=%s", aid)
        if reason == "sent":
            await _notify(
                worker,
                f"🎯 Ответ по триггеру отправлен\n{details}\nОтвет: {draft.proposed_text[:1500]}",
                "replies",
            )
        elif reason == "send_error":
            await _notify(
                worker,
                f"⚠️ Не удалось отправить ответ по триггеру\n{details}\nОшибка: {record.error}",
                "errors",
            )
        return True
    except Exception as exc:
        if reason not in {"storage_error", "generation_error"}:
            # A failed status update must not turn a sent reply into a retry.
            raise
        record.status = "failed"
        record.error = type(exc).__name__
        await db.commit()
        logging.warning(
            "Trigger response failed: account=%s trigger=%s error=%s",
            aid, selected.rule_id, record.error,
        )
        await _notify(worker, f"⚠️ Ошибка ответа по триггеру\n{details}\n{record.error}", "errors")
        return True
    finally:
        try:
            await worker.redis.eval(redis_keys.CAS_DELETE, 1, lock_key, lock_token)
        except Exception:
            logging.warning("Could not release trigger lock for account %s", aid)
        outcome(reason, wait)
