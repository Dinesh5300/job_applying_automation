"""Worker process entry point.

Phase 1 only verifies configuration and database connectivity and keeps the service
alive. The seven runtime agents are added in later phases.
"""

from __future__ import annotations

import argparse
import logging
import signal
import time
from types import FrameType

from job_db.session import check_connection, make_engine
from sqlalchemy import Engine

from app.config import Settings, get_settings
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Job_applying_auto foundation worker")
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify config and database connectivity, then exit 0",
    )
    args = parser.parse_args(argv)

    settings: Settings = get_settings()
    configure_logging(settings.log_level)
    safety = settings.to_safety_config()
    logger.info(
        "worker config loaded env=%s dry_run=%s auto_submit_mode=%s probation_count=%s "
        "voice_enabled=%s automation_paused=%s daily_llm_cost_cap_usd=%s",
        settings.app_env,
        safety.dry_run,
        safety.auto_submit_mode.value,
        safety.auto_submit_probation_count,
        safety.voice_enabled,
        safety.automation_paused,
        safety.daily_llm_cost_cap_usd,
    )

    engine = make_engine(settings.database_url)
    attempts = 1 if args.check else 15
    if not wait_for_database(engine, attempts=attempts, delay_seconds=2.0):
        logger.error("database is not reachable")
        return 1
    if args.check:
        print("worker check OK")
        return 0

    stopping = False

    def _handle_stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        logger.info("received signal %s; shutting down", signum)
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle_stop)

    logger.info(
        "Phase 1 foundation worker online; runtime agents are not enabled until later phases"
    )
    while not stopping:
        time.sleep(2.0)
    logger.info("worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
