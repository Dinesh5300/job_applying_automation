"""Alembic environment: reads DATABASE_URL, compares against job_db models."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from job_db import models  # noqa: F401  (registers all tables on Base.metadata)
from job_db.base import Base
from job_db.session import normalize_database_url
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    # Keep application loggers (for example app.vercel_setup) enabled when
    # migrations run in-process from the Vercel build hook.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def get_database_url() -> str:
    configured = config.attributes.get("database_url")
    if isinstance(configured, str) and configured.strip():
        return normalize_database_url(configured)
    url = os.environ.get("DATABASE_URL") or config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("DATABASE_URL is not set and no sqlalchemy.url fallback exists")
    return normalize_database_url(url)


def run_migrations_offline() -> None:
    context.configure(
        url=get_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = get_database_url()
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
