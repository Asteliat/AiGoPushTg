from contextlib import asynccontextmanager
import asyncio
import hmac
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.console import router as panel_router
from app.services.account_policies import PolicyConflict
from app.settings import _PLACEHOLDER_API_KEY, get_settings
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


app = FastAPI(title="AiGoPushTg API", version="0.3.0", lifespan=lifespan)


async def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    if not settings.api_secret_key.strip():
        raise HTTPException(status_code=503, detail="API_SECRET_KEY не настроен.")
    if not x_api_key or not hmac.compare_digest(
        x_api_key.encode(), settings.api_secret_key.encode()
    ):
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
        {
            "id": r.id,
            "name": r.name,
            "description": r.description,
            "style_instructions": r.style_instructions,
        }
        for r in rows
    ]


PANEL = Path(__file__).parent / "panel"
PANEL_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    # The charts use style attributes for computed widths and colors.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; connect-src 'self'; "
        "style-src 'self'; style-src-attr 'unsafe-inline'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'; object-src 'none'"
    ),
}


async def require_panel_key(x_api_key: str | None = Header(default=None)) -> None:
    """Never let an existing read-only integration inherit operator privileges."""
    key = settings.panel_secret_key.strip()
    if not key or key in {_PLACEHOLDER_API_KEY, settings.api_secret_key.strip()}:
        raise HTTPException(503, "Задайте отдельный PANEL_SECRET_KEY в .env и пересоздайте API.")
    if not x_api_key or not hmac.compare_digest(x_api_key.encode(), key.encode()):
        raise HTTPException(401, "Проверьте ключ доступа к панели.")


app.include_router(panel_router, dependencies=[Depends(require_panel_key)])
app.mount("/ui", StaticFiles(directory=PANEL), name="ui")


@app.get("/", include_in_schema=False)
@app.get("/panel", include_in_schema=False)
async def panel():
    return FileResponse(PANEL / "index.html")


@app.middleware("http")
async def private_api(request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/v1/"):
        response.headers["Cache-Control"] = "no-store"
    elif path in {"/", "/panel"} or path.startswith("/ui/"):
        # Also cover /ui/index.html served directly by StaticFiles.
        response.headers.update(PANEL_HEADERS)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.exception_handler(RequestValidationError)
async def invalid_input(request, exc):
    return JSONResponse({"detail": "Проверьте поля и формат данных."}, status_code=422)


@app.exception_handler(ValueError)
async def invalid_value(request, exc):
    return JSONResponse({"detail": "Недопустимое значение."}, status_code=400)


@app.exception_handler(PolicyConflict)
async def stale_policy(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


@app.exception_handler(SQLAlchemyError)
async def database_down(request, exc):
    return JSONResponse({"detail": "Не удалось выполнить операцию в БД."}, status_code=503)


@app.exception_handler(RedisError)
async def redis_down(request, exc):
    return JSONResponse({"detail": "Redis временно недоступен."}, status_code=503)
