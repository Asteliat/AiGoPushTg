"""Captcha solver client: parsing, confidence gate and transport errors."""

import base64

import pytest

from app.services import captcha_client
from app.services.captcha_client import CaptchaSolverClient, CaptchaSolverError, SolverAnswer


@pytest.fixture
def solver() -> CaptchaSolverClient:
    return CaptchaSolverClient(url="http://solver:8081", timeout=1.0, min_confidence=0.6)


def _record(monkeypatch, body=None, error=None) -> list[dict]:
    calls: list[dict] = []

    async def post_solve(url: str, payload: dict, timeout: float) -> dict:
        calls.append({"url": url, "payload": payload, "timeout": timeout})
        if error is not None:
            raise error
        return body

    monkeypatch.setattr(captcha_client, "post_solve", post_solve)
    return calls


async def test_text_answer_is_returned(solver, monkeypatch) -> None:
    calls = _record(
        monkeypatch,
        {"solved": True, "answer": "12", "solver": "arithmetic", "confidence": 0.95},
    )

    answer = await solver.solve_text("Сколько будет 7 + 5?", options=["7", "12"])

    assert answer == SolverAnswer(answer="12", solver="arithmetic", confidence=0.95)
    assert calls[0]["url"] == "http://solver:8081"
    assert calls[0]["payload"] == {
        "kind": "text",
        "prompt": "Сколько будет 7 + 5?",
        "options": ["7", "12"],
    }


async def test_unsolved_response_is_none(solver, monkeypatch) -> None:
    _record(monkeypatch, {"solved": False, "reason": "нет задачи"})

    assert await solver.solve_text("Нажмите кнопку") is None


async def test_low_confidence_answer_is_rejected(solver, monkeypatch) -> None:
    _record(monkeypatch, {"solved": True, "answer": "4f9a", "solver": "ocr", "confidence": 0.2})

    assert await solver.solve_text("введите код") is None


async def test_empty_answer_is_rejected(solver, monkeypatch) -> None:
    _record(monkeypatch, {"solved": True, "answer": "   ", "solver": "ocr", "confidence": 0.9})

    assert await solver.solve_text("введите код") is None


async def test_transport_error_becomes_solver_error(solver, monkeypatch) -> None:
    _record(monkeypatch, error=OSError("connection refused"))

    with pytest.raises(CaptchaSolverError):
        await solver.solve_text("Сколько будет 7 + 5?")


async def test_image_is_sent_as_base64(solver, monkeypatch) -> None:
    calls = _record(
        monkeypatch,
        {"solved": True, "answer": "4f9a", "solver": "ocr", "confidence": 0.99},
    )

    answer = await solver.solve_image(b"png-bytes", options=["4f9a"])

    assert answer is not None and answer.answer == "4f9a"
    payload = calls[0]["payload"]
    assert payload["kind"] == "image"
    assert base64.b64decode(payload["image_base64"]) == b"png-bytes"
    assert payload["options"] == ["4f9a"]


async def test_oversized_image_is_refused_without_a_request(solver, monkeypatch) -> None:
    calls = _record(monkeypatch, {"solved": True, "answer": "x", "confidence": 1.0})

    with pytest.raises(CaptchaSolverError):
        await solver.solve_image(b"x" * (captcha_client.MAX_IMAGE_BYTES + 1))

    assert calls == []


async def test_empty_image_never_calls_the_service(solver, monkeypatch) -> None:
    calls = _record(monkeypatch, {"solved": True, "answer": "x", "confidence": 1.0})

    assert await solver.solve_image(b"") is None
    assert calls == []


async def test_client_without_url_is_disabled(monkeypatch) -> None:
    calls = _record(monkeypatch, {"solved": True, "answer": "12", "confidence": 1.0})
    client = CaptchaSolverClient(url="  ")

    assert client.enabled is False
    assert await client.solve_text("Сколько будет 7 + 5?") is None
    assert calls == []


async def test_health_returns_none_when_unreachable(solver, monkeypatch) -> None:
    async def get_health(url: str, timeout: float) -> dict:
        raise OSError("connection refused")

    monkeypatch.setattr(captcha_client, "get_health", get_health)

    assert await solver.health() is None


async def test_health_returns_payload(solver, monkeypatch) -> None:
    async def get_health(url: str, timeout: float) -> dict:
        return {"status": "ok", "ocr": True}

    monkeypatch.setattr(captcha_client, "get_health", get_health)

    assert await solver.health() == {"status": "ok", "ocr": True}
