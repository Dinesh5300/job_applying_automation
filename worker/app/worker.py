"""Worker process entry point.

Verifies configuration and database connectivity, then runs the Phase 3 runtime
agents (scout_bulk, scout_careers, ranker) through the durable Postgres queue.
Later-phase agents (tailor, executor, tracker, watchdog) are not enabled yet.
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from collections.abc import Callable
from types import FrameType

from job_db.session import check_connection, make_engine
from sqlalchemy import Engine

from app.agents.runner import run_worker_loop
from app.config import (
    Settings,
    get_settings,
    is_loopback_database_url,
    is_vercel_environment,
)
from app.logging_setup import configure_logging

logger = logging.getLogger("app.worker")


def wait_for_database(engine: Engine, *, attempts: int = 5, delay_seconds: float = 1.0) -> bool:
    for attempt in range(1, attempts + 1):
        if check_connection(engine):
            return True
        if attempt < attempts:
            logger.warning("database not ready (attempt %s/%s)", attempt, attempts)
            time.sleep(delay_seconds)
    return False


def _database_configured(settings: Settings) -> bool:
    """False when Vercel has no hosted DB configured (default loopback URL)."""
    if not settings.database_url_configured:
        return False
    return not (is_vercel_environment() and is_loopback_database_url(settings.database_url))


def _install_stop_handlers() -> Callable[[], bool]:
    stopping = False

    def _handle_stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        logger.info("received signal %s; shutting down", signum)
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle_stop)
    return lambda: stopping


def _idle_until_stopped(is_stopping: Callable[[], bool], *, poll_seconds: float = 2.0) -> int:
    while not is_stopping():
        time.sleep(poll_seconds)
    logger.info("worker stopped")
    return 0


def _wait_for_database_forever(
    engine: Engine, is_stopping: Callable[[], bool], *, retry_seconds: float = 10.0
) -> bool:
    attempt = 0
    while not is_stopping():
        if check_connection(engine):
            return True
        attempt += 1
        logger.warning(
            "database not reachable (attempt %s); retrying in %ss", attempt, retry_seconds
        )
        deadline = time.monotonic() + retry_seconds
        while not is_stopping() and time.monotonic() < deadline:
            time.sleep(0.5)
    return False


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job_applying_auto foundation worker")
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify config and database connectivity, then exit 0",
    )
    args = parser.parse_args(argv)

    resolved: Settings = settings or get_settings()
    configure_logging(resolved.log_level)
    safety = resolved.to_safety_config()
    logger.info(
        "worker config loaded env=%s dry_run=%s auto_submit_mode=%s probation_count=%s "
        "voice_enabled=%s automation_paused=%s daily_llm_cost_cap_usd=%s",
        resolved.app_env,
        safety.dry_run,
        safety.auto_submit_mode.value,
        safety.auto_submit_probation_count,
        safety.voice_enabled,
        safety.automation_paused,
        safety.daily_llm_cost_cap_usd,
    )

    if not _database_configured(resolved):
        if args.check:
            logger.error("DATABASE_URL is not configured for a hosted PostgreSQL database")
            return 1
        logger.warning(
            "DATABASE_URL is not configured for a hosted PostgreSQL database; "
            "worker started in idle mode. Add a hosted PostgreSQL URL and redeploy "
            "to enable persistence."
        )
        return _idle_until_stopped(_install_stop_handlers())

    engine = make_engine(resolved.database_url)
    if args.check:
        if not check_connection(engine):
            logger.error("database is not reachable")
            return 1
        print("worker check OK")
        return 0

    is_stopping = _install_stop_handlers()
    if not _wait_for_database_forever(engine, is_stopping):
        logger.info("worker stopped")
        engine.dispose()
        return 0

    logger.info(
        "Phase 3 runtime agents online: scout_bulk, scout_careers, ranker "
        "(tailor jobs stay queued for Phase 4)"
    )
    exit_code = run_worker_loop(engine, resolved, is_stopping=is_stopping)
    engine.dispose()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
