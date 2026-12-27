import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation

from app.bot.ui import router
from app.settings import get_settings
from app.storage.db import engine


async def main() -> None:
    cfg = get_settings()
    cfg.validate_production("bot")
    logging.basicConfig(level=cfg.log_level.upper())
    if not cfg.bot_token:
        raise RuntimeError("BOT_TOKEN не задан в .env")
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "sessions").mkdir(parents=True, exist_ok=True)
    bot = Bot(token=cfg.bot_token)
    # Serialize one operator's updates so validation and consumption of an FSM
    # confirmation cannot race another button or a new message.
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.include_router(router)
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
