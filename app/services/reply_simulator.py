"""Read-only reply preview. The input is used for classification only."""

from app.services.reply_diagnostics import REASONS, ROUTES
from app.storage.models import Account, ChannelBinding, ChatBinding
from app.workers.channel_simulation import simulate_channel
from app.workers.redis_keys import reply_cooldown
from app.workers.reply_rules import (
    KEY_NOTICE,
    account_block,
    agent_configured,
    ai_access,
    has_encrypted_key,
    ordinary_route,
    ordinary_rules,
)
from app.workers.send_policy import cooldown_state
from app.workers.special_simulation import simulate_static, simulate_trigger


async def simulate(
    db,
    redis,
    *,
    aid: int,
    kind: str,
    binding_id: int,
    incoming: str = "",
    reply_to_me: bool = False,
    encrypted_present_only: bool = False,
    at=None,
) -> str:
    """The target always comes from a binding owned by this account, never the input."""
    account = await db.get(Account, aid)
    if not account:
        return "Аккаунт удалён. Вернитесь к списку аккаунтов."
    return await simulate_snapshot(
        db,
        redis,
        account,
        kind=kind,
        binding_id=binding_id,
        incoming=incoming,
        reply_to_me=reply_to_me,
        at=at,
        encrypted_present_only=encrypted_present_only,
    )


async def simulate_snapshot(
    db,
    redis,
    account,
    *,
    kind: str,
    binding_id: int,
    incoming: str = "",
    reply_to_me: bool = False,
    encrypted_present_only: bool = False,
    at=None,
) -> str:
    """Run the same checks for a loaded account or a read-only candidate snapshot."""
    aid = account.id
    if kind == "private" and binding_id == 0:
        binding = None
    elif kind in {"channel", "chat"}:
        binding = await db.get(ChannelBinding if kind == "channel" else ChatBinding, binding_id)
        if not binding or binding.account_id != aid:
            return "Привязка не найдена. Выберите диалог заново."
    else:
        return "Выберите сценарий заново."

    blocked = account_block(account, now=at)
    if blocked:
        return "⏸ Обработка остановлена. " + REASONS[blocked]
    if kind == "channel":
        return await simulate_channel(
            db, redis, account, binding, encrypted_present_only=encrypted_present_only
        )
    if len(incoming) > 4096 or not incoming.strip():
        return "Для проверки нужен текст от 1 до 4096 символов."
    incoming = incoming.strip()
    chat_id = binding.chat_id if binding else 0
    private = chat_id >= 0
    if not account.ai_enabled:
        if private:
            return await simulate_static(db, redis, account, incoming, chat_id)
        return "⏸ " + REASONS["ai_disabled"] + " Статический автоответчик работает только в личке."

    reason, agent = await ai_access(
        db, account, chat_id, selected=bool(binding and binding.enabled)
    )
    if reason:
        return "⏸ Ответ не запланирован. " + REASONS[reason]
    mode = "ручной" if account.reply_mode == "manual" else "автоматический"
    header = f"Режим — {mode} · агент #{agent.id}"
    configured = agent_configured(agent, encrypted_present_only=encrypted_present_only)
    if encrypted_present_only and has_encrypted_key(agent):
        header += "\n" + KEY_NOTICE
    trigger = await simulate_trigger(db, redis, account, incoming, configured=configured)
    if trigger is not None:
        return f"{header}\n{trigger}"

    route = ordinary_route(
        private=private,
        username=account.username,
        incoming=incoming,
        addressed=reply_to_me,
    )
    rules = await ordinary_rules(db, account, agent, route)
    lines = [
        header,
        f"Триггер не совпал. Сценарий — {ROUTES[route].lower()}.",
        f"Вероятность — {rules.probability}% · {rules.probability_source}",
        f"Интервал — {rules.cooldown} с · {rules.cooldown_source}",
    ]
    if rules.probability == 0:
        lines.append("⏸ Ответа не будет. Для этого сценария задано 0%.")
    else:
        active, remaining = (
            await cooldown_state(redis, reply_cooldown(aid, chat_id))
            if rules.cooldown
            else (False, None)
        )
        if active is None:
            lines.append("⚠️ Redis недоступен. Проверить текущий интервал не удалось.")
        elif active:
            duration = f" Осталось {remaining} с." if remaining is not None else " Срок неизвестен."
            lines.append("⏸ Сейчас ответ будет пропущен." + duration)
        elif not configured:
            lines.append("⏸ " + REASONS["agent_setup"])
        else:
            action = (
                "подготовит черновик для оператора"
                if account.reply_mode == "manual"
                else "попробует отправить ответ в чат"
            )
            condition = "Если сообщение пройдёт отбор, бот" if rules.probability < 100 else "Бот"
            lines.append(f"➡️ {condition} запросит ответ у модели и при успехе {action}.")
            if route == "proactive":
                lines.append("Прогноз не учитывает результат генерации.")
    return "\n".join(lines)
