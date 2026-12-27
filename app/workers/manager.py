"""Reconcile database settings without waiting on individual Telegram accounts."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from telethon.errors import FloodWaitError

from app.services.learning_access import reset_learning
from app.storage.db import SessionFactory
from app.storage.models import Account, ChatBinding
from app.workers import redis_keys
from app.workers.account_status import set_connection_status
from app.workers.dialogs_sync import sync_account_dialogs
from app.workers.learning import finalize_learning_buffer, run_learning
from app.workers.lease import release_session_lease, schedule_reconnect

_LEARNING_STATUSES = frozenset({"training", "stopping"})
_DISCOVERY_INTERVAL = timedelta(minutes=5)
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)
_MANAGER_INTERVAL = 10
_HEARTBEAT_TTL = 60


async def manager_loop(worker, connector, *, session_factory=SessionFactory) -> None:
    """Only a successful reconciliation refreshes the readiness signal."""
    while True:
        try:
            await manager_iteration(worker, connector, session_factory=session_factory)
            await worker.redis.set(redis_keys.WORKER_HEARTBEAT, "ok", ex=_HEARTBEAT_TTL)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Account manager iteration failed")
        await asyncio.sleep(_MANAGER_INTERVAL)


async def _connect(worker, connector, account):
    try:
        async with worker.connection_slots:
            await connector.connect(account)
    except Exception:
        logging.exception("Connection task failed for account %s", account.id)
        schedule_reconnect(worker, account.id)


async def _discover(worker, aid, client, labels):
    try:
        async with worker.discovery_slots:
            refreshed = await sync_account_dialogs(
                client, aid, last_discovery=worker.last_discovery
            )
        if worker.clients.get(aid) is client:
            # Handlers share this dict. Replace its contents without yielding.
            labels.clear()
            labels.update(refreshed)
            worker.discovery_after.pop(aid, None)
    except FloodWaitError as exc:
        wait = max(1, int(exc.seconds)) + 1
        worker.discovery_after[aid] = datetime.now(timezone.utc) + timedelta(seconds=wait)
        logging.warning("Dialog discovery paused, account=%s seconds=%s", aid, wait)
    except Exception:
        logging.exception("Discovery task failed for account %s", aid)


async def _cancel(*tasks):
    pending = [task for task in tasks if task is not None]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _config_changed(previous, current):
    return previous and current and (
        previous.proxy_config_encrypted != current.proxy_config_encrypted
        or previous.session_path != current.session_path
    )


async def _stop_account(worker, aid, account):
    await _cancel(
        worker.discovery_tasks.pop(aid, None),
        worker.learning_tasks.pop(aid, None),
        worker.tasks.pop(aid, None),
    )
    monitor = worker.monitors.pop(aid, None)
    if monitor is not None:
        await monitor.cancel_background_tasks()
    client = worker.clients.get(aid)
    if client and client.is_connected():
        await client.disconnect()
    await release_session_lease(worker, aid)
    worker.clients.pop(aid, None)
    worker.watched.pop(aid, None)
    worker.account_snapshot.pop(aid, None)
    worker.last_discovery.pop(aid, None)
    status = (
        "paused"
        if account and account.manual_pause
        else ("disconnected" if not account or not account.enabled else "error")
    )
    await set_connection_status(aid, status)


async def _finalize_offline(worker, account, key):
    guard = f"{key}:finalize"
    token = secrets.token_urlsafe(18)
    try:
        if not await worker.redis.set(guard, token, nx=True, ex=3600):
            return
        try:
            if await worker.redis.exists(redis_keys.session_lease(account.id)):
                # An active collector on another worker owns this account.
                return
            await finalize_learning_buffer(
                redis=worker.redis,
                send_log=worker.send_log,
                aid=account.id,
                key=key,
                sample_limit=min(1000, max(500, account.learning_limit)),
            )
        finally:
            await worker.redis.eval(redis_keys.CAS_DELETE, 1, guard, token)
    except Exception:
        logging.exception("Offline learning finalization failed for account %s", account.id)


async def manager_iteration(worker, connector, *, session_factory=SessionFactory, now=None) -> None:
    """Reconcile the accounts in the database with the clients of this worker."""
    now = now or datetime.now(timezone.utc)
    async with session_factory() as db:
        all_accounts = list((await db.scalars(select(Account))).all())
        bindings = list(
            (await db.scalars(select(ChatBinding).where(ChatBinding.enabled.is_(True)))).all()
        )
    all_by_id = {account.id: account for account in all_accounts}
    active = {a.id: a for a in all_accounts if a.enabled and not a.manual_pause}

    for aid, opening in list(worker.connection_tasks.items()):
        changed = _config_changed(worker.account_snapshot.get(aid), active.get(aid))
        if not opening.done() and aid in active and not changed:
            continue
        await _cancel(opening)
        worker.connection_tasks.pop(aid, None)
        if aid not in worker.clients:
            worker.account_snapshot.pop(aid, None)
            if aid not in active and (account := all_by_id.get(aid)):
                await set_connection_status(aid, "paused" if account.manual_pause else "disconnected")

    for aid in list(worker.clients):
        stopped = any(
            task is not None and task.done()
            for task in (worker.tasks.get(aid), worker.session_lease_tasks.get(aid))
        )
        account = all_by_id.get(aid)
        changed = _config_changed(worker.account_snapshot.get(aid), account)
        if stopped and aid in active and not changed:
            schedule_reconnect(worker, aid)
        if stopped or aid not in active or changed:
            await _stop_account(worker, aid, account)

    for account in all_accounts:
        aid = account.id
        if (
            account.learning_status not in _LEARNING_STATUSES
            or aid in worker.clients
            or aid in worker.connection_tasks
        ):
            continue
        expires = account.learning_ends_at
        if expires and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        started = account.learning_started_at
        if account.learning_status != "stopping" and started and expires and now < expires:
            continue
        # A detached collector owns this expired job until it writes the result.
        # Starting a client here could start a second collector for the same job.
        active.pop(aid, None)
        if started:
            learning = worker.learning_tasks.get(aid)
            if learning is None or learning.done():
                key = redis_keys.learning_buffer(aid, int(started.timestamp() * 1_000_000))
                worker.learning_tasks[aid] = asyncio.create_task(_finalize_offline(worker, account, key))
        else:
            async with session_factory() as cleanup_db:
                current = await cleanup_db.get(Account, aid)
                if current and current.learning_started_at is None:
                    reset_learning(current)
                    await cleanup_db.commit()

    by_account = defaultdict(dict)
    for binding in bindings:
        by_account[binding.account_id][binding.chat_id] = binding.title
    for aid, account in active.items():
        if aid not in worker.clients:
            if aid not in worker.connection_tasks and now >= worker.reconnect_after.get(aid, _EPOCH):
                worker.account_snapshot[aid] = account
                worker.connection_tasks[aid] = asyncio.create_task(_connect(worker, connector, account))
            continue
        client = worker.clients[aid]
        labels = worker.watched.setdefault(aid, {})
        labels.clear()
        labels.update(by_account[aid])
        discovery = worker.discovery_tasks.get(aid)
        if (
            (discovery is None or discovery.done())
            and now >= worker.discovery_after.get(aid, _EPOCH)
            and now - worker.last_discovery.get(aid, _EPOCH) >= _DISCOVERY_INTERVAL
        ):
            worker.discovery_tasks[aid] = asyncio.create_task(_discover(worker, aid, client, labels))
        if client.is_connected() and account.connection_status != "connected":
            await set_connection_status(aid, "connected")
        if account.learning_status in _LEARNING_STATUSES:
            learning = worker.learning_tasks.get(aid)
            if learning is None or learning.done():
                worker.learning_tasks[aid] = asyncio.create_task(
                    run_learning(
                        redis=worker.redis,
                        send_log=worker.send_log,
                        aid=aid,
                        client=client,
                    )
                )
