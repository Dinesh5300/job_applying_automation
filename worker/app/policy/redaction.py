"""PII and secret redaction for logs, API responses, and model prompts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"
REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"
REDACTED_TOKEN = "[REDACTED_TOKEN]"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# Indian mobile numbers (10 digits starting 6-9) with optional +91 / 0 prefix and separators.
_PHONE_RE = re.compile(
    r"(?<![\d])(?:(?:\+?91|0)[\s\-]?)?"
    r"(?:[6-9]\d{4}[\s\-]?\d{5}|[6-9]\d{2}[\s\-]?\d{3}[\s\-]?\d{4})(?!\d)"
)
_TOKEN_RE = re.compile(
    r"\b(?:"
    r"AIza[0-9A-Za-z_\-]{20,}"
    r"|sk-[A-Za-z0-9_\-]{20,}"
    r"|ghp_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{10,}"
    r")\b"
)
# Matches both raw tokens and tokens embedded in Bot API URLs (/bot<token>/...).
_TELEGRAM_TOKEN_RE = re.compile(r"(?<!\d)\d{6,15}:[A-Za-z0-9_-]{25,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{10,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b")

_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "database_url",
    "private_key",
)


def redact_pii(text: str) -> str:
    """Redact emails, phone numbers, and token-like strings from free text."""
    result = _BEARER_RE.sub(f"Bearer {REDACTED_TOKEN}", text)
    result = _TOKEN_RE.sub(REDACTED_TOKEN, result)
    result = _JWT_RE.sub(REDACTED_TOKEN, result)
    result = _TELEGRAM_TOKEN_RE.sub(REDACTED_TOKEN, result)
    result = _EMAIL_RE.sub(REDACTED_EMAIL, result)
    result = _PHONE_RE.sub(REDACTED_PHONE, result)
    return result


def _is_sensitive_key(key: str) -> bool:
    lowered = key.casefold()
    return any(fragment in lowered for fragment in _SENSITIVE_KEY_FRAGMENTS)


def redact_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively redact sensitive keys and PII inside string values."""
    cleaned: dict[str, Any] = {}
    for key, value in data.items():
        key_text = str(key)
        if _is_sensitive_key(key_text):
            cleaned[key_text] = REDACTED
        elif isinstance(value, Mapping):
            cleaned[key_text] = redact_mapping(value)
        elif isinstance(value, (list, tuple)):
            cleaned[key_text] = [_redact_value(item) for item in value]
        elif isinstance(value, str):
            cleaned[key_text] = redact_pii(value)
        else:
            cleaned[key_text] = value
    return cleaned


def _redact_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return redact_mapping(value)
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value
