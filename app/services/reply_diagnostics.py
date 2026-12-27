"""Short-lived reply outcomes. Only enumerated codes and integers cross into Redis."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from app.workers.redis_keys import reply_decisions
from app.services.analytics import count_decision

MAX_EVENTS = 100
KEEP_SECONDS = 24 * 3600
PAGE_SIZE = 6

ROUTES = {
    "chat": "Чат",
    "dm": "Личка",
    "mention": "Обращение",
    "proactive": "Инициатива",
    "trigger": "Триггер",
    "static": "Автоответчик",
    "discussion": "Обсуждение",
    "channel": "Пост канала",
}
REASONS = {
    "paused": "Аккаунт на паузе.",
    "outside_schedule": "Сейчас нерабочее время. Проверьте расписание и часовой пояс аккаунта.",
    "disabled": "Аккаунт выключен.",
    "chat_off": "Чат не включён в обработку. Проверьте раздел «Чаты».",
    "discussion_off": "Ответы в обсуждении отключены или изменилась привязка.",
    "verification": "Служебное сообщение бота исключено из обработки.",
    "ai_disabled": "ИИ аккаунта выключен.",
    "global_off": "Общий ИИ выключен в настройках бота.",
    "learning": "Идёт сбор истории или подготовка сводки.",
    "no_agent": "Назначьте ИИ-агента в карточке аккаунта.",
    "agent_off": "Выбранный агент отсутствует или выключен.",
    "agent_setup": "Проверьте ключ, адрес API и модель выбранного агента.",
    "manual_route": "Ранее для черновиков требовался получатель. Теперь они доступны в главном меню.",
    "invalid_mode": "Неизвестный режим ответов. Укажите ручной или автоматический.",
    "probability": "Сообщение не прошло отбор по вероятности.",
    "cooldown": "Ещё не закончился интервал между ответами.",
    "declined": "Модель решила пропустить инициативный ответ.",
    "changed": "После ожидания настройки изменились. Отправка отменена.",
    "duplicate": "Это сообщение уже обрабатывалось.",
    "static_empty": "У автоответчика не задан текст ответа.",
    "static_miss": "Ключевые слова автоответчика не совпали.",
    "sent": "✅ Ответ отправлен.",
    "prepared": "📝 Ручной режим. Черновик подготовлен для оператора.",
    "generation_error": "Ошибка генерации. Проверьте агента и журнал ошибок.",
    "send_error": "Telegram не подтвердил отправку. Проверьте чат вручную.",
    "queue_error": "Не удалось сохранить черновик в очереди.",
    "storage_error": "Сбой при обращении к хранилищу.",
    "processing_error": "Обработка прервана. Проверьте журнал воркера.",
    "channel_disabled": "Комментарии к новым постам выключены.",
    "channel_ai_off": "ИИ отключён для аккаунта или всего бота.",
    "channel_agent": "Агент не назначен или недоступен.",
    "channel_discussion": "Обсуждение не найдено или недоступно.",
    "channel_wait": "Ожидаются комментарии к посту.",
    "channel_threshold": "Комментариев под постом меньше заданного порога.",
    "channel_policy": "Настройки или срок действия изменились.",
    "channel_legacy": "Анализ сделан до включения текущих настроек.",
    "channel_busy": "Другая публикация ещё выполняется.",
    "channel_manual": "📝 Подготовлен комментарий в ручном режиме.",
    "channel_probability": "Пост не прошёл отбор по вероятности.",
    "channel_declined": "Модель не предложила комментарий.",
    "channel_cooldown": "Действует интервал между комментариями.",
    "channel_review": "Автоотправка остановлена. Проверьте обсуждение вручную.",
    "channel_published": "✅ Комментарий опубликован.",
    "channel_ai_error": "Не удалось проанализировать пост.",
    "channel_retry": "Сбой обработки. Запланирована повторная попытка.",
}


@dataclass(slots=True)
class DecisionTrace:
    reason: str | None = None
    route: str = "chat"
    rule_id: int | None = None
    wait: int | None = None
    probability: int | None = None
    roll: int | None = None
    agent_id: int | None = None

    def set(self, reason: str, *, route=None, rule_id=None, wait=None, probability=None, roll=None):
        self.reason = reason
        self.route = route or self.route
        self.rule_id = rule_id
        self.wait = wait
        self.probability = probability
        self.roll = roll


def _cutoff() -> str:
    return f"{int((time.time() - KEEP_SECONDS) * 1000)}-0"


async def record_decision(redis, aid, chat_id, message_id, trace: DecisionTrace) -> None:
    """One bounded write after processing. Diagnostics must never change delivery."""
    try:
        if trace.reason not in REASONS or trace.route not in ROUTES:
            return
        count_decision(aid, trace.agent_id, chat_id, trace.route, trace.reason)
        fields = {
            "route": trace.route,
            "reason": trace.reason,
            "chat": int(chat_id),
            "msg": int(message_id),
        }
        for field in ("rule_id", "wait", "probability", "roll"):
            value = getattr(trace, field)
            if type(value) is int and 0 <= value < 2**63:
                fields[field] = value
        key = reply_decisions(int(aid))
        async with asyncio.timeout(0.5), redis.pipeline(transaction=True) as pipe:
            pipe.xadd(key, fields, maxlen=MAX_EVENTS, approximate=False)
            pipe.xtrim(key, minid=_cutoff(), approximate=False)
            pipe.expire(key, KEEP_SECONDS)
            await pipe.execute()
    except Exception:
        logging.warning("Reply journal unavailable for account %s", aid)


def _line(event_id: str, row: dict) -> str:
    moment = datetime.fromtimestamp(int(event_id.split("-")[0]) / 1000, tz=timezone.utc)
    route = ROUTES[row["route"]]
    if "rule_id" in row:
        route += f" #{int(row['rule_id'])}"
    details = REASONS[row["reason"]]
    if "probability" in row:
        details += f" Шанс {int(row['probability'])}%."
    if "roll" in row:
        details += f" Выпало {int(row['roll'])} из 100."
    if "wait" in row:
        details += f" На тот момент оставалось {int(row['wait'])} с."
    return (
        f"{moment:%d.%m %H:%M:%S} · {route}\n"
        f"Чат {int(row['chat'])} · сообщение #{int(row['msg'])}\n{details}"
    )


async def journal_page(redis, aid: int, page: int = 0) -> tuple[str, bool]:
    """Read only this account's bounded stream. Bot Redis clients decode responses."""
    start = max(0, min(page, (MAX_EVENTS - 1) // PAGE_SIZE)) * PAGE_SIZE
    rows = await redis.xrevrange(reply_decisions(aid), min=_cutoff(), count=MAX_EVENTS)
    lines = []
    for event_id, values in rows:
        try:
            lines.append(_line(event_id, values))
        except (ValueError, KeyError, TypeError, OverflowError, OSError):
            continue  # Ignore malformed/unknown entries without reflecting raw data into the bot.
    body = "\n\n".join(lines[start : start + PAGE_SIZE])
    if not body:
        body = "Решений пока нет." if not start else "Записи устарели. Обновите журнал."
    return f"Последние {MAX_EVENTS} решений за 24 часа · UTC\n\n{body}", len(
        lines
    ) > start + PAGE_SIZE
