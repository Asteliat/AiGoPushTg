from contextlib import asynccontextmanager
import asyncio
import hmac

from fastapi import Depends, FastAPI, Header, HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.settings import get_settings
from app.services.operations import service_heartbeat
from app.storage.db import engine, get_session
from app.storage.models import Account, AIAgent, Persona

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    cfg = get_settings()
    cfg.validate_production("api")
    heartbeat = asyncio.create_task(service_heartbeat("api"))
    try:
        yield
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        await engine.dispose()


app = FastAPI(title="AiGoPushTg API", version="0.2.0", lifespan=lifespan)


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if not settings.api_secret_key:
        raise HTTPException(status_code=503, detail="API_SECRET_KEY не настроен.")
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.api_secret_key):
        raise HTTPException(status_code=401, detail="Требуется корректный X-API-Key.")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "aigopushtg-api"}


@app.get("/ready")
async def ready(session: AsyncSession = Depends(get_session)) -> dict[str, str]:
    """Readiness: the API is usable only when the database answers."""
    try:
        await session.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - any driver error means "not ready"
        raise HTTPException(status_code=503, detail="База данных недоступна.") from exc
    return {"status": "ok", "service": "aigopushtg-api"}


@app.get("/v1/accounts", dependencies=[Depends(require_api_key)])
async def list_accounts(session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.scalars(select(Account).order_by(Account.id))).all()
    return [
        {
            "id": r.id,
            "telegram_user_id": r.telegram_user_id,
            "username": r.username,
            "display_name": r.display_name,
            "enabled": r.enabled,
            "manual_pause": r.manual_pause,
            "connection_status": r.connection_status,
            "ai_enabled": r.ai_enabled,
            "ai_agent_id": r.ai_agent_id,
            "persona_id": r.persona_id,
            "reply_mode": r.reply_mode,
            "learning_status": r.learning_status,
            "learning_completed_at": r.learning_completed_at,
            "learning_limit": r.learning_limit,
        }
        for r in rows
    ]


@app.get("/v1/agents", dependencies=[Depends(require_api_key)])
async def list_agents(session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.scalars(select(AIAgent).order_by(AIAgent.id))).all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "base_url": r.base_url,
            "model": r.model,
            "timeout_seconds": r.timeout_seconds,
            "enabled": r.enabled,
            "is_default": r.is_default,
        }
        for r in rows
    ]


@app.get("/v1/personas", dependencies=[Depends(require_api_key)])
async def list_personas(session: AsyncSession = Depends(get_session)) -> list[dict]:
    rows = (await session.scalars(select(Persona).order_by(Persona.id))).all()
    return [
        {"id": r.id, "name": r.name, "description": r.description, "style_instructions": r.style_instructions}
        for r in rows
    ]


