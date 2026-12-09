from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = Field(
        default="postgresql+psycopg://postgres:postgres@127.0.0.1:5432/smartplant",
        alias="DATABASE_URL",
    )
    app_env: str = Field(default="development", alias="APP_ENV")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    plant_timezone: str = Field(default="Asia/Kolkata", alias="PLANT_TIMEZONE")

    # Domo AI Service Layer (optional — deterministic fallback when unset/unavailable)
    domo_instance_url: str = Field(default="", alias="DOMO_INSTANCE_URL")
    domo_developer_token: str = Field(default="", alias="DOMO_DEVELOPER_TOKEN")
    domo_model: str = Field(
        default="domo.domo_ai.domogpt-large-v2.2:anthropic",
        alias="DOMO_MODEL",
    )
    domo_timeout_seconds: float = Field(default=12.0, alias="DOMO_TIMEOUT_SECONDS")
    domo_max_retries: int = Field(default=2, alias="DOMO_MAX_RETRIES")
    domo_max_tokens: int = Field(default=600, alias="DOMO_MAX_TOKENS")

    cors_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ORIGINS",
    )

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def domo_configured(self) -> bool:
        return bool(
            self.domo_instance_url.strip()
            and self.domo_developer_token.strip()
            and "your-instance" not in self.domo_instance_url
            and "replace-with" not in self.domo_developer_token
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
