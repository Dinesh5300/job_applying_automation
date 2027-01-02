"""Telegram Bot API alerts (fail-closed, never logs or returns the bot token).

Delivery is optional: when TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are unset the
notifier reports ``not_configured`` without raising. Errors are reduced to
generic reason codes because httpx exception strings include the request URL,
which contains the bot token.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger("app.services.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
_MAX_MESSAGE_LENGTH = 3900  # Telegram hard limit is 4096; leave headroom.


@dataclass(frozen=True)
class TelegramResult:
    sent: bool
    reason: str
    message_id: int | None = None
    http_status: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "sent": self.sent,
            "reason": self.reason,
            "message_id": self.message_id,
            "http_status": self.http_status,
        }


def _generic_failure_reason(exc: Exception) -> str:
    # Never use str(exc): it can contain https://api.telegram.org/bot<TOKEN>/...
    return f"telegram_request_failed:{type(exc).__name__}"


class TelegramNotifier:
    """Sends plain-text Telegram messages via the Bot API."""

    def __init__(self, settings: Settings, *, client: httpx.Client | None = None) -> None:
        self._token = settings.telegram_bot_token.strip()
        self._chat_id = settings.telegram_chat_id.strip()
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(self._token and self._chat_id)

    def send_message(self, text: str) -> TelegramResult:
        if not self.configured:
            return TelegramResult(sent=False, reason="not_configured")
        body = {
            "chat_id": self._chat_id,
            "text": text[:_MAX_MESSAGE_LENGTH],
            "disable_web_page_preview": True,
        }
        url = f"{TELEGRAM_API_BASE}/bot{self._token}/sendMessage"
        try:
            if self._client is not None:
                response = self._client.post(url, json=body, timeout=15.0)
            else:
                with httpx.Client(timeout=15.0) as client:
                    response = client.post(url, json=body)
        except Exception as exc:  # noqa: BLE001 - fail closed, never leak URL/token
            reason = _generic_failure_reason(exc)
            logger.warning("telegram alert not delivered (%s)", reason)
            return TelegramResult(sent=False, reason=reason)

        status = response.status_code
        if status != 200:
            logger.warning("telegram alert not delivered (http_%s)", status)
            return TelegramResult(sent=False, reason=f"http_{status}", http_status=status)
        try:
            payload = response.json()
        except ValueError:
            return TelegramResult(sent=False, reason="invalid_json", http_status=status)
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            return TelegramResult(sent=False, reason="api_not_ok", http_status=status)
        result = payload.get("result")
        message_id: int | None = None
        if isinstance(result, dict):
            raw_id = result.get("message_id")
            if isinstance(raw_id, int):
                message_id = raw_id
        return TelegramResult(
            sent=True,
            reason="sent",
            message_id=message_id,
            http_status=status,
        )


def format_job_alert(
    *,
    title: str,
    company: str,
    location: str,
    url: str,
    total: Decimal | str | float,
    role_type: str = "unknown",
    pay_summary: str | None = None,
    domain_tier: str | None = None,
) -> str:
    score_text = f"{Decimal(str(total)):.2f}"
    lines = [
        f"🚨 Job alert — score {score_text}/100",
        f"{title.strip() or '(untitled role)'}",
        " · ".join(part for part in (company.strip(), location.strip()) if part),
    ]
    meta_parts = [f"Type: {role_type}"]
    if pay_summary:
        meta_parts.append(f"Pay: {pay_summary}")
    if domain_tier:
        meta_parts.append(f"Domain: {domain_tier}")
    lines.append(" | ".join(meta_parts))
    lines.append(url.strip())
    return "\n".join(line for line in lines if line).strip()


def send_job_alert(
    notifier: TelegramNotifier,
    *,
    title: str,
    company: str,
    location: str,
    url: str,
    total: Decimal | str | float,
    role_type: str = "unknown",
    pay_summary: str | None = None,
    domain_tier: str | None = None,
) -> TelegramResult:
    text = format_job_alert(
        title=title,
        company=company,
        location=location,
        url=url,
        total=total,
        role_type=role_type,
        pay_summary=pay_summary,
        domain_tier=domain_tier,
    )
    return notifier.send_message(text)


__all__ = [
    "TELEGRAM_API_BASE",
    "TelegramNotifier",
    "TelegramResult",
    "format_job_alert",
    "send_job_alert",
]
