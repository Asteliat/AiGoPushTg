import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon.errors import FloodWaitError

from app.storage.models import ChatBinding
from app.workers import manager as manager_module
from app.workers.manager import manager_iteration
from app.workers.state import WorkerState
from tests.fakes import FakeRedis, FakeSessionFactory, FakeTelethonClient, make_account

NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


class ConnectorRecorder:
    def __init__(self) -> None:
        self.connected: list = []

    async def connect(self, account) -> None:
        self.connected.append(account)


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch):
    recorded = SimpleNamespace(
        statuses=[],
        released=[],
        reconnects=[],
        finalized=[],
        learning_tasks=[],
    )

    async def fake_status(account_id, status):
        recorded.statuses.append((account_id, status))

    async def fake_release(worker, account_id):
        recorded.released.append(account_id)

    def fake_schedule(worker, account_id):
        recorded.reconnects.append(account_id)

    async def fake_finalize(**kwargs):
        recorded.finalized.append(kwargs)

    async def fake_run_learning(**kwargs):
        recorded.learning_tasks.append(kwargs)
        await asyncio.sleep(0)

    monkeypatch.setattr(manager_module, "set_connection_status", fake_status)
    monkeypatch.setattr(manager_module, "release_session_lease", fake_release)
    monkeypatch.setattr(manager_module, "schedule_reconnect", fake_schedule)
    monkeypatch.setattr(manager_module, "finalize_learning_buffer", fake_finalize)
    monkeypatch.setattr(manager_module, "run_learning", fake_run_learning)
    return recorded


def make_worker(redis=None) -> WorkerState:
    return WorkerState(
        cfg=SimpleNamespace(log_chat_id=-100999),
        worker_instance_id="worker-a",
        redis=redis or FakeRedis(),
        bot=None,
    )


def make_factory(accounts, bindings=()) -> FakeSessionFactory:
    factory = FakeSessionFactory()
    factory.scalar_queue = [list(accounts), list(bindings)]
    return factory


@pytest.mark.asyncio
async def test_new_active_account_is_connected(no_side_effects) -> None:
    worker = make_worker()
    connector = ConnectorRecorder()
    account = make_account(1)

    await manager_iteration(
        worker, connector, session_factory=make_factory([account]), now=NOW
    )
    await worker.connection_tasks[1]

    assert connector.connected == [account]
    assert 1 not in worker.clients


@pytest.mark.asyncio
async def test_disabled_account_is_disconnected_and_marked(no_side_effects) -> None:
    worker = make_worker()
    client = FakeTelethonClient(connected=True)
    worker.clients[1] = client
    worker.watched[1] = {}
    account = make_account(1, enabled=False)

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert client.disconnects == 1
    assert no_side_effects.released == [1]
    assert (1, "disconnected") in no_side_effects.statuses
    assert 1 not in worker.clients
    assert 1 not in worker.watched


@pytest.mark.asyncio
async def test_paused_account_reports_paused_status(no_side_effects) -> None:
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    worker.watched[1] = {}
    account = make_account(1, manual_pause=True)

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert (1, "paused") in no_side_effects.statuses


@pytest.mark.asyncio
async def test_changed_proxy_reconnects_the_account(no_side_effects) -> None:
    worker = make_worker()
    client = FakeTelethonClient(connected=True)
    worker.clients[1] = client
    worker.watched[1] = {}
    worker.account_snapshot[1] = make_account(1, proxy_config_encrypted="old")
    account = make_account(1, proxy_config_encrypted="new")

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert client.disconnects == 1
    assert no_side_effects.released == [1]
    assert 1 not in worker.clients


@pytest.mark.asyncio
async def test_old_discovery_refreshes_labels_in_the_same_dict(no_side_effects, monkeypatch) -> None:
    worker = make_worker()
    labels = {10: "Старый чат"}
    worker.clients[1] = FakeTelethonClient(connected=True)
    worker.watched[1] = labels
    worker.last_discovery[1] = NOW - timedelta(minutes=10)
    syncs: list[int] = []

    async def fake_sync(client, aid, *, last_discovery, attempt=0):
        syncs.append(aid)
        return {20: "Новый чат"}

    monkeypatch.setattr(manager_module, "sync_account_dialogs", fake_sync)

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([make_account(1)]), now=NOW
    )
    await worker.discovery_tasks[1]

    assert syncs == [1]
    # Handlers keep a reference to this dict, so it must be updated in place.
    assert worker.watched[1] is labels
    assert labels == {20: "Новый чат"}


@pytest.mark.asyncio
async def test_recent_discovery_uses_chat_bindings(no_side_effects, monkeypatch) -> None:
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    worker.watched[1] = {}
    worker.last_discovery[1] = NOW - timedelta(minutes=1)

    async def unexpected_sync(*_args, **_kwargs):
        raise AssertionError("Telegram must not be asked again within the interval")

    monkeypatch.setattr(manager_module, "sync_account_dialogs", unexpected_sync)
    binding = ChatBinding(account_id=1, chat_id=30, title="Чат из базы", enabled=True)

    await manager_iteration(
        worker,
        ConnectorRecorder(),
        session_factory=make_factory([make_account(1)], [binding]),
        now=NOW,
    )

    assert worker.watched[1] == {30: "Чат из базы"}


@pytest.mark.asyncio
async def test_connected_status_is_reconciled_for_running_client(no_side_effects) -> None:
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    worker.watched[1] = {}
    worker.last_discovery[1] = NOW
    account = make_account(1, connection_status="connecting")

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert (1, "connected") in no_side_effects.statuses


@pytest.mark.asyncio
async def test_stopping_account_without_client_is_finalized(no_side_effects) -> None:
    worker = make_worker()
    account = make_account(1, learning_status="stopping")
    account.learning_started_at = NOW - timedelta(hours=1)

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    await worker.learning_tasks[1]
    assert no_side_effects.finalized, "learning buffer must be finalized"
    assert no_side_effects.finalized[0]["aid"] == 1
    # The finalizer owns the DB transition. The manager must pass the exact
    # job identifier and must not overwrite a newer job on the detached row.
    assert no_side_effects.finalized[0]["key"] == (
        f"aigopushtg:learning:1:{int(account.learning_started_at.timestamp() * 1_000_000)}"
    )
    assert account.learning_status == "stopping"


@pytest.mark.asyncio
async def test_training_account_starts_the_collector(no_side_effects) -> None:
    worker = make_worker()
    client = FakeTelethonClient(connected=True)
    worker.clients[1] = client
    worker.watched[1] = {}
    worker.last_discovery[1] = NOW
    account = make_account(1, learning_status="training")

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert 1 in worker.learning_tasks
    await worker.cancel_background_tasks()


class MonitorRecorder:
    def __init__(self) -> None:
        self.cancelled = 0

    async def cancel_background_tasks(self) -> None:
        self.cancelled += 1


@pytest.mark.asyncio
async def test_dropped_account_monitor_is_stopped(no_side_effects) -> None:
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    worker.watched[1] = {}
    monitor = MonitorRecorder()
    worker.monitors[1] = monitor
    account = make_account(1, manual_pause=True)

    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]), now=NOW
    )

    assert monitor.cancelled == 1
    assert 1 not in worker.monitors


@pytest.mark.asyncio
async def test_slow_discovery_preserves_labels_and_does_not_block_another_account(monkeypatch):
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    labels = worker.watched[1] = {10: "Выбранный чат"}
    binding = ChatBinding(account_id=1, chat_id=10, title=labels[10], enabled=True)
    accounts = [make_account(1), make_account(2)]
    connector = ConnectorRecorder()
    blocked = asyncio.Event()

    async def slow_sync(*args, **kwargs):
        await blocked.wait()
        return {20: "Другой чат"}

    monkeypatch.setattr(manager_module, "sync_account_dialogs", slow_sync)
    try:
        await asyncio.wait_for(manager_iteration(
            worker, connector, session_factory=make_factory(accounts, [binding]), now=NOW,
        ), timeout=1)
        await worker.connection_tasks[2]
        assert connector.connected == [accounts[1]]
        assert labels == {10: "Выбранный чат"}
        discovery = worker.discovery_tasks[1]
        await manager_iteration(
            worker, connector, session_factory=make_factory(accounts, [binding]), now=NOW,
        )
        assert worker.discovery_tasks[1] is discovery
        blocked.set()
        await discovery
        assert labels == {20: "Другой чат"}
    finally:
        await worker.cancel_background_tasks()


@pytest.mark.asyncio
async def test_flood_wait_does_not_shorten_telegram_deadline(monkeypatch):
    worker = make_worker()
    worker.clients[1] = FakeTelethonClient(connected=True)
    account = make_account(1)

    async def delayed(*args, **kwargs):
        raise FloodWaitError(request=None, capture=900)

    monkeypatch.setattr(manager_module, "sync_account_dialogs", delayed)
    now = datetime.now(timezone.utc)
    await manager_iteration(worker, ConnectorRecorder(), session_factory=make_factory([account]), now=now)
    discovery = worker.discovery_tasks[1]
    await discovery
    assert worker.discovery_after[1] >= now + timedelta(seconds=900)
    await manager_iteration(
        worker, ConnectorRecorder(), session_factory=make_factory([account]),
        now=now + timedelta(seconds=700),
    )
    assert worker.discovery_tasks[1] is discovery


@pytest.mark.asyncio
async def test_pausing_account_cancels_pending_connect():
    worker = make_worker()
    started = asyncio.Event()

    async def hang(account):
        started.set()
        await asyncio.Event().wait()

    connector = SimpleNamespace(connect=hang)
    account = make_account(1)
    await manager_iteration(worker, connector, session_factory=make_factory([account]), now=NOW)
    await asyncio.wait_for(started.wait(), timeout=1)
    task = worker.connection_tasks[1]
    account.manual_pause = True
    await manager_iteration(worker, connector, session_factory=make_factory([account]), now=NOW)
    assert task.cancelled()
    assert not worker.connection_tasks
