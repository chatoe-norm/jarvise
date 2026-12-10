"""Scheduled GET fetches for Hermes external context (optional API keys)."""

from __future__ import annotations

import logging
import os
import time
from typing import Any

import httpx

from jarvise.hermes_external.constants import (
    HTTP_TIMEOUT_S,
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
)
from jarvise.hermes_external.db import db_path, open_db, upsert_row
from jarvise.hermes_external.session_clock import build_session_clock_payload

logger = logging.getLogger(__name__)


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _fetch_json(url: str, *, headers: dict[str, str] | None = None) -> dict[str, Any] | None:
    try:
        response = httpx.get(url, headers=headers or {}, timeout=HTTP_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("external fetch failed url=%s type=%s", url.split("?", 1)[0], type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.warning("external fetch status=%s url=%s", response.status_code, url.split("?", 1)[0])
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def fetch_coingecko_demo() -> dict[str, Any] | None:
    key = _env("JARVISE_COINGECKO_API_KEY")
    headers: dict[str, str] = {"Accept": "application/json"}
    url = "https://api.coingecko.com/api/v3/global"
    if key:
        headers["x-cg-demo-api-key"] = key
    else:
        logger.info("hermes external: coingecko key missing, skipped")
        return None
    body = _fetch_json(url, headers=headers)
    if not isinstance(body, dict):
        return None
    raw_data = body.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_market = data.get("total_market_cap")
    market: dict[str, Any] = raw_market if isinstance(raw_market, dict) else {}
    raw_dom = data.get("market_cap_percentage")
    dominance: dict[str, Any] = raw_dom if isinstance(raw_dom, dict) else {}
    return {
        "btc_dominance_pct": dominance.get("btc"),
        "total_market_cap_usd": market.get("usd"),
    }


def fetch_fred_snapshot() -> dict[str, Any] | None:
    key = _env("JARVISE_FRED_API_KEY")
    if not key:
        logger.info("hermes external: FRED key missing, skipped")
        return None
    url = "https://api.stlouisfed.org/fred/series/observations"
    try:
        response = httpx.get(
            url,
            params={
                "series_id": "DGS10",
                "api_key": key,
                "file_type": "json",
                "sort_order": "desc",
                "limit": 1,
            },
            timeout=HTTP_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("external fetch failed url=fred type=%s", type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.warning("external fetch status=%s url=fred", response.status_code)
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    body = body if isinstance(body, dict) else None
    if body is None:
        return None
    obs = body.get("observations")
    if not isinstance(obs, list) or not obs:
        return None
    latest = obs[0] if isinstance(obs[0], dict) else {}
    return {"series_id": "DGS10", "value": latest.get("value"), "observation_date": latest.get("date")}


def fetch_alpha_vantage_snapshot() -> dict[str, Any] | None:
    key = _env("JARVISE_ALPHAVANTAGE_API_KEY")
    if not key:
        logger.info("hermes external: Alpha Vantage key missing, skipped")
        return None
    url = "https://www.alphavantage.co/query"
    try:
        response = httpx.get(
            url,
            params={
                "function": "CURRENCY_EXCHANGE_RATE",
                "from_currency": "USD",
                "to_currency": "THB",
                "apikey": key,
            },
            timeout=HTTP_TIMEOUT_S,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("external fetch failed url=alphavantage type=%s", type(exc).__name__)
        return None
    if response.status_code != 200:
        logger.warning("external fetch status=%s url=alphavantage", response.status_code)
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    body = body if isinstance(body, dict) else None
    if body is None:
        return None
    block = body.get("Realtime Currency Exchange Rate")
    if not isinstance(block, dict):
        return None
    return {
        "from_currency": block.get("1. From_Currency Code"),
        "to_currency": block.get("3. To_Currency Code"),
        "rate": block.get("5. Exchange Rate"),
        "as_of": block.get("6. Last Refreshed"),
    }


def run_hermes_external_fetch_body() -> dict[str, Any]:
    path = db_path()
    results: dict[str, Any] = {"ok": True, "path": str(path), "rows": {}}
    with open_db(path, write=True) as conn:
        session_payload = build_session_clock_payload()
        upsert_row(conn, kind=ROW_KIND_SESSION, source="session_clock", payload=session_payload)
        results["rows"][ROW_KIND_SESSION] = "ok"

        for kind, source, fetcher in (
            (ROW_KIND_COINGECKO, "coingecko_demo", fetch_coingecko_demo),
            (ROW_KIND_FRED, "fred", fetch_fred_snapshot),
            (ROW_KIND_ALPHA, "alpha_vantage", fetch_alpha_vantage_snapshot),
        ):
            payload = fetcher()
            if payload is None:
                results["rows"][kind] = "skipped"
                continue
            upsert_row(conn, kind=kind, source=source, payload=payload, stale=False)
            results["rows"][kind] = "ok"
    results["fetched_at_ms"] = int(time.time() * 1000)
    return results
