"""Read-only Quick Menu GET routes. No orders and no SQLite writes."""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.market_scan import MARKET_SCAN_MAX_AGE_MS, latest_scan
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_klines_1h import SHADOW_BARS_1H
from jarvise_assist.quick_klines_1h import load_1h_klines as _load_1h_klines
from jarvise_assist.quick_review_service import preview_order as _preview_order
from jarvise_assist.quick_review_service import review_symbol as _review_symbol
from jarvise_assist.store import list_explore_symbols
from jarvise_ingest.db import BUSY_TIMEOUT_MS

router = APIRouter()

review_symbol = _review_symbol
preview_order = _preview_order
load_1h_klines = _load_1h_klines
reader: Any = None
klines_get: Any = None

_SYMBOL_RE = re.compile(r"^[A-Z0-9]+USDT$")
_DEFAULT_UNIVERSE = "core_explore"
_security = HTTPBasic(auto_error=False)


def db_path() -> Path:
    from jarvise_web.app import db_path as app_db_path

    return app_db_path()


def require_auth(credentials: HTTPBasicCredentials | None = Depends(_security)) -> None:
    """Owner gate. Calls app.require_auth so this module can load before that name exists."""
    from jarvise_web.app import require_auth as app_require_auth

    app_require_auth(credentials)


def _normalize_symbol(raw: str) -> str:
    symbol = raw.strip().upper()
    if not _SYMBOL_RE.fullmatch(symbol):
        raise HTTPException(status_code=422, detail="invalid_symbol")
    return symbol


def _open_read_only(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    uri = "file:" + quote(path.resolve().as_posix()) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        return None
    return conn


def _klines_payload(result: Any) -> dict[str, Any]:
    return {
        "symbol": result.symbol,
        "ok": result.ok,
        "bars": result.bars,
        "reason": result.reason,
        "source": result.source,
        "latest_closed_open_ms": result.latest_closed_open_ms,
    }


def _service_kwargs(
    *,
    entry: str | None,
    stop: str | None,
    leverage: int | None,
    risk_pct: str | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "entry": entry,
        "stop": stop,
        "leverage": leverage,
        "risk_pct": risk_pct,
    }
    if reader is not None:
        kwargs["reader"] = reader
    return kwargs


def _market_worker(symbol: str | None, limit: int) -> dict[str, Any]:
    path = db_path()
    conn = _open_read_only(path)
    universe = _DEFAULT_UNIVERSE
    explore: list[str] = []
    try:
        if conn is not None:
            try:
                universe = str(get_quick_config(conn)["quick_exec_universe"])
            except Exception:  # noqa: BLE001 — missing tables fail closed
                universe = _DEFAULT_UNIVERSE
            try:
                explore = list(list_explore_symbols(conn))
            except Exception:  # noqa: BLE001 — missing tables fail closed
                explore = []
        scan: dict[str, Any] | None
        try:
            scan = latest_scan(path, max_age_ms=MARKET_SCAN_MAX_AGE_MS)
        except Exception:  # noqa: BLE001 — missing or unreadable scan cache
            scan = None
        payload: dict[str, Any] = {
            "quick_exec_universe": universe,
            "core_symbols": list(ASSIST_SYMBOLS),
            "explore_symbols": explore,
            "latest_scan": scan,
        }
        if symbol is not None:
            load_kwargs: dict[str, Any] = {
                "now_ms": int(time.time() * 1000),
                "conn": conn,
                "limit": limit,
            }
            if klines_get is not None:
                load_kwargs["get"] = klines_get
            payload["klines"] = _klines_payload(load_1h_klines(symbol, **load_kwargs))
        return payload
    finally:
        if conn is not None:
            conn.close()


def _review_worker(
    symbol: str,
    side: str | None,
    entry: str | None,
    stop: str | None,
    leverage: int | None,
    risk_pct: str | None,
) -> dict[str, Any]:
    return review_symbol(
        db_path(),
        symbol,
        side=side,
        **_service_kwargs(entry=entry, stop=stop, leverage=leverage, risk_pct=risk_pct),
    )


def _preview_worker(
    symbol: str,
    side: str,
    entry: str | None,
    stop: str | None,
    leverage: int | None,
    risk_pct: str | None,
) -> dict[str, Any]:
    return preview_order(
        db_path(),
        symbol,
        side,
        **_service_kwargs(entry=entry, stop=stop, leverage=leverage, risk_pct=risk_pct),
    )


@router.get("/api/quick/market")
async def api_quick_market(
    symbol: str | None = Query(None),
    limit: int = Query(SHADOW_BARS_1H, ge=1, le=SHADOW_BARS_1H),
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    normalized = _normalize_symbol(symbol) if symbol is not None else None
    return await asyncio.to_thread(_market_worker, normalized, limit)


@router.get("/api/quick/review")
async def api_quick_review(
    symbol: str = Query(...),
    side: str | None = Query(None),
    entry: str | None = Query(None),
    stop: str | None = Query(None),
    leverage: int | None = Query(None, ge=1, le=125),
    risk_pct: str | None = Query(None),
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    normalized = _normalize_symbol(symbol)
    return await asyncio.to_thread(_review_worker, normalized, side, entry, stop, leverage, risk_pct)


@router.get("/api/quick/preview")
async def api_quick_preview(
    symbol: str = Query(...),
    side: str = Query(...),
    entry: str | None = Query(None),
    stop: str | None = Query(None),
    leverage: int | None = Query(None, ge=1, le=125),
    risk_pct: str | None = Query(None),
    _: None = Depends(require_auth),
) -> dict[str, Any]:
    normalized = _normalize_symbol(symbol)
    return await asyncio.to_thread(_preview_worker, normalized, side, entry, stop, leverage, risk_pct)
