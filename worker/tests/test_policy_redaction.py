"""PII and secret redaction tests."""

from __future__ import annotations

import logging

from app.logging_setup import RedactingFilter
from app.policy import redact_mapping, redact_pii


def test_redacts_email_addresses() -> None:
    text = "Contact dinesh143code@gmail.com or recruiter@company.co.in for details."
    redacted = redact_pii(text)
    assert "dinesh143code@gmail.com" not in redacted
    assert "recruiter@company.co.in" not in redacted
    assert redacted.count("[REDACTED_EMAIL]") == 2


def test_redacts_indian_phone_numbers_in_various_formats() -> None:
    for phone in ("9876543210", "+91 98765 43210", "+91-9876543210", "98765-43210"):
        redacted = redact_pii(f"Call {phone} now")
        assert phone not in redacted
        assert "[REDACTED_PHONE]" in redacted


def test_does_not_redact_plain_short_numbers_or_dates() -> None:
    text = "Scored 85 on 2026-12-31 with 3 robots and 12 V battery."
    assert redact_pii(text) == text


def test_redacts_tokens_and_bearer_and_jwt() -> None:
    google_key = "AIza" + "A" * 30
    openai_key = "sk-" + "b" * 30
    gh_key = "ghp_" + "C" * 30
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0."
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
    )
    text = f"{google_key} {openai_key} {gh_key} Bearer abcdefghijklmnop {jwt}"
    redacted = redact_pii(text)
    for secret in (google_key, openai_key, gh_key, jwt, "abcdefghijklmnop"):
        assert secret not in redacted
    assert "[REDACTED_TOKEN]" in redacted


def test_redact_mapping_hides_sensitive_keys_and_nested_pii() -> None:
    data = {
        "password": "hunter2",
        "DATABASE_URL": "postgresql://user:pass@host/db",
        "gemini_api_key": "secret-value",
        "gmail_refresh_token": "tok",
        "note": "Email me at a@b.com or call 9876543210",
        "nested": {"authorization": "Bearer xyz", "ok": "plain"},
        "items": ["text with c@d.org", {"api_key": "k", "value": 3}],
        "count": 4,
        "dry_run": True,
    }
    cleaned = redact_mapping(data)
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["DATABASE_URL"] == "[REDACTED]"
    assert cleaned["gemini_api_key"] == "[REDACTED]"
    assert cleaned["gmail_refresh_token"] == "[REDACTED]"
    assert "a@b.com" not in str(cleaned["note"])
    assert "9876543210" not in str(cleaned["note"])
    assert cleaned["nested"]["authorization"] == "[REDACTED]"  # type: ignore[index]
    assert cleaned["nested"]["ok"] == "plain"  # type: ignore[index]
    assert cleaned["items"][1]["api_key"] == "[REDACTED]"  # type: ignore[index]
    assert cleaned["count"] == 4
    assert cleaned["dry_run"] is True


def test_logging_filter_redacts_message_and_args() -> None:
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="user %s called with token %s",
        args=("a@b.com", "sk-" + "x" * 30),
        exc_info=None,
    )
    assert RedactingFilter().filter(record) is True
    rendered = record.getMessage()
    assert "a@b.com" not in rendered
    assert "sk-" not in rendered
    assert "[REDACTED_EMAIL]" in rendered
