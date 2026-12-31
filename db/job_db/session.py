"""Engine and session helpers shared by the worker and API."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# Local development default; production/compose always inject DATABASE_URL.
DEFAULT_DATABASE_URL = "postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp"


def make_engine(database_url: str, *, pool_pre_ping: bool = True) -> Engine:
    return create_engine(database_url, pool_pre_ping=pool_pre_ping, pool_size=5, max_overflow=5)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


def check_connection(engine: Engine) -> bool:
    """Return True when the database answers `SELECT 1`."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:
        return False
