"""Bind history access to a single confirmed job, provider and data set."""

import json
from hashlib import sha256

from sqlalchemy import select

from app.ai.provider import AIUnavailableError
from app.services.ai_responses import global_ai_enabled
from app.services.secrets import read_api_key
from app.settings import get_settings
from app.storage.models import Account, AIAgent, ChannelBinding, ChatBinding


class LearningRevoked(AIUnavailableError):
    """Stop collecting and discard any uncommitted summary."""


async def selected_chats(db, aid: int) -> list[ChatBinding]:
    bindings = (await db.scalars(select(ChatBinding).where(
        ChatBinding.account_id == aid, ChatBinding.enabled.is_(True),
    ).order_by(ChatBinding.chat_id))).all()
    channels = (await db.scalars(select(ChannelBinding).where(
        ChannelBinding.account_id == aid
    ))).all()
    excluded = {x for c in channels for x in (c.channel_id, c.discussion_group_id)}
    return [b for b in bindings if b.chat_id not in excluded]


def chat_scope(bindings) -> str:
    return json.dumps(sorted(b.chat_id for b in bindings))


def approval_token(aid, agent, scope: str) -> str:
    # Detect a changed selection between rendering and pressing the confirmation button.
    return sha256(f"{aid}:{agent.id}:{agent.base_url}:{scope}".encode()).hexdigest()[:16]


async def authorized_agent(db, account: Account, source: Account | ChannelBinding, started):
    """Call in a fresh transaction, including immediately before each external request."""
    if not (
        get_settings().history_learning_enabled and account and source and started
        and source.learning_started_at == started
        and source.learning_status in {"training", "stopping"}
        and account.enabled and not account.manual_pause and account.ai_enabled
        and account.ai_agent_id and account.ai_agent_id == source.learning_agent_id
        and await global_ai_enabled(db)
    ):
        raise LearningRevoked("Сбор истории остановлен или разрешение изменилось.")
    if isinstance(source, Account):
        if account.reply_mode != "manual" or source.learning_chat_ids != chat_scope(
            await selected_chats(db, account.id)
        ):
            raise LearningRevoked("Список чатов или режим изменился.")
    elif source.account_id != account.id:
        raise LearningRevoked("Изменился владелец канала.")
    agent = await db.get(AIAgent, account.ai_agent_id)
    if not (
        agent and agent.enabled and agent.base_url and agent.base_url == source.learning_agent_url
        and agent.model and read_api_key(agent).strip()
    ):
        raise LearningRevoked("Изменился или недоступен подтверждённый провайдер.")
    return agent


def reset_learning(account: Account) -> None:
    account.learning_status = "idle"
    account.learning_started_at = account.learning_ends_at = None
    account.learning_agent_id = account.learning_agent_url = account.learning_chat_ids = None
