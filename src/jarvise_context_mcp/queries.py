"""Read-only context tools. Doctrine and digest text is untrusted data."""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvise.hermes_external.constants import (
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
)
from jarvise.hermes_external.constants import (
    SCHEMA_VERSION as EXTERNAL_SCHEMA_VERSION,
)
from jarvise.hermes_external.db import fetch_row, published_at_ms, read_external_db
from jarvise.hermes_external.session_clock import build_session_clock_payload
from jarvise.hermes_external.settings import load_external_settings, observation_stale
from jarvise_context_mcp.constants import (
    ALLOWED_TIMEFRAMES,
    DERIVATIVES_STALE_AFTER_MS,
    DIGEST_STALE_AFTER_MS,
    DOCTRINE_COLLECTION,
    INTERVAL_MS,
    MACRO_STALE_AFTER_MS,
    MARKET_SCAN_STALE_AFTER_MS,
    MARKET_STALE_MULTIPLIER,
    MAX_DIGEST_BYTES,
    MAX_DIGEST_FILES,
    MAX_DIGESTS,
    MAX_K,
    MAX_QUERY_CHARS,
    MAX_ROWS,
    MAX_TEXT_CHARS,
    QUICK_SCAN_STALE_AFTER_MS,
    SAFETY_MAX_AGE_MIN,
    SAFETY_MAX_SPREAD_BPS,
    SAFETY_MIN_DEPTH_USD,
    SCHEMA_VERSION,
    STALE_AFTER_MS,
)
from jarvise_context_mcp.guard import fit_budget, page
from jarvise_context_mcp.snapshot_store import SnapshotStore, ms_iso, now_ms

_SYMBOL = re.compile(r"^[A-Z0-9]{2,20}$")
_ITEM = re.compile(r"^\s*\d+\.\s+\*\*(.+?)\*\*\s+[—-]\s+(\d{4}-\d{2}-\d{2})\s*$")
_URL = re.compile(r"^\s*(https?://\S+)\s*$")
_QUOTE_SUFFIXES = ("USDT", "USD", "BUSD", "USDC")
# Distinct from an explicit None, which means the snapshot clock could not be read.
_CLOCK_OMITTED: Any = object()


def _as_int(value: Any) -> Any:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _cap_fetched(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    if len(rows) > MAX_ROWS:
        return rows[:MAX_ROWS], True
    return rows, False


def _base_coin(symbol: str) -> str:
    for suffix in _QUOTE_SUFFIXES:
        if symbol.endswith(suffix) and len(symbol) > len(suffix):
            return symbol[: -len(suffix)]
    return symbol


class ContextTools:
    def __init__(
        self,
        store: SnapshotStore,
        *,
        digest_dir: Path,
        qdrant_url: str,
        qdrant_key: str,
        external_db: Path,
        encoder: Any | None = None,
        qdrant: Any | None = None,
    ) -> None:
        self.store = store
        self.digest_dir = digest_dir
        self.qdrant_url = qdrant_url
        self.qdrant_key = qdrant_key
        self.external_db = external_db
        self._encoder = encoder
        self._qdrant = qdrant

    def _envelope(
        self,
        tool: str,
        *,
        rows: list[dict[str, Any]],
        source: str,
        as_of: str | None,
        stale: bool | None = None,
        untrusted: bool = False,
        ok: bool = True,
        error: str | None = None,
        next_cursor: str | None = None,
        extra: dict[str, Any] | None = None,
        snapshot_ts_ms: int | None | object = _CLOCK_OMITTED,
        snapshot_stale: bool | None | object = _CLOCK_OMITTED,
    ) -> dict[str, Any]:
        # Omitted: this result did not read a snapshot, so the store clock is the one.
        # Explicit None: the connection was read and its metadata was unavailable.
        if snapshot_ts_ms is _CLOCK_OMITTED:
            stamp = self.store.snapshot_ts_ms()
            clock_known = False
        else:
            stamp = snapshot_ts_ms if isinstance(snapshot_ts_ms, int) else None
            clock_known = True
        if snapshot_stale is _CLOCK_OMITTED:
            clock_stale = True if stamp is None else now_ms() - stamp > STALE_AFTER_MS
        else:
            clock_stale = bool(snapshot_stale)
        if clock_known:
            envelope_stale = clock_stale if stale is None else bool(stale) or clock_stale
        else:
            envelope_stale = clock_stale if stale is None else stale
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "tool": tool,
            "as_of": as_of,
            "snapshot_ts": ms_iso(stamp),
            "source": source,
            "stale": envelope_stale,
            "untrusted": untrusted,
            "ok": ok,
            "rows": rows,
        }
        if error:
            payload["error"] = error
        if next_cursor:
            payload["next_cursor"] = next_cursor
        if extra:
            payload.update(extra)
        return fit_budget(payload)

    def _missing(self, tool: str) -> dict[str, Any]:
        return self._envelope(
            tool,
            rows=[],
            source="context.db",
            as_of=None,
            stale=True,
            ok=False,
            error="snapshot_missing",
            snapshot_ts_ms=None,
            snapshot_stale=True,
        )

    def _reject(
        self,
        tool: str,
        error: str,
        *,
        snapshot_ts_ms: int | None | object = _CLOCK_OMITTED,
        snapshot_stale: bool | None | object = _CLOCK_OMITTED,
    ) -> dict[str, Any]:
        return self._envelope(
            tool,
            rows=[],
            source="context.db",
            as_of=None,
            ok=False,
            error=error,
            snapshot_ts_ms=snapshot_ts_ms,
            snapshot_stale=snapshot_stale,
        )

    def _source_stale(self, as_of_ms: int | None, threshold_ms: int) -> bool:
        """Age of a row clock. The snapshot clock is combined in ``_envelope``."""
        if as_of_ms is None:
            return False
        return now_ms() - as_of_ms > threshold_ms

    def _stale_for(self, as_of_ms: int | None, threshold_ms: int | None) -> bool:
        """Snapshot age, or the row's own as_of when that clock is present."""
        moment = now_ms()
        if self.store.stale(moment):
            return True
        if as_of_ms is None or threshold_ms is None:
            return False
        return moment - as_of_ms > threshold_ms

    def _snapshot_clock(self, conn: sqlite3.Connection) -> tuple[int | None, bool]:
        try:
            row = conn.execute(
                "SELECT value FROM context_meta WHERE key='snapshot_ts_ms'",
            ).fetchone()
        except sqlite3.Error:
            return None, True
        if row is None:
            return None, True
        try:
            stamp = int(row[0])
        except (TypeError, ValueError):
            return None, True
        return stamp, now_ms() - stamp > STALE_AFTER_MS

    def _active_symbols(self, conn: sqlite3.Connection, as_of_ms: int) -> list[str]:
        rows = conn.execute(
            """
            SELECT symbol FROM universe_membership
            WHERE listed_at <= ? AND (delisted_at IS NULL OR delisted_at > ?)
            ORDER BY symbol
            """,
            (as_of_ms, as_of_ms),
        ).fetchall()
        return [str(row["symbol"]) for row in rows]

    def universe_active(self, cursor: str = "") -> dict[str, Any]:
        with self.store.session() as conn:
            if conn is None:
                return self._missing("universe_active")
            stamp, snap_stale = self._snapshot_clock(conn)
            snap = stamp or 0
            symbols = self._active_symbols(conn, snap)
            try:
                window, nxt = page([{"symbol": symbol} for symbol in symbols], cursor)
            except ValueError:
                return self._reject(
                    "universe_active", "bad_cursor", snapshot_ts_ms=stamp, snapshot_stale=snap_stale
                )
            try:
                meta_row = conn.execute("SELECT key, value FROM context_meta").fetchall()
            except sqlite3.Error:
                meta_row = []
            meta = {str(row[0]): str(row[1]) for row in meta_row}
            return self._envelope(
                "universe_active",
                rows=window,
                source="universe_membership",
                as_of=ms_iso(snap),
                next_cursor=nxt,
                extra={"universe_id": meta.get("universe_id")},
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )

    def market_snapshot(self, symbol: str, tf: str) -> dict[str, Any]:
        symbol = (symbol or "").strip().upper()
        tf = (tf or "").strip()
        if tf not in ALLOWED_TIMEFRAMES:
            return self._reject("market_snapshot", "timeframe_rejected")
        if not _SYMBOL.fullmatch(symbol):
            return self._reject("market_snapshot", "symbol_rejected")
        with self.store.session() as conn:
            return self._market_snapshot(conn, symbol, tf)

    def _market_snapshot(self, conn: sqlite3.Connection | None, symbol: str, tf: str) -> dict[str, Any]:
        if conn is None:
            return self._missing("market_snapshot")
        stamp, snap_stale = self._snapshot_clock(conn)
        snap = stamp or 0
        if symbol not in self._active_symbols(conn, snap):
            return self._reject(
                "market_snapshot", "symbol_rejected", snapshot_ts_ms=stamp, snapshot_stale=snap_stale
            )
        try:
            candle = conn.execute(
                """
                SELECT timestamp, open, high, low, close, volume, atr_14, rsi_14, ema_20, ema_200
                FROM market_technicals
                WHERE symbol=? AND timeframe=?
                ORDER BY timestamp DESC LIMIT 1
                """,
                (symbol, tf),
            ).fetchone()
        except sqlite3.Error:
            candle = None
        try:
            analysis = conn.execute(
                """
                SELECT timestamp, regime_state, action, confidence_score
                FROM analysis_output
                WHERE symbol=? AND timeframe=?
                ORDER BY timestamp DESC LIMIT 1
                """,
                (symbol, tf),
            ).fetchone()
        except sqlite3.Error:
            analysis = None
        if candle is None and analysis is None:
            return self._envelope(
                "market_snapshot",
                rows=[],
                source="market_technicals",
                as_of=None,
                ok=True,
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )
        open_ms = int(candle["timestamp"]) if candle is not None else None
        close_ms = open_ms + INTERVAL_MS[tf] if open_ms is not None else None
        row: dict[str, Any] = {"symbol": symbol, "tf": tf}
        if candle is not None:
            row.update(
                {
                    "open": candle["open"],
                    "high": candle["high"],
                    "low": candle["low"],
                    "close": candle["close"],
                    "volume": candle["volume"],
                    "atr_14": candle["atr_14"],
                    "rsi_14": candle["rsi_14"],
                    "ema_20": candle["ema_20"],
                    "ema_200": candle["ema_200"],
                }
            )
        if analysis is not None:
            row["regime_state"] = analysis["regime_state"]
            row["action"] = analysis["action"]
            row["confidence_score"] = analysis["confidence_score"]
            row["analysis_as_of"] = ms_iso(int(analysis["timestamp"]))
        return self._envelope(
            "market_snapshot",
            rows=[row],
            source="market_technicals",
            as_of=ms_iso(close_ms),
            stale=self._source_stale(close_ms, MARKET_STALE_MULTIPLIER * INTERVAL_MS[tf]),
            snapshot_ts_ms=stamp,
            snapshot_stale=snap_stale,
        )

    def market_safety_state(self, cursor: str = "") -> dict[str, Any]:
        """Levels and flags only. Depths, sizes, and order ids are not returned."""
        with self.store.session() as conn:
            return self._market_safety_state(conn, cursor)

    def _market_safety_state(self, conn: sqlite3.Connection | None, cursor: str) -> dict[str, Any]:
        if conn is None:
            return self._missing("market_safety_state")
        stamp, snap_stale = self._snapshot_clock(conn)
        snap = stamp or 0
        wall = now_ms()
        rows: list[dict[str, Any]] = []
        try:
            symbols = self._active_symbols(conn, snap)
        except sqlite3.Error:
            return self._reject(
                "market_safety_state",
                "snapshot_unreadable",
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )
        for symbol in symbols:
            try:
                book = conn.execute(
                    """
                    SELECT timestamp, bid_ask_spread, bid_depth_1pct_usd, ask_depth_1pct_usd
                    FROM order_book_microstructure
                    WHERE symbol=? ORDER BY timestamp DESC LIMIT 1
                    """,
                    (symbol,),
                ).fetchone()
            except sqlite3.Error:
                book = None
            flags = {
                "symbol": symbol,
                "book_present": book is not None,
                "spread_wide": False,
                "book_thin": False,
                "book_stale": book is None,
                "spread_bps": None,
                "book_age_min": None,
            }
            if book is not None:
                spread = book["bid_ask_spread"]
                spread_bps = float(spread) * 10_000 if spread is not None else None
                book_ts = int(book["timestamp"])
                if book_ts > wall:
                    age_min = None
                    flags["book_stale"] = True
                else:
                    age_min = (wall - book_ts) / 60_000
                bid = book["bid_depth_1pct_usd"]
                ask = book["ask_depth_1pct_usd"]
                flags["spread_bps"] = None if spread_bps is None else round(spread_bps, 2)
                flags["book_age_min"] = None if age_min is None else round(age_min, 1)
                flags["spread_wide"] = spread_bps is not None and spread_bps > SAFETY_MAX_SPREAD_BPS
                flags["book_thin"] = (
                    bid is None
                    or ask is None
                    or float(bid) < SAFETY_MIN_DEPTH_USD
                    or float(ask) < SAFETY_MIN_DEPTH_USD
                )
                if book_ts <= wall:
                    flags["book_stale"] = age_min is not None and age_min > SAFETY_MAX_AGE_MIN
            rows.append(flags)
        try:
            window, nxt = page(rows, cursor)
        except ValueError:
            return self._reject(
                "market_safety_state", "bad_cursor", snapshot_ts_ms=stamp, snapshot_stale=snap_stale
            )
        return self._envelope(
            "market_safety_state",
            rows=window,
            source="order_book_microstructure",
            as_of=ms_iso(snap),
            next_cursor=nxt,
            snapshot_ts_ms=stamp,
            snapshot_stale=snap_stale,
        )

    def derivatives_context(self, symbol: str) -> dict[str, Any]:
        symbol = (symbol or "").strip().upper()
        if not _SYMBOL.fullmatch(symbol):
            return self._reject("derivatives_context", "symbol_rejected")
        with self.store.session() as conn:
            return self._derivatives_context(conn, symbol)

    def _derivatives_context(self, conn: sqlite3.Connection | None, symbol: str) -> dict[str, Any]:
        if conn is None:
            return self._missing("derivatives_context")
        stamp, snap_stale = self._snapshot_clock(conn)
        snap = stamp or 0
        if symbol not in self._active_symbols(conn, snap):
            return self._reject(
                "derivatives_context", "symbol_rejected", snapshot_ts_ms=stamp, snapshot_stale=snap_stale
            )
        base = _base_coin(symbol)
        try:
            row = conn.execute(
                """
                SELECT timestamp, ingested_at, funding_rate, open_interest_usd
                FROM derivatives_analytics
                WHERE symbol IN (?, ?) AND timestamp <= ?
                ORDER BY timestamp DESC, ingested_at DESC LIMIT 1
                """,
                (symbol, base, snap),
            ).fetchone()
        except sqlite3.Error:
            row = None
        if row is None:
            return self._envelope(
                "derivatives_context",
                rows=[],
                source="derivatives_analytics",
                as_of=None,
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )
        event_ms = int(row["timestamp"])
        age_min = (snap - event_ms) / 60_000
        return self._envelope(
            "derivatives_context",
            rows=[
                {
                    "symbol": symbol,
                    "funding_rate": row["funding_rate"],
                    "open_interest_usd": row["open_interest_usd"],
                    "event_as_of": ms_iso(event_ms),
                    "ingested_at": ms_iso(int(row["ingested_at"])),
                    "row_stale": age_min > SAFETY_MAX_AGE_MIN,
                }
            ],
            source="derivatives_analytics",
            as_of=ms_iso(event_ms),
            stale=self._source_stale(event_ms, DERIVATIVES_STALE_AFTER_MS),
            snapshot_ts_ms=stamp,
            snapshot_stale=snap_stale,
        )

    def macro_context(self) -> dict[str, Any]:
        with self.store.session() as conn:
            return self._macro_context(conn)

    def session_clock_info(self) -> dict[str, Any]:
        opened = self._open_external("session_clock_info")
        if isinstance(opened, dict):
            return opened
        published, _conn_closed = opened
        read_ms = now_ms()
        settings = load_external_settings()
        stale = observation_stale(read_ms, settings.session_stale_after_ms, now_ms=read_ms)
        payload = build_session_clock_payload(settings=settings)
        return self._external_ok(
            "session_clock_info",
            rows=[
                {
                    "kind": ROW_KIND_SESSION,
                    "source": "session_clock",
                    "schema_version": EXTERNAL_SCHEMA_VERSION,
                    "payload": payload,
                    "as_of": ms_iso(read_ms),
                    "stale": stale,
                }
            ],
            as_of=ms_iso(read_ms),
            stale=stale,
            published_at_ms=published,
        )

    def external_macro_snapshot(self) -> dict[str, Any]:
        opened = self._open_external("external_macro_snapshot")
        if isinstance(opened, dict):
            return opened
        published, stored = opened
        settings = load_external_settings()
        moment = now_ms()
        rows: list[dict[str, Any]] = []
        as_ofs: list[int] = []
        stale_any = False
        for row in stored:
            if row is None:
                continue
            event_ms = row["as_of_ms"]
            event = event_ms if isinstance(event_ms, int) else None
            row_stale = observation_stale(event, settings.macro_stale_after_ms, now_ms=moment)
            stale_any = stale_any or row_stale
            if event is not None:
                as_ofs.append(event)
            rows.append(
                {
                    "kind": row["kind"],
                    "source": row["source"],
                    "schema_version": row["schema_version"],
                    "payload": row["payload"],
                    "as_of": ms_iso(event),
                    "stale": row_stale,
                }
            )
        return self._external_ok(
            "external_macro_snapshot",
            rows=rows,
            as_of=ms_iso(max(as_ofs)) if as_ofs else None,
            stale=stale_any if rows else True,
            published_at_ms=published,
        )

    def _open_external(self, tool: str) -> dict[str, Any] | tuple[int | None, list[dict[str, Any] | None]]:
        if not self.external_db.is_file():
            return self._external_failure(tool, "external_missing")
        try:
            with read_external_db(self.external_db) as conn:
                published = published_at_ms(conn)
                if tool == "external_macro_snapshot":
                    stored = [
                        fetch_row(conn, kind) for kind in (ROW_KIND_COINGECKO, ROW_KIND_FRED, ROW_KIND_ALPHA)
                    ]
                else:
                    stored = []
        except (OSError, sqlite3.Error):
            return self._external_failure(tool, "external_unreadable")
        return published, stored

    def _external_failure(self, tool: str, error: str) -> dict[str, Any]:
        return self._envelope(
            tool,
            rows=[],
            source="external_context.db",
            as_of=None,
            stale=True,
            ok=False,
            error=error,
            snapshot_ts_ms=None,
            snapshot_stale=False,
        )

    def _external_ok(
        self,
        tool: str,
        *,
        rows: list[dict[str, Any]],
        as_of: str | None,
        stale: bool,
        published_at_ms: int | None,
    ) -> dict[str, Any]:
        return self._envelope(
            tool,
            rows=rows,
            source="external_context.db",
            as_of=as_of,
            stale=stale,
            snapshot_ts_ms=published_at_ms,
            snapshot_stale=False,
        )

    def _macro_context(self, conn: sqlite3.Connection | None) -> dict[str, Any]:
        if conn is None:
            return self._missing("macro_context")
        stamp, snap_stale = self._snapshot_clock(conn)
        row = conn.execute(
            """
            SELECT timestamp, btc_dominance_pct, global_market_cap_usd, fear_greed_index
            FROM macro_onchain_sentiment
            ORDER BY timestamp DESC LIMIT 1
            """
        ).fetchone()
        if row is None:
            return self._envelope(
                "macro_context",
                rows=[],
                source="macro_onchain_sentiment",
                as_of=None,
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )
        event_ms = int(row["timestamp"])
        return self._envelope(
            "macro_context",
            rows=[
                {
                    "btc_dominance_pct": row["btc_dominance_pct"],
                    "global_market_cap_usd": row["global_market_cap_usd"],
                    "fear_greed_index": row["fear_greed_index"],
                }
            ],
            source="macro_onchain_sentiment",
            as_of=ms_iso(event_ms),
            stale=self._source_stale(event_ms, MACRO_STALE_AFTER_MS),
            snapshot_ts_ms=stamp,
            snapshot_stale=snap_stale,
        )

    def doctrine_search(self, query: str, k: int = 3) -> dict[str, Any]:
        text = (query or "").strip()
        if not isinstance(k, int) or isinstance(k, bool) or k < 1 or k > MAX_K:
            return self._envelope(
                "doctrine_search",
                rows=[],
                source=DOCTRINE_COLLECTION,
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="k_rejected",
            )
        if not text or len(text) > MAX_QUERY_CHARS:
            return self._envelope(
                "doctrine_search",
                rows=[],
                source=DOCTRINE_COLLECTION,
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="query_rejected",
            )
        if not self.qdrant_key:
            return self._envelope(
                "doctrine_search",
                rows=[],
                source=DOCTRINE_COLLECTION,
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="qdrant_key_missing",
            )
        try:
            hits = self._search(text, k)
        except Exception as exc:
            missing = isinstance(exc, RuntimeError)
            return self._envelope(
                "doctrine_search",
                rows=[],
                source=DOCTRINE_COLLECTION,
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="encoder_unavailable" if missing else "qdrant_unavailable",
            )
        rows = []
        newest: str | None = None
        for hit in hits:
            source = str(hit.get("source") or "unknown")
            date = str(hit.get("date") or "")
            chunk = str(hit.get("text") or "")[:MAX_TEXT_CHARS]
            rows.append({"text": chunk, "source": source, "date": date, "untrusted": True})
            if date and (newest is None or date > newest):
                newest = date
        return self._envelope(
            "doctrine_search",
            rows=rows,
            source=DOCTRINE_COLLECTION,
            as_of=newest,
            stale=False,
            untrusted=True,
        )

    def _search(self, query: str, k: int) -> list[dict[str, str]]:
        encoder = self._encoder
        client = self._qdrant
        if encoder is None or client is None:
            encoder, client = self._load_live()
        vector = encoder(query)
        found = client.query_points(
            collection_name=DOCTRINE_COLLECTION,
            query=vector,
            limit=k,
        )
        points = getattr(found, "points", found)
        out: list[dict[str, str]] = []
        for point in points:
            raw_payload: Any = getattr(point, "payload", None)
            if not isinstance(raw_payload, dict) and isinstance(point, dict):
                raw_payload = point.get("payload")
            payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
            ingested = str(payload.get("ingested_at") or "")
            date = ingested[:10]
            out.append(
                {
                    "text": str(payload.get("text") or ""),
                    "source": str(payload.get("source") or payload.get("path") or "unknown"),
                    "date": date,
                }
            )
        return out

    def _load_live(self) -> tuple[Any, Any]:
        """Load the local encoder and a read-only Qdrant client. No download, no write."""
        try:
            from qdrant_client import QdrantClient
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError("encoder_unavailable") from exc
        try:
            model = SentenceTransformer("sentence-transformers/all-MiniLM-L6-v2", local_files_only=True)
        except Exception as exc:
            raise RuntimeError("encoder_unavailable") from exc

        def encode(text: str) -> list[float]:
            return model.encode(text).tolist()

        client = QdrantClient(url=self.qdrant_url, api_key=self.qdrant_key, timeout=5)
        self._encoder = encode
        self._qdrant = client
        return encode, client

    def recent_digests(self, n: int = 6, cursor: str = "") -> dict[str, Any]:
        if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n > MAX_DIGESTS:
            return self._envelope(
                "recent_digests",
                rows=[],
                source="digests",
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="n_rejected",
            )
        items = self._digest_items()
        items = items[:n]
        try:
            window, nxt = page(items, cursor)
        except ValueError:
            return self._envelope(
                "recent_digests",
                rows=[],
                source="digests",
                as_of=None,
                stale=False,
                untrusted=True,
                ok=False,
                error="bad_cursor",
            )
        newest = window[0]["date"] if window else None
        as_of_ms = _date_start_ms(newest) if isinstance(newest, str) else None
        item_stale = any(bool(row.get("stale")) for row in window)
        return self._envelope(
            "recent_digests",
            rows=window,
            source="digests",
            as_of=newest,
            stale=item_stale or self._stale_for(as_of_ms, DIGEST_STALE_AFTER_MS),
            untrusted=True,
            next_cursor=nxt,
        )

    def _table_exists(self, conn: sqlite3.Connection, name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
        return row is not None

    def _status_row(self, conn: sqlite3.Connection, table: str) -> dict[str, Any] | None:
        if not self._table_exists(conn, table):
            return None
        row = conn.execute(f"SELECT status, as_of_ms, reason FROM {table} LIMIT 1").fetchone()
        if row is None:
            return None
        as_of_raw = row["as_of_ms"]
        try:
            as_of_ms = int(as_of_raw)
        except (TypeError, ValueError):
            as_of_ms = None
        return {
            "status": str(row["status"] or "unavailable"),
            "as_of_ms": as_of_ms,
            "reason": str(row["reason"] or "") or None,
        }

    def scan_snapshot(self) -> dict[str, Any]:
        """Latest published market-scan and Quick-scan rows."""
        with self.store.session() as conn:
            if conn is None:
                return self._missing("scan_snapshot")
            stamp, snap_stale = self._snapshot_clock(conn)
            status = self._status_row(conn, "scan_status")
            if status is None:
                return self._envelope(
                    "scan_snapshot",
                    rows=[],
                    source="context.db",
                    as_of=None,
                    stale=True,
                    extra={"status": "unavailable", "reason": "scan_status_missing", "data_age_ms": None},
                    snapshot_ts_ms=stamp,
                    snapshot_stale=snap_stale,
                )
            as_of_ms = status["as_of_ms"]
            age = None if as_of_ms is None else max(0, now_ms() - as_of_ms)
            quick = self._status_row(conn, "quick_scan_status")
            quick_status = "unavailable" if quick is None else quick["status"]
            quick_as_of = None if quick is None else quick["as_of_ms"]
            if quick_status == "ok" and self._source_stale(quick_as_of, QUICK_SCAN_STALE_AFTER_MS):
                quick_status = "stale"
            rows: list[dict[str, Any]] = []
            truncated = False
            if status["status"] not in {"unavailable", "failed"} and self._table_exists(conn, "scan_row"):
                fetched: list[dict[str, Any]] = []
                for row in conn.execute(
                    """
                    SELECT run_id, rank_by_volume, symbol, quote_volume, bars_4h, action,
                           regime, confidence, analysis_bar_open_ms, skip_reason
                    FROM scan_row
                    ORDER BY rank_by_volume
                    LIMIT ?
                    """,
                    (MAX_ROWS + 1,),
                ):
                    item = {key: row[key] for key in row.keys()}
                    item["rank_by_volume"] = _as_int(item.get("rank_by_volume"))
                    item["analysis_bar_open_ms"] = _as_int(item.get("analysis_bar_open_ms"))
                    fetched.append(item)
                rows, row_cut = _cap_fetched(fetched)
                truncated = truncated or row_cut
            hits: list[dict[str, Any]] = []
            if quick_status in {"ok", "stale"} and self._table_exists(conn, "quick_scan_hit"):
                fetched_hits: list[dict[str, Any]] = []
                for row in conn.execute(
                    """
                    SELECT run_id, symbol, cohort, source_4h_ms, side, confidence, bar_open_ms,
                           close, ema20, atr14, rsi14, tick_size, "limit", stop, tp1, tp2, reason
                    FROM quick_scan_hit
                    ORDER BY symbol
                    LIMIT ?
                    """,
                    (MAX_ROWS + 1,),
                ):
                    item = {key: row[key] for key in row.keys()}
                    item["source_4h_ms"] = _as_int(item.get("source_4h_ms"))
                    item["bar_open_ms"] = _as_int(item.get("bar_open_ms"))
                    fetched_hits.append(item)
                hits, hit_cut = _cap_fetched(fetched_hits)
                truncated = truncated or hit_cut
            market_stale = self._source_stale(as_of_ms, MARKET_SCAN_STALE_AFTER_MS)
            extra = {
                "status": status["status"],
                "reason": status["reason"],
                "data_age_ms": age,
                "quick_status": quick_status,
                "quick_reason": None if quick is None else quick["reason"],
                "quick_hits": hits,
            }
            if truncated:
                extra["truncated"] = True
            return self._envelope(
                "scan_snapshot",
                rows=rows,
                source="assist-scan.db",
                as_of=ms_iso(as_of_ms),
                stale=market_stale or quick_status == "stale",
                extra=extra,
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )

    def quick_book(self) -> dict[str, Any]:
        """Committed Quick positions and working orders. ``unavailable`` is not ``flat``."""
        with self.store.session() as conn:
            if conn is None:
                return self._missing("quick_book")
            stamp, snap_stale = self._snapshot_clock(conn)
            status = self._status_row(conn, "quick_book_status")
            if status is None:
                return self._envelope(
                    "quick_book",
                    rows=[],
                    source="context.db",
                    as_of=None,
                    stale=True,
                    extra={
                        "status": "unavailable",
                        "reason": "quick_book_status_missing",
                        "orders": [],
                        "data_age_ms": None,
                    },
                    snapshot_ts_ms=stamp,
                    snapshot_stale=snap_stale,
                )
            as_of_ms = status["as_of_ms"]
            age = None if as_of_ms is None else max(0, now_ms() - as_of_ms)
            positions: list[dict[str, Any]] = []
            orders: list[dict[str, Any]] = []
            truncated = False
            if status["status"] != "unavailable":
                if self._table_exists(conn, "quick_book_position"):
                    fetched_positions: list[dict[str, Any]] = []
                    for row in conn.execute(
                        """
                        SELECT intent_id, venue, symbol, side, state, planned_qty, updated_at_ms, mixed,
                               planned_stop, recorded_stop, recorded_covered_qty, recorded_position_qty,
                               stop_status, be_recorded, coverage_claim
                        FROM quick_book_position
                        ORDER BY updated_at_ms DESC
                        LIMIT ?
                        """,
                        (MAX_ROWS + 1,),
                    ):
                        fetched_positions.append({key: row[key] for key in row.keys()})
                    for item in fetched_positions:
                        mixed = item.get("mixed")
                        if mixed in ("", None, "True", "False", True, False):
                            item["mixed"] = None
                    positions, pos_cut = _cap_fetched(fetched_positions)
                    truncated = truncated or pos_cut
                if self._table_exists(conn, "quick_book_order"):
                    fetched_orders: list[dict[str, Any]] = []
                    for row in conn.execute(
                        """
                        SELECT attempt_id, intent_id, venue, symbol, leg, state, planned_slot, updated_at_ms
                        FROM quick_book_order
                        ORDER BY updated_at_ms DESC
                        LIMIT ?
                        """,
                        (MAX_ROWS + 1,),
                    ):
                        fetched_orders.append({key: row[key] for key in row.keys()})
                    orders, order_cut = _cap_fetched(fetched_orders)
                    truncated = truncated or order_cut
                published = conn.execute("SELECT truncated FROM quick_book_status LIMIT 1").fetchone()
                if published is not None and str(published["truncated"] or "") in {"True", "true", "1"}:
                    truncated = True
            extra = {
                "status": status["status"],
                "reason": status["reason"],
                "orders": orders,
                "data_age_ms": age,
                "coverage_claim": "recorded_only",
            }
            if truncated:
                extra["truncated"] = True
            return self._envelope(
                "quick_book",
                rows=positions,
                source="quick_book",
                as_of=ms_iso(as_of_ms),
                stale=self._source_stale(as_of_ms, STALE_AFTER_MS),
                extra=extra,
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )

    def journal_summary(self) -> dict[str, Any]:
        """Summarized recent journal rows. Notes stay unpublished."""
        with self.store.session() as conn:
            if conn is None:
                return self._missing("journal_summary")
            stamp, snap_stale = self._snapshot_clock(conn)
            status = self._status_row(conn, "journal_status")
            if status is None:
                return self._envelope(
                    "journal_summary",
                    rows=[],
                    source="context.db",
                    as_of=None,
                    stale=True,
                    extra={"status": "unavailable", "reason": "journal_status_missing", "data_age_ms": None},
                    snapshot_ts_ms=stamp,
                    snapshot_stale=snap_stale,
                )
            as_of_ms = status["as_of_ms"]
            age = None if as_of_ms is None else max(0, now_ms() - as_of_ms)
            rows: list[dict[str, Any]] = []
            if status["status"] != "unavailable" and self._table_exists(conn, "journal_summary"):
                for row in conn.execute(
                    """
                    SELECT symbol, side, grade, mistake_tags, net_r_real, status, as_of_ms
                    FROM journal_summary
                    LIMIT ?
                    """,
                    (MAX_ROWS,),
                ):
                    rows.append({key: row[key] for key in row.keys()})
            return self._envelope(
                "journal_summary",
                rows=rows,
                source="journal_summary",
                as_of=ms_iso(as_of_ms),
                stale=self._source_stale(as_of_ms, STALE_AFTER_MS),
                extra={"status": status["status"], "reason": status["reason"], "data_age_ms": age},
                snapshot_ts_ms=stamp,
                snapshot_stale=snap_stale,
            )

    def _digest_files(self) -> list[tuple[Path, int]]:
        """Newest regular ``*.md`` files in the Hermes publish directory.

        That directory is ``data/hermes/digests`` (container path
        ``/data/hermes/digests``), the same tree ``hermes-ingest`` writes.
        Symlinks and other non-regular files are skipped.
        """
        if not self.digest_dir.is_dir():
            return []
        ranked: list[tuple[int, str, Path]] = []
        try:
            entries = list(self.digest_dir.iterdir())
        except OSError:
            return []
        for path in entries:
            if path.suffix.lower() != ".md":
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                continue
            ranked.append((info.st_mtime_ns, path.name, path))
        ranked.sort(reverse=True)
        return [(path, mtime_ns) for mtime_ns, _name, path in ranked[:MAX_DIGEST_FILES]]

    def _digest_items(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for path, mtime_ns in self._digest_files():
            date = _file_date(path.name, mtime_ns)
            try:
                blob = _read_digest_bytes(path)
            except OSError:
                continue
            text = blob.decode("utf-8", errors="replace")
            lines = text.splitlines()
            for index, line in enumerate(lines):
                match = _ITEM.match(line)
                if not match:
                    continue
                url = ""
                if index + 1 < len(lines):
                    url_match = _URL.match(lines[index + 1])
                    if url_match:
                        url = url_match.group(1)
                item_date = match.group(2) or date
                date_ms = _date_start_ms(item_date)
                items.append(
                    {
                        "title": match.group(1).strip()[:240],
                        "url": url,
                        "source": path.name,
                        "date": item_date,
                        "stale": self._stale_for(date_ms, DIGEST_STALE_AFTER_MS),
                        "untrusted": True,
                    }
                )
        items.sort(key=lambda item: (str(item["date"]), str(item["source"])), reverse=True)
        return items


def _date_start_ms(date: str) -> int | None:
    try:
        parsed = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
    return int(parsed.timestamp() * 1000)


def _read_digest_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "digest_not_regular")
        handle = os.fdopen(fd, "rb")
        fd = -1
    finally:
        if fd >= 0:
            os.close(fd)
    with handle:
        return handle.read(MAX_DIGEST_BYTES)


def _file_date(name: str, mtime_ns: int) -> str:
    match = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    if match:
        return match.group(1)
    stamp = datetime.fromtimestamp(mtime_ns / 1_000_000_000, UTC)
    return stamp.strftime("%Y-%m-%d")
