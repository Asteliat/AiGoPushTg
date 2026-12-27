"""Publication outcomes and override resolution for channel posts."""

from __future__ import annotations

from dataclasses import dataclass

PUBLICATION_STATUS_TEXT: dict[str, str] = {
    "published": "Комментарий опубликован ответом на исходную публикацию.",
    "manual": "Подготовлен черновик. Ручной режим: комментарий не опубликован.",
    "skipped_probability": "ИИ проанализировал пост, но вероятность не выбрала подготовку комментария.",
    "skipped_ai": "ИИ решил, что отдельный комментарий к публикации не нужен.",
    "skipped_cooldown": "Публикация пропущена из-за паузы между ответами.",
    "approved": "Ответ подготовлен, ожидает публикации.",
    "publishing": "Публикация выполняется.",
    "needs_review": "Проверьте настройки и обсуждение вручную. Автоотправки не будет.",
    "skipped_policy": "Публикация отменена после изменения настроек или истечения срока.",
}

_FALLBACK_STATUS_TEXT = "Ответ не опубликован."


def publication_status_text(status: str) -> str:
    """Operator-facing sentence for a channel publication status."""
    return PUBLICATION_STATUS_TEXT.get(status, _FALLBACK_STATUS_TEXT)


def first_defined(*values: object) -> object:
    """First value that is not ``None``; used for channel -> agent -> account overrides."""
    for value in values:
        if value is not None:
            return value
    return None


@dataclass(frozen=True, slots=True)
class ChannelSetting:
    """Overrides, in the same order used to choose the effective value."""

    channel: int | None
    agent: int | None
    account: int

    @property
    def value(self) -> int:
        return max(0, int(first_defined(self.channel, self.agent, self.account) or 0))


def channel_probability(account, agent, channel) -> ChannelSetting:
    return ChannelSetting(
        channel.reply_probability_override,
        agent.channel_reply_probability_override,
        account.channel_reply_probability,
    )


def channel_cooldown(account, agent, channel) -> ChannelSetting:
    return ChannelSetting(
        channel.reply_cooldown_seconds_override,
        agent.channel_reply_cooldown_seconds_override,
        account.channel_reply_cooldown_seconds,
    )
