"""Reply pipeline: decide whether an incoming message gets an AI answer and send it.

Trigger rules, mention/DM/proactive probabilities, cooldowns, the final automatic-send
policy and the reply notifications all live here. The session factory and the AI call
are injectable, so the pipeline runs in tests without PostgreSQL or an AI provider.
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timezone

from telethon.errors import FloodWaitError

from app.ai.provider import AIUnavailableError, NoReplyNeeded
from app.services.ai_responses import generate_response, passes_reply_probability
from app.services.drafts import chat_binding, fingerprint, new_draft, reviewed, save_draft
from app.services.schedule import schedule_open
from app.services.reply_diagnostics import DecisionTrace, record_decision
from app.services.challenge_monitor import extract_button_labels, is_challenge_prompt
from app.services.confirmation_review import review_captions
from app.storage.db import SessionFactory
from app.storage.models import Account
from app.workers import redis_keys
from app.workers.autoresponder import process_static_autoresponder
from app.workers.memory import read_conversation_context, remember_message
from app.workers.reply_rules import account_block, agent_configured, ai_access, ordinary_route, ordinary_rules
from app.workers.send_policy import automatic_send_allowed, cooldown_remaining, reply_allowed
from app.workers.trigger_replies import process_trigger_message


async def on_message(
    event,
    *,
    aid,
    labels,
    worker,
    allow_unbound: bool = False,
    channel_id: int | None = None,
    forced_label: str | None = None,
    extra_context: str = "",
    force_addressed: bool = False,
    session_factory=SessionFactory,
    generate=generate_response,
) -> None:
    label = forced_label or labels.get(event.chat_id)
    if label is None and not allow_unbound and not event.is_private:
        logging.info(
            "Ignored group message because chat is not enabled in this account's Chats list: "
            "account=%s chat=%s",
            aid, event.chat_id,
        )
        return
    if not event.message or not event.message.message:
        return
    incoming = event.message.message.strip()
    if not incoming or event.message.out:
        return
    # Do not journal unrelated groups, outgoing messages or non-text events.
    trace = DecisionTrace(route="discussion" if allow_unbound else "dm" if event.is_private else "chat")
    try:
        await _process(
            event, aid=aid, label=label, worker=worker, incoming=incoming, trace=trace,
            allow_unbound=allow_unbound, channel_id=channel_id, extra_context=extra_context,
            force_addressed=force_addressed, session_factory=session_factory, generate=generate,
        )
    except Exception:
        if not trace.reason:
            trace.set("processing_error")
        raise
    finally:
        if trace.reason:
            await record_decision(worker.redis, aid, event.chat_id, event.message.id, trace)


async def _process(
    event, *, aid, label, worker, incoming, trace, allow_unbound, channel_id,
    extra_context, force_addressed, session_factory, generate,
):
    sender_id = int(event.sender_id or 0)
    try:
        sender = await event.get_sender()
        if bool(getattr(sender, "bot", False)) and (
            is_challenge_prompt(incoming, extract_button_labels(event.message))
            or (event.is_group and review_captions(event.message))
        ):
            trace.set("verification")
            logging.info(
                "Challenge prompt excluded from AI reply pipeline: account=%s chat=%s message=%s",
                aid, event.chat_id, event.message.id,
            )
            return
    except Exception:
        logging.debug("Failed to resolve sender for account %s", aid)

    async with session_factory() as db:
        current = await db.get(Account, aid)
        if not current:
            return
        trace.agent_id = current.ai_agent_id if current.ai_enabled else None
        blocked = account_block(current)
        if blocked:
            trace.set(blocked)
            return
        if not current.ai_enabled:
            trace.set("ai_disabled")
            if not allow_unbound and event.is_private:
                await process_static_autoresponder(
                    event, db=db, account=current, incoming=incoming, sender_id=sender_id,
                    redis=worker.redis, session_factory=session_factory, trace=trace,
                )
            return
        reason, agent = await ai_access(
            db, current, int(event.chat_id), selected=label is not None,
            discussion=allow_unbound, channel_id=channel_id,
        )
        if reason:
            trace.set(reason)
            return
        mode = current.reply_mode
        account_name = current.display_name
        expected_agent_id = current.ai_agent_id
        if await reviewed(db, aid, int(event.chat_id), int(event.message.id)):
            trace.set("duplicate")
            return

        # Trigger rules take precedence over ordinary mention/DM/proactive replies.
        if not allow_unbound and await process_trigger_message(
            event,
            db=db,
            account=current,
            label=label or "чат",
            incoming=incoming,
            sender_id=sender_id,
            worker=worker,
            generate=generate,
            trace=trace,
            session_factory=session_factory,
        ):
            return

        # Never pass legacy chat history or a discussion thread to the model by default.
        memory_enabled = getattr(worker.cfg, "chat_memory_enabled", False)
        context = ""
        if memory_enabled:
            history = await read_conversation_context(worker.redis, aid, int(event.chat_id), sender_id)
            context = "\n\n".join(part for part in (extra_context.strip(), history) if part)
            item = {
                "message_id": int(event.message.id),
                "sender_id": sender_id,
                "speaker": "Участник",
                "text": incoming[:700],
                "date": event.message.date.isoformat() if event.message.date else "",
            }
            await remember_message(worker.redis, aid, int(event.chat_id), sender_id, item)

        if not (event.is_group or event.is_private):
            return
        parent = await event.get_reply_message() if event.is_group and event.message.reply_to else None
        route = ordinary_route(
            private=not event.is_group, username=current.username, incoming=incoming,
            addressed=force_addressed or bool(parent and parent.sender_id == current.telegram_user_id),
        )
        proactive = route == "proactive"
        trace.route = "discussion" if allow_unbound else route
        rules = await ordinary_rules(db, current, agent, route)
        roll = random.randint(1, 100)
        if not passes_reply_probability(rules.probability, roll):
            trace.set("probability", probability=rules.probability, roll=roll)
            return

        cooldown_seconds = rules.cooldown
        if cooldown_seconds > 0:
            allowed = await worker.redis.set(
                redis_keys.reply_cooldown(aid, int(event.chat_id)), "1",
                ex=cooldown_seconds, nx=True,
            )
            if not allowed:
                trace.set("cooldown", wait=await cooldown_remaining(
                    worker.redis, redis_keys.reply_cooldown(aid, int(event.chat_id))
                ))
                logging.info("Reply skipped by cooldown for account %s in chat %s", aid, event.chat_id)
                return
        if mode == "manual":
            binding = await chat_binding(db, aid, int(event.chat_id), channel_id)
            review_context = fingerprint(current, agent, binding)
        # History, trigger matching and cooldown checks can cross a shift boundary.
        check = await db.get(Account, aid, populate_existing=True)
        if not check or not schedule_open(check):
            trace.set("outside_schedule")
            return
        try:
            draft = await generate(
                db, incoming_text=incoming, account_id=aid, agent_id=expected_agent_id,
                chat_label=f"{current.display_name} · {label}",
                conversation_context=context, proactive=proactive,
            )
        except NoReplyNeeded:
            trace.set("declined")
            logging.info("AI judged proactive message unnecessary for account %s in chat %s", aid, event.chat_id)
            return
        except AIUnavailableError as exc:
            trace.set("generation_error" if agent_configured(agent) else "agent_setup")
            logging.warning("AI generation failed for account %s: %s", aid, exc)
            await worker.send_log(f"⚠️ Ошибка генерации ИИ\nАккаунт: {current.display_name} (#{aid})\nЧат: {label}\nОшибка: {str(exc)[:900]}", category="errors")
            return
        except Exception as exc:
            trace.set("generation_error")
            logging.exception("Could not generate response for account %s", aid)
            await worker.send_log(f"⚠️ Не удалось создать ответ\nАккаунт: {current.display_name} (#{aid})\nЧат: {label}\nОшибка: {type(exc).__name__}: {str(exc)[:700]}", category="errors")
            return

    async def still_allowed():
        options = dict(allow_unbound=allow_unbound, channel_id=channel_id, session_factory=session_factory)
        if mode == "automatic":
            return await automatic_send_allowed(aid, int(event.chat_id), expected_agent_id, **options)
        return await reply_allowed(aid, int(event.chat_id), expected_agent_id, expected_mode=mode, **options)

    if not await still_allowed():
        trace.set("changed")
        logging.info("Reply cancelled after settings changed, account=%s chat=%s", aid, event.chat_id)
        return
    sent = False
    if mode == "automatic":
        try:
            sent_message = await (event.client.send_message(event.chat_id, draft.proposed_text) if proactive else event.reply(draft.proposed_text))
            sent = True
        except FloodWaitError as exc:
            wait_seconds = max(1, int(getattr(exc, "seconds", 1))) + 1
            logging.warning("Telegram FloodWait for account %s: retry in %ss", aid, wait_seconds)
            await asyncio.sleep(wait_seconds)
            if not await still_allowed():
                trace.set("changed")
                return
            try:
                sent_message = await (event.client.send_message(event.chat_id, draft.proposed_text) if proactive else event.reply(draft.proposed_text))
                sent = True
            except Exception as retry_exc:
                logging.exception("Automatic reply retry failed for account %s in chat %s", aid, event.chat_id)
                await worker.send_log(f"⚠️ Повторная отправка ответа не удалась\\nАккаунт: {account_name} (#{aid})\\nЧат: {label}\\nОшибка: {type(retry_exc).__name__}: {str(retry_exc)[:700]}", category="errors")
        except Exception as exc:
            logging.exception("Automatic reply failed for account %s in chat %s", aid, event.chat_id)
            await worker.send_log(f"⚠️ Не удалось отправить ответ\nАккаунт: {account_name} (#{aid})\nЧат: {label}\nОшибка: {type(exc).__name__}: {str(exc)[:700]}", category="errors")
        trace.set("sent" if sent else "send_error")
        if sent and memory_enabled:
            sent_item = {
                "message_id": int(getattr(sent_message, "id", 0)),
                "sender_id": int(current.telegram_user_id or 0),
                "speaker": "Мой ответ",
                "text": draft.proposed_text[:700],
                "date": datetime.now(timezone.utc).isoformat(),
            }
            await remember_message(
                worker.redis, aid, int(event.chat_id), int(current.telegram_user_id or 0), sent_item
            )

    if sent:
        text = f"✅ Ответ отправлен\nАккаунт: {account_name} (#{aid})\nЧат: {label}\nОтвет: {draft.proposed_text[:1800]}"
    elif mode == "automatic":
        text = f"⚠️ Ответ не отправлен\nАккаунт: {account_name} (#{aid})\nЧат: {label}\nТекст не сохранён; повторите обработку после проверки настроек."
    else:
        trace.set("queue_error")
        async with session_factory() as db:
            stored = await save_draft(db, new_draft(
                aid=aid, kind="chat", chat_id=int(event.chat_id), message_id=int(event.message.id),
                source=incoming, text=draft.proposed_text, context=review_context, channel_id=channel_id,
                reply_to=None if proactive else int(event.message.id),
                photo_id=getattr(getattr(event.message, "photo", None), "id", None),
            ))
        trace.set("prepared" if stored else "duplicate")
        if not stored:
            return
        text = f"💬 Ответ подготовлен · аккаунт #{aid}\nГлавное меню → 📥 Черновики."
    await worker.send_log(text, category="replies")
