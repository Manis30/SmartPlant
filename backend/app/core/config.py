import json
import os
import socket
from functools import lru_cache
from pathlib import Path
from typing import List, Literal
from urllib.parse import urlparse

from pydantic import Field, model_validator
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
    migration_mode: bool = Field(default=False, alias="MIGRATION_MODE")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    plant_timezone: str = Field(default="Asia/Kolkata", alias="PLANT_TIMEZONE")
    opcua_allowed_hosts: str = Field(default="", alias="OPCUA_ALLOWED_HOSTS")
    enable_external_notifications: bool = Field(default=False, alias="ENABLE_EXTERNAL_NOTIFICATIONS")
    notification_allowed_hosts: str = Field(default="", alias="NOTIFICATION_ALLOWED_HOSTS")
    enable_external_cmms: bool = Field(default=False, alias="ENABLE_EXTERNAL_CMMS")
    cmms_allowed_hosts: str = Field(default="", alias="CMMS_ALLOWED_HOSTS")
    metrics_enabled: bool = Field(default=False, alias="METRICS_ENABLED")
    metrics_token: str = Field(default="", alias="METRICS_TOKEN")

    # Domo AI Service Layer (optional — deterministic fallback when unset/unavailable)
    domo_instance_url: str = Field(default="", alias="DOMO_INSTANCE_URL")
    domo_developer_token: str = Field(default="", alias="DOMO_DEVELOPER_TOKEN")
    domo_model: str = Field(
        default="domo.domo_ai.domogpt-large-v2.2:anthropic",
        alias="DOMO_MODEL",
    )
    domo_timeout_seconds: float = Field(default=12.0, alias="DOMO_TIMEOUT_SECONDS")
    domo_max_retries: int = Field(default=2, ge=0, le=3, alias="DOMO_MAX_RETRIES")
    domo_max_tokens: int = Field(default=600, ge=1, le=8192, alias="DOMO_MAX_TOKENS")
    domo_use_chat_messages: bool = Field(default=False, alias="DOMO_USE_CHAT_MESSAGES")
    domo_use_embeddings: bool = Field(default=False, alias="DOMO_USE_EMBEDDINGS")
    domo_plant_daily_token_budget: int = Field(default=250_000, ge=0, le=10**12, alias="DOMO_PLANT_DAILY_TOKEN_BUDGET")
    domo_case_daily_token_budget: int = Field(default=30_000, ge=0, le=10**12, alias="DOMO_CASE_DAILY_TOKEN_BUDGET")

    cors_origins: str = Field(
        default="http://localhost:5173,http://127.0.0.1:5173",
        alias="CORS_ORIGINS",
    )

    # Process role & dedicated PostgreSQL EventIngestJob worker settings
    process_role: Literal["all", "web", "worker"] = Field(default="all", alias="PROCESS_ROLE")
    enable_in_process_ingest_worker: bool | None = Field(
        default=None,
        alias="ENABLE_IN_PROCESS_INGEST_WORKER",
    )
    enable_live_ticker: bool | None = Field(default=None, alias="ENABLE_LIVE_TICKER")

    worker_id: str = Field(default="", alias="WORKER_ID", max_length=64)
    worker_concurrency: int = Field(default=2, ge=1, le=32, alias="WORKER_CONCURRENCY")
    worker_poll_interval_seconds: float = Field(
        default=1.0, ge=0.1, le=60.0, alias="WORKER_POLL_INTERVAL_SECONDS"
    )
    worker_batch_limit: int = Field(default=10, ge=1, le=100, alias="WORKER_BATCH_LIMIT")
    worker_lease_seconds: int = Field(default=60, ge=15, le=3600, alias="WORKER_LEASE_SECONDS")
    worker_max_attempts: int = Field(default=3, ge=1, le=20, alias="WORKER_MAX_ATTEMPTS")
    worker_shutdown_grace_seconds: float = Field(
        default=15.0, ge=1.0, le=300.0, alias="WORKER_SHUTDOWN_GRACE_SECONDS"
    )
    worker_heartbeat_interval_seconds: float = Field(
        default=10.0, ge=1.0, le=120.0, alias="WORKER_HEARTBEAT_INTERVAL_SECONDS"
    )

    # Durable SSE LiveStreamOutbox retention & pruning settings
    outbox_retention_hours: int = Field(default=24, ge=1, le=720, alias="OUTBOX_RETENTION_HOURS")
    outbox_retention_max_rows_per_plant: int = Field(
        default=5000, ge=100, le=500000, alias="OUTBOX_RETENTION_MAX_ROWS_PER_PLANT"
    )
    outbox_prune_batch_size: int = Field(default=500, ge=10, le=5000, alias="OUTBOX_PRUNE_BATCH_SIZE")
    outbox_prune_interval_seconds: int = Field(
        default=300, ge=10, le=3600, alias="OUTBOX_PRUNE_INTERVAL_SECONDS"
    )

    # Authentication & generic OIDC/JWT settings
    auth_mode: Literal["demo", "oidc"] = Field(default="oidc", alias="AUTH_MODE")
    allow_demo_auth: bool = Field(default=False, alias="ALLOW_DEMO_AUTH")
    oidc_issuer: str = Field(default="", alias="OIDC_ISSUER")
    oidc_audience: str = Field(default="", alias="OIDC_AUDIENCE")
    oidc_jwks_url: str = Field(default="", alias="OIDC_JWKS_URL")
    oidc_algorithms: str = Field(default="RS256,ES256,PS256", alias="OIDC_ALGORITHMS")
    oidc_jwks_timeout_seconds: float = Field(
        default=5.0, ge=1.0, le=30.0, alias="OIDC_JWKS_TIMEOUT_SECONDS"
    )
    oidc_jwks_cache_ttl_seconds: int = Field(
        default=300, ge=30, le=86400, alias="OIDC_JWKS_CACHE_TTL_SECONDS"
    )
    oidc_clock_skew_seconds: int = Field(
        default=30, ge=0, le=120, alias="OIDC_CLOCK_SKEW_SECONDS"
    )
    oidc_subject_claim: str = Field(default="sub", alias="OIDC_SUBJECT_CLAIM")
    oidc_name_claim: str = Field(default="name", alias="OIDC_NAME_CLAIM")
    oidc_role_claim: str = Field(default="role", alias="OIDC_ROLE_CLAIM")
    oidc_roles_claim: str = Field(default="roles", alias="OIDC_ROLES_CLAIM")
    oidc_plants_claim: str = Field(default="plant_ids", alias="OIDC_PLANTS_CLAIM")
    oidc_role_mapping_json: str = Field(default="{}", alias="OIDC_ROLE_MAPPING_JSON")
    oidc_allow_unmapped_groups: bool = Field(default=False, alias="OIDC_ALLOW_UNMAPPED_GROUPS")
    oidc_sse_cookie_name: str = Field(default="smartplant_sse_token", alias="OIDC_SSE_COOKIE_NAME")
    oidc_sse_cookie_samesite: Literal["lax", "strict"] = Field(
        default="lax", alias="OIDC_SSE_COOKIE_SAMESITE"
    )
    oidc_sse_cookie_secure: bool | None = Field(default=None, alias="OIDC_SSE_COOKIE_SECURE")

    @model_validator(mode="after")
    def _validate_process_and_worker_config(self) -> "Settings":
        if self.worker_lease_seconds < self.worker_heartbeat_interval_seconds:
            raise ValueError(
                "WORKER_LEASE_SECONDS must be greater than or equal to WORKER_HEARTBEAT_INTERVAL_SECONDS."
            )
        if self.process_role == "worker" and self.enable_live_ticker is True:
            raise ValueError(
                "PROCESS_ROLE=worker never runs the live-stream ticker; leave ENABLE_LIVE_TICKER unset/false for worker processes."
            )
        return self

    @model_validator(mode="after")
    def _validate_auth_config(self) -> "Settings":
        env = self.app_env.strip().lower()
        if env == "production":
            database_user = urlparse(self.database_url).username
            if self.migration_mode:
                if database_user != "smartplant_migrator":
                    raise ValueError(
                        "MIGRATION_MODE=true requires DATABASE_URL user 'smartplant_migrator'."
                    )
            elif self.process_role == "all":
                raise ValueError(
                    "APP_ENV=production requires separate PROCESS_ROLE=web and PROCESS_ROLE=worker processes."
                )
            else:
                if self.process_role == "web" and self.enable_live_ticker is True:
                    raise ValueError("APP_ENV=production does not allow the synthetic live ticker in the API process.")
                if self.process_role == "web" and self.enable_in_process_ingest_worker is True:
                    raise ValueError("APP_ENV=production requires EventIngestJob processing in the worker process.")
                if self.auth_mode != "oidc":
                    raise ValueError(
                        "APP_ENV=production requires AUTH_MODE=oidc; demo authentication cannot run in production."
                    )
                if self.allow_demo_auth:
                    raise ValueError(
                        "APP_ENV=production requires ALLOW_DEMO_AUTH=false; demo headers are prohibited in production."
                    )
                expected_database_user = "smartplant_worker" if self.process_role == "worker" else "smartplant_api"
                if database_user != expected_database_user:
                    raise ValueError(
                        f"APP_ENV=production with PROCESS_ROLE={self.process_role} requires DATABASE_URL user "
                        f"'{expected_database_user}' (got '{database_user or 'missing'}')."
                    )

        allowed_algs = {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512", "EdDSA"}
        algs = self.oidc_algorithms_list
        if not algs:
            raise ValueError("OIDC_ALGORITHMS must contain at least one asymmetric signing algorithm.")
        invalid_algs = [a for a in algs if a not in allowed_algs]
        if invalid_algs:
            raise ValueError(
                f"OIDC_ALGORITHMS contains disallowed/unsupported algorithm(s): {invalid_algs}. "
                f"Allowed asymmetric algorithms: {sorted(allowed_algs)}."
            )

        _ = self.oidc_role_mapping  # Validate JSON structure early

        if self.auth_mode == "oidc" and not self.migration_mode:
            if not self.oidc_issuer.strip():
                raise ValueError("OIDC_ISSUER is required when AUTH_MODE=oidc.")
            if not self.oidc_audience.strip():
                raise ValueError("OIDC_AUDIENCE is required when AUTH_MODE=oidc.")
            jwks_url = self.oidc_jwks_url.strip()
            if not jwks_url:
                raise ValueError("OIDC_JWKS_URL is required when AUTH_MODE=oidc.")
            parsed = urlparse(jwks_url)
            if parsed.scheme not in {"https", "http"} or not parsed.netloc:
                raise ValueError("OIDC_JWKS_URL must be a valid http(s) URL.")
            if env == "production" and parsed.scheme != "https":
                raise ValueError("OIDC_JWKS_URL must use HTTPS when APP_ENV=production.")
        return self

    @property
    def demo_auth_enabled(self) -> bool:
        return (
            self.app_env.strip().lower() != "production"
            and self.auth_mode == "demo"
            and bool(self.allow_demo_auth)
        )

    @property
    def oidc_algorithms_list(self) -> List[str]:
        return [a.strip() for a in self.oidc_algorithms.split(",") if a.strip()]

    @property
    def opcua_allowed_hosts_list(self) -> list[str]:
        return [host.strip().lower() for host in self.opcua_allowed_hosts.split(",") if host.strip()]

    @property
    def notification_allowed_hosts_list(self) -> list[str]:
        return [host.strip().lower() for host in self.notification_allowed_hosts.split(",") if host.strip()]

    @property
    def cmms_allowed_hosts_list(self) -> list[str]:
        return [host.strip().lower() for host in self.cmms_allowed_hosts.split(",") if host.strip()]

    @property
    def oidc_role_mapping(self) -> dict[str, str]:
        raw = self.oidc_role_mapping_json.strip() or "{}"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("OIDC_ROLE_MAPPING_JSON must be valid JSON.") from exc
        if not isinstance(parsed, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in parsed.items()
        ):
            raise ValueError("OIDC_ROLE_MAPPING_JSON must be a JSON object mapping string claims to SmartPlant roles.")
        return {k.strip(): v.strip() for k, v in parsed.items() if k.strip() and v.strip()}

    @property
    def sse_cookie_secure_effective(self) -> bool:
        if self.oidc_sse_cookie_secure is not None:
            return bool(self.oidc_sse_cookie_secure)
        return self.app_env.strip().lower() == "production"

    @property
    def in_process_worker_enabled(self) -> bool:
        """Controls only FastAPI's optional in-process EventIngestJob loop (always False when PROCESS_ROLE=worker)."""
        if self.process_role == "worker":
            return False
        if self.enable_in_process_ingest_worker is not None:
            return bool(self.enable_in_process_ingest_worker)
        return self.process_role == "all"

    @property
    def dedicated_worker_enabled(self) -> bool:
        """True when standalone 'python -m app.worker' is permitted to run continuously."""
        return self.process_role in {"all", "worker"}

    @property
    def live_ticker_enabled(self) -> bool:
        if self.process_role == "worker":
            return False
        if self.enable_live_ticker is not None:
            return bool(self.enable_live_ticker)
        return self.process_role == "all"

    def resolved_worker_id(self, prefix: str = "worker") -> str:
        explicit = self.worker_id.strip()
        if explicit:
            return explicit[:64]
        host = socket.gethostname() or "local"
        return f"{prefix}-{host}-{os.getpid()}"[:64]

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
