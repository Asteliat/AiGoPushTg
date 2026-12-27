"""The panel fixture backs real aiogram handlers and the worker with in-memory SQLite."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import CallbackQuery
from telethon.tl.types import InputPeerChannel, InputPeerUser, PeerChannel

from app.bot.core import NAV_BACK, NAV_CANCEL, Flow, router
from app.bot.screens import drafts as ui
from app.services import analytics
from app.services.channels import publication_context
from app.services.drafts import (
    DraftError, act_on_draft, fingerprint, get_draft, list_drafts, new_draft, save_draft,
)
from app.storage.models import (
    Account, AIAgent, AppSetting, ChannelAnalysis, ChannelBinding, ChatBinding, ReplyDraft, TriggerRule, utcnow,
)
from app.workers import draft_dispatcher as dispatcher, redis_keys
from app.workers.reply_pipeline import on_message
from tests.fakes import FakeEvent, FakeMessage, FakeRedis
from tests.test_worker_triggers import make_rule

pytest_plugins = ("tests.test_bot_flows",)
pytestmark = pytest.mark.asyncio

INPUT = "цена?"
ANSWER = "Попробуйте **это** [без форматирования](https://example.test/)"
CHANNEL = -1000000000111
GROUP = -1000000000222


async def setup_worker(*, trigger=False, channel=False):
    async with ui.SessionFactory() as db:
        account = await db.get(Account, 1)
        account.ai_enabled = True
        account.ai_agent_id = 1
        db.add(AppSetting(key="ai_global_enabled", value="true"))
        db.add(ChatBinding(id=1, account_id=1, chat_id=42, peer_type="user", enabled=True))
        if trigger:
            db.add(make_rule())
        await db.commit()
    original = SimpleNamespace(
        chat_id=CHANNEL if channel else 42, id=12, message=INPUT, out=False, photo=None, date=utcnow(),
    )
    client = AsyncMock()
    client.is_connected = Mock(return_value=True)
    client.get_messages.return_value = original
    client.get_input_entity.side_effect = lambda peer: (
        InputPeerChannel(peer.channel_id, 5) if isinstance(peer, PeerChannel) else InputPeerUser(peer.user_id, 5)
    )
    client.send_message.return_value = SimpleNamespace(id=900)
    client.return_value = SimpleNamespace(messages=[SimpleNamespace(id=123, peer_id=PeerChannel(222))])
    worker = SimpleNamespace(
        clients={1: client}, account_snapshot={1: account}, session_lease_tokens={1: "mine"},
        redis=FakeRedis(), send_log=AsyncMock(return_value=False), cfg=SimpleNamespace(),
    )
    await worker.redis.set(redis_keys.session_lease(1), "mine")
    if channel:
        async with ui.SessionFactory() as db:
            binding = await db.get(ChannelBinding, 1)
            binding.channel_id = CHANNEL
            binding.discussion_group_id = GROUP
            binding.enabled = binding.reply_enabled = True
            agent = await db.get(AIAgent, 1)
            db.add(ChannelAnalysis(
                account_id=1, channel_id=CHANNEL, post_id=12, post_text=INPUT, publication_status="manual",
                publication_context=publication_context(account, binding, agent), discussion_group_id=GROUP,
            ))
            await save_draft(db, new_draft(
                aid=1, kind="channel", chat_id=CHANNEL, message_id=12, source=INPUT, text=ANSWER,
                context=fingerprint(account, agent, binding), peer_id=GROUP, reply_to=123, post_date=original.date,
            ))
    else:
        event = FakeEvent(FakeMessage(INPUT, message_id=12, sender_id=42), chat_id=42,
                          is_group=False, is_private=True, client=client)
        await on_message(
            event, aid=1, labels={42: "Client"}, worker=worker, session_factory=ui.SessionFactory,
            generate=AsyncMock(return_value=SimpleNamespace(proposed_text=ANSWER)),
        )
        assert not event.replies and not client.send_message.called
        assert INPUT not in repr(worker.send_log.await_args) and ANSWER not in repr(worker.send_log.await_args)
    async with ui.SessionFactory() as db:
        item = await get_draft(db, 1)
        assert item["kind"] == ("channel" if channel else "trigger" if trigger else "chat")
        assert item["status"] == "pending" and item["text"] == ANSWER and item["source"] == INPUT
    return worker


async def act(action="approve", version=1, **kwargs):
    async with ui.SessionFactory() as db:
        return await act_on_draft(db, 1, action=action, version=version, **kwargs)


async def dispatch(worker):
    return await dispatcher.dispatch_one(worker, session_factory=ui.SessionFactory)


@pytest.mark.parametrize("kind", ["chat", "trigger", "channel"])
async def test_manual_approval_only_sends_once_on_leased_worker(panel, kind, monkeypatch):
    from collections import Counter

    monkeypatch.setattr(analytics, "pending", Counter())
    worker = await setup_worker(trigger=kind == "trigger", channel=kind == "channel")
    sent = worker.clients[1].send_message
    assert (await act())["status"] == "queued"
    with pytest.raises(DraftError):
        await act()
    sent.assert_not_awaited()
    assert await dispatch(worker)
    assert not await dispatch(worker)
    peer = InputPeerChannel(222, 5) if kind == "channel" else InputPeerUser(42, 5)
    sent.assert_awaited_once_with(
        peer, ANSWER, reply_to=123 if kind == "channel" else 12, parse_mode=None, link_preview=False,
    )
    async with ui.SessionFactory() as db:
        assert await get_draft(db, 1) is None
        row = await db.get(ReplyDraft, 1)
        assert row.status == "sent" and not row.source and not row.text and not row.context
        if kind == "channel":
            analysis = await db.get(ChannelAnalysis, 1)
            assert analysis.published_comment_id == 900 and analysis.publication_status == "published"
    reason = "channel_published" if kind == "channel" else "sent"
    assert reason in repr(worker.redis.streams)
    assert sum(count for key, count in analytics.pending.items() if key[2] == 1 and key[-1] == reason) == 1


@pytest.mark.parametrize("changed", [
    "pause", "disabled", "global", "agent", "mode", "session", "binding", "chat", "message", "peer",
    "lost_lease", "rule", "discussion", "root", "post_expired", "channel_mode",
])
async def test_revalidate_before_send(panel, changed):
    worker = await setup_worker(
        trigger=changed == "rule", channel=changed in {"discussion", "root", "post_expired", "channel_mode"},
    )
    client = worker.clients[1]
    await act()
    async with ui.SessionFactory() as db:
        account = await db.get(Account, 1)
        if changed == "pause":
            account.manual_pause = True
        elif changed == "disabled":
            account.enabled = False
        elif changed == "agent":
            (await db.get(AIAgent, 1)).model = "updated"
        elif changed == "session":
            account.session_path += ".new"
        elif changed == "global":
            (await db.get(AppSetting, "ai_global_enabled")).value = "false"
        elif changed == "mode":
            account.reply_mode = "automatic"
        elif changed == "binding":
            (await db.get(ChatBinding, 1)).id = 77
        elif changed == "chat":
            (await db.get(ChatBinding, 1)).chat_id = 43
        elif changed == "message":
            client.get_messages.return_value.message = "edited"
        elif changed == "peer":
            client.get_input_entity.side_effect = lambda peer: InputPeerUser(43, 5)
        elif changed == "lost_lease":
            await worker.redis.set(redis_keys.session_lease(1), "other")
        elif changed == "rule":
            (await db.get(TriggerRule, 11)).response_instructions = "updated"
        elif changed == "discussion":
            (await db.get(ChannelBinding, 1)).discussion_group_id = -777
        elif changed == "root":
            client.return_value.messages[0].id = 888
        elif changed == "channel_mode":
            account.channel_reply_mode = "automatic"
        elif changed == "post_expired":
            client.get_messages.return_value.date -= timedelta(hours=2)
        await db.commit()
    assert await dispatch(worker)
    client.send_message.assert_not_awaited()
    async with ui.SessionFactory() as db:
        row = await db.get(ReplyDraft, 1)
        assert row.status == "cancelled" and not row.text and not row.source


async def test_pause_between_telegram_read_and_send(panel):
    worker = await setup_worker()
    await act()
    client = worker.clients[1]

    async def concurrent_update(peer, *, ids):
        async with ui.SessionFactory() as db:
            (await db.get(Account, 1)).manual_pause = True
            await db.commit()
        return client.get_messages.return_value

    client.get_messages.side_effect = concurrent_update
    assert await dispatch(worker)
    client.send_message.assert_not_awaited()


@pytest.mark.parametrize("kind", ["chat", "trigger", "channel"])
@pytest.mark.parametrize("action", ["approve", "regenerate"])
async def test_manual_drafts_require_explicit_reapproval_after_quiet_hours(panel, monkeypatch, kind, action):
    from tests.test_reply_schedule import closed

    worker = await setup_worker(trigger=kind == "trigger", channel=kind == "channel")
    generate = AsyncMock()
    monkeypatch.setattr(dispatcher, "generate_response", generate)
    monkeypatch.setattr(dispatcher, "generate_channel_decision", generate)
    await act(action)
    async with ui.SessionFactory() as db:
        (await db.get(Account, 1)).schedule = closed()
        await db.commit()
    assert await dispatch(worker)
    generate.assert_not_awaited()
    worker.clients[1].send_message.assert_not_awaited()
    async with ui.SessionFactory() as db:
        item = await get_draft(db, 1)
        assert item["status"] == "pending" and "Нерабочее время" in item["error"]
        (await db.get(Account, 1)).schedule = None
        await db.commit()
    assert not await dispatch(worker)
    await act("approve", item["version"])
    assert await dispatch(worker)
    worker.clients[1].send_message.assert_awaited_once()


async def test_rejected_draft_cannot_be_recreated_by_redelivery(panel):
    worker = await setup_worker()
    await act("reject")
    event = FakeEvent(FakeMessage(INPUT, message_id=12, sender_id=42), chat_id=42,
                      is_group=False, is_private=True, client=worker.clients[1])
    generate = AsyncMock()
    await on_message(event, aid=1, labels={42: "Client"}, worker=worker,
                     session_factory=ui.SessionFactory, generate=generate)
    generate.assert_not_awaited()
    async with ui.SessionFactory() as db:
        assert not await get_draft(db, 1)


@pytest.mark.parametrize("crash", [False, True])
async def test_ambiguous_send_never_retried_even_after_restart(panel, crash):
    worker = await setup_worker()
    await act()
    if crash:
        async with ui.SessionFactory() as db:
            row = await db.get(ReplyDraft, 1)
            row.status = "sending"
            row.claimed_at = utcnow() - timedelta(minutes=10)
            await db.commit()
        await dispatcher.sweep_drafts(session_factory=ui.SessionFactory)
    else:
        worker.clients[1].send_message.side_effect = TimeoutError()
        assert await dispatch(worker)
    assert not await dispatch(worker)
    async with ui.SessionFactory() as db:
        item = await get_draft(db, 1)
        assert item["status"] == "uncertain" and not item["source"] and not item["text"]
    for action in ("approve", "regenerate", "edit"):
        with pytest.raises(DraftError):
            await act(action, item["version"], text="another")
    await act("reject", item["version"])
    assert not await dispatch(worker)
    assert worker.clients[1].send_message.await_count == int(not crash)


@pytest.mark.parametrize("kind", ["chat", "trigger", "channel"])
async def test_regeneration_requires_new_approval(panel, monkeypatch, kind):
    worker = await setup_worker(trigger=kind == "trigger", channel=kind == "channel")
    generate = AsyncMock(return_value=SimpleNamespace(proposed_text="Updated", should_reply=True, response="Updated"))
    monkeypatch.setattr(dispatcher, "generate_response", generate)
    monkeypatch.setattr(dispatcher, "generate_channel_decision", generate)
    monkeypatch.setattr(dispatcher, "fetch_discussion_comments", AsyncMock(return_value=([], "")))
    assert (await act("regenerate"))["status"] == "regenerating"
    generate.assert_not_awaited()
    assert await dispatch(worker)
    generate.assert_awaited_once()
    if kind == "trigger":
        assert "Отвечай вежливо" in generate.await_args.kwargs["additional_instructions"]
    async with ui.SessionFactory() as db:
        item = await get_draft(db, 1)
        assert item["status"] == "pending" and item["text"] == "Updated"
    with pytest.raises(DraftError):
        await act()
    worker.clients[1].send_message.assert_not_awaited()
    await act("approve", item["version"])
    await dispatch(worker)
    assert worker.clients[1].send_message.await_args.args[1] == "Updated"


async def test_queue_expires_and_hides_content_even_before_cleanup(panel):
    worker = await setup_worker()
    await act()
    async with ui.SessionFactory() as db:
        row = await db.get(ReplyDraft, 1)
        row.expires_at = utcnow() - timedelta(seconds=1)
        await db.commit()
        assert not await get_draft(db, 1)
        assert (await list_drafts(db))["total"] == 0
    with pytest.raises(DraftError):
        await act()
    assert not await dispatch(worker)
    await dispatcher.sweep_drafts(session_factory=ui.SessionFactory)
    async with ui.SessionFactory() as db:
        row = await db.get(ReplyDraft, 1)
        assert row.status == "expired" and not row.text and not row.source


@pytest.mark.parametrize("purpose", ["chat", "trigger", "channel_analysis"])
async def test_regeneration_routes_through_budget_gate(panel, monkeypatch, purpose):
    from app.ai import provider
    from app.services import channels
    from app.services.budgets import BudgetExceeded

    channel = purpose == "channel_analysis"
    worker = await setup_worker(trigger=purpose == "trigger", channel=channel)
    async with ui.SessionFactory() as db:
        (await db.get(AIAgent, 1)).api_key = "fixture"
        await db.commit()
    model = AsyncMock()
    monkeypatch.setattr(provider, "AsyncOpenAI", lambda **kwargs: model)
    monkeypatch.setattr(channels, "AsyncOpenAI", lambda **kwargs: model)
    monkeypatch.setattr(dispatcher, "fetch_discussion_comments", AsyncMock(return_value=([], "")))
    gate = AsyncMock(side_effect=BudgetExceeded("limit"))
    monkeypatch.setattr(provider, "metered_request", gate)
    await act("regenerate")
    assert await dispatch(worker)
    gate.assert_awaited_once()
    args = gate.await_args.kwargs
    assert args["account_id"] == args["agent_id"] == 1 and args["purpose"] == purpose
    model.chat.completions.create.assert_not_awaited()
    worker.clients[1].send_message.assert_not_awaited()
    async with ui.SessionFactory() as db:
        item = await get_draft(db, 1)
        assert item["text"] == ANSWER and item["status"] == "pending" and item["error"]


async def test_panel_edit_cancel_stale_buttons_and_approval(panel):
    worker = await setup_worker()
    await panel.press(ui.HOME, "draft:view:1", "draft:edit:1:1", NAV_CANCEL)
    assert ANSWER in panel.text and INPUT in panel.text
    await panel.press("draft:edit:1:1")
    assert await panel.state.get_state() == Flow.draft_edit.state
    await panel.enter("  ")
    assert "4096" in panel.text
    await panel.enter("**Edited**")
    assert "**Edited**" in panel.text and not await panel.state.get_data()
    with pytest.raises(DraftError):
        await act("approve", 1)
    await panel.press("draft:approve:1:2")
    assert "В очереди" in panel.text
    assert not worker.clients[1].send_message.called
    assert await dispatch(worker)
    assert worker.clients[1].send_message.await_args.args[1] == "**Edited**"


async def test_filters_long_text_and_rejection(panel):
    await setup_worker()
    async with ui.SessionFactory() as db:
        for i in range(10):
            db.add(new_draft(
                aid=2, kind="trigger", chat_id=7, message_id=i, source="Input", text="Response",
                context="test", reply_to=i,
            ))
        await db.commit()
        result = await list_drafts(db, kind="chat")
        assert result["total"] == 1 and result["counts"] == {"chat": 1, "trigger": 10, "channel": 0}
    await panel.press(ui.HOME, "draft:list:0:all:1", "draft:accounts:all:0", "draft:list:1:all:0")
    assert "draft:view:1" in panel.buttons and "draft:view:2" not in panel.buttons
    await panel.press("draft:list:1:chat:0", "draft:view:1", "draft:edit:1:1")
    await panel.enter("x" * 4096)
    assert "draft:approve:1:2" not in panel.buttons and len(panel.text) <= 4096
    await panel.press("draft:view:1:2:1")
    assert "draft:approve:1:2" in panel.buttons and len(panel.text) <= 4096
    await panel.press("draft:reject:1:2", NAV_BACK)
    assert "пусто" in panel.text
    async with ui.SessionFactory() as db:
        row = await db.get(ReplyDraft, 1)
        assert row.status == "rejected" and not row.source and not row.text


async def test_private_admin_only(panel, monkeypatch):
    factory = Mock(side_effect=AssertionError("unauthorized database access"))
    monkeypatch.setattr(ui, "SessionFactory", factory)
    for msg, user in (
        (panel.message, panel.user.model_copy(update={"id": 8})),
        (panel.message.model_copy(update={"chat": panel.message.chat.model_copy(update={"type": "group"})}), panel.user),
    ):
        query = CallbackQuery(id="1", from_user=user, chat_instance="test", data=ui.HOME, message=msg).as_(panel)
        await router.callback_query.trigger(query, state=panel.state)
    factory.assert_not_called()
