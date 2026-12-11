"""Scheduled GET fetches for Hermes external context (optional API keys).

FRED and Alpha Vantage keep the key in the query string. Those requests go
through one client path: a logging filter redacts ``api_key`` and ``apikey``
before httpx or httpcore can emit the URL, exception text is reduced to a
reason code, and stored rows never contain the URL.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from jarvise.hermes_external.constants import (
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
    SETTINGS_VERSION,
)
from jarvise.hermes_external.db import ExternalRow, db_path
from jarvise.hermes_external.publish import publish_external_snapshot
from jarvise.hermes_external.redact import install_query_redaction
from jarvise.hermes_external.settings import load_external_settings, observation_stale

logger = logging.getLogger(__name__)

_HOST_COINGECKO = "coingecko"
_HOST_FRED = "fred"
_HOST_ALPHA = "alphavantage"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

install_query_redaction()


class _BodyTooLarge(Exception):
    """The response exceeded the decompressed byte cap."""


class _DeadlineExceeded(Exception):
    """The response was still arriving after the wall-clock deadline."""


@dataclass(frozen=True)
class ProviderResult:
    status: str
    reason: str
    payload: dict[str, Any] | None = None
    as_of_ms: int | None = None


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _log_failure(host: str, reason: str, exc: BaseException | None = None) -> None:
    if exc is None:
        logger.warning("external fetch host=%s reason=%s", host, reason)
        return
    logger.warning(
        "external fetch host=%s reason=%s type=%s",
        host,
        reason,
        type(exc).__name__,
    )


def _clock(clock: Callable[[], float] | None) -> Callable[[], float]:
    return clock if clock is not None else time.monotonic


def _read_bounded(
    response: httpx.Response,
    *,
    max_bytes: int,
    deadline_at: float,
    clock: Callable[[], float],
) -> bytes:
    """Read decompressed bytes until the cap or the wall-clock deadline."""
    declared = response.headers.get("content-length")
    if declared is not None and declared.strip().isdigit() and int(declared) > max_bytes:
        raise _BodyTooLarge
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if clock() >= deadline_at:
            raise _DeadlineExceeded
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise _BodyTooLarge
        chunks.append(chunk)
    if clock() >= deadline_at:
        raise _DeadlineExceeded
    return b"".join(chunks)


def _get_json(
    url: str,
    *,
    host: str,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    """GET one JSON object. The return value and logs never include the URL."""
    settings = load_external_settings()
    now = _clock(clock)
    deadline_at = now() + settings.http_deadline_s
    timeout = httpx.Timeout(settings.http_timeout_s)
    try:
        with httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            request = client.build_request("GET", url, params=params, headers=headers or {})
            try:
                response = client.send(request, stream=True)
            except httpx.HTTPError as exc:
                _log_failure(host, "transport", exc)
                return ProviderResult("error", "transport")
            try:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    logger.warning(
                        "external fetch host=%s reason=http_status status=%s type=%s",
                        host,
                        response.status_code,
                        type(exc).__name__,
                    )
                    return ProviderResult("error", "http_status")
                raw = _read_bounded(
                    response,
                    max_bytes=settings.max_body_bytes,
                    deadline_at=deadline_at,
                    clock=now,
                )
            finally:
                response.close()
    except _BodyTooLarge:
        _log_failure(host, "body_too_large")
        return ProviderResult("error", "body_too_large")
    except _DeadlineExceeded:
        _log_failure(host, "deadline")
        return ProviderResult("error", "deadline")
    except httpx.HTTPError as exc:
        _log_failure(host, "transport", exc)
        return ProviderResult("error", "transport")
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        _log_failure(host, "bad_body")
        return ProviderResult("error", "bad_body")
    if not isinstance(body, dict):
        _log_failure(host, "bad_body")
        return ProviderResult("error", "bad_body")
    return ProviderResult("ok", "ok", body)


def _observation_ms(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return _unix_ms(float(value))
    if isinstance(value, str):
        text = value.strip()
        if text == "" or text in {".", "null", "None"}:
            return None
        if _DATE.fullmatch(text):
            return _date_ms(text)
        try:
            return _unix_ms(float(text))
        except ValueError:
            return _parsed_ms(text)
    return None


def _unix_ms(number: float) -> int | None:
    if number <= 0 or number != number or number in {float("inf"), float("-inf")}:
        return None
    if number < 10_000_000_000:
        number *= 1000.0
    return int(number)


def _date_ms(text: str) -> int | None:
    year_text, month_text, day_text = text.split("-")
    try:
        instant = datetime(int(year_text), int(month_text), int(day_text), tzinfo=UTC)
    except ValueError:
        return None
    return int(instant.timestamp() * 1000)


def _parsed_ms(text: str) -> int | None:
    normalized = text.replace("Z", "+00:00")
    if " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        instant = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return int(instant.timestamp() * 1000)


def fetch_coingecko_demo(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_COINGECKO_API_KEY")
    if not key:
        logger.info("hermes external: coingecko key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://api.coingecko.com/api/v3/global",
        host=_HOST_COINGECKO,
        headers={"Accept": "application/json", "x-cg-demo-api-key": key},
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    raw_data = fetched.payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_market = data.get("total_market_cap")
    market: dict[str, Any] = raw_market if isinstance(raw_market, dict) else {}
    raw_dom = data.get("market_cap_percentage")
    dominance: dict[str, Any] = raw_dom if isinstance(raw_dom, dict) else {}
    as_of = _observation_ms(data.get("updated_at"))
    if as_of is None:
        as_of = _observation_ms(data.get("last_updated"))
    return ProviderResult(
        "ok",
        "ok",
        {"btc_dominance_pct": dominance.get("btc"), "total_market_cap_usd": market.get("usd")},
        as_of,
    )


def fetch_fred_snapshot(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_FRED_API_KEY")
    if not key:
        logger.info("hermes external: FRED key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://api.stlouisfed.org/fred/series/observations",
        host=_HOST_FRED,
        params={
            "series_id": "DGS10",
            "api_key": key,
            "file_type": "json",
            "sort_order": "desc",
            "limit": "1",
        },
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    obs = fetched.payload.get("observations")
    if not isinstance(obs, list) or not obs or not isinstance(obs[0], dict):
        _log_failure(_HOST_FRED, "bad_body")
        return ProviderResult("error", "bad_body")
    latest = obs[0]
    return ProviderResult(
        "ok",
        "ok",
        {
            "series_id": "DGS10",
            "value": latest.get("value"),
            "observation_date": latest.get("date"),
        },
        _observation_ms(latest.get("date")),
    )


def fetch_alpha_vantage_snapshot(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_ALPHAVANTAGE_API_KEY")
    if not key:
        logger.info("hermes external: Alpha Vantage key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://www.alphavantage.co/query",
        host=_HOST_ALPHA,
        params={
            "function": "CURRENCY_EXCHANGE_RATE",
            "from_currency": "USD",
            "to_currency": "THB",
            "apikey": key,
        },
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    block = fetched.payload.get("Realtime Currency Exchange Rate")
    if not isinstance(block, dict):
        _log_failure(_HOST_ALPHA, "bad_body")
        return ProviderResult("error", "bad_body")
    refreshed = block.get("6. Last Refreshed")
    return ProviderResult(
        "ok",
        "ok",
        {
            "from_currency": block.get("1. From_Currency Code"),
            "to_currency": block.get("3. To_Currency Code"),
            "rate": block.get("5. Exchange Rate"),
            "as_of": refreshed,
        },
        _observation_ms(refreshed),
    )


def _row_from_result(kind: str, source: str, result: ProviderResult, *, now_ms: int) -> ExternalRow | None:
    if result.status != "ok" or result.payload is None:
        return None
    settings = load_external_settings()
    return ExternalRow(
        kind=kind,
        source=source,
        payload=result.payload,
        as_of_ms=result.as_of_ms,
        fetched_at_ms=now_ms,
        stale=observation_stale(result.as_of_ms, settings.macro_stale_after_ms, now_ms=now_ms),
    )


def run_hermes_external_fetch_body(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    path = db_path()
    now_ms = int(time.time() * 1000)
    results: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "rows": {},
        "reasons": {},
        "failed": [],
    }
    updates: list[ExternalRow] = [
        ExternalRow(
            kind=ROW_KIND_SESSION,
            source="session_clock",
            payload={"settings_version": SETTINGS_VERSION},
            as_of_ms=None,
            fetched_at_ms=now_ms,
            stale=False,
        )
    ]
    results["rows"][ROW_KIND_SESSION] = "ok"
    results["reasons"][ROW_KIND_SESSION] = "ok"

    providers = (
        (ROW_KIND_COINGECKO, "coingecko_demo", fetch_coingecko_demo),
        (ROW_KIND_FRED, "fred", fetch_fred_snapshot),
        (ROW_KIND_ALPHA, "alpha_vantage", fetch_alpha_vantage_snapshot),
    )
    for kind, source, fetcher in providers:
        result = fetcher(transport=transport, clock=clock)
        results["rows"][kind] = result.status
        results["reasons"][kind] = result.reason
        if result.status == "error":
            results["failed"].append(kind)
        row = _row_from_result(kind, source, result, now_ms=now_ms)
        if row is not None:
            updates.append(row)

    published = publish_external_snapshot(path, updates, now_ms=now_ms)
    if not published.get("ok"):
        error = published.get("error")
        allowed = {"snapshot_busy", "lock_refused", "sqlite_error", "kind_mismatch"}
        results["ok"] = False
        results["error"] = error if error in allowed else "sqlite_error"
        return results
    results["fetched_at_ms"] = now_ms
    results["published_at_ms"] = published.get("published_at_ms", now_ms)
    return results
