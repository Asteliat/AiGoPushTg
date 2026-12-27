"""Reliable per-post channel monitor with recovery after worker restarts.

Text and photo channel posts are analyzed independently from ordinary Chats.
Channel publication mode and its settings never inherit the Chats reply mode.
"""
import asyncio
import base64
import io
import logging
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import and_, or_, select
from telethon import events, utils
from telethon.errors import FloodWaitError, MsgIdInvalidError
from telethon.tl.functions.messages import GetDiscussionMessageRequest

from app.ai.provider import AIUnavailableError
from app.services.channels import (
    analyze_channel_post,
    channel_comment_threshold_decision,
    effective_channel_chat_replies_enabled,
    effective_channel_reply_mode,
    learn_channel_style,
    publication_context,
    resolve_channel_comment_policy,
)
from app.services.ai_responses import global_ai_enabled
from app.services.drafts import fingerprint, new_draft, save_draft
from app.services.schedule import schedule_open
from app.services.learning_access import authorized_agent
from app.services.reply_diagnostics import DecisionTrace, record_decision
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent, ChannelAnalysis, ChannelBinding, ChannelPostState
from app.workers import redis_keys
from app.workers.channel_publication import (
    channel_cooldown,
    channel_probability,
    publication_status_text,
)
from app.workers.send_policy import cooldown_remaining
from app.workers.channel_recovery import (
    MAX_RECOVERY_AGE,
    PROCESSING_STALE_MINUTES,
    as_utc,
    post_is_current,
    should_scan_recovered_post,
)
from app.workers.channel_filters import (
    channel_reply_probability_passes,
    fetch_discussion_comments,
    has_channel_post_content,
    is_legacy_comment_threshold_skip,
    utcnow,
)

_utcnow = utcnow


SCAN_INTERVAL_SECONDS = 60
RECOVERY_SCAN_LIMIT = 500
RECOVERY_DUE_BATCH = 10
RECOVERY_NEW_BATCH = 5
MAX_PARALLEL_POSTS = 3
MAX_PENDING_POSTS = 15
POST_LOCK_TTL = 30 * 60
COOLDOWN_LOCK_TTL = 90
PUBLISHED_REPLY_POLL_LIMIT = 100
PUBLISHED_REPLY_POLL_BATCH = 10
PUBLISHED_REPLY_COMMENT_LIMIT = 100
DISCUSSION_COMMENT_SCAN_LIMIT = 100
DISCUSSION_COMMENT_CONTEXT_LIMIT = 10

_PUBLICATION_REASONS = {
    "published": "channel_published",
    "manual": "channel_manual",
    "skipped_probability": "channel_probability",
    "skipped_ai": "channel_declined",
    "skipped_cooldown": "channel_cooldown",
    "needs_review": "channel_review",
    "skipped_policy": "channel_policy",
}


@dataclass(frozen=True, slots=True)
class PostClaim:
    """What processing a channel post needs after it has been claimed."""

    was_waiting: bool
    comment_policy_enabled: bool
    comment_policy_action: str
    min_comments: int
    wait_seconds: int
    was_retry: bool = False



class ChannelMonitor:
    """Per-account channel monitor: posts, comments, publications and recovery.

    One instance owns every mutable set of the monitor, so the account's state is
    explicit and the same object is reused for the account's whole lifetime.
    """

    def __init__(
        self, client, account_id: int, redis, send_log, route_chat_reply
    ) -> None:
        self.client = client
        self.account_id = int(account_id)
        self.redis = redis
        self.send_log = send_log
        self.route_chat_reply = route_chat_reply
        self.recovery_task: asyncio.Task | None = None
        self.active_posts: set[tuple[int, int]] = set()
        self.pending_posts: set[tuple[int, int]] = set()
        self.post_slots = asyncio.Semaphore(MAX_PARALLEL_POSTS)
        self.poll_slots = asyncio.Semaphore(2)
        self.background_tasks: set[asyncio.Task] = set()
        self.active_channel_learning: set[int] = set()
        self.discussion_channels: dict[int, int] = {}
        self.discussion_entities: dict[int, object] = {}
        self.active_reply_polls: set[int] = set()
        self.reply_poll_offsets: dict[int, int] = {}

    def install(self) -> None:
        """Register the monitor handlers and start the recovery loop."""
        self.client.add_event_handler(self.handle, events.NewMessage(incoming=True))
        self.client.add_event_handler(self.handle_reply_to_our_channel_comment, events.NewMessage(incoming=True))
        self.recovery_task = self.spawn(self.recovery_loop())


    def _analysis_query(self, channel_id: int, post_id: int):
        return select(ChannelAnalysis).where(
            ChannelAnalysis.account_id == self.account_id,
            ChannelAnalysis.channel_id == channel_id,
            ChannelAnalysis.post_id == post_id,
        )

    async def _release_lock(self, key: str, token: str) -> None:
        try:
            await self.redis.eval(redis_keys.CAS_DELETE, 1, key, token)
        except Exception:
            logging.exception("Could not release channel lock: %s", key)

    async def _find_sent_comment(self, account, analysis, group_entity, root_message_id):
        """Resolve a previous ambiguous send. An unsuccessful lookup never permits a resend."""
        if analysis.published_comment_id:
            found = await self.client.get_messages(group_entity, ids=int(analysis.published_comment_id))
            if found and found.out:
                return found
        async for candidate in self.client.iter_messages(
            group_entity, reply_to=root_message_id, limit=100
        ):
            if (
                candidate.out
                and int(candidate.sender_id or 0) == int(account.telegram_user_id or 0)
                and (candidate.message or "").strip() == analysis.suggested_response.strip()
            ):
                return candidate
        return None

    async def _publish_comment(
        self, *, account, channel_id, post_id, post_date, recovering,
        group_entity, group_peer_id, root_message_id, post_token, trace: DecisionTrace,
    ) -> str | None:
        """Reserve one send in PostgreSQL and never re-send an uncertain publication."""
        cooldown_lock = redis_keys.channel_cooldown_lock(self.account_id, channel_id)
        cooldown_key = redis_keys.channel_reply_cooldown(self.account_id, channel_id)
        lock_token = uuid4().hex
        locked = False
        cooldown = 0
        query = self._analysis_query(channel_id, post_id)
        try:
            async with SessionFactory() as db:
                current = await db.scalar(query.with_for_update())
                if not current:
                    raise RuntimeError("Channel analysis disappeared before publication")
                reconcile = current.publication_status == "publishing"
                if not reconcile and current.publication_status != "approved":
                    return current.publication_status

                if not reconcile:
                    # Re-read in a new transaction after the slow model call. No Telegram
                    # lookup or generation can intervene between this decision and send.
                    fresh = await db.get(Account, self.account_id)
                    binding = await db.scalar(select(ChannelBinding).where(
                        ChannelBinding.account_id == self.account_id,
                        ChannelBinding.channel_id == channel_id,
                    ))
                    agent = await db.get(AIAgent, fresh.ai_agent_id) if fresh and fresh.ai_agent_id else None
                    if (
                        not fresh or not binding or not agent
                        or current.publication_context != publication_context(fresh, binding, agent)
                    ):
                        current.publication_status = "needs_review"
                        current.publication_error = "Настройки генерации изменились или не сохранены."
                        await db.commit()
                        return current.publication_status
                    if not (
                        fresh and fresh.enabled and fresh.ai_enabled and not fresh.manual_pause
                        and fresh.ai_agent_id == account.ai_agent_id and agent and agent.enabled
                        and binding and binding.enabled and binding.reply_enabled
                        and binding.discussion_group_id == group_peer_id
                        and post_is_current(
                            post_date, binding.activated_at, _utcnow(), recovering=recovering
                        )
                        and await global_ai_enabled(db)
                    ):
                        current.publication_status = "skipped_policy"
                        await db.commit()
                        return current.publication_status
                    if effective_channel_reply_mode(fresh, binding) != "automatic":
                        # The normal manual flow runs in process_post with the original
                        # photo and thread context. Never adopt an older automatic job.
                        current.publication_status = "needs_review"
                        await db.commit()
                        return current.publication_status
                    cooldown = channel_cooldown(fresh, agent, binding).value
                    if cooldown:
                        locked = bool(await self.redis.set(
                            cooldown_lock, lock_token, nx=True, ex=COOLDOWN_LOCK_TTL
                        ))
                        if not locked:
                            await self.update_state(
                                channel_id, post_id, status="retry",
                                next_retry_at=_utcnow() + timedelta(seconds=60),
                                last_error="another channel publication is in progress",
                            )
                            trace.set("channel_busy", wait=60)
                            return None
                        if await self.redis.exists(cooldown_key):
                            current.publication_status = "skipped_cooldown"
                            await db.commit()
                            return current.publication_status
                    if not await self.redis.eval(
                        redis_keys.CAS_EXPIRE, 1,
                        redis_keys.channel_post(self.account_id, channel_id, post_id),
                        post_token, POST_LOCK_TTL,
                    ):
                        return None
                    # The schedule may have changed while waiting for Redis.
                    latest = await db.get(Account, self.account_id, populate_existing=True)
                    if not latest or not schedule_open(latest):
                        trace.set("outside_schedule")
                        current.publication_status = "skipped_policy"
                        await db.commit()
                        return current.publication_status
                    current.publication_status = "publishing"
                    current.discussion_group_id = group_peer_id
                    await db.commit()

            sent = None
            if reconcile:
                if current.discussion_group_id in (None, group_peer_id):
                    sent = await self._find_sent_comment(
                        account, current, group_entity, root_message_id
                    )
            else:
                sent = await self.client.send_message(
                    group_entity, current.suggested_response, reply_to=root_message_id
                )
            async with SessionFactory() as db:
                row = await db.scalar(query.with_for_update())
                if not row:
                    raise RuntimeError("Channel analysis disappeared after publication")
                if row.publication_status != "publishing":
                    return row.publication_status
                if sent is None:
                    row.publication_status = "needs_review"
                    row.publication_error = "Не удалось подтвердить предыдущую отправку."
                else:
                    row.published_comment_id = int(sent.id)
                    row.discussion_group_id = group_peer_id
                    row.publication_status = "published"
                    row.publication_error = ""
                await db.commit()
            if sent is not None and cooldown:
                await self.redis.set(cooldown_key, "1", ex=cooldown)
            return row.publication_status
        finally:
            if locked:
                await self._release_lock(cooldown_lock, lock_token)

    async def _resolve_discussion(
        self, channel_entity, channel_id: int, post_id: int, trace: DecisionTrace
    ) -> tuple[object, object, int, int] | None:
        """Resolve the linked discussion group and the root message of a post.

        Returns ``None`` when Telegram has no discussion for this post yet; the
        post state is moved to a retry in that case.
        """
        try:
            discussion = await self.client(GetDiscussionMessageRequest(peer=channel_entity, msg_id=post_id))
        except Exception as exc:
            await self.update_state(
                channel_id, post_id, status="retry",
                next_retry_at=_utcnow() + timedelta(minutes=5),
                last_error=f"discussion lookup: {type(exc).__name__}",
            )
            trace.set("channel_discussion", wait=300)
            logging.exception(
                "Channel discussion lookup failed: account=%s channel_id=%s post_id=%s",
                self.account_id, channel_id, post_id,
            )
            return

        group_entity = next(
            (chat for chat in getattr(discussion, "chats", []) if getattr(chat, "megagroup", False)),
            None,
        )
        discussion_messages = getattr(discussion, "messages", [])
        root_message = next(
            (
                item for item in discussion_messages
                if group_entity
                and getattr(getattr(item, "peer_id", None), "channel_id", None) == getattr(group_entity, "id", None)
            ),
            None,
        )
        if not group_entity or not root_message:
            await self.update_state(
                channel_id, post_id, status="retry",
                next_retry_at=_utcnow() + timedelta(minutes=30),
                last_error="linked discussion group or root message unavailable",
            )
            trace.set("channel_discussion", wait=1800)
            logging.warning(
                "Channel discussion target unavailable: account=%s channel_id=%s post_id=%s",
                self.account_id, channel_id, post_id,
            )
            return

        await self.register_discussion_group(channel_id, group_entity)
        group_peer_id = int(utils.get_peer_id(group_entity))
        root_message_id = int(root_message.id)
        logging.info(
            "Channel post processing started: account=%s channel_id=%s post_id=%s "
            "discussion_group=%s root_message_id=%s",
            self.account_id, channel_id, post_id, group_peer_id, root_message_id,
        )
        return group_entity, root_message, group_peer_id, root_message_id

    async def _claim_post(
        self, channel_id: int, post_id: int, stored_post_text: str, channel_title: str,
        *, post_date, recovering: bool, trace: DecisionTrace,
    ) -> PostClaim | None:
        """Mark the post as processing and return what the pipeline needs.

        Returns ``None`` when this post must not be processed now: the account or
        channel is paused, another worker holds the lock, the post is already done,
        or its retry time has not come yet.
        """
        was_waiting = False
        was_retry = False
        comment_policy_enabled = False
        comment_policy_action = "wait"
        min_comments = 2
        wait_seconds = 300
        async with SessionFactory() as db:
            account = await db.get(Account, self.account_id)
            binding = await db.scalar(select(ChannelBinding).where(
                ChannelBinding.account_id == self.account_id,
                ChannelBinding.channel_id == channel_id,
            ))
            if not account or not binding:
                # Ignore unrelated subscriptions the operator never added.
                return
            trace.agent_id = account.ai_agent_id if account.ai_enabled else None
            if not binding.enabled or not binding.reply_enabled:
                if not recovering:
                    trace.set("channel_disabled")
                return
            if not account.enabled or account.manual_pause:
                if not recovering:
                    trace.set("paused" if account.manual_pause else "disabled")
                return
            # Recovery must not turn a deliberately quiet interval into a backlog.
            if not schedule_open(account) or (post_date and not schedule_open(account, as_utc(post_date))):
                if not recovering:
                    trace.set("outside_schedule")
                return
            if not account.ai_enabled or not await global_ai_enabled(db):
                if not recovering:
                    trace.set("channel_ai_off")
                return
            if not account.ai_agent_id:
                if not recovering:
                    trace.set("channel_agent")
                return
            if not post_is_current(
                post_date, binding.activated_at, _utcnow(), recovering=recovering
            ):
                if not recovering:
                    trace.set("channel_policy")
                return

            (
                comment_policy_enabled,
                comment_policy_action,
                min_comments,
                wait_seconds,
            ) = resolve_channel_comment_policy(account, binding)

            state = await db.scalar(select(ChannelPostState).where(
                ChannelPostState.account_id == self.account_id,
                ChannelPostState.channel_id == channel_id,
                ChannelPostState.post_id == post_id,
            ).with_for_update())
            now = _utcnow()
            if state:
                was_waiting = state.status == "waiting"
                was_retry = state.status in {"retry", "processing"}
                legacy_skip = state.status == "done" and is_legacy_comment_threshold_skip(state.last_error)
                if not legacy_skip and not should_scan_recovered_post(
                    status=state.status,
                    next_retry_at=None if was_waiting and not comment_policy_enabled else state.next_retry_at,
                    updated_at=state.updated_at,
                    message_date=post_date,
                    binding_created_at=binding.activated_at or binding.created_at,
                    now=now,
                ):
                    return
                state.status = "processing"
                state.attempts += 1
                state.post_text = stored_post_text
                state.channel_title = channel_title[:255]
                state.next_retry_at = None
                state.last_error = ""
                state.updated_at = now
            else:
                state = ChannelPostState(
                    account_id=self.account_id,
                    channel_id=channel_id,
                    post_id=post_id,
                    channel_title=channel_title[:255],
                    post_text=stored_post_text,
                    status="processing",
                    attempts=1,
                    updated_at=now,
                )
                db.add(state)
            await db.commit()
        return PostClaim(
            was_waiting=was_waiting,
            was_retry=was_retry,
            comment_policy_enabled=comment_policy_enabled,
            comment_policy_action=comment_policy_action,
            min_comments=min_comments,
            wait_seconds=wait_seconds,
        )

    async def cancel_background_tasks(self) -> None:
        """Cancel and await this account's background tasks."""
        pending = [task for task in self.background_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    async def update_state(self, channel_id: int, post_id: int, **values) -> None:
        async with SessionFactory() as db:
            state = await db.scalar(select(ChannelPostState).where(
                ChannelPostState.account_id == self.account_id,
                ChannelPostState.channel_id == channel_id,
                ChannelPostState.post_id == post_id,
            ))
            if state:
                for key, value in values.items():
                    setattr(state, key, value)
                state.updated_at = _utcnow()
                await db.commit()

    async def register_discussion_group(self, channel_id: int, group) -> None:
        group_peer_id = int(utils.get_peer_id(group))
        for old_group_id, mapped_channel_id in list(self.discussion_channels.items()):
            if mapped_channel_id == channel_id and old_group_id != group_peer_id:
                self.discussion_channels.pop(old_group_id, None)
                self.discussion_entities.pop(old_group_id, None)
        self.discussion_channels[group_peer_id] = int(channel_id)
        self.discussion_entities[group_peer_id] = group
        async with SessionFactory() as db:
            binding = await db.scalar(select(ChannelBinding).where(
                ChannelBinding.account_id == self.account_id,
                ChannelBinding.channel_id == channel_id,
            ))
            if binding and binding.discussion_group_id != group_peer_id:
                binding.discussion_group_id = group_peer_id
                await db.commit()

    async def download_post_image_data_uri(self, message) -> str | None:
        """Download and normalize a Telegram photo for a vision-capable AI model."""
        if not getattr(message, "photo", None):
            return None
        try:
            raw = await self.client.download_media(message, file=bytes)
            if not raw:
                return None
            if not isinstance(raw, (bytes, bytearray)):
                raise TypeError("Telegram did not return photo bytes")
            if len(raw) > 20 * 1024 * 1024:
                raise AIUnavailableError("Фотография слишком большая для анализа (лимит 20 МБ).")
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as source:
                source.load()
                source.thumbnail((1600, 1600))
                if source.mode not in {"RGB", "L"}:
                    source = source.convert("RGB")
                output = io.BytesIO()
                source.save(output, format="JPEG", quality=82, optimize=True)
            encoded = base64.b64encode(output.getvalue()).decode("ascii")
            return "data:image/jpeg;base64," + encoded
        except AIUnavailableError:
            raise
        except Exception as exc:
            raise AIUnavailableError(
                f"Не удалось подготовить фотографию публикации: {type(exc).__name__}: {str(exc)[:180]}"
            ) from exc

    async def find_published_comment_ancestor(self, chat_id: int, message, immediate_parent=None, published_by_id=None):
        """Return the saved analysis when a reply chain descends from a published channel comment."""
        if published_by_id is None:
            async with SessionFactory() as db:
                rows = list((await db.scalars(select(ChannelAnalysis).where(
                    ChannelAnalysis.account_id == self.account_id,
                    ChannelAnalysis.discussion_group_id == int(chat_id),
                    ChannelAnalysis.publication_status == "published",
                    ChannelAnalysis.published_comment_id.is_not(None),
                ))).all())
            published_by_id = {int(row.published_comment_id): row for row in rows}
        if not published_by_id:
            return None
        header = getattr(message, "reply_to", None)
        parent_id = int(getattr(header, "reply_to_msg_id", 0) or 0)
        parent = immediate_parent
        for _ in range(8):
            if not parent_id:
                return None
            matched = published_by_id.get(parent_id)
            if matched:
                return matched
            if parent is None:
                try:
                    parent = await self.client.get_messages(chat_id, ids=parent_id)
                except Exception:
                    return None
            if not parent:
                return None
            parent_header = getattr(parent, "reply_to", None)
            parent_id = int(getattr(parent_header, "reply_to_msg_id", 0) or 0)
            parent = None
        return None

    async def find_account_message_ancestor(self, chat_id: int, message, immediate_parent, own_user_id: int):
        """Find an account-authored message in the reply chain, including replies not stored as analyses."""
        header = getattr(message, "reply_to", None)
        parent_id = int(getattr(header, "reply_to_msg_id", 0) or 0)
        parent = immediate_parent
        for _ in range(8):
            if not parent_id:
                return None
            if parent is None:
                try:
                    parent = await self.client.get_messages(chat_id, ids=parent_id)
                except Exception:
                    return None
            if not parent:
                return None
            sender_id = int(getattr(parent, "sender_id", 0) or 0)
            if bool(getattr(parent, "out", False)) or sender_id == int(own_user_id):
                return parent
            parent_header = getattr(parent, "reply_to", None)
            parent_id = int(getattr(parent_header, "reply_to_msg_id", 0) or 0)
            parent = None
        return None

    async def poll_published_comment_replies(self, binding, channel_entity) -> None:
        """Recover only replies addressed to a comment previously published by this account."""
        binding_id = int(binding.id)
        if binding_id in self.active_reply_polls:
            return
        self.active_reply_polls.add(binding_id)
        try:
            async with self.poll_slots:
                await self._poll_replies(binding, channel_entity)
        finally:
            self.active_reply_polls.discard(binding_id)

    async def _poll_replies(self, binding, channel_entity):
        try:
            async with SessionFactory() as db:
                published_rows = list((await db.scalars(
                    select(ChannelAnalysis).where(
                        ChannelAnalysis.account_id == self.account_id,
                        ChannelAnalysis.channel_id == int(binding.channel_id),
                        ChannelAnalysis.publication_status == "published",
                        ChannelAnalysis.published_comment_id.is_not(None),
                        ChannelAnalysis.discussion_group_id.is_not(None),
                    ).order_by(ChannelAnalysis.created_at.desc()).limit(PUBLISHED_REPLY_POLL_LIMIT)
                )).all())

            # Keep the newest thread responsive while rotating through older ones.
            if not published_rows:
                return
            start = self.reply_poll_offsets.get(binding.id, 1)
            if start >= len(published_rows):
                start = 1
            stop = min(len(published_rows), start + PUBLISHED_REPLY_POLL_BATCH - 1)
            self.reply_poll_offsets[binding.id] = stop
            for analysis in [published_rows[0], *published_rows[start:stop]]:
                group_peer_id = int(analysis.discussion_group_id)
                published_by_id = {
                    int(row.published_comment_id): row
                    for row in published_rows
                    if int(row.discussion_group_id) == group_peer_id
                }
                group_entity = self.discussion_entities.get(group_peer_id)
                if group_entity is None:
                    try:
                        group_entity = await self.client.get_entity(group_peer_id)
                        self.discussion_entities[group_peer_id] = group_entity
                    except Exception:
                        logging.exception(
                            "Could not resolve discussion group while polling own-comment replies: "
                            "account=%s group_id=%s", self.account_id, group_peer_id,
                        )
                        continue

                async for comment in self.client.iter_messages(
                    channel_entity,
                    reply_to=int(analysis.post_id),
                    limit=PUBLISHED_REPLY_COMMENT_LIMIT,
                ):
                    if (
                        comment.out or not (comment.message or "").strip()
                        or not getattr(comment, "reply_to", None)
                    ):
                        continue
                    async def get_reply_message(parent_id=int(getattr(comment.reply_to, "reply_to_msg_id", 0) or 0)):
                        return await self.client.get_messages(group_entity, ids=parent_id)

                    async def get_sender(comment=comment):
                        if not comment.sender_id:
                            return None
                        return await self.client.get_entity(comment.sender_id)

                    async def reply(text, comment=comment):
                        return await self.client.send_message(
                            group_entity, text, reply_to=int(comment.id)
                        )

                    event = SimpleNamespace(
                        message=comment,
                        chat_id=group_peer_id,
                        chat=group_entity,
                        client=self.client,
                        sender_id=int(comment.sender_id or 0),
                        is_group=True,
                        is_private=False,
                        is_channel=False,
                        get_reply_message=get_reply_message,
                        get_sender=get_sender,
                        published_by_id=published_by_id,
                        reply=reply,
                    )
                    await self.handle_reply_to_our_channel_comment(event)
        except asyncio.CancelledError:
            raise
        except FloodWaitError as exc:
            logging.warning(
                "Published-comment reply polling FloodWait: account=%s channel_id=%s wait=%ss",
                self.account_id, int(binding.channel_id), int(getattr(exc, "seconds", 0)),
            )
        except Exception:
            logging.exception(
                "Published-comment reply polling failed: account=%s channel_id=%s",
                self.account_id, int(binding.channel_id),
            )

    async def process_post(
        self, channel_entity, channel_id: int, post_id: int, post_text: str,
        channel_title: str, post_message=None, *, recovering: bool = False,
    ):
        key = (channel_id, post_id)
        post_text = post_text or ""
        if key in self.active_posts or not has_channel_post_content(post_text, post_message):
            return
        stored_post_text = post_text.strip() or "[Фотография без текстового описания]"
        self.active_posts.add(key)
        lock_key = redis_keys.channel_post(self.account_id, channel_id, post_id)
        post_token = uuid4().hex
        lock_acquired = False
        post_date = getattr(post_message, "date", None)
        trace = DecisionTrace(route="channel")
        try:
            lock_acquired = bool(await self.redis.set(
                lock_key, post_token, nx=True, ex=POST_LOCK_TTL
            ))
            if not lock_acquired:
                return
            claim = await self._claim_post(
                channel_id, post_id, stored_post_text, channel_title,
                post_date=post_date, recovering=recovering, trace=trace,
            )
            if claim is None:
                return
            was_waiting = claim.was_waiting
            comment_policy_enabled = claim.comment_policy_enabled
            comment_policy_action = claim.comment_policy_action
            min_comments = claim.min_comments
            wait_seconds = claim.wait_seconds
            resolved = await self._resolve_discussion(
                channel_entity, channel_id, post_id, trace
            )
            if resolved is None:
                return
            group_entity, root_message, group_peer_id, root_message_id = resolved

            comments, comment_fetch_diagnostics = await fetch_discussion_comments(
                self.client,
                channel_entity=channel_entity,
                channel_post_id=post_id,
                discussion_group=group_entity,
                discussion_root_id=root_message_id,
            )
            reply_metadata = (
                getattr(post_message, "replies", None)
                or getattr(root_message, "replies", None)
            )
            telegram_reply_count = getattr(reply_metadata, "replies", None)
            logging.info(
                "Channel discussion context loaded: account=%s channel_id=%s post_id=%s "
                "telegram_replies=%s text_comments=%s sources=[%s] threshold_enabled=%s "
                "minimum=%s action=%s was_waiting=%s",
                self.account_id, channel_id, post_id, telegram_reply_count,
                len(comments), comment_fetch_diagnostics, comment_policy_enabled,
                min_comments, comment_policy_action, was_waiting,
            )

            threshold_decision = channel_comment_threshold_decision(
                enabled=comment_policy_enabled,
                action=comment_policy_action,
                comment_count=len(comments),
                minimum=min_comments,
                was_waiting=was_waiting,
            )
            if threshold_decision == "wait":
                delay_seconds = max(1, wait_seconds)
                await self.update_state(
                    channel_id, post_id,
                    status="waiting",
                    next_retry_at=_utcnow() + timedelta(seconds=delay_seconds),
                    last_error=(
                        f"waiting for comments: {len(comments)}/{min_comments}; "
                        f"next check in {delay_seconds}s"
                    ),
                )
                logging.info(
                    "Channel post is waiting for discussion comments: account=%s "
                    "channel_id=%s post_id=%s count=%s minimum=%s retry_in=%ss",
                    self.account_id, channel_id, post_id, len(comments), min_comments, delay_seconds,
                )
                if not was_waiting:
                    trace.set("channel_wait", wait=delay_seconds)
                return
            if threshold_decision == "skip":
                reason = (
                    f"comment-threshold-timeout: skipped with {len(comments)} comments; "
                    f"minimum {min_comments}; action={comment_policy_action}"
                )
                await self.send_log(
                    f"⏭ Публикация пропущена: за время ожидания не набралось нужное "
                    f"количество комментариев. Канал: {channel_title} · пост #{post_id}. "
                    f"Сейчас: {len(comments)}, требуется: {min_comments}.",
                    category="channels",
                )
                await self.update_state(
                    channel_id, post_id, status="done",
                    next_retry_at=None, last_error=reason,
                )
                trace.set("channel_threshold")
                return

            async with SessionFactory() as db:
                account = await db.get(Account, self.account_id)
                binding = await db.scalar(select(ChannelBinding).where(
                    ChannelBinding.account_id == self.account_id,
                    ChannelBinding.channel_id == channel_id,
                    ChannelBinding.enabled.is_(True),
                    ChannelBinding.reply_enabled.is_(True),
                ))
                if (
                    not account or not binding or not account.enabled or account.manual_pause
                    or not account.ai_enabled or not await global_ai_enabled(db)
                    or not account.ai_agent_id
                ):
                    await self.update_state(
                        channel_id, post_id, status="retry",
                        next_retry_at=_utcnow() + timedelta(minutes=2),
                        last_error="account or channel paused during processing",
                    )
                    trace.set("channel_policy", wait=120)
                    return

                agent = await db.get(AIAgent, account.ai_agent_id)
                if not agent or not agent.enabled:
                    await self.update_state(
                        channel_id, post_id, status="retry",
                        next_retry_at=_utcnow() + timedelta(minutes=5),
                        last_error="assigned AI agent unavailable",
                    )
                    trace.set("channel_agent", wait=300)
                    return

                probability = min(100, channel_probability(account, agent, binding).value)
                reply_requested = channel_reply_probability_passes(probability)

                image_data_uri = await self.download_post_image_data_uri(post_message)
                latest = await db.get(Account, self.account_id, populate_existing=True)
                if not latest or not schedule_open(latest):
                    await self.update_state(
                        channel_id, post_id, status="done", next_retry_at=None,
                        last_error="outside reply schedule",
                    )
                    trace.set("outside_schedule")
                    return
                result = await analyze_channel_post(
                    db, account=account, channel=binding, post_id=post_id,
                    post_text=stored_post_text, comments=comments[:10],
                    image_data_uri=image_data_uri,
                    reply_requested=reply_requested,
                )
                if result.publication_status == "pending":
                    result.discussion_group_id = group_peer_id
                if not result.should_reply and result.publication_status == "pending":
                    result.publication_status = "skipped_ai"
                    await db.commit()

                if (
                    result.publication_status in {"pending", "approved"}
                    and result.publication_context != publication_context(account, binding, agent)
                ):
                    result.publication_status = "needs_review"
                    result.publication_error = "Настройки генерации изменились или не сохранены."
                    await db.commit()

                # Existing analyses from before publication support was introduced are
                # deliberately not published retroactively.
                if result.publication_status == "legacy":
                    trace.set("channel_legacy")
                    await db.commit()
                    notification_status = "Ранее сохранённый анализ; автоматическая публикация не выполнялась."
                    label = "по теме" if result.on_topic else "не по теме"
                    notification = (
                        f"📡 Анализ канала: {result.channel_title or channel_title}\n"
                        f"Аккаунт: #{self.account_id} · Публикация #{post_id}\n"
                        f"Комментариев проанализировано: {result.comments_count}\n"
                        f"Обсуждение: {label}\n\n"
                        f"Сводка ИИ:\n{result.comments_summary[:1200]}\n\n"
                        f"Вариант ответа:\n{result.suggested_response[:1800]}\n\n"
                        f"Статус: {notification_status}"
                    )
                    await self.send_log(notification, category="channels")
                    await self.update_state(channel_id, post_id, status="done", next_retry_at=None, last_error="")
                    return

                if result.publication_status == "pending":
                    result.publication_status = "approved"
                    await db.commit()

                mode = effective_channel_reply_mode(account, binding)
                account_name = account.display_name
                if result.publication_status == "approved" and mode != "automatic":
                    review = new_draft(
                        aid=self.account_id, kind="channel", chat_id=channel_id, message_id=post_id,
                        source=getattr(result, "post_text", None) or stored_post_text,
                        text=result.suggested_response, context=fingerprint(account, agent, binding),
                        peer_id=group_peer_id, reply_to=root_message_id, post_date=post_date,
                        photo_id=getattr(getattr(post_message, "photo", None), "id", None),
                    )
                    result.discussion_group_id = group_peer_id
                    result.publication_status = "manual"
                    result.suggested_response = ""
                    if not await save_draft(db, review):
                        trace.set("duplicate")
                        return

                publication_status = result.publication_status

            if publication_status in {"approved", "publishing"}:
                publication_status = await self._publish_comment(
                    account=account,
                    channel_id=channel_id,
                    post_id=post_id,
                    post_date=post_date,
                    recovering=recovering,
                    group_entity=group_entity,
                    group_peer_id=group_peer_id,
                    root_message_id=root_message_id,
                    post_token=post_token,
                    trace=trace,
                )
                if publication_status is None:
                    return
            if not trace.reason and (reason := _PUBLICATION_REASONS.get(publication_status)):
                # A retry may reuse a stored analysis. The current draw then says
                # nothing about the original probability or model's decision.
                trace.set(reason, probability=None if claim.was_retry else probability)
            label = "по теме" if result.on_topic else "не по теме"
            status_text = publication_status_text(publication_status)
            notification = (
                f"📡 Анализ канала: {result.channel_title or channel_title}\n"
                f"Аккаунт: {account_name} (#{self.account_id}) · Публикация #{post_id}\n"
                f"Комментариев проанализировано: {result.comments_count}\n"
                f"Обсуждение: {label}\n\n"
                f"Сводка ИИ:\n{result.comments_summary[:1200]}\n\n"
                f"Вариант ответа:\n{result.suggested_response[:1800]}\n\n"
                f"Статус: {status_text}"
            )
            if publication_status == "manual":
                notification = (
                    f"📡 Подготовлен черновик комментария · аккаунт #{self.account_id}\n"
                    "Главное меню → 📥 Черновики."
                )
            await self.send_log(notification, category="channels")
            await self.update_state(channel_id, post_id, status="done", next_retry_at=None, last_error="")

        except AIUnavailableError as exc:
            if not trace.reason:
                trace.set("channel_ai_error", wait=300)
            logging.warning(
                "Channel AI analysis unavailable: account=%s channel_id=%s post_id=%s error=%s",
                self.account_id, channel_id, post_id, exc,
            )
            await self.update_state(
                channel_id, post_id, status="retry",
                next_retry_at=_utcnow() + timedelta(minutes=5),
                last_error=str(exc)[:500],
            )
            await self.send_log(
                f"⚠️ Не удалось проанализировать публикацию #{post_id} канала "
                f"{channel_title}: {str(exc)[:500]}. Повторная попытка будет позже.",
                category="errors",
            )
        except Exception as exc:
            logging.exception(
                "Channel post processing failed: account=%s channel_id=%s post_id=%s",
                self.account_id, channel_id, post_id,
            )
            try:
                async with SessionFactory() as db:
                    failed_analysis = await db.scalar(select(ChannelAnalysis).where(
                        ChannelAnalysis.account_id == self.account_id,
                        ChannelAnalysis.channel_id == channel_id,
                        ChannelAnalysis.post_id == post_id,
                    ))
                    if failed_analysis and failed_analysis.publication_status == "publishing":
                        trace.set("channel_review")
                        failed_analysis.publication_error = f"{type(exc).__name__}: {str(exc)[:500]}"
                        await db.commit()
            except Exception:
                logging.exception("Could not save channel publication error: account=%s channel_id=%s post_id=%s", self.account_id, channel_id, post_id)
            await self.update_state(
                channel_id, post_id, status="retry",
                next_retry_at=_utcnow() + timedelta(minutes=5),
                last_error=f"{type(exc).__name__}: {str(exc)[:400]}",
            )
            if not trace.reason:
                trace.set("channel_retry", wait=300)
            await self.send_log(
                f"⚠️ Ошибка обработки публикации #{post_id} канала {channel_title}: "
                f"{type(exc).__name__}: {str(exc)[:400]}",
                category="errors",
            )
        finally:
            try:
                if lock_acquired:
                    await self._release_lock(lock_key, post_token)
            finally:
                self.active_posts.discard(key)
            if trace.reason:
                if trace.reason == "channel_cooldown":
                    trace.wait = await cooldown_remaining(
                        self.redis, redis_keys.channel_reply_cooldown(self.account_id, channel_id)
                    )
                await record_decision(self.redis, self.account_id, channel_id, post_id, trace)

    async def process_channel_learning(self, binding_id: int) -> None:
        started = None
        try:
            async with SessionFactory() as db:
                binding = await db.get(ChannelBinding, binding_id)
                account = await db.get(Account, binding.account_id) if binding else None
                if not binding or not account or binding.learning_status != "training":
                    return
                started = binding.learning_started_at
                if account.id != self.account_id:
                    return
                await authorized_agent(db, account, binding, started)
            prompt = await learn_channel_style(self.client, account=account, channel=binding)
            async with SessionFactory() as db:
                current = await db.get(ChannelBinding, binding_id, with_for_update=True)
                if (
                    not current or current.learning_status != "training"
                    or current.learning_started_at != started
                ):
                    return
                owner = await db.get(Account, self.account_id)
                await authorized_agent(db, owner, current, started)
                current.learning_prompt = prompt
                current.learning_status = "idle"
                current.learning_started_at = None
                current.learning_agent_id = current.learning_agent_url = None
                current.learning_completed_at = _utcnow()
                await db.commit()
            await self.send_log("Автообучение канала завершено: " + binding.title, category="learning")
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Channel learning failed for binding %s", binding_id)
            async with SessionFactory() as db:
                current = await db.get(ChannelBinding, binding_id, with_for_update=True)
                if (
                    current and current.learning_status == "training"
                    and current.learning_started_at == started
                ):
                    current.learning_status = "error"
                    current.learning_started_at = None
                    current.learning_agent_id = current.learning_agent_url = None
                    await db.commit()
                else:
                    # An operator cancelled the job or started a new one.
                    return
            await self.send_log(
                f"Ошибка автообучения канала #{binding_id}. Проверьте настройки ИИ и права на данные.",
                category="errors",
            )
        finally:
            self.active_channel_learning.discard(binding_id)

    async def handle_reply_to_our_channel_comment(self, event):
        """Route replies to account-authored messages in linked channel discussions into Chats."""
        message = event.message
        if (
            not event.is_group or not message or message.out
            or not (message.message or "").strip()
            or not getattr(message, "reply_to", None)
            or not int(message.sender_id or 0)
        ):
            return

        chat_id = int(event.chat_id)
        try:
            immediate_parent = await event.get_reply_message()
        except Exception:
            return
        if not immediate_parent:
            return

        try:
            sender = await event.get_sender()
            if getattr(sender, "bot", False):
                return
        except Exception:
            pass

        analysis = await self.find_published_comment_ancestor(
            chat_id, message, immediate_parent, getattr(event, "published_by_id", None)
        )

        async with SessionFactory() as db:
            account = await db.get(Account, self.account_id)
            if (
                not account or not account.enabled or account.manual_pause
                or int(message.sender_id or 0) == int(account.telegram_user_id or 0)
            ):
                return

            own_message = None
            if not analysis:
                own_message = await self.find_account_message_ancestor(
                    chat_id, message, immediate_parent, int(account.telegram_user_id or 0)
                )
                if not own_message:
                    return
                binding = await db.scalar(select(ChannelBinding).where(
                    ChannelBinding.account_id == self.account_id,
                    ChannelBinding.discussion_group_id == chat_id,
                ).limit(1))
            else:
                binding = await db.scalar(select(ChannelBinding).where(
                    ChannelBinding.account_id == self.account_id,
                    ChannelBinding.channel_id == int(analysis.channel_id),
                ))
            if not binding:
                return
            if binding.discussion_group_id is not None and int(binding.discussion_group_id) != chat_id:
                return
            if analysis and analysis.discussion_group_id is not None and int(analysis.discussion_group_id) != chat_id:
                return
            if not effective_channel_chat_replies_enabled(account, binding):
                logging.info(
                    "Channel discussion reply ignored by Chats-reply setting: "
                    "account=%s channel_id=%s group_id=%s message_id=%s",
                    self.account_id, int(binding.channel_id), chat_id, int(message.id),
                )
                return

            channel_title = (
                analysis.channel_title if analysis else binding.title
            ) or f"канал {binding.channel_id}"
            original_post = analysis.post_text[:2500] if analysis else ""
            own_message_text = (
                analysis.suggested_response[:1500]
                if analysis else (getattr(own_message, "message", "") or "")[:1500]
            )
            chat_context = (
                f"Контекст обсуждения канала «{channel_title}». "
                "Используй его только чтобы понять, на какое сообщение аккаунта отвечает собеседник. "
                "Дальше веди обычный диалог по настройкам раздела «Чаты».\n"
                + (f"Исходная публикация:\n{original_post}\n\n" if original_post else "")
                + f"Сообщение аккаунта, с которого начался диалог:\n{own_message_text}"
            )

        root_message_id = (
            int(analysis.published_comment_id) if analysis else int(own_message.id)
        )
        if self.route_chat_reply is None:
            logging.warning(
                "A reply to our channel message was detected but no chat router is configured: "
                "account=%s group_id=%s root_message_id=%s",
                self.account_id, chat_id, root_message_id,
            )
            return

        lock_key = f"aigopushtg:channel-to-chat:{self.account_id}:{chat_id}:{int(message.id)}"
        token = uuid4().hex
        if not await self.redis.set(lock_key, token, nx=True, ex=POST_LOCK_TTL):
            return
        try:
            logging.info(
                "Routing reply-chain to our channel comment into Chats pipeline: "
                "account=%s channel=%s group_id=%s root_message_id=%s message_id=%s",
                self.account_id, channel_title, chat_id, root_message_id, int(message.id),
            )
            await self.route_chat_reply(
                event, channel_title, chat_context, channel_id=int(binding.channel_id)
            )
            await self.redis.eval(redis_keys.CAS_EXPIRE, 1, lock_key, token, 365 * 24 * 3600)
        except asyncio.CancelledError:
            await self._release_lock(lock_key, token)
            raise
        except Exception:
            await self._release_lock(lock_key, token)
            logging.exception(
                "Could not route channel-discussion reply into Chats pipeline: account=%s group_id=%s message_id=%s",
                self.account_id, chat_id, int(message.id),
            )

    def _schedule_post(self, entity, channel_id, title, message, *, recovering: bool) -> bool:
        """Bound queued tasks as well as running ones. History catches a burst on the next pass."""
        key = (int(channel_id), int(message.id))
        if key in self.pending_posts or key in self.active_posts:
            return False
        if len(self.pending_posts) >= MAX_PENDING_POSTS:
            return False
        self.pending_posts.add(key)

        async def run():
            try:
                async with self.post_slots:
                    await self.process_post(
                        entity, *key, message.message or "", title,
                        post_message=message, recovering=recovering,
                    )
            finally:
                self.pending_posts.discard(key)

        self.spawn(run())
        return True

    async def handle(self, event):
        message = event.message
        if not message or not has_channel_post_content(message.message, message):
            return
        if not event.is_channel or event.is_group:
            return
        self._schedule_post(
            event.chat, int(event.chat_id), getattr(event.chat, "title", "") or "Канал",
            message, recovering=False,
        )

    def _due_filters(self, binding, now):
        return (
            ChannelPostState.account_id == self.account_id,
            ChannelPostState.channel_id == binding.channel_id,
            or_(
                ChannelPostState.next_retry_at.is_(None),
                ChannelPostState.next_retry_at <= now,
            ),
            or_(
                ChannelPostState.status.in_(("retry", "waiting", "queued")),
                and_(
                    ChannelPostState.status == "processing",
                    ChannelPostState.updated_at <= now - timedelta(minutes=PROCESSING_STALE_MINUTES),
                ),
            ),
        )

    async def _retire_expired_posts(self, binding, post_ids, now):
        """Close expired/deleted work without sending it or requesting AI analysis."""
        if not post_ids:
            return
        async with SessionFactory() as db:
            rows = (await db.scalars(select(ChannelPostState).where(
                *self._due_filters(binding, now), ChannelPostState.post_id.in_(post_ids)
            ).with_for_update(skip_locked=True))).all()
            if not rows:
                return
            for state in rows:
                state.status = "done"
                state.next_retry_at = None
                state.updated_at = now
                state.last_error = "post expired, predates activation or is unavailable"
            analyses = (await db.scalars(select(ChannelAnalysis).where(
                ChannelAnalysis.account_id == self.account_id,
                ChannelAnalysis.channel_id == binding.channel_id,
                ChannelAnalysis.post_id.in_([r.post_id for r in rows]),
                ChannelAnalysis.publication_status.in_(("pending", "approved", "publishing")),
            ).with_for_update())).all()
            for row in analyses:
                row.publication_status = (
                    "needs_review" if row.publication_status == "publishing" else "skipped_policy"
                )
            await db.commit()

    async def _recover_due(self, binding, entity, now, account=None):
        """The durable retry queue is independent of Telegram's recent-history window."""
        async with SessionFactory() as db:
            due_rows = (await db.execute(select(
                ChannelPostState.post_id, ChannelPostState.status, ChannelPostState.next_retry_at
            ).where(
                *self._due_filters(binding, now)
            ).order_by(
                ChannelPostState.next_retry_at.asc().nullsfirst(), ChannelPostState.id
            ).limit(RECOVERY_DUE_BATCH))).all()
        if not due_rows:
            return
        # A long wait chosen by the operator is not downtime. Only grant this
        # exception to on-time comment checks, never to stale retries.
        due = {
            post_id: status == "waiting" and when is not None
            and as_utc(when) >= now - MAX_RECOVERY_AGE
            for post_id, status, when in due_rows
        }
        messages = await self.client.get_messages(entity, ids=list(due))
        expired = set(due)
        for message in messages:
            if not message or not has_channel_post_content(message.message, message):
                continue
            recovering = not due[int(message.id)]
            if account and not schedule_open(account, as_utc(message.date)):
                continue
            if not post_is_current(
                message.date, binding.activated_at or binding.created_at, now, recovering=recovering
            ):
                continue
            expired.discard(int(message.id))
            self._schedule_post(
                entity, binding.channel_id, binding.title, message, recovering=recovering
            )
        await self._retire_expired_posts(binding, expired, now)

    async def _recover_recent(self, binding, entity, now, account=None):
        """Only discover unseen posts. Already queued work goes through _recover_due."""
        candidates = {}
        async for message in self.client.iter_messages(entity, limit=RECOVERY_SCAN_LIMIT):
            if not post_is_current(
                message.date, binding.activated_at or binding.created_at, now, recovering=True
            ):
                # Telegram history is newest first.
                if message.date:
                    break
                continue
            if account and not schedule_open(account, as_utc(message.date)):
                continue
            if has_channel_post_content(message.message, message):
                candidates[int(message.id)] = message
        if not candidates:
            return
        async with SessionFactory() as db:
            seen = (await db.execute(select(
                ChannelPostState.post_id, ChannelPostState.status, ChannelPostState.last_error
            ).where(
                ChannelPostState.account_id == self.account_id,
                ChannelPostState.channel_id == binding.channel_id,
                ChannelPostState.post_id.in_(list(candidates)),
            ))).all()
        for post_id, status, error in seen:
            if status == "done" and is_legacy_comment_threshold_skip(error):
                # Old releases wrote a permanent marker. Never erase a live owner's lock.
                key = redis_keys.channel_post(self.account_id, binding.channel_id, post_id)
                await self._release_lock(key, "done")
            else:
                candidates.pop(post_id, None)
        scheduled = 0
        for message in candidates.values():
            if self._schedule_post(
                entity, binding.channel_id, binding.title, message, recovering=True
            ):
                scheduled += 1
            if scheduled >= RECOVERY_NEW_BATCH or len(self.pending_posts) >= MAX_PENDING_POSTS:
                break

    async def _discover_discussion(self, binding, entity) -> None:
        # A recent post can have comments disabled. Try several posts and
        # keep searching when Telegram reports MSG_ID_INVALID for one thread.
        async for recent_post in self.client.iter_messages(entity, limit=10):
            if not has_channel_post_content(recent_post.message, recent_post):
                continue
            try:
                logging.info(
                    "Discussion discovery started: account=%s channel_id=%s post_id=%s",
                    self.account_id, int(binding.channel_id), int(recent_post.id),
                )
                discussion = await self.client(GetDiscussionMessageRequest(
                    peer=entity, msg_id=int(recent_post.id)
                ))
            except MsgIdInvalidError:
                logging.debug(
                    "No discussion thread for channel post; checking an older post: "
                    "account=%s channel_id=%s post_id=%s",
                    self.account_id, int(binding.channel_id), int(recent_post.id),
                )
                continue
            except FloodWaitError as exc:
                logging.warning(
                    "Discussion discovery FloodWait: account=%s channel_id=%s wait=%ss",
                    self.account_id, int(binding.channel_id), int(getattr(exc, "seconds", 0)),
                )
                break
            except Exception as exc:
                logging.exception(
                    "Discussion discovery failed: account=%s channel_id=%s post_id=%s "
                    "error_type=%s error=%s",
                    self.account_id, int(binding.channel_id), int(recent_post.id),
                    type(exc).__name__, exc,
                )
                continue

            group = next((
                chat for chat in getattr(discussion, "chats", [])
                if getattr(chat, "megagroup", False)
            ), None)
            if not group:
                continue
            await self.register_discussion_group(int(binding.channel_id), group)
            logging.info(
                "Discussion discovery succeeded: account=%s channel_id=%s post_id=%s "
                "group_id=%s group_peer_id=%s",
                self.account_id, int(binding.channel_id), int(recent_post.id),
                int(group.id), int(utils.get_peer_id(group)),
            )
            break

    async def _recover_binding(self, binding, account) -> None:
        """Revisit individual posts and, when enabled, replies to past comments."""
        new_posts = binding.enabled and binding.reply_enabled
        dialogs = effective_channel_chat_replies_enabled(account, binding)
        if not new_posts and not dialogs:
            return
        entity = await self.client.get_entity(binding.channel_id)
        if dialogs and binding.id not in self.active_reply_polls:
            self.spawn(self.poll_published_comment_replies(binding, entity))
        if new_posts:
            now = _utcnow()
            await self._recover_due(binding, entity, now, account)
            if not binding.discussion_group_id:
                await self._discover_discussion(binding, entity)
            if len(self.pending_posts) < MAX_PENDING_POSTS:
                await self._recover_recent(binding, entity, now, account)

    async def _start_pending_channel_learning(self) -> None:
        """Start the style collector for channels whose learning is queued."""
        if self.active_channel_learning:
            return
        async with SessionFactory() as db:
            training_bindings = list((await db.scalars(select(ChannelBinding).where(
                ChannelBinding.account_id == self.account_id,
                ChannelBinding.learning_status == "training",
            ).order_by(ChannelBinding.learning_started_at).limit(1))).all())
        for learning_binding in training_bindings:
            if learning_binding.id not in self.active_channel_learning:
                self.active_channel_learning.add(learning_binding.id)
                self.spawn(self.process_channel_learning(learning_binding.id))

    async def recovery_loop(self):
        """Revisit recent channel history to recover missed events and due retries."""
        while True:
            if not self.client.is_connected():
                return
            try:
                await self._start_pending_channel_learning()
                async with SessionFactory() as db:
                    account = await db.get(Account, self.account_id)
                    bindings = []
                    if (
                        account and account.enabled and not account.manual_pause and schedule_open(account)
                        and account.ai_enabled and account.ai_agent_id and await global_ai_enabled(db)
                    ):
                        has_threads = select(ChannelAnalysis.id).where(
                            ChannelAnalysis.account_id == self.account_id,
                            ChannelAnalysis.channel_id == ChannelBinding.channel_id,
                            ChannelAnalysis.publication_status == "published",
                        ).exists()
                        bindings = (await db.scalars(select(ChannelBinding).where(
                            ChannelBinding.account_id == self.account_id,
                            or_(ChannelBinding.enabled.is_(True), has_threads),
                        ))).all()

                for binding in bindings:
                    if binding.enabled and binding.discussion_group_id:
                        self.discussion_channels[int(binding.discussion_group_id)] = int(binding.channel_id)
                    try:
                        await self._recover_binding(binding, account)
                    except Exception:
                        logging.exception(
                            "Channel recovery scan failed for account %s channel %s",
                            self.account_id, binding.channel_id,
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Channel recovery loop failed for account %s", self.account_id)
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)


def install_channel_monitor(
    client, account_id, redis, send_log, route_chat_reply
) -> ChannelMonitor:
    """Create the account's channel monitor, register it and start recovery."""
    monitor = ChannelMonitor(client, account_id, redis, send_log, route_chat_reply)
    monitor.install()
    return monitor
