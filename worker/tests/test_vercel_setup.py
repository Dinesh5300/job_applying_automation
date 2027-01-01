"""Unit tests for the Vercel build hook and deployment-safe fallbacks."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from sqlalchemy.exc import OperationalError

from app import vercel_setup
from app.config import Settings, is_loopback_database_url, is_vercel_environment
from app.worker import _database_configured
from app.worker import main as worker_main

DB_ENV_VARS = (
    "DATABASE_URL",
    "MIGRATION_DATABASE_URL",
    "DATABASE_URL_UNPOOLED",
    "VERCEL",
    "VERCEL_ENV",
)


@pytest.fixture(autouse=True)
def _clean_db_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in DB_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def test_settings_default_database_url_is_not_configured() -> None:
    settings = Settings(_env_file=None)
    assert settings.database_url_configured is False
    assert vercel_setup.resolve_migration_database_url(settings) is None


def test_database_url_from_env_is_configured_and_normalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@db.example.com:5432/app")
    settings = Settings(_env_file=None)
    assert settings.database_url_configured is True
    assert vercel_setup.resolve_migration_database_url(settings) == (
        "postgresql+psycopg://user:pass@db.example.com:5432/app"
    )


def test_migration_url_prefers_direct_unpooled_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@pooled.example.com/app")
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "postgres://user:pass@direct.example.com/app")
    settings = Settings(_env_file=None)
    assert vercel_setup.resolve_migration_database_url(settings) == (
        "postgresql+psycopg://user:pass@direct.example.com/app"
    )

    monkeypatch.setenv("MIGRATION_DATABASE_URL", "postgresql://user:pass@migrate.example.com/app")
    assert vercel_setup.resolve_migration_database_url(settings) == (
        "postgresql+psycopg://user:pass@migrate.example.com/app"
    )


def test_loopback_detection() -> None:
    assert is_loopback_database_url("postgresql+psycopg://u:p@localhost:5432/db")
    assert is_loopback_database_url("postgresql://u:p@127.0.0.1:5432/db")
    assert is_loopback_database_url("postgresql://u:p@[::1]:5432/db")
    assert not is_loopback_database_url("postgresql://u:p@db.example.com:5432/db")


def test_vercel_build_skips_migrations_when_database_not_configured(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    calls: list[str] = []
    monkeypatch.setattr(vercel_setup, "run_migrations", calls.append)

    with caplog.at_level(logging.WARNING, logger="app.vercel_setup"):
        assert vercel_setup.main(Settings(_env_file=None)) == 0

    assert calls == []
    assert "skipping Alembic migrations" in caplog.text
    assert "DATABASE_URL" in caplog.text


def test_vercel_build_skips_loopback_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/app")
    calls: list[str] = []
    monkeypatch.setattr(vercel_setup, "run_migrations", calls.append)

    assert vercel_setup.main(Settings(_env_file=None)) == 0
    assert calls == []


def test_vercel_build_runs_migrations_for_hosted_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com:5432/app")
    calls: list[str] = []
    monkeypatch.setattr(vercel_setup, "run_migrations", calls.append)

    assert vercel_setup.main(Settings(_env_file=None)) == 0
    assert calls == ["postgresql+psycopg://u:p@db.example.com:5432/app"]


def test_vercel_build_skips_migrations_when_database_unreachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example.com:5432/app")

    def _fail(_url: str) -> None:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(vercel_setup, "run_migrations", _fail)
    with caplog.at_level(logging.WARNING, logger="app.vercel_setup"):
        assert vercel_setup.main(Settings(_env_file=None)) == 0
    assert "Could not connect to the configured database" in caplog.text
    assert "connection refused" not in caplog.text


def test_build_hook_skips_without_explicit_database_url_anywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_vercel_environment() is False
    calls: list[str] = []
    monkeypatch.setattr(vercel_setup, "run_migrations", calls.append)

    assert vercel_setup.main(Settings(_env_file=None)) == 0
    assert calls == []


def test_local_build_hook_runs_for_explicit_local_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@localhost:5432/app")
    assert is_vercel_environment() is False
    calls: list[str] = []
    monkeypatch.setattr(vercel_setup, "run_migrations", calls.append)

    assert vercel_setup.main(Settings(_env_file=None)) == 0
    assert calls == ["postgresql+psycopg://u:p@localhost:5432/app"]


def test_worker_treats_default_and_vercel_loopback_as_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _database_configured(Settings(_env_file=None)) is False

    monkeypatch.setenv("VERCEL", "1")
    local = Settings(_env_file=None, database_url="postgresql://u:p@localhost:5432/app")
    assert _database_configured(local) is False

    hosted = Settings(_env_file=None, database_url="postgresql://u:p@db.example.com:5432/app")
    assert _database_configured(hosted) is True


def test_worker_check_fails_fast_without_database_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert worker_main(["--check"], Settings(_env_file=None)) == 1
    monkeypatch.setenv("VERCEL", "1")
    assert worker_main(["--check"], Settings(_env_file=None)) == 1


def test_vercel_config_api_entrypoint_is_existing_python_file() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    config = json.loads((repo_root / "vercel.json").read_text(encoding="utf-8"))
    api = config["services"]["api"]
    entrypoint = api["entrypoint"]
    assert entrypoint == "app/main.py"
    assert (repo_root / "worker" / entrypoint).is_file()
    assert config["services"]["dashboard"]["bindings"] == [
        {"type": "service", "service": "api", "format": "url", "env": "API_URL"}
    ]
