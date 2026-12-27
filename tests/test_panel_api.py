"""Panel integration through ASGI and a real SQLAlchemy schema, without live services."""

import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from redis.exceptions import RedisError
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.api import console, main
from app.services.drafts import new_draft
from app.storage.db import Base, get_session
from app.storage.metrics import DecisionHour
from app.storage.models import (
    Account,
    AIAgent,
    AppSetting,
    ChannelBinding,
    ChatBinding,
    OutboxNotification,
    ReplyDraft,
)
from tests.test_agent_comparison import Queue


ROOT = "/v1/panel"
SECRET = "panel-secret-for-tests"
PRIVATE = "not-for-the-panel"
SHIFT = {"days": [0], "timezone": "UTC", "start": "10:00", "end": "13:00"}
CASE = {
    "kind": "chat",
    "binding_id": 8,
    "name": "До открытия",
    "incoming": "fictional-request",
    "at": "2026-12-21T09:00:00+00:00",
    "reply_to_me": True,
}


class Stream:
    def __init__(self, rows):
        self.rows = rows

    async def __aiter__(self):
        for row in self.rows:
            yield row

    async def close(self):
        self.rows.close()


class LocalRedis(Queue):
    async def ping(self):
        return True

    async def mget(self, *keys):
        return ["ok" for _ in keys]

    async def scan_iter(self, **kwargs):
        yield "worker-1"


@pytest.fixture
async def panel(monkeypatch):
    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def register_sql(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: 1)

    Base.metadata.create_all(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add_all(
            [
                AIAgent(
                    id=3, name="Alpha", api_key="enc:v1:" + PRIVATE, base_url="https://" + PRIVATE
                ),
                AIAgent(id=4, name="Beta", api_key=PRIVATE),
                Account(
                    id=1,
                    display_name="A",
                    username=PRIVATE,
                    telegram_user_id=90001,
                    session_path=PRIVATE,
                    persona_style_override=PRIVATE,
                    ai_enabled=True,
                    ai_agent_id=3,
                    learning_prompt=PRIVATE,
                    proxy_config_encrypted=PRIVATE,
                ),
                Account(id=2, display_name="B", telegram_user_id=90002, session_path=PRIVATE),
                AppSetting(key="ai_global_enabled", value="true"),
                ChatBinding(
                    id=8, account_id=1, chat_id=-100, enabled=True, title="Group", access_hash=21
                ),
                ChatBinding(id=9, account_id=2, chat_id=10, enabled=True, title=PRIVATE),
                ChannelBinding(id=7, account_id=1, channel_id=-200, title="Channel", enabled=True),
                DecisionHour(
                    hour=now.replace(minute=0, second=0, microsecond=0),
                    account_id=1,
                    agent_id=3,
                    chat_id=-100,
                    route="mention",
                    reason="sent",
                    amount=4,
                ),
                OutboxNotification(text=PRIVATE, chat_id=101, status="failed", last_error=PRIVATE),
                new_draft(
                    aid=1,
                    kind="chat",
                    chat_id=-100,
                    message_id=42,
                    reply_to=42,
                    source="input for review",
                    text="draft",
                    context=PRIVATE,
                ),
            ]
        )
        db.commit()

    async def session():
        with Session(engine, expire_on_commit=False) as sync:

            async def stream(query):
                return Stream(sync.scalars(query))

            methods = {
                name: AsyncMock(wraps=getattr(sync, name))
                for name in (
                    "get",
                    "execute",
                    "scalars",
                    "scalar",
                    "flush",
                    "commit",
                    "rollback",
                    "delete",
                )
            }
            yield SimpleNamespace(**methods, add=sync.add, stream_scalars=stream)

    redis = LocalRedis()

    @asynccontextmanager
    async def redis_client():
        yield redis

    monkeypatch.setattr(console, "redis_client", redis_client)
    monkeypatch.setattr(main.settings, "api_secret_key", "legacy-read-only")
    monkeypatch.setattr(main.settings, "panel_secret_key", SECRET)
    monkeypatch.setitem(main.app.dependency_overrides, get_session, session)
    transport = httpx.ASGITransport(app=main.app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://panel", headers={"X-API-Key": SECRET}
        ) as client:
            yield SimpleNamespace(http=client, redis=redis, engine=engine)
    finally:
        engine.dispose()


def body(response, code=200):
    assert response.status_code == code, response.text
    assert response.headers["cache-control"] == "no-store"
    assert PRIVATE not in response.text and SECRET not in response.text
    return response.json()


async def test_every_panel_method_requires_the_key_before_db_access(panel, monkeypatch):
    async def blocked():
        pytest.fail("No database access allowed before authentication")

    monkeypatch.setitem(main.app.dependency_overrides, get_session, blocked)
    for route, methods in main.app.openapi()["paths"].items():
        if not route.startswith(ROOT):
            continue
        path = re.sub(r"\{[^}]+\}", "1", route)
        for method in methods:
            for supplied in (None, "wrong", "legacy-read-only"):
                panel.http.headers.clear()
                if supplied:
                    panel.http.headers["X-API-Key"] = supplied
                response = await panel.http.request(
                    method, path, json={} if method == "post" else None
                )
                body(response, 401)
    for unsafe in (" ", "legacy-read-only", "generate-a-long-random-secret"):
        monkeypatch.setattr(main.settings, "panel_secret_key", unsafe)
        body(await panel.http.get(ROOT + "/catalog"), 503)


async def test_panel_key_and_read_only_integration_have_separate_permissions(panel):
    body(await panel.http.get("/v1/accounts"), 401)
    assert (
        await panel.http.get("/v1/accounts", headers={"X-API-Key": "legacy-read-only"})
    ).status_code == 200


@pytest.mark.parametrize("route", ["/", "/panel", "/ui/index.html"])
async def test_all_public_entry_points_have_the_same_browser_protections(panel, route):
    panel.http.headers.clear()
    response = await panel.http.get(route)
    assert response.status_code == 200 and 'type="password"' in response.text
    assert SECRET not in response.text and PRIVATE not in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    policy = response.headers["content-security-policy"]
    assert "script-src 'self';" in policy and "frame-ancestors 'none'" in policy
    assert "connect-src 'self'" in policy and "base-uri 'none'" in policy


async def test_catalog_health_analytics_and_journal_return_only_expected_data(panel):
    get = panel.http.get
    catalog = body(await get(ROOT + "/catalog"))
    assert set(catalog) == {"accounts", "agents", "scenarios", "draft_count"}
    assert set(catalog["agents"][0]) == {"id", "name", "model", "enabled"}
    assert set(catalog["accounts"][0]) == {
        "id",
        "display_name",
        "enabled",
        "manual_pause",
        "connection_status",
        "ai_enabled",
        "ai_agent_id",
        "reply_mode",
    }
    assert catalog["accounts"][0]["ai_agent_id"] == 3
    assert "booking" in catalog["scenarios"]
    health = body(await get(ROOT + "/health"))
    assert health["postgres"] and health["redis"] and health["workers"] == 1
    assert health["accounts"]["total"] == 2
    assert set(health["errors"][0]) == {"category", "status", "time"}
    stats = body(await get(ROOT + "/analytics?account_id=1&days=7"))
    assert stats["totals"]["sent"] == 4 and len(stats["timeline"]) == 7
    assert stats["agents"][0]["id"] == 3 and stats["accounts"][0]["id"] == 1
    assert body(await get(ROOT + "/analytics?account_id=2"))["totals"]["total"] == 0
    body(await get(ROOT + "/analytics?days=3"), 400)
    journal = body(await get(ROOT + "/accounts/1/journal"))
    assert set(journal) == {"message", "more"} and not journal["more"]
    body(await get(ROOT + "/accounts/404/journal"), 404)
    panel.redis.xrevrange = AsyncMock(side_effect=RedisError(PRIVATE))
    body(await get(ROOT + "/accounts/1/journal"), 503)


@pytest.mark.parametrize(
    "action,status",
    [
        ("approve", "queued"),
        ("regenerate", "regenerating"),
        ("reject", "rejected"),
    ],
)
async def test_draft_review_checks_confirmation_version_and_final_state(panel, action, status):
    url = ROOT + "/drafts"
    inbox = body(await panel.http.get(url + "?account_id=1&kind=chat"))
    assert inbox["counts"] == {"chat": 1, "trigger": 0, "channel": 0}
    assert inbox["total"] == 1 and inbox["page_size"] == 12
    item = inbox["items"][0]
    assert item["source"] == "input for review" and item["text"] == "draft"
    assert "context" not in item
    assert not body(await panel.http.get(url + "?account_id=2"))["items"]
    url += f"/{item['id']}"
    data = {"action": action, "version": item["version"]}
    body(await panel.http.post(url, json=data), 400)
    body(await panel.http.post(url, json=data | {"confirm": "yes"}), 422)
    updated = body(await panel.http.post(url, json=data | {"action": "edit", "text": "edited"}))
    assert updated["version"] == 2 and updated["status"] == "pending"
    body(await panel.http.post(url, json=data | {"confirm": True}), 409)
    data.update(version=2, confirm=True)
    body(await panel.http.post(url, json=data | {"text": "not saved"}), 400)
    result = body(await panel.http.post(url, json=data))
    assert result == {"id": item["id"], "version": 3, "status": status}
    body(await panel.http.post(url, json=data), 409)
    with Session(panel.engine) as db:
        row = db.get(ReplyDraft, item["id"])
        assert row.text == ("" if action == "reject" else "edited")


async def test_price_and_limit_contract(panel):
    url = ROOT + "/budgets"
    values = {
        "scope": "agent",
        "id": 3,
        "daily_usd": "1.25",
        "monthly_usd": "50",
        "input_per_million": "0.5",
        "output_per_million": "1",
    }
    assert body(await panel.http.post(url, json=values)) == {"ok": True}
    body(await panel.http.post(url, json=values | {"daily_usd": "-5"}), 400)
    body(await panel.http.post(url, json=values | {"id": True}), 422)
    result = body(await panel.http.get(url + "?period=month"))
    row = next(r for r in result["limits"] if r["scope"] == "agent" and r["id"] == 3)
    assert all(row[field] == value for field, value in values.items())
    assert row["month"]["calls"] == 0 and result["totals"]["held_usd"] == "0"


async def test_preview_time_confirmation_conflicts_and_historical_restore(panel):
    url = ROOT + "/accounts/1"
    before = body(await panel.http.get(url))
    assert before["chats"] == [{"id": 8, "title": "Group", "enabled": True, "private": False}]
    assert before["channels"] == [{"id": 7, "title": "Channel", "enabled": True}]
    data = {"patch": {"schedule": SHIFT}, "cases": [CASE]}
    preview = body(await panel.http.post(url + "/preview", json=data))
    assert preview["changes"]["schedule"] == [None, SHIFT]
    result = preview["results"][0]
    assert CASE["incoming"] not in str(preview)
    assert CASE["at"] in result["after"] and result["before"] != result["after"]
    assert "Зашифрованный" in result["before"]
    assert body(await panel.http.get(url)) == before
    assert not panel.redis.values
    apply = {"patch": preview["after"], "revision": preview["revision"], "confirm": False}
    body(await panel.http.post(url + "/apply", json=apply), 400)
    apply["confirm"] = True
    saved = body(await panel.http.post(url + "/apply", json=apply))
    assert saved["settings"]["schedule"] == SHIFT
    body(await panel.http.post(url + "/apply", json=apply), 409)
    history = body(await panel.http.get(url))["versions"]
    restore = body(await panel.http.post(url + "/preview", json={"version_id": history[0]["id"]}))
    assert restore["after"] == before["settings"]


async def test_suites_are_opt_in_and_scoped_while_templates_can_be_shared(panel):
    url = ROOT + "/accounts/1"
    other = ROOT + "/accounts/2"
    cases = {"name": "Test", "cases": [CASE], "confirm": True}
    body(await panel.http.post(url + "/suites", json=cases | {"confirm": False}), 400)
    suite = body(await panel.http.post(url + "/suites", json=cases))["id"]
    body(await panel.http.post(url + "/suites", json=cases), 409)
    template = body(await panel.http.post(url + "/templates", json={"name": "Copy"}))["id"]
    body(await panel.http.post(url + "/templates", json={"name": "Copy"}), 409)
    settings = body(await panel.http.get(url))
    assert settings["suites"] == [{"name": "Test", "id": suite, "count": 1}]
    preview = body(await panel.http.post(url + "/preview", json={"suite_id": suite}))
    assert preview["results"][0]["name"] == CASE["name"]
    assert CASE["incoming"] not in str((settings, preview))
    body(await panel.http.post(other + "/preview", json={"suite_id": suite}), 400)
    body(await panel.http.post(other + "/preview", json={"template_id": template}))
    body(await panel.http.delete(f"{other}/suites/{suite}"), 400)
    body(await panel.http.delete(f"{url}/suites/{suite}"))
    body(await panel.http.delete(f"{ROOT}/templates/{template}"))
    updated = body(await panel.http.get(url))
    assert updated["templates"] == updated["suites"] == []


async def test_invalid_inputs_are_not_reflected_or_persisted(panel):
    url = ROOT + "/accounts/1"
    before = body(await panel.http.get(url))
    for payload, code in [
        ({"patch": {"session_path": PRIVATE}}, 400),
        ({"cases": [CASE | {"at": "2026-12-21T09:00:00", "incoming": PRIVATE}]}, 422),
        ({"cases": [CASE | {"binding_id": 9, "incoming": PRIVATE}]}, 400),
        ({"cases": [CASE | {"future_field": PRIVATE}]}, 422),
        ({"patch": {"schedule": SHIFT | {"timezone": PRIVATE}}}, 400),
    ]:
        body(await panel.http.post(url + "/preview", json=payload), code)
    body(await panel.http.get(ROOT + "/accounts/999999999999999999999"), 422)
    assert body(await panel.http.get(url)) == before


async def test_comparison_requires_explicit_consent_and_only_queues_once(panel):
    url = ROOT + "/compare"
    data = {
        "left_id": 3,
        "right_id": 4,
        "scenario": "booking",
        "request_id": str(uuid4()),
        "paid_consent": True,
    }
    body(await panel.http.post(url, json=data | {"paid_consent": "yes"}), 422)
    body(await panel.http.post(url, json=data | {"paid_consent": False}), 400)
    body(await panel.http.post(url, json=data | {"scenario": PRIVATE}), 400)
    assert not panel.redis.values
    first = body(await panel.http.post(url, json=data))
    assert first == body(await panel.http.post(url, json=data))
    job = body(await panel.http.get(url + "/" + first["job_id"]))
    assert job == dict(
        status="queued", scenario="booking", left_id=3, right_id=4, results=[], error=None
    )
    body(await panel.http.get(url + "/" + uuid4().hex), 404)
