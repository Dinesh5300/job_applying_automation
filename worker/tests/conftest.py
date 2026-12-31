"""Shared pytest fixtures. Integration tests need a live PostgreSQL (see .env.example)."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp_test"


def get_test_database_url() -> str:
    return os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)


def _safe_db_name(url: str) -> str:
    name = make_url(url).database or ""
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise ValueError(f"unsafe test database name: {name!r}")
    return name


def run_alembic(database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = database_url
    command = [
        sys.executable,
        "-m",
        "alembic",
        "-c",
        str(REPO_ROOT / "db" / "alembic.ini"),
        *args,
    ]
    return subprocess.run(
        command, cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=180
    )


@pytest.fixture(scope="session")
def migrated_database_url() -> Iterator[str]:
    url = get_test_database_url()
    db_name = _safe_db_name(url)
    admin_url = make_url(url).set(database="postgres").render_as_string(hide_password=False)
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{db_name}"'))
    except Exception as exc:  # pragma: no cover - environment failure path
        admin_engine.dispose()
        pytest.fail(
            "PostgreSQL test database is not reachable. Start it with "
            f"`docker compose up -d postgres` and check TEST_DATABASE_URL ({url}): {exc}"
        )
    result = run_alembic(url, "upgrade", "head")
    if result.returncode != 0:  # pragma: no cover - migration failure path
        admin_engine.dispose()
        pytest.fail(f"alembic upgrade head failed:\n{result.stdout}\n{result.stderr}")
    yield url
    admin_engine.dispose()


@pytest.fixture(scope="session")
def db_engine(migrated_database_url: str) -> Iterator[Engine]:
    engine = create_engine(migrated_database_url, pool_pre_ping=True)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(db_engine: Engine) -> Iterator[Session]:
    factory = sessionmaker(bind=db_engine, expire_on_commit=False, autoflush=False)
    session = factory()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
