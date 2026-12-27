"""Private admin screens for AI usage and budget changes."""

from aiogram import F
from aiogram.fsm.state import State, StatesGroup
from sqlalchemy import select

from app.bot.core import (
    CANCEL, check_cb, check_msg, edit, finish_prompt, kb, page_buttons, prompt_message, router,
)
from app.services.budgets import PERIODS, SCOPES, budget_report, save_budget
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent

PAGE_SIZE = 6
REPORT = "budget:report:"
REPORT_PATH = r"(?:day|month|7d|30d):(?:agent|account):[0-9]{1,9}"
TARGET_PATH = r"(?:global:0|(?:agent|account):[1-9][0-9]{0,9})"


class BudgetInput(StatesGroup):
    values = State()


def _summary(stats):
    cost = stats["cost_usd"]
    amount = f"≈ {cost} USD" if cost is not None else "стоимость неизвестна"
    if stats["unknown_cost"] and cost is not None:
        amount += f" + без оценки {stats['unknown_cost']}"
    if stats["held_usd"] != "0":
        amount += f" · резерв {stats['held_usd']} USD"
    if stats["calls"] == stats["unknown_usage"] and stats["calls"]:
        tokens = "токены неизвестны"
    else:
        tokens = f"вход {stats['input_tokens']} · выход {stats['output_tokens']}"
        if stats["unknown_usage"]:
            tokens += f" · неполных данных {stats['unknown_usage']}"
    return (f"{amount}\nЗапросов {stats['calls']} · ошибок {stats['failed']} · {tokens}")


def _limits(item):
    lines = []
    for period, limit, label in (("day", "daily_usd", "День"), ("month", "monthly_usd", "Месяц")):
        cap = item[limit]
        shown = f"{cap} USD" if cap is not None else "без лимита"
        lines.append(f"{label} UTC · {shown}\n{_summary(item[period])}")
    if item["scope"] == "agent":
        lines.append(
            f"Тариф за 1 млн токенов в USD\nВход {item['input_per_million'] or 'не задан'} · "
            f"выход {item['output_per_million'] or 'не задан'}"
        )
    return "\n\n".join(lines)


@router.callback_query(F.data.startswith("budget:report:") & F.data.regexp(REPORT + REPORT_PATH + "$"))
async def report(c):
    if not await check_cb(c):
        return
    _, _, period, scope, page = c.data.split(":")
    async with SessionFactory() as db:
        data = await budget_report(db, period)
        labels = (select(AIAgent.id, AIAgent.name) if scope == "agent"
                  else select(Account.id, Account.display_name))
        names = dict((await db.execute(labels)).all())

    stats = {item["id"]: item for item in data[scope + "s"]}
    ids = sorted(set(names).union(stats), key=lambda key: key or 0)
    pages = max(1, (len(ids) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(int(page), pages - 1)
    lines = [
        f"💳 Расходы ИИ · {PERIODS[period]} UTC\n{_summary(data['totals'])}",
        "Оценка по тарифам на момент вызова. Повторные запросы учитываются отдельно.",
    ]
    buttons = [
        [(label, f"{REPORT}{value}:{scope}:0") for value, label in PERIODS.items()],
        [("По агентам", f"{REPORT}{period}:agent:0"), ("По аккаунтам", f"{REPORT}{period}:account:0")],
        [("🌐 Общий бюджет", "budget:view:global:0")],
    ]
    lines.append(("Агенты" if scope == "agent" else "Аккаунты") + f" · {page + 1}/{pages}")
    for key in ids[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        name = " ".join((names.get(key) or "").split())[:36]
        label = f"{SCOPES[scope]} #{key} {name}" if key else "Сравнение без аккаунта"
        lines.append(f"{label}\n{_summary(stats[key])}" if key in stats else f"{label} · нет запросов")
        if key in names:
            buttons.append([(f"⚙️ {label}", f"budget:view:{scope}:{key}")])
    buttons.extend(page_buttons(f"{REPORT}{period}:{scope}", page, pages))
    await edit(c, "\n\n".join(lines), kb(buttons))


async def _details(scope, target_id):
    async with SessionFactory() as db:
        data = await budget_report(db)
    return next((row for row in data["limits"]
                 if row["scope"] == scope and row["id"] == target_id), None)


def _title(scope, target_id):
    return SCOPES[scope] + (f" #{target_id}" if target_id else "")


@router.callback_query(F.data.startswith("budget:view:") & F.data.regexp("budget:view:" + TARGET_PATH + "$"))
async def view(c):
    if not await check_cb(c):
        return
    _, _, scope, key = c.data.split(":")
    item = await _details(scope, int(key))
    if item is None:
        await c.answer("Объект удалён.", show_alert=True)
        return
    await edit(
        c, f"💳 {_title(scope, item['id'])}\n\n{_limits(item)}\n\n"
        "Действуют все заданные лимиты. Бот резервирует сумму перед запросом. Без данных "
        "о токенах резерв сохраняется до конца периода. При активном лимите агенту нужны оба "
        "тарифа. Предупреждение при 80% поступает в основной лог.",
        kb([[("✏️ Изменить", f"budget:edit:{scope}:{key}")]]),
    )


def _editable(scope):
    fields = ["daily_usd", "monthly_usd"]
    if scope == "agent":
        fields.extend(["input_per_million", "output_per_million"])
    return fields


@router.callback_query(F.data.regexp("^budget:edit:" + TARGET_PATH + "$"))
async def start_edit(c, state):
    if not await check_cb(c):
        return
    _, _, scope, key = c.data.split(":")
    item = await _details(scope, int(key))
    if item is None:
        await c.answer("Объект удалён.", show_alert=True)
        return
    hint = "лимит на день и на месяц"
    if scope == "agent":
        hint += ", затем тарифы за миллион входных и выходных токенов"
    current = " ".join(item[field] or "-" for field in _editable(scope))
    back = f"budget:view:{scope}:{key}"
    await state.clear()
    await state.update_data(
        scope=scope, target_id=int(key), ui_chat_id=c.message.chat.id,
        ui_message_id=c.message.message_id, return_callback=back,
    )
    await state.set_state(BudgetInput.values)
    await edit(
        c, f"{_title(scope, item['id'])}\n\nВведите через пробел {hint} в USD.\n"
        f"Сейчас — {current}\n\nДефис отключает значение. Нулевой лимит останавливает запросы. "
        "Нулевой тариф означает бесплатные токены. Все поля будут заменены.",
        CANCEL, cancel_to=back,
    )


@router.message(BudgetInput.values)
async def save(m, state):
    if not await check_msg(m):
        return
    data = await state.get_data()
    scope, key = data["scope"], data["target_id"]
    fields = _editable(scope)
    parts = (m.text or "").split()
    if len(parts) != len(fields):
        await prompt_message(m, state, f"Нужно значений через пробел — {len(fields)}. Дефис отключает поле.")
        return
    values = {name: None if value == "-" else value for name, value in zip(fields, parts)}
    try:
        async with SessionFactory() as db:
            await save_budget(db, scope, key, **values)
            await db.commit()
    except ValueError as exc:
        await prompt_message(m, state, str(exc))
        return
    await finish_prompt(
        m, state, f"✅ {_title(scope, key)}. Настройки бюджета сохранены.",
        kb([[("Посмотреть бюджет", f"budget:view:{scope}:{key}")]]),
    )
