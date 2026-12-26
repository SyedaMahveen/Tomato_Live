"""Environment-backed application settings."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings loaded from environment variables and an optional .env file."""

    app_name: str = "Tomato Live API"
    app_env: str = "development"
    debug: bool = False
    database_url: str = "postgresql+psycopg://tomato:tomato@localhost:5432/tomato_live"
    test_database_url: SecretStr | None = None
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret_key: str = Field(default="development-only-change-this-secret-key", min_length=32)
    jwt_access_token_minutes: int = Field(default=30, gt=0, le=1440)
    payment_webhook_secret: str = Field(default="whsec_aiopen_r2_test", min_length=1)
    support_llm_provider: Literal["openai_compatible", "disabled"] = "openai_compatible"
    support_llm_base_url: str = "https://api.openai.com/v1"
    support_llm_api_key: SecretStr | None = None
    support_llm_model: str = "gpt-4o-mini"
    support_llm_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    enable_eval_endpoints: bool = False
    dispatch_radius_km: float = Field(default=5.0, gt=0, le=100)
    rider_capacity: int = Field(default=3, gt=0, le=100)
    dispatch_retry_seconds: int = Field(default=5, gt=0, le=300)

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

@model_validator(mode="after")
def require_production_secret(self) -> "Settings":
        if (
            self.app_env.lower() == "production"
            and self.jwt_secret_key == "development-only-change-this-secret-key"
        ):
            raise ValueError(
                "Set a private JWT_SECRET_KEY before running in production"
            )

        if (
            self.app_env.lower() == "production"
            and self.payment_webhook_secret == "whsec_aiopen_r2_test"
            and not self.enable_eval_endpoints
        ):
            raise ValueError(
                "The competition webhook secret requires "
                "ENABLE_EVAL_ENDPOINTS=true"
            )

        return self


@lru_cache
def get_settings() -> Settings:
    """Return one cached settings instance for the application process."""

    return Settings()
