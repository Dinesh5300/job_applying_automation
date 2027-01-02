"""Unit tests for Telegram alerts, secret handling, and redaction (no live network)."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from app.config import Settings
from app.policy.redaction import REDACTED_TOKEN, redact_pii
from app.services.telegram import (
    TELEGRAM_API_BASE,
    TelegramNotifier,
    format_job_alert,
    send_job_alert,
)

BOT_TOKEN = "123456789:AAExampleSecretTokenValue_abcdefghij"
CHAT_ID = "-1009876543210"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"_env_file": None}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _notifier(handler: object, **overrides: object) -> TelegramNotifier:
    client = httpx.Client(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    return TelegramNotifier(
        _settings(telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID, **overrides),
        client=client,
    )


def test_not_configured_fails_closed_without_network() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    notifier = TelegramNotifier(
        _settings(), client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert notifier.configured is False
    result = notifier.send_message("hello")
    assert result.sent is False
    assert result.reason == "not_configured"
    assert calls == 0

    # Only one of the two settings present is still "not configured".
    half = TelegramNotifier(
        _settings(telegram_bot_token=BOT_TOKEN),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert half.configured is False
    assert half.send_message("hello").reason == "not_configured"


def test_send_message_success_posts_to_bot_api() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    notifier = _notifier(handler)
    result = notifier.send_message("Test alert")
    assert result.sent is True
    assert result.reason == "sent"
    assert result.message_id == 42
    assert result.http_status == 200
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == f"{TELEGRAM_API_BASE}/bot{BOT_TOKEN}/sendMessage"
    import json as _json

    body = _json.loads(request.content)
    assert body["chat_id"] == CHAT_ID
    assert body["text"] == "Test alert"
    assert body["disable_web_page_preview"] is True


def test_send_message_truncates_long_text() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    notifier = _notifier(handler)
    result = notifier.send_message("x" * 10_000)
    assert result.sent is True
    import json as _json

    body = _json.loads(seen[0].content)
    assert len(body["text"]) <= 3900


@pytest.mark.parametrize(
    ("status", "payload", "expected_reason"),
    [
        (400, {"ok": False, "description": "Bad Request"}, "http_400"),
        (401, {"ok": False}, "http_401"),
        (429, {"ok": False}, "http_429"),
        (500, {"ok": False}, "http_500"),
    ],
)
def test_send_message_non_200_returns_failure(
    status: int, payload: dict[str, object], expected_reason: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload)

    result = _notifier(handler).send_message("alert")
    assert result.sent is False
    assert result.reason == expected_reason
    assert result.http_status == status


def test_send_message_ok_false_and_invalid_json() -> None:
    def not_ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "chat not found"})

    result = _notifier(not_ok).send_message("alert")
    assert result.sent is False
    assert result.reason == "api_not_ok"

    def invalid(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>oops</html>")

    invalid_result = _notifier(invalid).send_message("alert")
    assert invalid_result.sent is False
    assert invalid_result.reason == "invalid_json"


def test_send_message_network_error_never_leaks_token(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed to connect to {request.url}", request=request)

    with caplog.at_level("WARNING"):
        result = _notifier(handler).send_message("alert")
    assert result.sent is False
    assert result.reason == "telegram_request_failed:ConnectError"
    assert BOT_TOKEN not in result.reason
    assert all(BOT_TOKEN not in record.getMessage() for record in caplog.records)
    assert all(BOT_TOKEN not in str(record.args) for record in caplog.records)


def test_format_and_send_job_alert() -> None:
    text = format_job_alert(
        title="Robotics Software Intern",
        company="Figure AI",
        location="Bengaluru, India",
        url="https://boards.greenhouse.io/figureai/jobs/1",
        total=Decimal("87.50"),
        role_type="internship",
        pay_summary="₹40,000 - ₹50,000 per month",
        domain_tier="robotics_autonomy_control",
    )
    assert "87.50/100" in text
    assert "Robotics Software Intern" in text
    assert "Figure AI" in text
    assert "Bengaluru, India" in text
    assert "https://boards.greenhouse.io/figureai/jobs/1" in text
    assert "Type: internship" in text

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    result = send_job_alert(
        _notifier(handler),
        title="Robotics Software Intern",
        company="Figure AI",
        location="Bengaluru, India",
        url="https://boards.greenhouse.io/figureai/jobs/1",
        total=Decimal("87.50"),
    )
    assert result.sent is True
    import json as _json

    body = _json.loads(seen[0].content)
    assert "Robotics Software Intern" in body["text"]


def test_telegram_settings_are_never_exposed_in_repr_or_public_status() -> None:
    settings = _settings(telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    assert settings.telegram_configured is True
    assert BOT_TOKEN not in repr(settings)
    assert CHAT_ID not in repr(settings)
    assert settings.telegram_public_status() == {"configured": True}
    assert BOT_TOKEN not in str(settings.telegram_public_status())
    assert CHAT_ID not in str(settings.telegram_public_status())

    unconfigured = _settings()
    assert unconfigured.telegram_configured is False
    assert unconfigured.telegram_public_status() == {"configured": False}


def test_redaction_masks_telegram_bot_token_in_urls_and_text() -> None:
    raw = f"POST https://api.telegram.org/bot{BOT_TOKEN}/sendMessage failed for user a@b.com"
    redacted = redact_pii(raw)
    assert BOT_TOKEN not in redacted
    assert REDACTED_TOKEN in redacted
    assert "a@b.com" not in redacted
    # Generic strings with a colon are not mangled.
    assert redact_pii("score 12:30 ratio 3:1") == "score 12:30 ratio 3:1"
