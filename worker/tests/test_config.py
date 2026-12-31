"""Config and safety-default tests."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.policy.types import AutoSubmitMode, SafetyConfig
from tests.factories import live_config


def test_safety_config_defaults_are_safe() -> None:
    config = SafetyConfig()
    assert config.dry_run is True
    assert config.auto_submit_mode is AutoSubmitMode.OFF
    assert config.auto_submit_probation_count == 10
    assert config.voice_enabled is False
    assert config.automation_paused is False
    assert config.daily_llm_cost_cap_usd == Decimal("2")


def test_safety_config_rejects_invalid_values() -> None:
    with pytest.raises(ValueError):
        live_config(auto_submit_mode="yolo")
    with pytest.raises(ValueError):
        live_config(auto_submit_probation_count=-1)
    with pytest.raises(ValueError):
        live_config(daily_llm_cost_cap_usd=-1)
    with pytest.raises(ValueError):
        live_config(dry_run="yes")  # type: ignore[arg-type]


def test_safety_config_accepts_string_mode() -> None:
    config = live_config(auto_submit_mode="probation")
    assert config.auto_submit_mode is AutoSubmitMode.PROBATION


def test_settings_defaults_are_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "DRY_RUN",
        "AUTO_SUBMIT_MODE",
        "AUTO_SUBMIT_PROBATION_COUNT",
        "VOICE_ENABLED",
        "AUTOMATION_PAUSED",
        "DAILY_LLM_COST_CAP_USD",
        "AUTO_SUBMIT_ADAPTER_ALLOWLIST",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert settings.dry_run is True
    assert settings.auto_submit_mode == "off"
    assert settings.auto_submit_probation_count == 10
    assert settings.voice_enabled is False
    assert settings.automation_paused is False
    assert settings.daily_llm_cost_cap_usd == Decimal("2")
    assert settings.adapter_allowlist == frozenset()

    safety = settings.to_safety_config()
    assert safety.dry_run is True
    assert safety.auto_submit_mode is AutoSubmitMode.OFF


def test_settings_rejects_unsafe_or_invalid_values() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, auto_submit_mode="auto")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, daily_llm_cost_cap_usd="-0.01")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="mysql://nope")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, dry_run="maybe")


def test_settings_normalizes_mode_and_parses_allowlist() -> None:
    settings = Settings(
        _env_file=None,
        auto_submit_mode="  LIVE ",
        auto_submit_adapter_allowlist="Greenhouse, lever ,, ashby",
        cors_origins="http://localhost:3000, https://app.example",
    )
    assert settings.auto_submit_mode == "live"
    assert settings.adapter_allowlist == frozenset({"greenhouse", "lever", "ashby"})
    assert settings.cors_origin_list == ["http://localhost:3000", "https://app.example"]


def test_settings_normalizes_hosted_postgres_urls() -> None:
    for raw in (
        "postgres://user:pass@db.example.com:5432/app?sslmode=require",
        "postgresql://user:pass@db.example.com:5432/app?sslmode=require",
    ):
        settings = Settings(_env_file=None, database_url=raw)
        assert settings.database_url == (
            "postgresql+psycopg://user:pass@db.example.com:5432/app?sslmode=require"
        )

    explicit = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://user:pass@db.example.com:5432/app",
    )
    assert explicit.database_url == "postgresql+psycopg://user:pass@db.example.com:5432/app"


def test_public_status_never_exposes_database_url_or_secret() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://jobapp:supersecret@localhost:5432/jobapp",
    )
    status = settings.public_status()
    dumped = repr(status)
    assert "supersecret" not in dumped
    assert "database_url" not in status
    assert status["dry_run"] is True
    assert status["auto_submit_mode"] == "off"
    assert status["daily_llm_cost_cap_usd"] == "2"
