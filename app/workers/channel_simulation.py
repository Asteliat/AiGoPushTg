"""Read-only prediction for a new channel post. No Telegram requests or random draws."""

from app.services.ai_responses import global_ai_enabled
from app.services.channels import (
    channel_agent_error,
    channel_comment_threshold_decision,
    effective_channel_reply_mode,
    resolve_channel_comment_policy,
)
from app.storage.models import AIAgent
from app.workers import redis_keys
from app.workers.channel_publication import ChannelSetting, channel_cooldown, channel_probability
from app.workers.send_policy import cooldown_state
from app.workers.reply_rules import KEY_NOTICE, agent_configured, has_encrypted_key


def _overrides(setting: ChannelSetting, unit: str) -> str:
    values = (("канал", setting.channel), ("агент", setting.agent), ("аккаунт", setting.account))
    return " → ".join(f"{name} {value}{unit}" for name, value in values if value is not None)


def _threshold(account, channel) -> str:
    enabled, action, minimum, interval = resolve_channel_comment_policy(account, channel)
    if not enabled:
        return "Бот не ждёт комментариев читателей."

    def after_wait(count):
        return channel_comment_threshold_decision(
            enabled=True, action=action, comment_count=count, minimum=minimum, was_waiting=True
        )

    if after_wait(0) == "wait":
        outcome = "Бот продолжит ждать, пока не наберётся минимум."
    elif minimum > 1 and after_wait(1) == "wait":
        outcome = "При нуле пропустит пост, иначе продолжит ждать до минимума."
    else:
        outcome = "Если комментариев всё ещё мало, пропустит пост."
    return (
        f"Минимум текстовых комментариев — {minimum}. Если их меньше, бот проверит "
        f"обсуждение снова не раньше чем через {max(1, interval)} с. {outcome}"
    )


async def _timers(redis, account_id: int, channel_id: int) -> str:
    busy, lock_ttl = await cooldown_state(
        redis, redis_keys.channel_cooldown_lock(account_id, channel_id)
    )
    active, remaining = await cooldown_state(
        redis, redis_keys.channel_reply_cooldown(account_id, channel_id)
    )
    lines = []
    if busy:
        duration = f" Блокировка истечёт через {lock_ttl} с." if lock_ttl is not None else ""
        lines.append(
            f"⏳ Сейчас идёт другая публикация.{duration} Если канал останется занят, "
            "бот отложит попытку на 60 с."
        )
    if active:
        duration = f"Осталось {remaining} с." if remaining is not None else "Срок неизвестен."
        lines.append(
            f"⏸ Сейчас действует пауза. {duration} Если она сохранится, бот пропустит отправку."
        )
    if active is None or busy is None:
        lines.append("⚠️ Не удалось проверить все таймеры Redis. Состояние отправки неизвестно.")
    return " ".join(lines) or "Сейчас канал свободен, пауза не действует."


async def simulate_channel(db, redis, account, channel, *, encrypted_present_only=False) -> str:
    """The caller checks account ownership and pause. This route ignores chat reply settings."""
    if not channel.enabled or not channel.reply_enabled:
        return "Комментария не будет. Включите комментарии к новым постам в карточке канала."
    if not account.ai_enabled:
        return "Комментария не будет. Включите ИИ для этого аккаунта."
    if not await global_ai_enabled(db):
        return "Комментария не будет. ИИ отключён для всего бота."
    if not account.ai_agent_id:
        return "Комментария не будет. Назначьте аккаунту ИИ-агента."
    agent = await db.get(AIAgent, account.ai_agent_id)
    limited = encrypted_present_only and has_encrypted_key(agent)
    if limited:
        if not agent.enabled or not agent_configured(agent, encrypted_present_only=True):
            return "Комментария не будет. Проверьте агента, адрес API и модель."
    elif error := channel_agent_error(agent):
        return f"Комментария не будет. {error}"

    probability = channel_probability(account, agent, channel)
    chance = min(100, probability.value)
    cooldown = channel_cooldown(account, agent, channel)
    automatic = effective_channel_reply_mode(account, channel) == "automatic"
    mode = "автопубликация" if automatic else "ручной режим"
    source = "канал" if channel.reply_mode_override is not None else "аккаунт"
    if not chance:
        verdict = "⏸ Комментария не будет. ИИ сможет сделать только анализ."
    elif not automatic:
        verdict = (
            "📝 Автоотправки не будет. Если ИИ предложит комментарий, он останется черновиком."
        )
    else:
        verdict = "➡️ Автоотправка возможна, если ИИ предложит комментарий и канал будет свободен."
    lines = [
        f"Новый пост · агент #{account.ai_agent_id} · {mode} ({source})",
        verdict,
        "Указаны настройки в порядке приоритета.",
        f"Шанс подготовки комментария — {chance}% ({_overrides(probability, '%')}).",
        f"Пауза между публикациями — {cooldown.value} с ({_overrides(cooldown, ' с')}).",
    ]
    if automatic and chance and cooldown.value:
        lines.append(await _timers(redis, account.id, channel.channel_id))
    elif not automatic and cooldown.value:
        lines.append("На черновики пауза не влияет.")
    lines.append(_threshold(account, channel))
    if limited:
        lines.append(KEY_NOTICE)
    lines.append(
        "Нужен пост с текстом или фото и доступное обсуждение. Бот проверит обсуждение "
        "и число комментариев в Telegram. Решение ИИ заранее неизвестно."
    )
    return "\n".join(lines)
