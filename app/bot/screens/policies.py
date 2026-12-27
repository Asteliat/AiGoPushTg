"""Private account policy screens. Navigation restores only read-only destinations."""

from __future__ import annotations

import asyncio
import secrets
import time

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from redis.asyncio import Redis
from sqlalchemy import select

from app.bot.core import (
    CANCEL,
    check_cb,
    check_msg,
    delete_msg,
    edit,
    edit_anchor,
    finish_prompt,
    kb,
    page_buttons,
    prompt_message,
    router,
    with_nav,
)
from app.services import account_policies as policies
from app.settings import get_settings
from app.storage.db import SessionFactory
from app.storage.models import ChannelBinding, ChatBinding

_DAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
_LABELS = {
    "schedule": "Расписание",
    "reply_mode": "Ответы в чатах",
    "channel_reply_mode": "Посты каналов",
    "channel_chat_replies_enabled": "Диалоги с читателями",
    "reply_cooldown_seconds_override": "Пауза в чатах, с",
    "channel_reply_cooldown_seconds": "Пауза в каналах, с",
    "channel_reply_probability": "Шанс комментария, %",
    "channel_wait_seconds": "Ожидание, с",
    "channel_min_comments": "Минимум комментариев",
    "channel_insufficient_action": "Если комментариев мало",
}
_VALUES = {
    "manual": "черновики",
    "automatic": "автоотправка",
    "wait": "ждать",
    "skip": "пропустить",
    "skip_empty": "пропустить пустые обсуждения",
    "off": "выключено",
    "off_wait": "выключено (ждать)",
    "off_skip": "выключено (пропуск)",
    "off_empty": "выключено (пустые)",
}


class PolicyInput(StatesGroup):
    text = State()


def _describe(key, value):
    if key == "schedule":
        if value is None:
            return "круглосуточно"
        days = " ".join(_DAYS[day] for day in value["days"])
        return f"{days} · {value['start']}–{value['end']} · {value['timezone']}"
    if value is None:
        return "наследуется"
    if isinstance(value, bool):
        return "вкл" if value else "выкл"
    return _VALUES.get(value, str(value))


def parse_schedule(text):
    """Monday is 1 on screen and 0 in the persisted policy."""
    try:
        zone, days, hours = text.split()
        start, end = hours.split("-")
        selected = [int(day) - 1 for day in days.split(",")]
    except ValueError:
        raise ValueError("Используйте формат Europe/Moscow 1,2,3,4,5 09:00-18:00") from None
    return {"timezone": zone, "days": selected, "start": start, "end": end}


@router.callback_query(F.data.regexp(r"^policy:home:[0-9]+$"))
async def home(c, state: FSMContext):
    if not await check_cb(c):
        return
    await state.clear()
    aid = int(c.data.split(":")[2])
    try:
        async with SessionFactory() as db:
            data = await policies.get_policies(db, aid)
    except ValueError as exc:
        await c.answer(str(exc), show_alert=True)
        return
    hours = data["settings"]["schedule"]
    status = "рабочее время" if data["schedule_open"] else "нерабочее время"
    rows = [[("🕒 Задать расписание", f"policy:hours:{aid}")]]
    if hours:
        rows.append([("Круглосуточно", f"policy:trial:{aid}:clear:0")])
    rows.extend(
        [
            [
                ("🧩 Шаблоны", f"policy:templates:{aid}:0"),
                ("🕓 Версии", f"policy:versions:{aid}:0"),
            ],
            [("Создать шаблон из настроек", f"policy:save:{aid}")],
        ]
    )
    await edit(
        c,
        f"🕒 Правила аккаунта #{aid}\n\n{_describe('schedule', hours)}\nСейчас {status}.\n\n"
        "Расписание действует для чатов, триггеров, автоответчика и комментариев канала. "
        "Перед применением шаблона или версии вы увидите все изменения. "
        "Сессии, ключи, агенты, тексты и история в шаблоны не входят.",
        kb(rows),
    )


@router.callback_query(F.data.regexp(r"^policy:(templates|versions):[0-9]+:[0-9]+$"))
async def catalog(c):
    if not await check_cb(c):
        return
    _, section, raw, number = c.data.split(":")
    aid, page = int(raw), int(number)
    try:
        async with SessionFactory() as db:
            entries = (await policies.get_policies(db, aid))[section]
    except ValueError as exc:
        await c.answer(str(exc), show_alert=True)
        return
    versions = section == "versions"
    title = "Настройки до предыдущих изменений · UTC" if versions else "Общие шаблоны"
    pages = max(1, (len(entries) + 7) // 8)
    page = min(page, pages - 1)
    rows = []
    for item in entries[page * 8 : (page + 1) * 8]:
        label = (
            f"#{item['id']} · {item['created_at'][:16].replace('T', ' ')}"
            if versions
            else item["name"]
        )
        rows.append([(label, f"policy:trial:{aid}:{section}:{item['id']}")])
    rows += page_buttons(f"policy:{section}:{aid}", page, pages)
    hint = "Выберите запись для сравнения." if entries else "Здесь пока нет записей."
    await edit(c, f"{title} · #{aid}\n\n{hint}", kb(rows))


@router.callback_query(F.data.regexp(r"^policy:(hours|save):[0-9]+$"))
async def prompt(c, state: FSMContext):
    if not await check_cb(c):
        return
    _, action, raw = c.data.split(":")
    await state.clear()
    await state.update_data(
        ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id,
        return_callback=f"policy:home:{raw}",
        policy_aid=int(raw),
        policy_action=action,
    )
    await state.set_state(PolicyInput.text)
    text = (
        "Введите часовой пояс IANA, дни недели и часы одной строкой.\n\n"
        "Europe/Moscow 1,2,3,4,5 09:00-18:00\n\n"
        "1 — понедельник, 7 — воскресенье. Для ночной смены укажите день её начала "
        "и, например, 22:00-06:00. Одинаковые часы означают смену 24 часа."
        if action == "hours"
        else "Как назвать общий шаблон? Пришлите до 60 символов без личных данных. "
        "Будут сохранены режимы ответов, интервалы, расписание и условия комментариев."
    )
    await edit(c, text, CANCEL)


async def _comparison(state, aid, plan):
    await state.clear()
    changes = plan["changes"]
    lines = [f"🔎 Сравнение · #{aid}", ""]
    for key, (old, new) in changes.items():
        lines.append(f"{_LABELS[key]} · {_describe(key, old)} → {_describe(key, new)}")
    rows = []
    if changes:
        nonce = secrets.token_urlsafe(10)
        await state.update_data(
            policy_pending={
                "aid": aid,
                "after": plan["after"],
                "revision": plan["revision"],
                "nonce": nonce,
                "expires": time.time() + 600,
            }
        )
        lines.append("\nИзменения вступят в силу только после подтверждения.")
        rows.append([("🧪 Проверить на примерах", f"policy:sets:{aid}:{nonce}:0")])
        rows.append([("✅ Применить изменения", f"policy:apply:{aid}:{nonce}")])
    else:
        lines.append("Настройки совпадают.")
    rows.append([("Вернуться к правилам", f"policy:home:{aid}")])
    return "\n".join(lines), kb(rows)


@router.message(PolicyInput.text)
async def input_text(m, state: FSMContext):
    if not await check_msg(m):
        return
    data = await state.get_data()
    aid = data["policy_aid"]
    raw = (m.text or "").strip()
    try:
        async with SessionFactory() as db:
            if data["policy_action"] == "save":
                await policies.save_template(db, aid, raw)
                await db.commit()
                await finish_prompt(
                    m,
                    state,
                    "Шаблон сохранён.",
                    kb([[("Мои шаблоны", f"policy:templates:{aid}:0")]]),
                )
                return
            plan = await policies.preview_policy(
                db, None, aid, patch={"schedule": parse_schedule(raw)}
            )
    except ValueError as exc:
        await prompt_message(m, state, f"{exc}\nПопробуйте ещё раз.")
        return
    await delete_msg(m)
    text, keyboard = await _comparison(state, aid, plan)
    if not await edit_anchor(m.bot, data, text, keyboard):
        await m.answer(text, reply_markup=with_nav(keyboard, None))


@router.callback_query(F.data.regexp(r"^policy:trial:[0-9]+:(templates|versions|clear):[0-9]+$"))
async def trial(c, state: FSMContext):
    if not await check_cb(c):
        return
    _, _, raw, section, idx = c.data.split(":")
    aid = int(raw)
    proposal = {
        "templates": {"template_id": int(idx)},
        "versions": {"version_id": int(idx)},
        "clear": {"patch": {"schedule": None}},
    }[section]
    try:
        async with SessionFactory() as db:
            plan = await policies.preview_policy(db, None, aid, **proposal)
    except ValueError as exc:
        await c.answer(str(exc), show_alert=True)
        return
    await edit(c, *await _comparison(state, aid, plan))


async def _pending(c, state):
    aid, nonce = c.data.split(":")[2:4]
    pending = (await state.get_data()).get("policy_pending", {})
    if (
        pending.get("aid") != int(aid)
        or pending.get("nonce") != nonce
        or pending.get("expires", 0) <= time.time()
    ):
        await c.answer("Сравнение устарело. Откройте настройки заново.", show_alert=True)
        return None
    return pending


async def _sample_cases(db, aid):
    """Fixed fictional examples. Never read or copy text from the message journal."""
    examples = []
    chat = await db.scalar(
        select(ChatBinding)
        .where(ChatBinding.account_id == aid, ChatBinding.enabled.is_(True))
        .order_by(ChatBinding.id)
        .limit(1)
    )
    if chat:
        examples.append(
            {
                "name": f"Пример в чате #{chat.id}",
                "kind": "chat",
                "binding_id": chat.id,
                "incoming": "В какое время вы работаете?",
                "reply_to_me": chat.chat_id < 0,
            }
        )
    channel = await db.scalar(
        select(ChannelBinding)
        .where(
            ChannelBinding.account_id == aid,
            ChannelBinding.enabled.is_(True),
            ChannelBinding.reply_enabled.is_(True),
        )
        .order_by(ChannelBinding.id)
        .limit(1)
    )
    if channel:
        examples.append(
            {
                "name": f"Пост канала #{channel.id}",
                "kind": "channel",
                "binding_id": channel.id,
            }
        )
    examples.append({"name": "ЛС без привязки", "kind": "private", "incoming": "Добрый день!"})
    return examples


@router.callback_query(F.data.regexp(r"^policy:sets:[0-9]+:[A-Za-z0-9_-]+:[0-9]+$"))
async def choose_suite(c, state: FSMContext):
    if not await check_cb(c) or not (proposal := await _pending(c, state)):
        return
    aid, nonce = proposal["aid"], proposal["nonce"]
    try:
        async with SessionFactory() as db:
            suites = (await policies.get_policies(db, aid))["suites"]
    except ValueError as exc:
        await c.answer(str(exc), show_alert=True)
        return
    pages = max(1, (len(suites) + 7) // 8)
    page = min(int(c.data.split(":")[-1]), pages - 1)
    rows = [[("Типовые примеры", f"policy:test:{aid}:{nonce}:0:0")]]
    for suite in suites[8 * page : 8 * (page + 1)]:
        rows.append(
            [(f"{suite['name']} · {suite['count']}", f"policy:test:{aid}:{nonce}:{suite['id']}:0")]
        )
    rows += page_buttons(f"policy:sets:{aid}:{nonce}", page, pages)
    rows.append([("К изменениям", f"policy:review:{aid}:{nonce}")])
    await edit(
        c,
        "🧪 Примеры для сравнения\n\nВыберите готовый набор или типовые примеры для "
        "первого активного чата, канала и личных сообщений. Симулятор не вызывает ИИ "
        "и не отправляет сообщения.",
        kb(rows),
    )


@router.callback_query(F.data.regexp(r"^policy:test:[0-9]+:[A-Za-z0-9_-]+:[0-9]+:[0-9]+$"))
@router.callback_query(F.data.regexp(r"^policy:review:[0-9]+:[A-Za-z0-9_-]+$"))
async def test_changes(c, state: FSMContext):
    if not await check_cb(c) or not (proposal := await _pending(c, state)):
        return
    aid, nonce = proposal["aid"], proposal["nonce"]
    parts = c.data.split(":")
    review = parts[1] == "review"
    await c.answer()
    try:
        async with (
            asyncio.timeout(7),
            SessionFactory() as db,
            Redis.from_url(
                get_settings().redis_url, decode_responses=True, socket_timeout=1
            ) as redis,
        ):
            options = {}
            if not review:
                suite, page = map(int, parts[4:6])
                options = {"suite_id": suite} if suite else {"cases": await _sample_cases(db, aid)}
            plan = await policies.preview_policy(db, redis, aid, patch=proposal["after"], **options)
            if plan["revision"] != proposal["revision"]:
                await state.clear()
                raise ValueError("Настройки изменились. Сравните их ещё раз.")
    except (ValueError, TimeoutError) as exc:
        error = (
            str(exc) if isinstance(exc, ValueError) else "Проверка заняла слишком много времени."
        )
        await edit(c, error, kb([[("К правилам", f"policy:home:{aid}")]]), answer_callback=False)
        return
    if review:
        await edit(c, *await _comparison(state, aid, plan), answer_callback=False)
        return
    results = plan["results"]
    page = min(page, len(results) - 1)
    entry = results[page]
    rows = page_buttons(f"policy:test:{aid}:{nonce}:{suite}", page, len(results))
    rows.append([("Выбрать набор", f"policy:sets:{aid}:{nonce}:0")])
    rows.append([("К изменениям", f"policy:review:{aid}:{nonce}")])
    await edit(
        c,
        f"🧪 {entry['name']} · {page + 1}/{len(results)}\n\nДо\n{entry['before'][:1750]}"
        f"\n\nПосле\n{entry['after'][:1750]}",
        kb(rows),
        answer_callback=False,
    )


@router.callback_query(F.data.regexp(r"^policy:apply:[0-9]+:[A-Za-z0-9_-]+$"))
async def apply(c, state: FSMContext):
    if not await check_cb(c) or not (pending := await _pending(c, state)):
        return
    aid = pending["aid"]
    try:
        async with SessionFactory() as db:
            await policies.apply_policy(
                db,
                int(aid),
                patch=pending["after"],
                revision=pending["revision"],
                confirm=True,
                actor_id=c.from_user.id,
            )
            await db.commit()
    except ValueError as exc:
        await state.clear()
        await c.answer(str(exc), show_alert=True)
        return
    await state.clear()
    await edit(
        c,
        "Изменения применены. Прежние настройки доступны в версиях.",
        kb([[("Открыть правила", f"policy:home:{aid}")]]),
    )
