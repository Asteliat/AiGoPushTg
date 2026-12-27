"""Explicit, transactional conversion of legacy agent keys after a verified backup."""

import asyncio

from sqlalchemy import select

from app.services.secrets import PREFIX, decrypt_secret, encrypt_secret, encryption_available
from app.storage.db import SessionFactory, engine
from app.storage.models import AIAgent


async def convert(db) -> int:
    if not encryption_available():
        raise RuntimeError("Укажите PROXY_ENCRYPTION_KEY перед преобразованием.")
    agents = (await db.scalars(select(AIAgent).with_for_update())).all()
    changed = 0
    for agent in agents:
        original = agent.api_key
        if not original:
            continue
        if original.startswith(PREFIX):
            # Reject a wrong key before committing any changes.
            decrypt_secret(original)
            continue
        token = encrypt_secret(original)
        if not token or not token.startswith(PREFIX) or decrypt_secret(token) != original:
            raise RuntimeError("Не удалось проверить результат шифрования.")
        agent.api_key = token
        changed += 1
    await db.commit()
    return changed


async def main():
    try:
        async with SessionFactory() as db:
            changed = await convert(db)
        print(f"Зашифровано ключей агентов — {changed}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
