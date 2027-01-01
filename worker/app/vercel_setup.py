"""Vercel backend build hook: apply pending Alembic migrations safely.

Configured via ``[tool.vercel.scripts] build = "python -m app.vercel_setup"``.
Runs after dependencies are installed and before the FastAPI service is
deployed. A PostgreSQL session advisory lock serializes concurrent builds
(for example overlapping preview or production deployments).

If the Vercel build environment has no hosted PostgreSQL URL configured, the
hook logs a clear warning and skips migrations so the deployment itself can
succeed. The API still serves /health and /api/v1/status, while /health/ready
stays 503 and the worker daemon idles until a hosted database URL is added and
a new deployment is built.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from job_db.session import normalize_database_url
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app.config import Settings, is_loopback_database_url, is_vercel_environment
from app.logging_setup import configure_logging

logger = logging.getLogger("app.vercel_setup")

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "db" / "alembic.ini"
MIGRATION_ADVISORY_LOCK_ID = 0x4A4F4253
_MIGRATION_URL_ENV_VARS = ("MIGRATION_DATABASE_URL", "DATABASE_URL_UNPOOLED")


def _migration_config() -> Config:
    if not ALEMBIC_INI.is_file():
        raise RuntimeError(
            f"Alembic config not found at {ALEMBIC_INI}; "
            "the Vercel service build needs the repository's db/ directory"
        )
    return Config(str(ALEMBIC_INI))


def resolve_migration_database_url(settings: Settings) -> str | None:
    """Return the explicitly configured database URL for migrations, if any.

    ``MIGRATION_DATABASE_URL`` and Neon-style ``DATABASE_URL_UNPOOLED`` take
    priority over ``DATABASE_URL`` because PostgreSQL session advisory locks
    are safest on a direct (unpooled) connection. Settings created from the
    built-in local default (no env/.env value) return ``None`` so a Vercel
    build never tries to reach ``localhost``.
    """
    for env_name in _MIGRATION_URL_ENV_VARS:
        value = os.environ.get(env_name, "").strip()
        if value:
            return normalize_database_url(value)
    if settings.database_url_configured:
        return settings.database_url
    return None


def run_migrations(database_url: str) -> None:
    """Bring the target database to Alembic head under an advisory lock."""
    normalized = normalize_database_url(database_url)
    config = _migration_config()
    # Pass the resolved URL explicitly so db/migrations/env.py never falls back
    # to a different env var or to the local alembic.ini default.
    config.attributes["database_url"] = normalized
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


def main(settings: Settings | None = None) -> int:
    resolved = settings or Settings()
    configure_logging(resolved.log_level)
    database_url = resolve_migration_database_url(resolved)

    if database_url is None:
        logger.warning(
            "DATABASE_URL is not configured for a hosted PostgreSQL database; "
            "skipping Alembic migrations so this deployment can proceed. "
            "Add a hosted PostgreSQL URL (for example Neon or Supabase) to DATABASE_URL "
            "(or a direct migration URL to MIGRATION_DATABASE_URL) in Vercel for this "
            "environment, then create a new deployment to apply migrations."
        )
        return 0

    if is_vercel_environment() and is_loopback_database_url(database_url):
        logger.warning(
            "DATABASE_URL points at localhost, which is unreachable from Vercel; "
            "skipping Alembic migrations so this deployment can proceed. "
            "Use a hosted PostgreSQL URL instead, then create a new deployment."
        )
        return 0

    logger.info("applying Alembic migrations to head (vercel build hook)")
    try:
        run_migrations(database_url)
    except OperationalError as exc:
        if not is_vercel_environment():
            raise
        logger.warning(
            "Could not connect to the configured database during the Vercel build; "
            "skipping Alembic migrations so this deployment can proceed. "
            "Check DATABASE_URL/MIGRATION_DATABASE_URL credentials and network access, "
            "then create a new deployment; /health/ready will return 503 until "
            "migrations succeed (%s).",
            type(exc).__name__,
        )
        return 0
    logger.info("database schema is up to date")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
