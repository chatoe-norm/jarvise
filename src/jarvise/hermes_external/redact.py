"""Redact credential query values before a log record is emitted.

Logger filters run only on the logger that creates the record. A filter on
``httpcore`` does not see ``httpcore.http11``, and a filter on the root logger
does not see records that propagate up to its handlers. The log record factory
runs for every logger, including children created after installation, and
redacts the message, arguments, and exception text before any handler formats
them. Exception text is the formatted chain: ``__cause__``, ``__context__``,
exception-group members, and the traceback. The original exception's ``args``
are not changed. Records that do not carry an ``api_key`` or ``apikey`` query
are left unchanged. Installing twice keeps the same factory.
"""

from __future__ import annotations

import logging
import re
import threading
from types import TracebackType

_PREFIX = re.compile(r"(?i)[?&#](?:api_key|apikey)(?:=|%3D)")
_HINT = re.compile(r"(?i)(?:api_key|apikey)")
_MARKER = "_jarvise_query_redactor"
_OPENERS: tuple[tuple[str, str], ...] = (
    ("'", "'"),
    ('"', '"'),
    ("%27", "%27"),
    ("%22", "%22"),
)
_STOP = frozenset("&# \t\r\n\"'<>")
_QUOTE_STOP = frozenset("&# \t\r\n")
_install_lock = threading.Lock()
_busy = threading.local()


def redact_text(text: str) -> str:
    """Replace ``api_key`` / ``apikey`` query values, including quoted forms."""
    if not text or _PREFIX.search(text) is None:
        return text
    pieces: list[str] = []
    cursor = 0
    for match in _PREFIX.finditer(text):
        if match.start() < cursor:
            continue
        pieces.append(text[cursor : match.end()])
        pieces.append("REDACTED")
        cursor = _value_end(text, match.end())
    pieces.append(text[cursor:])
    return "".join(pieces)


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


def _value_end(text: str, start: int) -> int:
    """Index just after the credential that begins at ``start``."""
    for opener, closer in _OPENERS:
        if _starts_with(text, start, opener):
            return _quoted_end(text, start + len(opener), closer)
    end = start
    limit = len(text)
    while end < limit and text[end] not in _STOP:
        end += 1
    return end


def _starts_with(text: str, start: int, token: str) -> bool:
    return text[start : start + len(token)].lower() == token.lower()


def _quoted_end(text: str, start: int, closer: str) -> int:
    """Consume a quoted credential, including a missing closer up to a delimiter."""
    index = start
    limit = len(text)
    raw_quote = closer in {"'", '"'}
    while index < limit:
        if raw_quote and text[index] == "\\":
            index += 2
            continue
        if _starts_with(text, index, closer):
            return index + len(closer)
        if text[index] in _QUOTE_STOP:
            return index
        index += 1
    return limit


def _sanitize_record(record: logging.LogRecord) -> None:
    formatted = _format_exception(record.exc_info) if record.exc_info else ""
    if not _record_hints(record, formatted):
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
    if formatted:
        record.exc_text = redact_text(formatted)
    elif isinstance(record.exc_text, str):
        cleaned = redact_text(record.exc_text)
        if cleaned != record.exc_text:
            record.exc_text = cleaned
    if isinstance(record.stack_info, str):
        cleaned_stack = redact_text(record.stack_info)
        if cleaned_stack != record.stack_info:
            record.stack_info = cleaned_stack


def _format_exception(exc_info: tuple[object, ...] | BaseException | bool | None) -> str:
    """Formatted chain. Does not read or write the exception's ``args``."""
    if not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return ""
    exc_type = exc_info[0]
    exc_value = exc_info[1]
    exc_tb = exc_info[2]
    if not isinstance(exc_type, type) or not issubclass(exc_type, BaseException):
        return ""
    if not isinstance(exc_value, BaseException):
        return ""
    tb = exc_tb if isinstance(exc_tb, TracebackType) else None
    info = (exc_type, exc_value, tb)
    try:
        return logging.Formatter().formatException(info)
    except Exception:
        return ""


def _record_hints(record: logging.LogRecord, formatted: str) -> bool:
    if formatted and _HINT.search(formatted) is not None:
        return True
    return _hints(record.msg) or _hints(record.args) or _hints(record.exc_text) or _hints(record.stack_info)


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
