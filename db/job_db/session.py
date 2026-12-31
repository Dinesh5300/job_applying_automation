"""Engine and session helpers shared by the worker and API."""

from __future__ import annotations

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

# Local development default; production/compose always inject DATABASE_URL.
DEFAULT_DATABASE_URL = "postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp"


def normalize_database_url(database_url: str) -> str:
    """Use the installed psycopg 3 driver for hosted PostgreSQL URLs.

    Managed providers (Neon, Vercel Postgres, Supabase, Railway) commonly hand
    out ``postgres://`` or ``postgresql://`` URLs. SQLAlchemy would otherwise
    select the psycopg2 dialect, which is not installed in this project.
    """
    cleaned = database_url.strip()
    for prefix in ("postgres://", "postgresql://"):
        if cleaned.startswith(prefix):
            return f"postgresql+psycopg://{cleaned[len(prefix) :]}"
    return cleaned


def make_engine(database_url: str, *, pool_pre_ping: bool = True) -> Engine:
    return create_engine(
        normalize_database_url(database_url),
        pool_pre_ping=pool_pre_ping,
        pool_size=5,
        max_overflow=5,
    )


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
