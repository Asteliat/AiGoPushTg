"""Read-only bot views of hourly decision counters."""

from aiogram import F
from sqlalchemy import select

from app.bot.core import router, check_cb, edit, kb, page_buttons
from app.services.analytics import report
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent

TABS = {"total": "Сводка", "accounts": "Аккаунты", "agents": "Агенты", "chats": "Чаты"}


@router.callback_query(F.data.regexp(r"^stats:(1|7|30):(total|accounts|agents|chats):[0-9]+$"))
async def overview(c):
    if not await check_cb(c):
        return
    _, period, tab, page = c.data.split(":")
    page = int(page)
    async with SessionFactory() as db:
        data = await report(db, int(period))
        names = {}
        if tab == "accounts":
            names = dict((await db.execute(select(Account.id, Account.display_name))).all())
        if tab == "agents":
            names = dict((await db.execute(select(AIAgent.id, AIAgent.name))).all())
    total = data["totals"]
    lines = [f"📊 {TABS[tab]} · {period} дн. · UTC", ""]
    rows = []
    if tab == "total":
        lines += [
            f"Решений воркера — {total['total']}",
            f"Ответов отправлено — {total['sent']}, в том числе комментариев — {total['published']}",
            f"Ручных черновиков — {total['prepared']}",
            f"Пропусков — {total['skipped']} · Ожиданий — {total['waiting']}",
            f"Ошибок — {total['failed']}",
        ]
        if data["reasons"]:
            lines += ["", "Частые причины"]
            lines += [f"{r['count']} × {r['name']}" for r in data["reasons"][:6]]
    else:
        items = data[tab]
        for item in items[page * 8 : page * 8 + 8]:
            label = names.get(item["id"]) or (f"#{item['id']}" if item["id"] else "Без агента")
            lines += [
                str(label)[:72],
                f"Решений {item['total']} · отправлено {item['sent']} · ошибок {item['failed']}",
                "",
            ]
        rows = page_buttons(f"stats:{period}:{tab}", page, (len(items) + 7) // 8)
    if not total["total"]:
        lines.append("Решения появятся после запуска обновлённого воркера.")
    rows += [
        [
            (("✓ " if period == p else "") + name, f"stats:{p}:{tab}:0")
            for p, name in {"1":"Сегодня", "7":"7 дней", "30":"30 дней"}.items()
        ],
        [(name, f"stats:{period}:{k}:0") for k, name in TABS.items() if k != tab],
    ]
    await edit(c, "\n".join(lines), kb(rows))
