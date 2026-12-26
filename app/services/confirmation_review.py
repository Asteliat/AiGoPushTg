"""Notify a human about an addressed confirmation with no explanatory prompt.

A caption like «Подтвердить» says nothing about the action being approved. This
path never selects a button, visits its URL or sends anything to the group.
"""

from __future__ import annotations

import re
import unicodedata

from telethon import utils
from telethon.tl.types import MessageEntityMentionName, MessageEntityTextUrl, PeerChannel

_REVIEW_CAPTION = re.compile(
    r"(?:да,? )?я (?:[-–—] )?(?:настоящий |живой )?человек|"
    r"(?:подтвердить|подтверждаю)(?:,? что я человек)?|"
    r"пройти проверку|пройти верификацию|"
    r"i(?: am|['’]m) (?:a )?human|confirm|verify(?: me)?"
)
_DECORATION = " ✅☑✓✔🟢👤🤖🔘🔒🔓👉👇!.,«»\ufe0f"
_HANDLE = re.compile(r"(?<![\w@/])@([a-zA-Z0-9_]+)(?![\w@])")


def review_captions(message) -> list[str]:
    """Only whole captions of non-link buttons may appear in the operator notice."""
    captions = []
    for row in getattr(message, "buttons", None) or ():
        for button in row or ():
            if getattr(button, "url", None):
                continue
            text = " ".join((getattr(button, "text", None) or "").split())
            label = unicodedata.normalize("NFKC", text).casefold().strip(_DECORATION)
            if _REVIEW_CAPTION.fullmatch(label) and text not in captions:
                captions.append(text[:80])
    return captions


async def addressed_for_review(event, *, user_id: int, username: str | None) -> bool:
    """Require a specific recipient. Conflicting evidence wins over a name or flag."""
    message = event.message
    if getattr(message, "fwd_from", None):
        return False
    handles = {s.casefold() for s in _HANDLE.findall(message.message or "")}
    if handles and handles != {(username or "").lstrip("@").casefold()}:
        return False

    ids = set()
    for entity in getattr(message, "entities", None) or ():
        if isinstance(entity, MessageEntityMentionName):
            ids.add(entity.user_id)
        elif isinstance(entity, MessageEntityTextUrl):
            match = re.fullmatch(r"tg://user\?id=([0-9]+)", entity.url)
            if match:
                ids.add(int(match[1]))
    if ids and ids != {user_id}:
        return False

    header = getattr(message, "reply_to", None)
    # In a forum, the topic root alone does not address its creator.
    topic_only = getattr(header, "forum_topic", False) and not getattr(
        header, "reply_to_top_id", None
    )
    if header is not None and not topic_only:
        replied = await event.get_reply_message()
        return getattr(replied, "sender_id", None) == user_id

    return bool(ids or handles or getattr(message, "mentioned", False))


def review_notice(
    *, account: str, group: str, chat_id: int, message_id: int, captions: list[str]
) -> str:
    """Link to the original group message, never to a URL supplied by its sender."""
    bare_id, peer = utils.resolve_id(chat_id)
    location = (
        f"https://t.me/c/{bare_id}/{message_id}"
        if peer is PeerChannel
        else f"Сообщение №{message_id}"
    )
    return (
        "🔎 Подтверждение · проверьте вручную\n"
        f"Аккаунт: {' '.join(account.split())}\n"
        f"Группа: {' '.join(group.split()) or chat_id}\n"
        f"Кнопки: {', '.join(captions[:4])}\n"
        "Кнопка не нажата. Откройте сообщение и проверьте, что именно вы подтверждаете.\n"
        f"{location}"
    )
