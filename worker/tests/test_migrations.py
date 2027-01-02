"""Alembic migration round-trip and model-drift tests (integration: needs live Postgres)."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from app.vercel_setup import run_migrations
from tests.conftest import get_test_database_url, run_alembic

pytestmark = pytest.mark.integration


@pytest.fixture
def scratch_database_url() -> Iterator[str]:
    """Create a dedicated scratch database for destructive migration tests."""
    base_url = get_test_database_url()
    scratch_name = f"jobapp_migration_test_{os.getpid()}"
    admin_url = make_url(base_url).set(database="postgres").render_as_string(hide_password=False)
    scratch_url = (
        make_url(base_url).set(database=scratch_name).render_as_string(hide_password=False)
    )
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{scratch_name}"'))
    try:
        yield scratch_url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{scratch_name}" WITH (FORCE)'))
        admin.dispose()


def test_upgrade_downgrade_upgrade_roundtrip(scratch_database_url: str) -> None:
    up = run_alembic(scratch_database_url, "upgrade", "head")
    assert up.returncode == 0, up.stderr

    engine = create_engine(scratch_database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "applications" in tables
        assert "task_queue" in tables
        assert "scout_cursors" in tables
        assert "alembic_version" in tables
        assert len(tables) == 21

        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert version == "0003_phase3_portals_eval_seed"
            weight_count = conn.execute(text("SELECT count(*) FROM scoring_weights")).scalar_one()
            assert weight_count == 1
            portal_count = conn.execute(text("SELECT count(*) FROM portals")).scalar_one()
            assert portal_count == 4
            policy_count = conn.execute(text("SELECT count(*) FROM portal_policies")).scalar_one()
            assert policy_count == 4
            auto_submit_count = conn.execute(
                text("SELECT count(*) FROM portal_policies WHERE auto_submit_allowed = true")
            ).scalar_one()
            assert auto_submit_count == 0
            eval_count = conn.execute(text("SELECT count(*) FROM eval_cases")).scalar_one()
            assert eval_count >= 10

        down = run_alembic(scratch_database_url, "downgrade", "base")
        assert down.returncode == 0, down.stderr
        remaining = set(inspect(engine).get_table_names())
        assert remaining == {"alembic_version"}

        up_again = run_alembic(scratch_database_url, "upgrade", "head")
        assert up_again.returncode == 0, up_again.stderr
        assert "applications" in set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_alembic_check_reports_no_model_drift(scratch_database_url: str) -> None:
    up = run_alembic(scratch_database_url, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    check = run_alembic(scratch_database_url, "check")
    assert check.returncode == 0, check.stdout + check.stderr


def test_vercel_setup_run_migrations_reaches_head(scratch_database_url: str) -> None:
    run_migrations(scratch_database_url)

    engine = create_engine(scratch_database_url)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "applications" in tables
        assert "scout_cursors" in tables
        assert len(tables) == 21
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert version == "0003_phase3_portals_eval_seed"
    finally:
        engine.dispose()
