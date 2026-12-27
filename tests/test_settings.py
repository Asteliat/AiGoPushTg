import pytest

from app.settings import Settings

def test_admin_id_set_parses_csv() -> None:
    assert Settings(admin_ids="123, 456,no,,789").admin_id_set == {123, 456, 789}

def test_ai_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AI_ENABLED", raising=False)
    assert Settings(_env_file=None).ai_enabled is False

def test_captcha_solver_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAPTCHA_SOLVER_URL", raising=False)
    assert Settings(_env_file=None).captcha_solver_url == ""

def test_production_validation_is_skipped_outside_production() -> None:
    Settings(app_env="development").validate_production()

def test_production_validation_lists_missing_settings() -> None:
    # Explicit values, so the ambient environment and .env cannot hide a problem.
    cfg = Settings(
        app_env="production",
        bot_token="",
        admin_ids="",
        telegram_api_id=0,
        telegram_api_hash="",
        api_secret_key="",
        database_url="postgresql+asyncpg://aigopushtg:change-me-before-deploy@localhost:5432/aigopushtg",
    )
    with pytest.raises(RuntimeError) as error:
        cfg.validate_production()
    message = str(error.value)
    assert "BOT_TOKEN" in message
    assert "ADMIN_IDS" in message
    assert "TELEGRAM_API_ID/TELEGRAM_API_HASH" in message
    assert "API_SECRET_KEY" in message
    assert "DATABASE_URL" in message

def test_production_validation_rejects_the_example_api_key() -> None:
    cfg = Settings(
        app_env="production",
        bot_token="123:abc",
        admin_ids="1",
        telegram_api_id=1,
        telegram_api_hash="hash",
        api_secret_key="generate-a-long-random-secret",
        database_url="postgresql+asyncpg://aigopushtg:strong@postgres:5432/aigopushtg",
    )
    with pytest.raises(RuntimeError) as error:
        cfg.validate_production()
    assert "API_SECRET_KEY" in str(error.value)

def test_production_validation_accepts_a_complete_config() -> None:
    Settings(
        app_env="production",
        bot_token="123:abc",
        admin_ids="1",
        telegram_api_id=1,
        telegram_api_hash="hash",
        api_secret_key="s3cret",
        proxy_encryption_key="key",
        database_url="postgresql+asyncpg://aigopushtg:strong@postgres:5432/aigopushtg",
    ).validate_production()
