"""FastAPI application (health, readiness, non-secret safety status, Phase 2 APIs)."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from job_db.session import check_connection, make_engine
from sqlalchemy import Engine

from app import __version__
from app.api.phase2 import router as phase2_router
from app.config import Settings, get_settings
from app.llm.types import LlmProvider
from app.logging_setup import configure_logging
from app.policy.types import (
    AUTO_SUBMIT_MIN_SCORE,
    TAILOR_MIN_SCORE,
    TELEGRAM_ALERT_MIN_SCORE,
)


def create_app(
    settings: Settings | None = None, *, llm_provider: LlmProvider | None = None
) -> FastAPI:
    resolved = settings or get_settings()
    configure_logging(resolved.log_level)
    engine: Engine = make_engine(resolved.database_url)

    app = FastAPI(
        title="Job_applying_auto API",
        version=__version__,
        description="Job_applying_auto API: health, safety status, Fact Bank, packages.",
    )
    app.state.settings = resolved
    app.state.engine = engine
    app.state.llm_provider = llm_provider

    origins = resolved.cors_origin_list
    if origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST"],
            allow_headers=["*"],
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "service": "api", "version": __version__}

    @app.get("/health/ready")
    def readiness() -> JSONResponse:
        database_ok = check_connection(engine)
        return JSONResponse(
            status_code=200 if database_ok else 503,
            content={
                "status": "ready" if database_ok else "not_ready",
                "database": "ok" if database_ok else "unavailable",
            },
        )

    @app.get("/api/v1/status")
    def status() -> dict[str, object]:
        return {
            "service": "api",
            "version": __version__,
            "app_env": resolved.app_env,
            "safety": resolved.public_status(),
            "llm": resolved.llm_public_status(),
            "storage": resolved.storage_public_status(),
            "telegram": resolved.telegram_public_status(),
            "thresholds": {
                "telegram_alert_min_score": str(TELEGRAM_ALERT_MIN_SCORE),
                "tailor_min_score": str(TAILOR_MIN_SCORE),
                "auto_submit_min_score": str(AUTO_SUBMIT_MIN_SCORE),
            },
        }

    app.include_router(phase2_router)
    return app


app = create_app()
