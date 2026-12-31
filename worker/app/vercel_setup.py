"""Vercel backend build hook: apply pending Alembic migrations safely.

Configured via ``[tool.vercel.scripts] build = "python -m app.vercel_setup"``.
Runs after dependencies are installed and before the FastAPI service is
deployed. A PostgreSQL session advisory lock serializes concurrent builds
(for example overlapping preview or production deployments).
"""

from __future__ import annotations

import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from job_db.session import normalize_database_url
from sqlalchemy import create_engine, text

from app.config import Settings, get_settings
from app.logging_setup import configure_logging

logger = logging.getLogger("app.vercel_setup")

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "db" / "alembic.ini"
MIGRATION_ADVISORY_LOCK_ID = 0x4A4F4253


def _migration_config() -> Config:
    if not ALEMBIC_INI.is_file():
        raise RuntimeError(
            f"Alembic config not found at {ALEMBIC_INI}; "
            "the Vercel service build needs the repository's db/ directory"
        )
    return Config(str(ALEMBIC_INI))


def run_migrations(database_url: str) -> None:
    """Bring the target database to Alembic head under an advisory lock."""
    normalized = normalize_database_url(database_url)
    config = _migration_config()
    engine = create_engine(normalized, pool_pre_ping=True)
    try:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock_conn:
            lock_conn.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": MIGRATION_ADVISORY_LOCK_ID},
            )
            try:
                command.upgrade(config, "head")
            finally:
                lock_conn.execute(
                    text("SELECT pg_advisory_unlock(:key)"),
                    {"key": MIGRATION_ADVISORY_LOCK_ID},
                )
    finally:
        engine.dispose()


def main() -> int:
    settings: Settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("applying Alembic migrations to head (vercel build hook)")
    run_migrations(settings.database_url)
    logger.info("database schema is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
