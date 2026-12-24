"""Captcha answering rules for Telegram verification prompts.

The solver service (:mod:`app.services.captcha_client`) decides *what* the answer to a
prompt is. This module decides *whether* an answer may be sent at all and how it maps
back to Telegram: which buttons may be offered as options, which prompts must never be
answered, and what a typed answer has to look like.

Every rule here is deliberately conservative. A wrong captcha answer can mute or kick
an account, so an unrecognised prompt is reported to the operator instead of guessed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from app.services.challenge_monitor import is_destructive_label

MAX_ANSWER_LENGTH = 32
MAX_WAIT_SECONDS = 120

# Prompts that ask for personal data are never answered automatically.
_PERSONAL_DATA = re.compile(
    r"номер\s+телефона|телефон|пароль|паспорт|банковск\w*\s+карт|номер\s+карт|cvv|cvc|"
    r"e-?mail|почт\w+\s+адрес|домашн\w+\s+адрес|адрес\s+прожив|"
    r"phone\s+number|password|passport|credit\s+card|card\s+number|home\s+address",
    re.IGNORECASE,
)

_ORDINAL_DIGITS = re.compile(
    r"(?:нажми(?:те)?|выбери(?:те)?|кликни(?:те)?|press|click|choose)\s+(?:на\s+|the\s+)?"
    r"(?P<num>\d{1,2})\s*-?\s*(?:ю|я|ый|ой|ая|е|th|st|nd|rd)?\s*"
    r"(?:кнопк|символ|цифр|букв|вариант|button|symbol|digit|letter|option)",
    re.IGNORECASE,
)
_ORDINAL_WORDS = re.compile(
    r"(?:нажми(?:те)?|выбери(?:те)?|кликни(?:те)?)\s+(?:на\s+)?"
    r"(?P<word>перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)",
    re.IGNORECASE,
)
_ORDINAL_VALUES = {
    "перв": 1,
    "втор": 2,
    "трет": 3,
    "четверт": 4,
    "пят": 5,
    "шест": 6,
    "седьм": 7,
    "восьм": 8,
    "девят": 9,
    "десят": 10,
}

_WAIT_SECONDS = re.compile(
    r"(?:подожди(?:те)?|ждать|wait)\s+(?:около\s+|примерно\s+)?(?P<num>\d{1,5})\s*"
    r"(?:секунд|сек|seconds|sec|s\b)",
    re.IGNORECASE,
)


def asks_for_personal_data(prompt: str | None) -> bool:
    """True when a prompt asks for data an account must never hand over."""
    return bool(prompt and _PERSONAL_DATA.search(prompt))


def clean_answer(answer: str | None) -> str | None:
    """A typed answer must be one short line and must not look like a bot command."""
    if not answer:
        return None
    text = " ".join(answer.split())
    if not text or len(text) > MAX_ANSWER_LENGTH or text.startswith("/"):
        return None
    return text


def pressable_options(rows: Sequence[Sequence[str]]) -> tuple[str, ...]:
    """Button captions that may be offered to the solver and pressed afterwards."""
    return tuple(
        caption.strip()
        for row in rows
        for caption in row
        if isinstance(caption, str) and caption.strip() and not is_destructive_label(caption)
    )


def _canonical(value: str) -> str:
    return "".join(symbol for symbol in value.casefold() if symbol.isalnum())


def find_button(rows: Sequence[Sequence[str]], label: str) -> tuple[int, int] | None:
    """Position of the button whose caption matches ``label``."""
    target = _canonical(label)
    if not target:
        return None
    for row_index, row in enumerate(rows):
        for column_index, caption in enumerate(row):
            if isinstance(caption, str) and _canonical(caption) == target:
                return row_index, column_index
    return None


def find_pressable_button(rows: Sequence[Sequence[str]], label: str) -> tuple[int, int] | None:
    """Position of a matching button that may be pressed: never a destructive one."""
    position = find_button(rows, label)
    if position is None:
        return None
    row_index, column_index = position
    caption = rows[row_index][column_index]
    if not isinstance(caption, str) or is_destructive_label(caption):
        return None
    return position


def ordinal_index(prompt: str | None) -> int | None:
    """1-based position of the button a prompt asks to press, when it names one."""
    if not prompt:
        return None
    digits = _ORDINAL_DIGITS.search(prompt)
    if digits:
        value = int(digits.group("num"))
        return value if 1 <= value <= 20 else None
    words = _ORDINAL_WORDS.search(prompt)
    if words:
        return _ORDINAL_VALUES.get(words.group("word").casefold())
    return None


def wait_seconds(prompt: str | None) -> int:
    """Seconds a prompt asks to wait before answering, capped for safety."""
    if not prompt:
        return 0
    found = _WAIT_SECONDS.search(prompt)
    if not found:
        return 0
    return min(MAX_WAIT_SECONDS, max(0, int(found.group("num"))))


def format_captcha_log(
    *,
    account_id: int,
    account_name: str,
    chat_title: str,
    sender_name: str,
    prompt: str | None,
    reason: str,
) -> str:
    """One bounded line about a captcha the account did not answer on its own."""
    question = " ".join((prompt or "").split())[:300] or "без текста"
    return (
        "🧩 Капча не пройдена автоматически\n"
        f"Аккаунт: {account_name} · #{account_id}\n"
        f"Группа: {chat_title or 'без названия'}\n"
        f"Бот: {sender_name or 'неизвестен'}\n"
        f"Вопрос: {question}\n"
        f"Причина: {reason}"
    )
