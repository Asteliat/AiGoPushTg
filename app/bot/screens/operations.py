from aiogram import F

from app.bot.core import router, kb, check_cb, edit
from app.services.operations import snapshot, redis_client
from app.storage.db import SessionFactory


@router.callback_query(F.data == "ops:status")
async def status(c):
    if not await check_cb(c):
        return
    await c.answer()
    try:
        async with SessionFactory() as db, redis_client() as redis:
            state = await snapshot(db, redis)
    except Exception:
        await edit(
            c,
            "Не удалось получить сводку. Проверьте подключение к БД.",
            kb([[("Обновить", "ops:status")]]),
            answer_callback=False,
        )
        return
    icons = {True: "🟢", False: "🔴", None: "⚪"}
    lines = ["🩺 Состояние системы", ""]
    for key, label in dict(
        postgres="PostgreSQL", redis="Redis", worker="Воркер", bot="Бот", api="API"
    ).items():
        lines.append(f"{icons[state[key]]} {label}")
    accounts, queue = state["accounts"], state["queue"]
    lines += [
        "",
        f"Подключено {accounts['online']} из {accounts['total']} · на паузе {accounts['paused']}",
        f"Очередь уведомлений — {queue['count']}, старейшее ждёт {queue['age']} с.",
    ]
    for key, label in dict(database="БД", sessions="сессий").items():
        age = state["backups"][key]
        lines.append(
            f"Копия {label} — " + (f"{age // 3600} ч назад" if age is not None else "нет данных")
        )
    lines += ["", *["⚠️ " + p for p in state["issues"]]]
    if state["errors"]:
        lines += ["Последние сбои уведомлений за сутки (UTC)"]
        lines += [f"{e['time'][11:16]} · {e['category']} · {e['status']}" for e in state["errors"]]
    await edit(
        c,
        "\n".join(lines),
        kb([[("🔄 Обновить", "ops:status"), ("📊 Аналитика", "stats:7:total:0")]]),
        answer_callback=False,
    )
