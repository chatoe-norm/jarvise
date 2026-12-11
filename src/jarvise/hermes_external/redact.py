"""Redact credential query values before a log record is emitted.

Logger filters run only on the logger that creates the record. A filter on
``httpcore`` does not see ``httpcore.http11``, and a filter on the root logger
does not see records that propagate up to its handlers. The log record factory
runs for every logger, including children created after installation, and
redacts the message, arguments, and exception text before any handler formats
them. Records that do not carry an ``api_key`` or ``apikey`` query are left
unchanged. Installing twice keeps the same factory.
"""

from __future__ import annotations

import logging
import re
import threading

_SECRET_QUERY = re.compile(r"(?i)([?&#](?:api_key|apikey)(?:=|%3D))[^&#\s\"'<>]*")
_HINT = re.compile(r"(?i)(?:api_key|apikey)")
_MARKER = "_jarvise_query_redactor"
_install_lock = threading.Lock()
_busy = threading.local()


def redact_text(text: str) -> str:
    return _SECRET_QUERY.sub(r"\1REDACTED", text)


def install_query_redaction() -> None:
    """Install the redacting log-record factory. A second call does nothing."""
    with _install_lock:
        current = logging.getLogRecordFactory()
        if getattr(current, _MARKER, False):
            return

        def factory(*args: object, **kwargs: object) -> logging.LogRecord:
            record = current(*args, **kwargs)  # type: ignore[arg-type, misc]
            if getattr(_busy, "on", False):
                return record
            _busy.on = True
            try:
                _sanitize_record(record)
            except Exception:
                return record
            finally:
                _busy.on = False
            return record

        setattr(factory, _MARKER, True)
        logging.setLogRecordFactory(factory)


def _sanitize_record(record: logging.LogRecord) -> None:
    if not _record_hints(record):
        return
    args = record.args
    if isinstance(args, tuple):
        safe_args: object = tuple(_redact_value(item) for item in args)
    elif isinstance(args, dict):
        safe_args = {key: _redact_value(value) for key, value in args.items()}
    else:
        safe_args = args
    rendered = _render(record.msg, safe_args)
    redacted = redact_text(rendered)
    if redacted != rendered or safe_args != args:
        record.msg = redacted
        record.args = None
    _sanitize_exception(record)
    if isinstance(record.stack_info, str):
        cleaned = redact_text(record.stack_info)
        if cleaned != record.stack_info:
            record.stack_info = cleaned


def _sanitize_exception(record: logging.LogRecord) -> None:
    if record.exc_info:
        _redact_exception_inplace(record.exc_info)
        try:
            formatted = logging.Formatter().formatException(record.exc_info)
        except Exception:
            formatted = record.exc_text if isinstance(record.exc_text, str) else ""
        cleaned = redact_text(formatted)
        prior = record.exc_text
        prior_dirty = isinstance(prior, str) and redact_text(prior) != prior
        if cleaned != formatted or prior_dirty:
            record.exc_text = cleaned
        return
    if isinstance(record.exc_text, str):
        cleaned = redact_text(record.exc_text)
        if cleaned != record.exc_text:
            record.exc_text = cleaned


def _redact_exception_inplace(exc_info: tuple[object, ...] | BaseException | None) -> None:
    if not isinstance(exc_info, tuple) or len(exc_info) < 2:
        return
    value = exc_info[1]
    if not isinstance(value, BaseException):
        return
    args = getattr(value, "args", None)
    if not isinstance(args, tuple):
        return
    redacted = tuple(_redact_value(item) for item in args)
    if redacted == args:
        return
    try:
        value.args = redacted  # type: ignore[misc]
    except Exception:
        return


def _record_hints(record: logging.LogRecord) -> bool:
    if _hints(record.msg) or _hints(record.args) or _hints(record.exc_text) or _hints(record.stack_info):
        return True
    exc_info = record.exc_info
    if isinstance(exc_info, tuple) and len(exc_info) >= 2 and exc_info[1] is not None:
        try:
            return _hints(str(exc_info[1]))
        except Exception:
            return False
    return False


def _hints(value: object) -> bool:
    if isinstance(value, str):
        return _HINT.search(value) is not None
    if isinstance(value, tuple):
        return any(_hints(item) for item in value)
    if isinstance(value, dict):
        return any(_hints(item) for item in value.values())
    if value is None:
        return False
    try:
        text = str(value)
    except Exception:
        return False
    return _HINT.search(text) is not None


def _render(msg: object, args: object) -> str:
    if isinstance(msg, str):
        text = msg
    else:
        try:
            text = str(msg)
        except Exception:
            return ""
    if not args:
        return text
    try:
        return text % args  # type: ignore[arg-type]
    except Exception:
        return text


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
