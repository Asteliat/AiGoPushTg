"""Operator inbox shared by the bot and the web panel. No Telegram or AI calls."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.storage.models import ChannelAnalysis, ChannelBinding, ChatBinding, ReplyDraft, TriggerEvent, utcnow


KINDS = ("chat", "trigger", "channel")
VISIBLE = ("pending", "queued", "regenerating", "sending", "uncertain")
MAX_TEXT = 4096


class DraftError(ValueError):
    """Safe for display to an operator."""


def as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def fingerprint(account, agent, binding, trigger=None) -> str:
    """Pin identity, generation settings and exact binding, never credentials."""
    snapshot = [
        (account, "id telegram_user_id session_path ai_agent_id persona_id persona_style_override learning_prompt"),
        (agent, "id base_url model"),
        (binding, "id chat_id peer_type channel_id discussion_group_id activated_at"),
    ]
    if isinstance(binding, ChannelBinding):
        snapshot.extend([
            (account, "channel_post_instructions channel_comments_instructions channel_restrictions_instructions"),
            (binding, "learning_prompt post_instructions_override comments_instructions_override restrictions_instructions_override"),
        ])
    values = tuple(getattr(obj, key, None) for obj, keys in snapshot for key in keys.split())
    return sha256(repr((values, trigger)).encode()).hexdigest()


async def chat_binding(db, aid, chat_id, channel_id=None):
    if channel_id is not None:
        return await db.scalar(select(ChannelBinding).where(
            ChannelBinding.account_id == aid, ChannelBinding.channel_id == channel_id,
        ))
    return await db.scalar(select(ChatBinding).where(
        ChatBinding.account_id == aid, ChatBinding.chat_id == chat_id,
    ))


async def reviewed(db, account_id, chat_id, message_id):
    return await db.scalar(select(ReplyDraft.id).where(
        ReplyDraft.account_id == account_id, ReplyDraft.chat_id == chat_id, ReplyDraft.message_id == message_id,
    ))


def new_draft(*, aid, kind, chat_id, message_id, source, text, context,
              reply_to, peer_id=None, channel_id=None, post_date=None, photo_id=None):
    now = utcnow()
    expires = now + timedelta(hours=24)
    if kind == "channel":
        expires = min(now, as_utc(post_date or now)) + timedelta(hours=1)
    return ReplyDraft(
        account_id=aid, kind=kind, chat_id=chat_id, message_id=message_id, photo_id=photo_id,
        source=source, text=text, context=context, channel_id=channel_id,
        peer_id=peer_id if peer_id is not None else chat_id, reply_to=reply_to,
        created_at=now, updated_at=now, expires_at=expires, status="pending", version=1, error="",
    )


async def save_draft(db, row) -> bool:
    """Atomically persist a review and its associated trigger/analysis transition."""
    key = row.account_id, row.chat_id, row.message_id
    db.add(row)
    try:
        await db.commit()
        return True
    except IntegrityError:
        await db.rollback()
        if await reviewed(db, *key):
            return False
        raise


def _dto(row):
    return dict(
        id=row.id, account_id=row.account_id, kind=row.kind, status=row.status, version=row.version,
        chat_id=row.chat_id, message_id=row.message_id, peer_id=row.peer_id, reply_to=row.reply_to,
        source=row.source, text=row.text, error=row.error,
        created_at=as_utc(row.created_at).isoformat(), expires_at=as_utc(row.expires_at).isoformat(),
    )


async def list_drafts(db, *, account_id=None, kind=None, page=0, page_size=12) -> dict:
    if kind is not None and kind not in KINDS:
        raise DraftError("Неизвестный тип черновика.")
    filters = [ReplyDraft.status.in_(VISIBLE), ReplyDraft.expires_at > utcnow()]
    if account_id is not None:
        filters.append(ReplyDraft.account_id == account_id)
    counts = {
        key: await db.scalar(select(func.count()).select_from(ReplyDraft).where(*filters, ReplyDraft.kind == key))
        for key in KINDS
    }
    if kind:
        filters.append(ReplyDraft.kind == kind)
    total = counts[kind] if kind else sum(counts.values())
    page_size = min(50, max(1, page_size))
    page = max(0, min(page, (total - 1) // page_size))
    rows = (await db.scalars(select(ReplyDraft).where(*filters).order_by(
        ReplyDraft.created_at.desc(), ReplyDraft.id.desc(),
    ).limit(page_size).offset(page * page_size))).all()
    return dict(items=[_dto(row) for row in rows], total=total, page=page, page_size=page_size, counts=counts)


async def get_draft(db, draft_id: int) -> dict | None:
    row = await db.get(ReplyDraft, draft_id, populate_existing=True)
    if not row or row.status not in VISIBLE or as_utc(row.expires_at) <= utcnow():
        return None
    return _dto(row)


def transition(row, status, *, error=""):
    row.status = status
    row.updated_at = utcnow()
    row.version += 1
    row.error = error
    row.claimed_at = None


async def analysis_for(db, row):
    return await db.scalar(select(ChannelAnalysis).where(
        ChannelAnalysis.account_id == row.account_id, ChannelAnalysis.channel_id == row.chat_id,
        ChannelAnalysis.post_id == row.message_id,
    ))


async def finish(db, row, status, *, error="", sent_id=None):
    """Leave a tombstone so redelivery of the same inbound update cannot recreate it."""
    transition(row, status, error=error)
    row.source = row.text = row.context = ""
    if row.kind == "channel":
        analysis = await analysis_for(db, row)
        if analysis and analysis.publication_status == "manual":
            analysis.suggested_response = ""
            analysis.published_comment_id = sent_id
            analysis.publication_status = {
                "sent": "published", "uncertain": "needs_review",
            }.get(status, "skipped_policy")
            analysis.publication_error = error
    elif row.kind == "trigger":
        event = await db.scalar(select(TriggerEvent).where(
            TriggerEvent.account_id == row.account_id, TriggerEvent.chat_id == row.chat_id,
            TriggerEvent.message_id == row.message_id,
        ))
        if event and event.status == "prepared":
            event.status = status


def valid_text(text):
    return isinstance(text, str) and bool(text.strip()) and len(text) <= MAX_TEXT and "\x00" not in text


async def act_on_draft(db, draft_id: int, *, action: str, version: int, text: str | None = None) -> dict:
    # Lock before checking revision. Stale callbacks and two operators cannot both win.
    row = await db.get(ReplyDraft, draft_id, with_for_update=True, populate_existing=True)
    if not row or as_utc(row.expires_at) <= utcnow():
        raise DraftError("Черновик недоступен или срок истёк.")
    if row.version != version or not (
        row.status == "pending" or (row.status == "uncertain" and action == "reject")
    ):
        raise DraftError("Черновик изменился или уже обработан. Обновите список.")
    if action == "reject":
        await finish(db, row, "rejected")
    elif action == "edit":
        if not valid_text(text):
            raise DraftError(f"Введите от 1 до {MAX_TEXT} символов.")
        row.text = text
        transition(row, "pending")
    elif action in {"approve", "regenerate"}:
        if action == "approve" and not valid_text(row.text):
            raise DraftError("Сначала отредактируйте ответ до 4096 символов.")
        transition(row, "queued" if action == "approve" else "regenerating")
    else:
        raise DraftError("Неизвестное действие.")
    result = dict(id=row.id, status=row.status, version=row.version)
    await db.commit()
    return result
