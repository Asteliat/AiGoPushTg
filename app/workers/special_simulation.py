"""Read-only previews of private static replies and priority trigger rules."""

from app.services.reply_diagnostics import REASONS
from app.workers import redis_keys
from app.workers.autoresponder import static_reply_settings
from app.workers.send_policy import cooldown_state, matching_trigger


def _pause_message(active: bool | None, seconds: int | None) -> str:
    if active is None:
        return "⚠️ Результат неизвестен. Не удалось проверить паузу в Redis."
    duration = f"Осталось {seconds} с." if seconds is not None else "Срок неизвестен."
    return f"⏸ Сейчас ответ будет пропущен. Действует пауза. {duration}"


async def simulate_trigger(
    db,
    redis,
    account,
    incoming: str,
    *,
    configured: bool = True,
) -> str | None:
    aid = int(account.id)
    rule = await matching_trigger(db, aid, incoming)
    if rule is None:
        return None

    if rule.scope == "local":
        scope = "Локальный триггер"
    elif rule.scope == "empty_only":
        scope = "Глобальный триггер для аккаунтов без локальных правил"
    else:
        scope = "Глобальный триггер для всех аккаунтов"
    lines = [
        f"{scope} #{rule.rule_id}",
        (
            "Приоритет у локальных правил, затем у глобальных. В каждой группе берётся первое "
            "совпадение по номеру. Вероятность обычного ответа не применяется."
        ),
        (
            f"Интервал правила — {rule.cooldown_seconds} с · между триггерами аккаунта — "
            f"{rule.message_cooldown_seconds} с."
        ),
    ]
    # The worker waits for the account lock before testing the timers.
    busy, _ = await cooldown_state(redis, redis_keys.trigger_lock(aid))
    if busy is None:
        lines.append("⚠️ Результат неизвестен. Не удалось проверить занятость аккаунта в Redis.")
    elif busy:
        lines.append("⏳ Другой триггер ещё обрабатывается. После него пауза может измениться.")
    else:
        active, remaining = await cooldown_state(redis, *rule.cooldowns(aid))
        if active is not False:
            lines.append(_pause_message(active, remaining))
        elif not configured:
            lines.append("⏸ " + REASONS["agent_setup"])
        elif account.reply_mode == "manual":
            lines.append(
                "➡️ Бот запросит черновик у модели для оператора. В чат ничего не отправит."
            )
        else:
            lines.append(
                "➡️ Бот запросит ответ у модели и при успехе попробует отправить его в чат."
            )
    return "\n".join(lines)


async def simulate_static(db, redis, account, incoming: str, chat_id: int) -> str:
    aid = int(account.id)
    settings = await static_reply_settings(db, aid)
    reason = settings.skip_reason(incoming)
    if reason == "ai_disabled":
        return "⏸ ИИ и статический автоответчик выключены. Ответа не будет."

    condition = "по ключевым словам" if settings.terms else "на любой текст"
    lines = [
        f"Статический автоответчик в личке · {condition} · без ИИ",
        f"Интервал для одного собеседника — {settings.cooldown} с.",
    ]
    if reason:
        lines.append("⏸ Ответа не будет. " + REASONS[reason])
    elif not chat_id:
        if settings.cooldown:
            lines.append("⚠️ Сообщение подходит. Собеседник не выбран, его паузу проверить нельзя.")
        else:
            lines.append("➡️ Собеседник не выбран. Без паузы бот попробует отправить готовый ответ.")
    else:
        active, remaining = (
            await cooldown_state(redis, redis_keys.autoresponder_cooldown(aid, chat_id))
            if settings.cooldown
            else (False, None)
        )
        if active is not False:
            lines.append(_pause_message(active, remaining))
        else:
            lines.append("➡️ Бот попробует автоматически отправить готовый ответ в личку.")
    return "\n".join(lines)
