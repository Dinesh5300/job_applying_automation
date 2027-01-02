"""API health/status tests (integration: needs live Postgres for /health/ready)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app

pytestmark = pytest.mark.integration


def _client(database_url: str) -> TestClient:
    settings = Settings(_env_file=None, database_url=database_url)
    return TestClient(create_app(settings))


def test_health_endpoint(migrated_database_url: str) -> None:
    with _client(migrated_database_url) as client:
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == "api"


def test_readiness_endpoint_ok_with_database(migrated_database_url: str) -> None:
    with _client(migrated_database_url) as client:
        response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": "ok"}


def test_readiness_returns_503_when_database_unreachable() -> None:
    # Port 1 refuses connections immediately -> readiness must fail closed with 503.
    with _client("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none") as client:
        response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "database": "unavailable"}


def test_status_endpoint_exposes_only_safe_flags(migrated_database_url: str) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://jobapp:supersecret@localhost:5432/jobapp",
    )
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/v1/status")
    assert response.status_code == 200
    body = response.json()
    assert body["safety"]["dry_run"] is True
    assert body["safety"]["auto_submit_mode"] == "off"
    assert body["safety"]["auto_submit_probation_count"] == 10
    assert body["safety"]["voice_enabled"] is False
    assert body["safety"]["automation_paused"] is False
    assert body["safety"]["daily_llm_cost_cap_usd"] == "2"
    assert body["safety"]["auto_submit_adapter_allowlist"] == []
    assert body["thresholds"]["auto_submit_min_score"] == "70"
    assert "supersecret" not in response.text
    assert "database_url" not in response.text
    assert "password" not in response.text.lower()


def test_status_telegram_flag_is_boolean_and_never_leaks_secrets(
    migrated_database_url: str,
) -> None:
    token = "123456789:AAExampleSecretTokenValue_abcdefghij"
    chat_id = "-1009876543210"

    unconfigured = Settings(_env_file=None, database_url=migrated_database_url)
    with TestClient(create_app(unconfigured)) as client:
        body = client.get("/api/v1/status").json()
    assert body["telegram"] == {"configured": False}

    configured = Settings(
        _env_file=None,
        database_url=migrated_database_url,
        telegram_bot_token=token,
        telegram_chat_id=chat_id,
    )
    with TestClient(create_app(configured)) as client:
        response = client.get("/api/v1/status")
    assert response.status_code == 200
    assert response.json()["telegram"] == {"configured": True}
    assert token not in response.text
    assert chat_id not in response.text


def test_cors_allows_dashboard_origin(migrated_database_url: str) -> None:
    with _client(migrated_database_url) as client:
        response = client.get("/api/v1/status", headers={"Origin": "http://localhost:3000"})
    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"
