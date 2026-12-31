"""Logging setup with PII redaction on every handler record."""

from __future__ import annotations

import logging

from app.policy.redaction import redact_pii


class RedactingFilter(logging.Filter):
    """Render the final log message and scrub PII/tokens before any handler emits it."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_pii(record.getMessage())
        record.args = None
        return True


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
