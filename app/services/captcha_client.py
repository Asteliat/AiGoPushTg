"""HTTP client for the local captcha-solver service.

The service answers "what should the account send?" for text prompts and for images.
It is optional: without ``CAPTCHA_SOLVER_URL`` the worker never answers a captcha and
reports every prompt to the operator instead.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Sequence
from dataclasses import dataclass

import aiohttp

_logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 4 * 1024 * 1024


class CaptchaSolverError(RuntimeError):
    """The solver service could not be reached or answered with an error."""


@dataclass(frozen=True, slots=True)
class SolverAnswer:
    """An answer the solver is confident enough about to send."""

    answer: str
    solver: str
    confidence: float


async def post_solve(url: str, payload: dict, timeout: float) -> dict:
    """POST ``/v1/solve`` and return the parsed JSON body."""
    endpoint = url.rstrip("/") + "/v1/solve"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.post(endpoint, json=payload) as response:
            if response.status != 200:
                raise CaptchaSolverError(f"HTTP {response.status}")
            return await response.json(content_type=None)


async def get_health(url: str, timeout: float) -> dict:
    """GET ``/health`` and return the parsed JSON body."""
    endpoint = url.rstrip("/") + "/health"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as session:
        async with session.get(endpoint) as response:
            if response.status != 200:
                raise CaptchaSolverError(f"HTTP {response.status}")
            return await response.json(content_type=None)


class CaptchaSolverClient:
    """Thin wrapper that turns solver responses into answers or nothing."""

    def __init__(self, *, url: str, timeout: float = 8.0, min_confidence: float = 0.55) -> None:
        self._url = url.strip()
        self._timeout = timeout
        self._min_confidence = min_confidence

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    async def solve_text(self, prompt: str, options: Sequence[str] = ()) -> SolverAnswer | None:
        payload = {"kind": "text", "prompt": prompt, "options": list(options)}
        return await self._solve(payload)

    async def solve_image(self, image: bytes, options: Sequence[str] = ()) -> SolverAnswer | None:
        if not image:
            return None
        if len(image) > MAX_IMAGE_BYTES:
            raise CaptchaSolverError("изображение больше 4 МБ")
        payload = {
            "kind": "image",
            "image_base64": base64.b64encode(image).decode("ascii"),
            "options": list(options),
        }
        return await self._solve(payload)

    async def health(self) -> dict | None:
        """Solver status for the settings screen, or ``None`` when unreachable."""
        if not self.enabled:
            return None
        try:
            return await get_health(self._url, self._timeout)
        except Exception as exc:  # noqa: BLE001 - any transport error means "unreachable"
            _logger.debug("Captcha solver health check failed: %s", exc)
            return None

    async def _solve(self, payload: dict) -> SolverAnswer | None:
        if not self.enabled:
            return None
        try:
            body = await post_solve(self._url, payload, self._timeout)
        except CaptchaSolverError:
            raise
        except Exception as exc:  # noqa: BLE001 - network, timeout and JSON errors
            raise CaptchaSolverError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
        if not isinstance(body, dict) or not body.get("solved"):
            return None
        answer = body.get("answer")
        if not isinstance(answer, str) or not answer.strip():
            return None
        try:
            confidence = float(body.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < self._min_confidence:
            _logger.info(
                "Captcha answer rejected: confidence %.2f is below %.2f",
                confidence,
                self._min_confidence,
            )
            return None
        return SolverAnswer(
            answer=answer.strip(),
            solver=str(body.get("solver") or "unknown"),
            confidence=confidence,
        )
