"""Shared FastAPI dependencies (DB session bound to the app engine)."""

from __future__ import annotations

import logging
from collections.abc import Iterator

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

logger = logging.getLogger("app.api.deps")


def get_session(request: Request) -> Iterator[Session]:
    """Yield a request-scoped Session; DB outages fail closed with HTTP 503."""
    engine = request.app.state.engine
    session = Session(engine, expire_on_commit=False)
    try:
        yield session
    except HTTPException:
        session.rollback()
        raise
    except SQLAlchemyError:
        session.rollback()
        logger.warning("database unavailable for API request")
        raise HTTPException(status_code=503, detail="database unavailable") from None
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
