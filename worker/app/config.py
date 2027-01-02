"""Application settings (env + .env) and conversion to the pure SafetyConfig."""

from __future__ import annotations

import os
import tempfile
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from job_db.session import normalize_database_url
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from app.policy.types import AutoSubmitMode, SafetyConfig

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LOOPBACK_HOSTS = frozenset({"localhost", "::1", "0.0.0.0"})


def is_vercel_environment() -> bool:
    """True when code is running in a Vercel build or runtime environment."""
    return bool(os.environ.get("VERCEL") or os.environ.get("VERCEL_ENV"))


def is_loopback_database_url(database_url: str) -> bool:
    """True when the URL points at the local machine (unreachable from Vercel)."""
    try:
        host = (make_url(normalize_database_url(database_url)).host or "").strip().lower()
    except Exception:
        return False
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


class Settings(BaseSettings):
    """Runtime settings. Safe defaults apply even when no env file exists."""

    model_config = SettingsConfigDict(
        env_file=(_REPO_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "job-applying-automation"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    database_url: str = "postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp"
    cors_origins: str = "http://localhost:3000"

    # Safety flags (AGENTS.md "Safety defaults (v2)").
    dry_run: bool = True
    auto_submit_mode: Literal["off", "probation", "live"] = "off"
    auto_submit_probation_count: int = Field(default=10, ge=0, le=100_000)
    auto_submit_adapter_allowlist: str = ""
    voice_enabled: bool = False
    automation_paused: bool = False
    daily_llm_cost_cap_usd: Decimal = Field(default=Decimal("2"), ge=0)

    # Phase 2: LLM router (Gemini API; the key never leaves the backend).
    gemini_api_key: str = Field(default="", repr=False)
    llm_cheap_model: str = "gemini-3.5-flash-lite"
    llm_strong_model: str = "gemini-helium"
    llm_timeout_seconds: float = Field(default=120.0, gt=0)

    # Phase 2: package generator / candidate profile used in generated documents.
    package_storage_dir: str = ""
    candidate_name: str = "Dinesh Athiyannan"
    candidate_email: str = "dinesh143code@gmail.com"
    candidate_phone: str = ""
    candidate_github: str = "https://github.com/Dinesh5300"
    candidate_linkedin: str = "https://www.linkedin.com/in/dinesh-a-dev"

    # Base resume / object storage. "local" keeps files under LOCAL_STORAGE_DIR
    # (default: gitignored repo data/ or a temp dir on Vercel). "s3" uploads to any
    # S3-compatible bucket (Supabase Storage S3 endpoint, Cloudflare R2, AWS S3).
    object_storage_backend: Literal["local", "s3"] = "local"
    local_storage_dir: str = ""
    s3_bucket: str = ""
    s3_endpoint_url: str = ""
    s3_region: str = "us-east-1"
    s3_access_key_id: str = Field(default="", repr=False)
    s3_secret_access_key: str = Field(default="", repr=False)
    s3_prefix: str = "job_applying_auto"
    s3_force_path_style: bool = True

    # Phase 3: Telegram alerts + public-source scouting. Secrets never leave the backend.
    telegram_bot_token: str = Field(default="", repr=False)
    telegram_chat_id: str = Field(default="", repr=False)
    scout_targets: str = ""
    scout_interval_seconds: int = Field(default=3600, ge=1)

    @field_validator("auto_submit_mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("dry_run", "voice_enabled", "automation_paused", mode="before")
    @classmethod
    def _strict_bool(cls, value: object) -> object:
        # Reject ambiguous truthy strings instead of silently enabling a safety flag.
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "1", "yes", "on"):
                return True
            if lowered in ("false", "0", "no", "off"):
                return False
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        cleaned = normalize_database_url(value)
        if not cleaned.startswith("postgresql"):
            raise ValueError("database_url must be a PostgreSQL URL")
        return cleaned

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        upper = value.strip().upper()
        if upper not in allowed:
            raise ValueError(f"log_level must be one of {sorted(allowed)}")
        return upper

    @property
    def database_url_configured(self) -> bool:
        """True when database_url came from env/.env instead of the local default."""
        return "database_url" in self.model_fields_set

    @property
    def llm_configured(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())

    def telegram_public_status(self) -> dict[str, object]:
        """Non-secret Telegram status (never exposes token or chat id)."""
        return {"configured": self.telegram_configured}

    @property
    def local_storage_root(self) -> Path:
        """Root directory for local object storage (base resumes, packages)."""
        configured = self.local_storage_dir.strip()
        if configured:
            return Path(configured).expanduser().resolve()
        if is_vercel_environment():
            return Path(tempfile.gettempdir()) / "job_applying_auto"
        return _REPO_ROOT / "data"

    @property
    def package_output_dir(self) -> Path:
        configured = self.package_storage_dir.strip()
        if configured:
            return Path(configured).expanduser().resolve()
        return self.local_storage_root / "packages"

    @property
    def object_storage_s3_configured(self) -> bool:
        return bool(
            self.s3_bucket.strip()
            and self.s3_access_key_id.strip()
            and self.s3_secret_access_key.strip()
        )

    @property
    def object_storage_configured(self) -> bool:
        if self.object_storage_backend == "s3":
            return self.object_storage_s3_configured
        return True

    def storage_public_status(self) -> dict[str, object]:
        """Non-secret object storage status for the dashboard/API."""
        return {
            "backend": self.object_storage_backend,
            "configured": self.object_storage_configured,
            "bucket": self.s3_bucket.strip() if self.object_storage_backend == "s3" else None,
        }

    @property
    def candidate_contact_values(self) -> tuple[str, ...]:
        return tuple(
            value.strip()
            for value in (
                self.candidate_name,
                self.candidate_email,
                self.candidate_phone,
                self.candidate_github,
                self.candidate_linkedin,
            )
            if value and value.strip()
        )

    @property
    def adapter_allowlist(self) -> frozenset[str]:
        return frozenset(
            item.strip().lower()
            for item in self.auto_submit_adapter_allowlist.split(",")
            if item.strip()
        )

    @property
    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    def to_safety_config(self) -> SafetyConfig:
        return SafetyConfig(
            dry_run=self.dry_run,
            auto_submit_mode=AutoSubmitMode(self.auto_submit_mode),
            auto_submit_probation_count=self.auto_submit_probation_count,
            voice_enabled=self.voice_enabled,
            automation_paused=self.automation_paused,
            daily_llm_cost_cap_usd=self.daily_llm_cost_cap_usd,
        )

    def public_status(self) -> dict[str, object]:
        """Non-secret status for the dashboard/API."""
        return {
            "dry_run": self.dry_run,
            "auto_submit_mode": self.auto_submit_mode,
            "auto_submit_probation_count": self.auto_submit_probation_count,
            "auto_submit_adapter_allowlist": sorted(self.adapter_allowlist),
            "voice_enabled": self.voice_enabled,
            "automation_paused": self.automation_paused,
            "daily_llm_cost_cap_usd": str(self.daily_llm_cost_cap_usd),
        }

    def llm_public_status(self) -> dict[str, object]:
        """Non-secret LLM router status for the dashboard/API."""
        return {
            "configured": self.llm_configured,
            "cheap_model": self.llm_cheap_model,
            "strong_model": self.llm_strong_model,
        }


@lru_cache
def get_settings() -> Settings:
    return Settings()
