"""Display-only evaluator headlines for the Telegram coin-trend press.

SQLite stays on the caller thread. Exchange reads run in one worker with its
own HTTP client. The 🔍 tap pool is not used.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from jarvise_assist.futures import build_futures_client
from jarvise_ingest.http import DEFAULT_TIMEOUT_S
from jarvise_review.bundle import build_review_bundle
from jarvise_review.evaluator import EvaluatorResult
from jarvise_review.evaluator_inputs import (
    evaluate_main_card,
    format_evaluator_lines,
    log_shadow,
    logger,
    prefetch_sqlite_facts,
)
from jarvise_review.job import card_from_signal
from jarvise_trader.settings import TraderSettings, load_trader_settings

_TREND_MAX_SYMBOLS = 2
# Coin-trend budget. Scan and prep count against it. Separate from tap.py
# _TAP_BUDGET_S, which stays 1.8.
_TREND_BUDGET_S = 2.6
_TREND_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvise-eval-trend")
_TREND_SLOTS = threading.BoundedSemaphore(1)


@dataclass
class _Prepared:
    symbol: str
    side: str
    ref_id: str
    card: Mapping[str, Any] | None
    bundle: Mapping[str, Any] | None
    sqlite_facts: Mapping[str, Any] | None
    sizing: Mapping[str, Any] | None


@dataclass(frozen=True)
class _Published:
    result: EvaluatorResult | None
    completed_at: float


class _ResultBoard:
    """Publish worker results with a completion time the caller can filter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, _Published] = {}

    def publish(self, symbol: str, result: EvaluatorResult | None) -> None:
        stamped = _Published(result=result, completed_at=time.monotonic())
        with self._lock:
            self._rows[symbol] = stamped

    def snapshot(self, deadline: float) -> dict[str, EvaluatorResult | None]:
        with self._lock:
            return {symbol: row.result for symbol, row in self._rows.items() if row.completed_at <= deadline}


class _PressClient:
    """Share account reads across the symbols of one coin-trend press.

    One client is shared by the reader threads because these methods keep no per-request state.
    """

    def __init__(
        self,
        inner: Any,
        filters_by_symbol: Mapping[str, Any],
        *,
        positions: Sequence[Any] | None = None,
    ) -> None:
        self._inner = inner
        self._filters = dict(filters_by_symbol)
        self._positions = None if positions is None else list(positions)
        self._cache: dict[str, Any] = {}
        self._errors: dict[str, BaseException] = {}
        self._futures: dict[str, Future[Any]] = {}
        self._prefetch_started = False
        self._signed_submitted = False

    def prefetch_public(self, pool: ThreadPoolExecutor, symbols: Sequence[str]) -> None:
        self._prefetch_started = True
        self._submit(pool, "assert_key_safe", self._inner.assert_key_safe)
        for symbol in symbols:
            self._submit(pool, f"mark_price:{symbol}", lambda symbol=symbol: self._inner.mark_price(symbol))
            self._submit(pool, f"book_ticker:{symbol}", lambda symbol=symbol: self._inner.book_ticker(symbol))

    def wait_key_safe(self, deadline: float) -> bool:
        future = self._futures.get("assert_key_safe")
        if future is None:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            future.result(timeout=remaining)
        except Exception as exc:  # noqa: BLE001 — fail closed; signed reads stay unsent
            logger.warning("evaluator trend key check failed (%s)", type(exc).__name__)
            return False
        return True

    def prefetch_signed(self, pool: ThreadPoolExecutor, symbols: Sequence[str], deadline: float) -> None:
        def in_time(reader: Any, *args: Any) -> Any:
            if time.monotonic() >= deadline:
                raise FuturesTimeout
            return reader(*args)

        self._submit(pool, "balance_rows", lambda: in_time(self._inner.balance_rows))
        if self._positions is None:
            self._submit(pool, "position_risk", lambda: in_time(self._inner.position_risk))
        for symbol in symbols:
            self._submit(
                pool,
                f"leverage_bracket:{symbol}",
                lambda symbol=symbol: in_time(self._inner.leverage_bracket, symbol),
            )
        self._signed_submitted = True

    def read_done(self, name: str) -> bool:
        future = self._futures.get(name)
        return future is not None and future.done()

    def job_reads_done(self, symbol: str) -> bool:
        if not self._signed_submitted:
            return False
        needed = [
            "assert_key_safe",
            "balance_rows",
            f"mark_price:{symbol}",
            f"book_ticker:{symbol}",
            f"leverage_bracket:{symbol}",
        ]
        if self._positions is None:
            needed.append("position_risk")
        return all(self.read_done(name) for name in needed)

    def pending_futures(self) -> list[Future[Any]]:
        return [future for future in self._futures.values() if not future.done()]

    def _signed_once(self, name: str, reader: Any) -> Any:
        if self._prefetch_started and name not in self._futures:
            raise RuntimeError("signed read unavailable")
        return self._once(name, reader)

    def _submit(self, pool: ThreadPoolExecutor, name: str, reader: Any) -> None:
        if name not in self._futures:
            self._futures[name] = pool.submit(reader)

    def _once(self, name: str, reader: Any) -> Any:
        if name in self._errors:
            raise self._errors[name]
        if name in self._cache:
            return self._cache[name]
        try:
            future = self._futures.get(name)
            value = reader() if future is None else future.result()
        except Exception as exc:
            self._errors[name] = exc
            raise
        self._cache[name] = value
        return value

    def assert_key_safe(self) -> Any:
        return self._once("assert_key_safe", self._inner.assert_key_safe)

    def balance_rows(self) -> Any:
        return self._signed_once("balance_rows", self._inner.balance_rows)

    def mark_price(self, symbol: str) -> Decimal:
        key = f"mark_price:{symbol}"
        if key in self._errors:
            raise self._errors[key]
        if key in self._cache:
            return self._cache[key]
        try:
            future = self._futures.get(key)
            raw = self._inner.mark_price(symbol) if future is None else future.result()
            mark = raw if isinstance(raw, Decimal) else Decimal(str(raw))
            if not mark.is_finite() or mark <= 0:
                raise ValueError("mark price unavailable")
        except (InvalidOperation, ValueError, ArithmeticError, TypeError) as exc:
            error = ValueError("mark price unavailable")
            self._errors[key] = error
            raise error from exc
        except Exception as exc:
            self._errors[key] = exc
            raise
        self._cache[key] = mark
        return mark

    def book_ticker(self, symbol: str) -> Any:
        return self._once(f"book_ticker:{symbol}", lambda: self._inner.book_ticker(symbol))

    def leverage_bracket(self, symbol: str) -> Any:
        return self._signed_once(f"leverage_bracket:{symbol}", lambda: self._inner.leverage_bracket(symbol))

    def position_risk(self, *, symbol: str | None = None) -> Any:
        if symbol is None and self._positions is not None:
            return list(self._positions)

        def _read() -> Any:
            if symbol is None:
                return self._inner.position_risk()
            return self._inner.position_risk(symbol=symbol)

        return self._signed_once("position_risk", _read)

    def symbol_filters(self, symbol: str) -> Any:
        cached = self._filters.get(symbol)
        if cached is None:
            cached = self._filters.get(str(symbol).upper())
        if cached is not None:
            return cached
        return self._inner.symbol_filters(symbol)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _ref_id(sized: Any, symbol: str, now_ms: int) -> str:
    raw = getattr(sized, "analysis_id", None)
    if raw:
        return str(raw)
    return f"{symbol}:{now_ms}"


def _sizing(sized: Any) -> dict[str, Any]:
    return {
        "qty": getattr(sized, "qty", None),
        "leverage": getattr(sized, "leverage", None),
        "notional": getattr(sized, "notional", None),
    }


def _prepare_one(
    conn: sqlite3.Connection,
    sized: Any,
    *,
    settings: TraderSettings,
    now_ms: int,
) -> _Prepared:
    symbol = str(sized.symbol)
    side = str(sized.side)
    prepared = _Prepared(
        symbol=symbol,
        side=side,
        ref_id=_ref_id(sized, symbol, now_ms),
        card=None,
        bundle=None,
        sqlite_facts=None,
        sizing=None,
    )
    try:
        row = {
            "symbol": symbol,
            "side": side,
            "entry": sized.entry,
            "stop": sized.stop,
            "target": sized.target,
            "sent_at_ms": now_ms,
        }
        card = card_from_signal(conn, row, settings, now_ms=now_ms, as_of_ms=now_ms, mode="main")
        bundle = build_review_bundle(card, settings, mode="main")
        facts = prefetch_sqlite_facts(conn, symbol)
    except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
        logger.warning("evaluator trend card failed (%s)", type(exc).__name__)
        return prepared
    prepared.card = card
    prepared.bundle = bundle
    prepared.sqlite_facts = facts
    prepared.sizing = _sizing(sized)
    return prepared


def _evaluate_jobs(
    jobs: Sequence[_Prepared],
    *,
    filters_by_symbol: Mapping[str, Any],
    settings: TraderSettings,
    now_ms: int,
    deadline: float,
    board: _ResultBoard,
    positions: Sequence[Any] | None = None,
) -> None:
    owned_http: httpx.Client | None = None
    reader_pool: ThreadPoolExecutor | None = None
    try:
        owned_http = httpx.Client(timeout=DEFAULT_TIMEOUT_S)
        raw = build_futures_client(client=owned_http)
        client = (
            None
            if raw is None
            else _PressClient(
                raw,
                filters_by_symbol,
                positions=positions,
            )
        )
        symbols = [job.symbol for job in jobs if job.card is not None]
        if client is not None:
            reader_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="jarvise-eval-read")
            client.prefetch_public(reader_pool, symbols)
            if client.wait_key_safe(deadline) and time.monotonic() < deadline:
                client.prefetch_signed(reader_pool, symbols, deadline)
        pending: list[_Prepared] = []
        for job in jobs:
            if job.card is None or job.bundle is None or job.sqlite_facts is None or job.sizing is None:
                board.publish(job.symbol, None)
                continue
            pending.append(job)
        if client is None:
            for index, job in enumerate(pending):
                if index > 0 and time.monotonic() >= deadline:
                    break
                card, bundle, facts, sizing = job.card, job.bundle, job.sqlite_facts, job.sizing
                if card is None or bundle is None or facts is None or sizing is None:
                    board.publish(job.symbol, None)
                    continue
                board.publish(
                    job.symbol,
                    evaluate_main_card(
                        card=card,
                        bundle=bundle,
                        settings=settings,
                        futures=None,
                        sizing=sizing,
                        now_ms=now_ms,
                        conn=None,
                        sqlite_facts=facts,
                    ),
                )
            return
        while pending and time.monotonic() < deadline:
            # Snapshot first: a read that ends during the check below must still wake the loop.
            waiting = client.pending_futures()
            still: list[_Prepared] = []
            for job in pending:
                if not client.job_reads_done(job.symbol):
                    still.append(job)
                    continue
                card, bundle, facts, sizing = job.card, job.bundle, job.sqlite_facts, job.sizing
                if card is None or bundle is None or facts is None or sizing is None:
                    board.publish(job.symbol, None)
                    continue
                board.publish(
                    job.symbol,
                    evaluate_main_card(
                        card=card,
                        bundle=bundle,
                        settings=settings,
                        futures=client,
                        sizing=sizing,
                        now_ms=now_ms,
                        conn=None,
                        sqlite_facts=facts,
                    ),
                )
            pending = still
            if not pending:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not waiting:
                break
            wait(waiting, timeout=remaining, return_when=FIRST_COMPLETED)
    except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
        logger.warning("evaluator trend worker failed (%s)", type(exc).__name__)
    finally:
        try:
            if reader_pool is not None:
                reader_pool.shutdown(wait=True)
        except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
            logger.warning("evaluator trend worker cleanup failed (%s)", type(exc).__name__)
        try:
            if owned_http is not None:
                owned_http.close()
        except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
            logger.warning("evaluator trend worker cleanup failed (%s)", type(exc).__name__)
        finally:
            _TREND_SLOTS.release()


def _lines_for(result: EvaluatorResult | None, *, now_ms: int) -> tuple[str, str]:
    lines = format_evaluator_lines(result, now_ms=now_ms)[:2]
    return lines[0], lines[1]


def evaluate_openable(
    conn: sqlite3.Connection,
    ideas: Sequence[Any],
    *,
    filters_by_symbol: Mapping[str, Any],
    now_ms: int,
    settings: TraderSettings | None = None,
    deadline: float | None = None,
    positions: Sequence[Any] | None = None,
) -> dict[str, tuple[str, str]]:
    """Map openable symbols to (headline, trial label). Never raises."""
    try:
        selected = list(ideas)[:_TREND_MAX_SYMBOLS]
        if not selected:
            return {}
        if deadline is None:
            deadline = time.monotonic() + _TREND_BUDGET_S
        if settings is None:
            settings = load_trader_settings(quiet=True)
        jobs = [_prepare_one(conn, sized, settings=settings, now_ms=now_ms) for sized in selected]
        board = _ResultBoard()
        ready = [job for job in jobs if job.card is not None]
        if ready:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning("evaluator trend timed out")
            elif not _TREND_SLOTS.acquire(blocking=False):
                logger.warning("evaluator trend worker busy")
            else:
                try:
                    future = _TREND_POOL.submit(
                        _evaluate_jobs,
                        jobs,
                        filters_by_symbol=filters_by_symbol,
                        settings=settings,
                        now_ms=now_ms,
                        deadline=deadline,
                        board=board,
                        positions=None if positions is None else list(positions),
                    )
                except Exception as exc:  # noqa: BLE001
                    _TREND_SLOTS.release()
                    logger.warning("evaluator trend worker failed (%s)", type(exc).__name__)
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        logger.warning("evaluator trend timed out")
                    else:
                        try:
                            future.result(timeout=remaining)
                        except FuturesTimeout:
                            logger.warning("evaluator trend timed out")
        finished = board.snapshot(deadline)
        out: dict[str, tuple[str, str]] = {}
        for job in jobs:
            result = finished.get(job.symbol)
            headline, trial = _lines_for(result, now_ms=now_ms)
            log_shadow(
                surface="trend_view",
                ref_id=job.ref_id,
                symbol=job.symbol,
                side=job.side,
                result=result,
            )
            out[job.symbol] = (headline, trial)
        return out
    except Exception as exc:  # noqa: BLE001 — never raise into the listener
        logger.warning("evaluator trend worker failed (%s)", type(exc).__name__)
        return {}
