"""Drain operator decisions using the client that already owns the account lease."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from sqlalchemy import and_, or_, select
from telethon import utils
from telethon.tl.functions.messages import GetDiscussionMessageRequest

from app.services.ai_responses import generate_response, global_ai_enabled
from app.services.channels import effective_channel_reply_mode, generate_channel_decision, publication_context
from app.services.drafts import (
    VISIBLE, analysis_for, as_utc, chat_binding, fingerprint, finish, transition, valid_text,
)
from app.services.reply_diagnostics import DecisionTrace, record_decision
from app.services.schedule import schedule_open
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent, ReplyDraft, utcnow
from app.workers import redis_keys
from app.workers.channel_filters import fetch_discussion_comments
from app.workers.channel_publication import channel_cooldown
from app.workers.channel_recovery import post_is_current
from app.workers.send_policy import chat_reply_allowed, matching_trigger
from app.workers.trigger_replies import trigger_instructions

UNKNOWN = "Telegram не подтвердил отправку. Проверьте чат вручную. Повтора не будет."
CLAIM_TIMEOUT = timedelta(minutes=5)


class Changed(Exception):
    """The original incoming update or its permissions no longer match."""


class OutsideSchedule(Exception):
    """A closed shift requires a new operator action, never a delayed send."""


async def _policy(db, row):
    account = await db.get(Account, row.account_id)
    if (
        not account or not account.enabled or account.manual_pause or not account.ai_enabled
        or account.learning_status in {"training", "stopping"} or not account.ai_agent_id
        or as_utc(row.expires_at) <= utcnow() or not await global_ai_enabled(db)
    ):
        raise Changed
    if not schedule_open(account):
        raise OutsideSchedule
    agent = await db.get(AIAgent, account.ai_agent_id)
    if not agent or not agent.enabled:
        raise Changed
    trigger = None
    if row.kind == "channel":
        binding = await chat_binding(db, row.account_id, row.chat_id, row.chat_id)
        analysis = await analysis_for(db, row)
        if (
            not binding or not binding.enabled or not binding.reply_enabled
            or binding.learning_status in {"training", "stopping"}
            or binding.discussion_group_id != row.peer_id
            or effective_channel_reply_mode(account, binding) != "manual"
            or not analysis or analysis.publication_status != "manual"
            or analysis.published_comment_id or analysis.discussion_group_id != row.peer_id
            or analysis.post_text != row.source
            or analysis.publication_context != publication_context(account, binding, agent)
        ):
            raise Changed
    else:
        if (
            row.kind not in {"chat", "trigger"} or account.reply_mode != "manual"
            or row.peer_id != row.chat_id or row.reply_to not in (None, row.message_id)
            or not await chat_reply_allowed(
                db, account, row.chat_id, allow_unbound=row.channel_id is not None, channel_id=row.channel_id,
            )
        ):
            raise Changed
        binding = await chat_binding(db, row.account_id, row.chat_id, row.channel_id)
        if row.channel_id is None:
            trigger = await matching_trigger(db, row.account_id, row.source)
            if bool(trigger) != (row.kind == "trigger"):
                raise Changed
        elif not binding or binding.discussion_group_id != row.peer_id:
            raise Changed
    if not binding or fingerprint(account, agent, binding, trigger) != row.context:
        raise Changed
    return account, agent, binding, trigger


async def _owns_session(worker, client, account):
    aid = account.id
    snapshot = worker.account_snapshot.get(aid)
    token = worker.session_lease_tokens.get(aid)
    if (
        not token or not snapshot or snapshot.session_path != account.session_path
        or snapshot.telegram_user_id != account.telegram_user_id
        or worker.clients.get(aid) is not client or not client.is_connected()
        or await worker.redis.get(redis_keys.session_lease(aid)) != token
    ):
        raise Changed


async def _peer(client, signed_id):
    # Never resolve a username, alias or a bare positive ID of ambiguous peer type.
    entity_id, peer_type = utils.resolve_id(signed_id)
    peer = await client.get_input_entity(peer_type(entity_id))
    if utils.get_peer_id(peer) != signed_id:
        raise Changed
    return peer


async def _original(client, row, binding):
    peer = await _peer(client, row.chat_id)
    message = await client.get_messages(peer, ids=row.message_id)
    if (
        not message or message.id != row.message_id or message.chat_id != row.chat_id
        or getattr(getattr(message, "photo", None), "id", None) != row.photo_id
    ):
        raise Changed
    text = (message.message or "").strip()
    if row.kind == "channel":
        if not post_is_current(message.date, binding.activated_at, utcnow(), recovering=True):
            raise Changed
        if not text and row.photo_id:
            text = "[Фотография без текстового описания]"
        discussion = await client(GetDiscussionMessageRequest(peer=peer, msg_id=row.message_id))
        if not any(
            item.id == row.reply_to and utils.get_peer_id(item.peer_id) == row.peer_id
            for item in discussion.messages
        ):
            raise Changed
    elif message.out:
        raise Changed
    if text != row.source:
        raise Changed
    target = peer if row.kind != "channel" else await _peer(client, row.peer_id)
    return message, peer, target


async def _regenerate(worker, client, factory, row, message, peer, target):
    comments, image = [], None
    if row.kind == "channel":
        comments, _ = await fetch_discussion_comments(
            client, channel_entity=peer, channel_post_id=row.message_id,
            discussion_group=target, discussion_root_id=row.reply_to,
        )
        if row.photo_id:
            image = await worker.monitors[row.account_id].download_post_image_data_uri(message)
    async with factory() as db:
        account, agent, binding, trigger = await _policy(db, row)
        await _owns_session(worker, client, account)
        if row.kind == "channel":
            decision = await generate_channel_decision(
                db, account=account, agent=agent, channel=binding, post_text=row.source,
                comments=comments[:10], image_data_uri=image,
            )
            return decision.response if decision.should_reply else None
        result = await generate_response(
            db, account_id=account.id, agent_id=agent.id, incoming_text=row.source,
            trigger_mode=bool(trigger), proactive=row.reply_to is None,
            additional_instructions=trigger_instructions(trigger) if trigger else "",
        )
        return result.proposed_text


async def _owned(db, job):
    row = await db.get(ReplyDraft, job.id, with_for_update=True, populate_existing=True)
    if row and row.version == job.version and row.status == job.status and row.claimed_at:
        return row
    return None


async def _record(factory, job, status, *, error="", sent_id=None):
    async with factory() as db:
        row = await _owned(db, job)
        if not row:
            return
        if status == "pending" and as_utc(row.expires_at) > utcnow():
            transition(row, status, error=error)
        else:
            await finish(db, row, "expired" if status == "pending" else status, error=error, sent_id=sent_id)
        await db.commit()


async def _perform(worker, factory, job):
    client = worker.clients.get(job.account_id)
    async with factory() as db:
        account, _, binding, _ = await _policy(db, job)
    await _owns_session(worker, client, account)
    message, peer, target = await _original(client, job, binding)
    if job.status == "regenerating":
        updated = await _regenerate(worker, client, factory, job, message, peer, target)
        async with factory() as db:
            row = await _owned(db, job)
            if row:
                await _policy(db, row)
                if valid_text(updated):
                    row.text = updated
                    transition(row, "pending")
                else:
                    transition(row, "pending", error="ИИ не предложил новый ответ. Оставлен предыдущий текст.")
                await db.commit()
        return

    # A shift boundary or a binding change can occur during Telegram and lease checks.
    await _owns_session(worker, client, account)
    async with factory() as db:
        row = await _owned(db, job)
        if not row:
            return
        account, agent, binding, _ = await _policy(db, row)
        if not valid_text(row.text) or row.text != job.text:
            raise Changed
        if row.kind == "channel":
            seconds = channel_cooldown(account, agent, binding).value
            if seconds and not await worker.redis.set(
                redis_keys.channel_reply_cooldown(row.account_id, row.chat_id), "1", nx=True, ex=seconds,
            ):
                transition(row, "pending", error="Действует пауза между комментариями. Подтвердите позже.")
                await db.commit()
                return
        if as_utc(row.expires_at) <= utcnow():
            raise Changed
        # A Redis round trip or cooldown reservation may cross a shift boundary.
        latest = await db.get(Account, row.account_id, populate_existing=True)
        if not latest or not latest.enabled or latest.manual_pause or not latest.ai_enabled:
            raise Changed
        if not schedule_open(latest):
            raise OutsideSchedule
        # A committed 'sending' is a one-way barrier. Even cancellation, worker death
        # and a lost COMMIT acknowledgement must never result in a second send.
        transition(row, "sending")
        row.claimed_at = utcnow()
        await db.commit()

    try:
        sent = await client.send_message(
            target, row.text, reply_to=row.reply_to, parse_mode=None, link_preview=False,
        )
        sent_id = int(sent.id)
    except Exception:
        await _record(factory, row, "uncertain", error=UNKNOWN)
        await record_decision(
            worker.redis, row.account_id, row.chat_id, row.message_id,
            DecisionTrace("send_error", route=row.kind, agent_id=agent.id),
        )
        return
    await _record(factory, row, "sent", sent_id=sent_id)
    trace = DecisionTrace(
        "channel_published" if row.kind == "channel" else "sent", route=row.kind, agent_id=agent.id,
    )
    await record_decision(worker.redis, row.account_id, row.chat_id, row.message_id, trace)


async def dispatch_one(worker, *, session_factory=SessionFactory):
    if not worker.clients:
        return False
    async with session_factory() as db:
        job = await db.scalar(select(ReplyDraft).where(
            ReplyDraft.status.in_(("queued", "regenerating")), ReplyDraft.claimed_at.is_(None),
            ReplyDraft.account_id.in_(list(worker.clients)), ReplyDraft.expires_at > utcnow(),
        ).order_by(ReplyDraft.updated_at, ReplyDraft.id).limit(1).with_for_update(skip_locked=True))
        if not job:
            return False
        job.claimed_at = utcnow()
        job.version += 1
        await db.commit()
    try:
        async with asyncio.timeout(240):
            await _perform(worker, session_factory, job)
    except OutsideSchedule:
        await _record(session_factory, job, "pending", error="Нерабочее время. Подтвердите заново в рабочие часы.")
        await record_decision(
            worker.redis, job.account_id, job.chat_id, job.message_id,
            DecisionTrace("outside_schedule", route=job.kind),
        )
    except Changed:
        await _record(session_factory, job, "cancelled", error="Настройки, привязка или исходное сообщение изменились.")
        await record_decision(worker.redis, job.account_id, job.chat_id, job.message_id,
                              DecisionTrace("changed", route=job.kind))
    except Exception as exc:
        # This version can only reset a job which has NOT crossed the sending barrier.
        logging.warning("Draft %s interrupted: %s", job.id, type(exc).__name__)
        await _record(session_factory, job, "pending", error="Проверка или генерация не удалась. Проверьте чат.")
    return True


async def sweep_drafts(*, session_factory=SessionFactory):
    now = utcnow()
    unavailable = select(Account.id).where(or_(
        Account.manual_pause.is_(True), Account.enabled.is_(False), Account.ai_enabled.is_(False),
    ))
    async with session_factory() as db:
        rows = (await db.scalars(select(ReplyDraft).where(
            ReplyDraft.status.in_(VISIBLE),
            or_(
                ReplyDraft.expires_at <= now,
                ReplyDraft.claimed_at <= now - CLAIM_TIMEOUT,
                and_(ReplyDraft.status.in_(("queued", "regenerating")), ReplyDraft.account_id.in_(unavailable)),
            ),
        ).order_by(ReplyDraft.expires_at).limit(100).with_for_update(skip_locked=True))).all()
        for row in rows:
            if row.status == "sending":
                await finish(db, row, "uncertain", error=UNKNOWN)
            elif as_utc(row.expires_at) <= now:
                await finish(db, row, "expired")
            elif row.claimed_at and as_utc(row.claimed_at) <= now - CLAIM_TIMEOUT:
                transition(row, "pending", error="Обработка прервалась до отправки. Проверьте ответ заново.")
            else:
                await finish(db, row, "cancelled")
        await db.commit()


async def draft_dispatcher(worker):
    next_sweep = 0
    loop = asyncio.get_running_loop()
    while True:
        try:
            if loop.time() >= next_sweep:
                await sweep_drafts()
                next_sweep = loop.time() + 30
            if await dispatch_one(worker):
                continue
        except Exception as exc:
            logging.warning("Draft dispatcher unavailable: %s", type(exc).__name__)
        await asyncio.sleep(2)
