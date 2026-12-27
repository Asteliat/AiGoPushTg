"""Session leases: only one worker may drive one Telegram session at a time.

The lease is a Redis key whose value is ``"<worker instance>|<random token>"``. It is
renewed by a background task, released only by its owner (compare-and-delete), and a
lost lease disconnects the client so the session is not used by two processes.
"""
from __future__ import annotations

import asyncio
import logging

from app.workers import redis_keys
from app.workers.reconnect import reconnect_at
from app.workers.state import WorkerState

_logger = logging.getLogger(__name__)


def lease_owner(value: object) -> str:
    """Worker instance that owns a lease value, for diagnostics."""
    text = str(value or "")
    return text.split("|", 1)[0] if "|" in text else "unknown/legacy-worker"


def schedule_reconnect(worker: WorkerState, account_id: int) -> None:
    """Count a failed connection and set the next attempt time with backoff."""
    failures = worker.reconnect_failures.get(account_id, 0) + 1
    worker.reconnect_failures[account_id] = failures
    worker.reconnect_after[account_id] = reconnect_at(failures)
    _logger.warning(
        "Telegram account %s reconnect scheduled (attempt %s)", account_id, failures
    )


async def maintain_session_lease(
    worker: WorkerState, account_id: int, token: str, client, *, acquired_at: float | None = None
) -> None:
    """Disconnect before the last confirmed TTL runs out, including network partitions."""
    key = redis_keys.session_lease(account_id)
    loop = asyncio.get_running_loop()
    # Measure from the start of SET/EVAL, not from a possibly delayed response.
    # Leave 10% of the TTL for shutting down the Telethon client.
    safe_window = redis_keys.SESSION_LEASE_TTL_SECONDS * 0.9
    deadline = (loop.time() if acquired_at is None else acquired_at) + safe_window
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(redis_keys.SESSION_LEASE_RENEW_SECONDS, remaining))
        started = loop.time()
        if started >= deadline:
            break
        try:
            async with asyncio.timeout_at(min(deadline, started + 5)):
                renewed = await worker.redis.eval(
                    redis_keys.CAS_EXPIRE,
                    1,
                    key,
                    token,
                    redis_keys.SESSION_LEASE_TTL_SECONDS,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception(
                "Could not renew Telegram session lease for account %s", account_id
            )
            continue
        if not renewed:
            break
        deadline = started + safe_window
    _logger.error(
        "Telegram session lease lost or unconfirmed for account %s on worker %s; disconnecting",
        account_id,
        worker.worker_instance_id,
    )
    if client.is_connected():
        await client.disconnect()


async def release_session_lease(worker: WorkerState, account_id: int) -> None:
    """Stop renewing and drop the lease, but only if this worker still owns it."""
    task = worker.session_lease_tasks.pop(account_id, None)
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    token = worker.session_lease_tokens.pop(account_id, None)
    if not token:
        return
    try:
        await worker.redis.eval(
            redis_keys.CAS_DELETE, 1, redis_keys.session_lease(account_id), token
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.exception(
            "Could not release Telegram session lease for account %s", account_id
        )
