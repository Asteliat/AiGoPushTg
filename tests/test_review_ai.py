"""Контракт с провайдером ИИ. Сеть и ключи не нужны."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import AsyncOpenAI

from app.ai import provider
from app.services import channels

pytest_plugins = ("tests.budget_fixtures",)


def test_restrictions_reach_the_model_even_with_long_instructions():
    """Оба поля короче лимита интерфейса. Запрет не должен исчезнуть из запроса."""
    rule = "Не публиковать цены"
    style = channels.build_channel_analysis_style(
        post_instructions="А" * 1500,
        comments_instructions="Б" * 1500,
        restrictions_instructions=rule,
        channel_learning_prompt="",
    )
    prompt = channels.build_channel_analysis_prompt(style, reply_requested=True)
    assert rule in prompt, "Две инструкции вытеснили ограничение из запроса к модели"


def _agent():
    return SimpleNamespace(
        id=1,
        enabled=True,
        api_key="unit-test",
        model="test-model",
        base_url="https://test.invalid/v1",
        timeout_seconds=2,
    )


@pytest.mark.asyncio
async def test_null_is_not_a_comment(monkeypatch):
    """Нельзя предлагать к публикации строку None, полученную из JSON null."""
    payload = {"on_topic": True, "should_reply": True, "summary": "Есть тема", "response": None}
    message = SimpleNamespace(content=json.dumps(payload))
    result = SimpleNamespace(choices=[SimpleNamespace(message=message)])
    monkeypatch.setattr(channels, "AsyncOpenAI", Mock(return_value=SimpleNamespace(close=AsyncMock())))
    monkeypatch.setattr(
        channels, "request_channel_analysis_completion", AsyncMock(return_value=result)
    )
    db = SimpleNamespace(
        get=AsyncMock(return_value=_agent()),
        scalar=AsyncMock(return_value=None),
        add=Mock(),
        commit=AsyncMock(),
        refresh=AsyncMock(),
    )
    account = SimpleNamespace(
        id=1,
        ai_enabled=True,
        ai_agent_id=1,
        channel_post_instructions="",
        channel_comments_instructions="",
        channel_restrictions_instructions="",
    )
    channel = SimpleNamespace(
        channel_id=2,
        title="Новости",
        post_instructions_override=None,
        comments_instructions_override=None,
        restrictions_instructions_override=None,
        learning_prompt="",
    )
    try:
        analysis = await channels.analyze_channel_post(
            db, account=account, channel=channel, post_id=42, post_text="Текст", comments=[]
        )
    except provider.AIUnavailableError:
        return
    assert not analysis.should_reply, (
        f"При response=null разрешена публикация текста {analysis.suggested_response!r}"
    )


@pytest.mark.asyncio
async def test_retry_budget_counts_actual_requests(monkeypatch, metering_db):
    """Проверяем предлагаемый лимит в три попытки на всех уровнях вместе."""
    calls = []

    def unavailable(request):
        calls.append(request.method)
        return httpx.Response(503, json={"error": {"message": "Unavailable"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unavailable)) as http:

        def client(**kwargs):
            return AsyncOpenAI(http_client=http, **kwargs)

        monkeypatch.setattr(provider, "AsyncOpenAI", client)
        # Count actual HTTP requests, independently of wall-clock delays and cold SDK imports.
        monkeypatch.setattr(provider, "_retry_delay", lambda exc, attempt: 0)
        agent = _agent()
        agent.timeout_seconds = 30
        with pytest.raises(provider.AIUnavailableError):
            await provider.generate_reply(
                agent=agent, incoming_text="Тест", style_instructions="", examples=[]
            )
    assert len(calls) == 3, f"Один черновик при HTTP 503 вызвал {len(calls)} запросов"
    from app.services.budgets import budget_report

    async with metering_db() as db:
        report = await budget_report(db)
    assert report["totals"]["calls"] == report["totals"]["failed"] == 3
    assert report["accounts"][0]["id"] is None
