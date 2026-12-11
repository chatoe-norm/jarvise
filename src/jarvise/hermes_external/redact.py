"""Redact credential query values before httpx or httpcore can log them.

FRED and Alpha Vantage only accept the key as a query parameter. httpx logs
the request URL at INFO, and that record is formatted by whichever handler
sits on the logger. A logger filter runs only when that logger has a handler,
so each of these loggers also gets a ``NullHandler``. The filter mutates the
record before it propagates to the root logger.
"""

from __future__ import annotations

import logging
import re

_SECRET_QUERY = re.compile(r"(?i)([?&#](?:api_key|apikey)(?:=|%3D))[^&#\s\"'<>]*")
_INSTALLED = False


def redact_text(text: str) -> str:
    return _SECRET_QUERY.sub(r"\1REDACTED", text)


class QueryCredentialRedactor(logging.Filter):
    """Replace ``api_key`` and ``apikey`` query values with ``REDACTED``."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if args:
            if isinstance(args, tuple):
                record.args = tuple(_redact_value(arg) for arg in args)
            elif isinstance(args, dict):
                record.args = {key: _redact_value(value) for key, value in args.items()}
        elif isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


def install_query_redaction() -> None:
    """Install the redactor once on the httpx, httpcore, and root loggers."""
    global _INSTALLED
    if _INSTALLED:
        return
    redactor = QueryCredentialRedactor()
    for name in ("httpx", "httpcore"):
        log = logging.getLogger(name)
        if not any(isinstance(item, QueryCredentialRedactor) for item in log.filters):
            log.addFilter(redactor)
        if not any(isinstance(item, logging.NullHandler) for item in log.handlers):
            log.addHandler(logging.NullHandler())
    root = logging.getLogger()
    if not any(isinstance(item, QueryCredentialRedactor) for item in root.filters):
        root.addFilter(redactor)
    _INSTALLED = True


def _redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact_text(value)
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 — a log arg that cannot be rendered stays as-is
        return value
    redacted = redact_text(text)
    if redacted != text:
        return redacted
    return value
