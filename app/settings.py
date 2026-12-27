from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_API_KEY = "generate-a-long-random-secret"
_PLACEHOLDER_PASSWORD = "change-me-before-deploy"

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)
    bot_token: str = ""
    api_secret_key: str = ""
    panel_secret_key: str = ""
    admin_ids: str = ""
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str = "postgresql+asyncpg://aigopushtg:change-me-before-deploy@localhost:5432/aigopushtg"
    redis_url: str = "redis://localhost:6379/0"
    data_dir: Path = Path("./data")
    ai_enabled: bool = False
    chat_memory_enabled: bool = False
    history_learning_enabled: bool = False
    ai_base_url: str = "https://api.openai.com/v1"
    ai_api_key: str = ""
    ai_model: str = "gpt-4o-mini"
    ai_timeout_seconds: float = 45.0
    proxy_encryption_key: str = ""
    log_chat_id: int = 0
    # Local captcha-solver service. Empty means captchas are never answered.
    captcha_solver_url: str = ""
    captcha_solver_timeout: float = 8.0
    captcha_min_confidence: float = 0.55

    @property
    def admin_id_set(self) -> set[int]:
        return {int(x.strip()) for x in self.admin_ids.split(",") if x.strip().isdigit()}

    def validate_production(self, service: str = "all") -> None:
        """Refuse to start a production deployment on missing or example values."""
        if self.app_env.strip().casefold() != "production":
            return
        problems: list[str] = []
        if service in {"all", "bot", "worker"}:
            if not self.bot_token.strip():
                problems.append("BOT_TOKEN")
            if not self.admin_id_set or 123456789 in self.admin_id_set or 0 in self.admin_id_set:
                problems.append("ADMIN_IDS")
            if not self.telegram_api_id or not self.telegram_api_hash.strip():
                problems.append("TELEGRAM_API_ID/TELEGRAM_API_HASH")
            if not self.proxy_encryption_key.strip():
                problems.append("PROXY_ENCRYPTION_KEY")
        if service in {"all", "api"} and (
            not self.api_secret_key.strip() or self.api_secret_key.strip() == _PLACEHOLDER_API_KEY
        ):
            problems.append("API_SECRET_KEY")
        if _PLACEHOLDER_PASSWORD in self.database_url:
            problems.append("DATABASE_URL (пароль из примера)")
        if problems:
            raise RuntimeError(
                "Не заданы обязательные настройки для production: " + ", ".join(problems)
            )

@lru_cache
def get_settings() -> Settings:
    return Settings()
