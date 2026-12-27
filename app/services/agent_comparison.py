"""Short-lived, administrator-approved comparison of two agents on fictional prompts.

The API only validates configuration and enqueues IDs. The worker decrypts keys,
meters each provider attempt and keeps the result in Redis. A worker crash can
lose a job, but must never trigger automatic replay of a paid comparison.
"""

import asyncio
import hashlib
import json
import logging
import re
import secrets
from time import monotonic
from uuid import UUID

from app.ai.provider import generate_reply
from app.services.ai_responses import global_ai_enabled
from app.services.budgets import BudgetExceeded
from app.services.secrets import read_api_key
from app.storage.db import SessionFactory
from app.storage.models import AIAgent
from app.workers import redis_keys

SCENARIOS = {
    "delivery": "В вымышленном магазине «Лунный сад» заказал лейку. Как уточнить срок доставки?",
    "booking": "Хочу забронировать два места на вымышленную экскурсию по городу Облаков. Что нужно?",
    "refund": "В вымышленной лавке «Три орбиты» купил пазл, а одной детали нет. Как оформить возврат?",
}
_TTL = 300
_JOB = re.compile(r"[0-9a-f]{32}")
_logger = logging.getLogger(__name__)

# The browser reuses a UUID on resubmission. Never enqueue the same confirmation twice.
_ENQUEUE = """
local existing = redis.call('GET', KEYS[1])
if existing then
    if string.sub(existing, 33) ~= ARGV[2] then return 'conflict' end
    return string.sub(existing, 1, 32)
end
if redis.call('LLEN', KEYS[3]) >= 100 then return 'full' end
redis.call('SET', KEYS[1], ARGV[1] .. ARGV[2], 'EX', ARGV[4])
redis.call('SET', KEYS[2], ARGV[3], 'EX', ARGV[4])
redis.call('RPUSH', KEYS[3], ARGV[1])
redis.call('EXPIRE', KEYS[3], ARGV[4])
return ARGV[1]
"""

# Bind each transition to the exact previous state, even for duplicate queue items.
_TRANSITION = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
return 1
"""


def _encode(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


async def _agent(db, agent_id):
    agent = await db.get(AIAgent, agent_id)
    if not (agent and agent.enabled and agent.model.strip() and agent.base_url.strip()
            and agent.api_key and agent.api_key.strip()):
        raise ValueError(f"Проверьте доступность и настройки агента #{agent_id}.")
    return agent


def _fingerprint(agent):
    # No key, URL, model name or user text is copied to the queue.
    config = [agent.id, agent.base_url, agent.model, agent.name]
    return hashlib.sha256(_encode(config).encode()).hexdigest()


async def start_comparison(db, redis, *, left_id: int, right_id: int, scenario: str,
                           paid_consent: bool, request_id: str) -> str:
    """The API must authenticate the admin before calling this function."""
    if paid_consent is not True:
        raise ValueError("Подтвердите два запроса к ИИ и возможные расходы.")
    if not isinstance(scenario, str) or scenario not in SCENARIOS:
        raise ValueError("Выберите один из предложенных вымышленных примеров.")
    if (left_id == right_id or any(type(i) is not int or not 0 < i < 2**31 for i in (left_id, right_id))):
        raise ValueError("Выберите двух разных агентов.")
    try:
        nonce = UUID(str(request_id))
        if nonce.version != 4:
            raise ValueError
    except ValueError:
        raise ValueError("Обновите страницу для нового подтверждения.") from None
    if not await global_ai_enabled(db):
        raise ValueError("Общий ИИ выключен.")
    snapshots = [_fingerprint(await _agent(db, i)) for i in (left_id, right_id)]
    data = {
        "status": "queued", "scenario": scenario, "left_id": left_id, "right_id": right_id,
        "error": None, "results": [], "_snapshots": snapshots, "_nonce": nonce.hex,
    }
    job_id = secrets.token_hex(16)
    result = await redis.eval(
        _ENQUEUE, 3, redis_keys.comparison_request(nonce.hex),
        redis_keys.comparison_job(job_id), redis_keys.COMPARISON_QUEUE,
        job_id, f":{left_id}:{right_id}:{scenario}", _encode(data), _TTL,
    )
    if isinstance(result, bytes):
        result = result.decode()
    if result == "conflict":
        raise ValueError("Подтверждение уже использовано для другого сравнения.")
    if result == "full":
        raise ValueError("Очередь сравнений заполнена. Попробуйте позже.")
    return result


async def get_comparison(redis, job_id: str) -> dict | None:
    if not isinstance(job_id, str) or not _JOB.fullmatch(job_id):
        return None
    raw = await redis.get(redis_keys.comparison_job(job_id))
    if not raw:
        return None
    data = json.loads(raw)
    return {key: data[key] for key in ("status", "scenario", "left_id", "right_id", "results", "error")}


class _Changed(Exception):
    pass


async def _run_one(agent_id, expected, scenario, redis, key):
    started = monotonic()
    answer = error = None

    async def verify():
        if not await redis.exists(key):
            raise _Changed
        async with SessionFactory() as db:
            if not await global_ai_enabled(db):
                raise _Changed
            try:
                current = await _agent(db, agent_id)
            except ValueError as exc:
                raise _Changed from exc
            if _fingerprint(current) != expected:
                raise _Changed
            return current

    try:
        async with asyncio.timeout(90):
            agent = await verify()
            secret = read_api_key(agent)
            if not secret:
                raise _Changed
            result = await generate_reply(
                agent=agent, account_id=None, incoming_text=SCENARIOS[scenario],
                style_instructions="Ответь кратко на вымышленную ситуацию. Не выдумывай условий.",
                examples=[], conversation_context="", before_request=verify,
            )
            answer = result.replace(secret, "[скрыто]")[:1800]
    except Exception as exc:
        # Never pass SDK errors, endpoint details or credentials to Redis / the browser.
        if isinstance(exc, BudgetExceeded) or isinstance(exc.__cause__, BudgetExceeded):
            error = "Запрос остановлен бюджетом. Проверьте лимиты и тариф агента."
        elif isinstance(exc, _Changed) or isinstance(exc.__cause__, _Changed):
            error = "Настройки или доступность агента изменились. Запустите сравнение заново."
        else:
            error = "Не удалось получить ответ от агента."
    return {"agent_id": agent_id, "text": answer, "error": error,
            "elapsed_ms": int((monotonic() - started) * 1000)}


async def process_comparison(redis, job_id: str) -> None:
    """Claim once before any billable operation. Never requeue on ambiguous errors."""
    if not _JOB.fullmatch(job_id):
        return
    key = redis_keys.comparison_job(job_id)
    raw = await redis.get(key)
    if not raw:
        return
    data = json.loads(raw)
    if data["status"] != "queued":
        return
    nonce_key = redis_keys.comparison_request(data["_nonce"])
    data["status"] = "running"
    running = _encode(data)
    if not await redis.eval(_TRANSITION, 2, key, nonce_key, raw, running, _TTL):
        return
    try:
        data["results"] = await asyncio.gather(*(
            _run_one(data[side], expected, data["scenario"], redis, key)
            for side, expected in zip(("left_id", "right_id"), data["_snapshots"], strict=True)
        ))
        data["status"] = "done"
    except Exception:
        data["status"] = "error"
        data["error"] = "Сравнение прервано. Проверьте доступность воркера."
    await redis.eval(_TRANSITION, 2, key, nonce_key, running, _encode(data), _TTL)


async def comparison_loop(redis):
    while True:
        try:
            item = await redis.blpop(redis_keys.COMPARISON_QUEUE, timeout=2)
            if item:
                job_id = item[1]
                await process_comparison(redis, job_id.decode() if isinstance(job_id, bytes) else job_id)
        except Exception as exc:
            _logger.warning("Comparison worker unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(3)
