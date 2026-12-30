"""Fixture-only Quick paper identity, preview store, and simulated journal.

No credentials, no signed transport, no trading client, and no exchange
fallback. Every simulated mutation re-reads the stamped venue and refuses
anything other than ``paper``. Production loops do not import this module.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_live.identity import FP_HEX_LEN, ExecIdentity, account_fingerprint
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER, route_for
from jarvise_assist.quick_live.quote import PAXG_SYMBOL, load_thresholds, read_inert
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    append_event_in_tx,
    attach_ref_in_tx,
    inert_overrides,
    open_paper_intent_in_tx,
    planned_client_id,
    record_unsigned_paper_entry_in_tx,
    set_account_label,
    stamp_intent_in_tx,
)
from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert
from jarvise_assist.quick_live.sla import guard_invariant_reasons

PAPER_VENUE = "paper"
PREVIEW_PREFIX = "qp_"
_KEY_TAG = b"jvq-paper-keyfp-v1"
_PREVIEW_KIND = "paper_preview"
_BPS = Decimal(10000)
_PCT = Decimal(100)
_EPS = Decimal("0.00000001")
_MS = 1000
_SKEW_FLOOR_MS = 60_000
ClockMs = Callable[[], int]

_PREVIEW_REQUIRED = (
    "owner",
    "card_id",
    "card_revision",
    "origin",
    "mode",
    "venue",
    "account_fp",
    "credential_era",
    "cfg_version",
    "symbol",
    "side",
    "entry_type",
    "qty",
    "entry",
    "stop",
    "leverage",
    "fee_bps",
    "risk",
    "margin",
    "tp",
    "cfg",
)
_PREVIEW_CFG_REQUIRED = (
    "quick_tp1_r",
    "quick_tp1_close_pct",
    "quick_fee_bps_per_side",
)


@dataclass(frozen=True)
class PaperQuote:
    """REST bid/ask snapshot. ``age_ms`` is the measured fetch duration ending at ``observed_ts_ms``."""

    bid: Decimal
    ask: Decimal
    last: Decimal
    age_ms: int
    symbol: str = ""
    observed_ts_ms: int = 0


@dataclass(frozen=True)
class PaperMark:
    symbol: str
    mark: Decimal
    last: Decimal
    source_ts_ms: int
    observed_ts_ms: int


@dataclass(frozen=True)
class PaperBracket:
    leverage: int
    maint_margin_ratio: Decimal


@dataclass(frozen=True)
class PaperAdmission:
    """Typed read-only inputs for preview and confirmation. Missing fields refuse."""

    mode: str
    guard_mode: str
    assist_mode: str
    quick_mode: str
    guard_healthy: bool
    venue_window: str
    kill_switch_known: bool
    kill_switch_engaged: bool
    card_id: str
    card_revision: int
    card_authorized: bool
    owner: str
    equity: Decimal
    available: Decimal
    filters: SymbolFilters
    weekly_pause_until_ms: int | None = None
    position_amt: Decimal = Decimal("0")
    open_order_count: int = 0
    main_positions: tuple[Any, ...] = ()
    main_orders: tuple[Any, ...] = ()


@dataclass(frozen=True)
class PaperClaim:
    preview_id: str
    confirmation_id: str
    mark: PaperMark | None
    quote: PaperQuote
    bracket: PaperBracket
    admission: PaperAdmission
    mode: str
    cfg_version: int
    confirmed_at_ms: int
    clock_ms: ClockMs | None = None


@dataclass(frozen=True)
class PaperFill:
    trade_id: int
    order_id: str
    qty_signed: Decimal
    price: Decimal
    commission: Decimal
    event_ts_ms: int
    attempt_id: str
    client_order_id: str


class PaperJournalReader:
    """Admission and protection reads from the paper journal. No history, funding, or wallet."""

    def __init__(self, conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> None:
        self._conn = conn
        self._account_fp = account_fp
        self._symbol = symbol.upper()

    def signed_qty(self) -> Decimal:
        rows = self._conn.execute(
            """
            SELECT qty_signed FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=? AND intent_id IS NOT NULL
            """,
            (PAPER_VENUE, self._account_fp, self._symbol),
        ).fetchall()
        total = Decimal("0")
        for row in rows:
            total += Decimal(str(row["qty_signed"]))
        return total

    def position_residual(self) -> Decimal:
        signed = self.signed_qty()
        return signed if signed > 0 else -signed

    def position_side(self) -> str | None:
        signed = self.signed_qty()
        if signed > 0:
            return "long"
        if signed < 0:
            return "short"
        return None

    def open_orders(self) -> list[dict[str, Any]]:
        return []

    def query_order(self, *, client_order_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            """
            SELECT attempt_id, client_order_id, state, terminal_outcome, exchange_order_id, symbol
            FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND symbol=? AND client_order_id=?
            """,
            (PAPER_VENUE, self._account_fp, self._symbol, client_order_id),
        ).fetchone()
        if row is None:
            return None
        status = "FILLED" if row["terminal_outcome"] == "FILLED" else str(row["state"])
        return {
            "symbol": str(row["symbol"]),
            "clientOrderId": str(row["client_order_id"]),
            "orderId": None if row["exchange_order_id"] is None else str(row["exchange_order_id"]),
            "status": status,
        }


class PaperAdmissionReader:
    """LedgerReader over the paper journal. Equity stays on a separate read-only account."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        account_fp: str,
        equity_reader: object,
        clock_ms: ClockMs,
    ) -> None:
        self._conn = conn
        self._account_fp = account_fp
        self._equity = equity_reader
        self._clock_ms = clock_ms

    def usdt_wallet(self) -> tuple[Decimal, Decimal]:
        fn = getattr(self._equity, "usdt_wallet", None)
        if fn is None:
            fn = getattr(self._equity, "usdt_wallet_and_available", None)
        if fn is None:
            raise RuntimeError("equity_unavailable")
        raw = fn()
        if not isinstance(raw, tuple) or len(raw) < 1:
            raise RuntimeError("equity_unavailable")
        wallet = raw[0]
        available = raw[1] if len(raw) > 1 else wallet
        if type(wallet) is not Decimal or type(available) is not Decimal:
            raise RuntimeError("equity_unavailable")
        return wallet, available

    def cached_unrealized_usdt(self) -> str | None:
        fn = getattr(self._equity, "cached_unrealized_usdt", None)
        if fn is None:
            return "0"
        raw = fn()
        return None if raw is None else str(raw)

    def server_time_ms(self) -> int:
        return int(self._clock_ms())

    def position_risk(self, *, symbol: str | None = None) -> list[FuturesPosition]:
        names = [symbol.upper()] if symbol is not None else self._journal_symbols()
        found: list[FuturesPosition] = []
        for name in names:
            signed = self._signed_qty(name)
            if signed == 0:
                continue
            entry, mark, stamp = self._position_stamp(name)
            intent = self._conn.execute(
                """
                SELECT intent_id FROM assist_quick_fill
                WHERE venue=? AND account_fp=? AND symbol=? AND intent_id IS NOT NULL AND leg='entry'
                ORDER BY trade_id DESC LIMIT 1
                """,
                (PAPER_VENUE, self._account_fp, name),
            ).fetchone()
            if intent is not None:
                from jarvise_assist.quick_live.paper_venue import average_entry

                filled = average_entry(
                    self._conn,
                    account_fp=self._account_fp,
                    symbol=name,
                    intent_id=str(intent["intent_id"]),
                )
                if filled is not None:
                    entry = filled
            found.append(FuturesPosition(name, "BOTH", signed, entry, mark, update_time_ms=stamp))
        return found

    def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        del strict
        from jarvise_assist.quick_live.paper_venue import open_journal_regulars

        if symbol is None:
            return []
        return open_journal_regulars(self._conn, account_fp=self._account_fp, symbol=symbol)

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[dict[str, Any]]:
        del strict
        from jarvise_assist.quick_live.paper_venue import open_journal_algos

        if symbol is None:
            return []
        return open_journal_algos(self._conn, account_fp=self._account_fp, symbol=symbol)

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT trade_id, order_id, qty_signed, price, realized_pnl, commission,
                   commission_asset, event_ts_ms
            FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=?
            ORDER BY trade_id
            """,
            (PAPER_VENUE, self._account_fp, symbol.upper()),
        ).fetchall()
        found: list[dict[str, Any]] = []
        for row in rows:
            trade_id = int(row["trade_id"])
            if from_id is not None and trade_id < from_id:
                continue
            found.append(
                {
                    "id": trade_id,
                    "symbol": symbol.upper(),
                    "qty": str(row["qty_signed"]),
                    "orderId": str(row["order_id"]),
                    "price": str(row["price"]),
                    "realizedPnl": str(row["realized_pnl"] or "0"),
                    "commission": str(row["commission"] or "0"),
                    "commissionAsset": str(row["commission_asset"] or "USDT"),
                    "time": int(row["event_ts_ms"] or 0),
                }
            )
            if limit is not None and len(found) >= limit:
                break
        return found

    def query_order(
        self, *, symbol: str, orig_client_order_id: str | None = None, order_id: str | None = None
    ) -> dict[str, Any] | None:
        if orig_client_order_id is None and order_id is None:
            return None
        from jarvise_assist.quick_live.paper_venue import query_journal_order

        found = query_journal_order(
            self._conn,
            account_fp=self._account_fp,
            symbol=symbol,
            algo=False,
            client_id=orig_client_order_id,
            exchange_id=None if order_id is None else str(order_id),
        )
        if found is not None:
            return found
        if orig_client_order_id is not None:
            row = self._conn.execute(
                """
                SELECT client_order_id, state, terminal_outcome, exchange_order_id, symbol
                FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND symbol=? AND client_order_id=?
                """,
                (PAPER_VENUE, self._account_fp, symbol.upper(), orig_client_order_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                """
                SELECT client_order_id, state, terminal_outcome, exchange_order_id, symbol
                FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND symbol=? AND exchange_order_id=?
                """,
                (PAPER_VENUE, self._account_fp, symbol.upper(), str(order_id)),
            ).fetchone()
        if row is None:
            return None
        status = "FILLED" if row["terminal_outcome"] == "FILLED" else str(row["state"])
        return {
            "symbol": str(row["symbol"]),
            "clientOrderId": str(row["client_order_id"]),
            "orderId": None if row["exchange_order_id"] is None else str(row["exchange_order_id"]),
            "status": status,
        }

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
    ) -> dict[str, Any] | None:
        from jarvise_assist.quick_live.paper_venue import query_journal_order

        return query_journal_order(
            self._conn,
            account_fp=self._account_fp,
            symbol=symbol,
            algo=True,
            client_id=client_algo_id,
            exchange_id=None if algo_id is None else str(algo_id),
        )

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        del symbol
        return []

    def position_risk_u(self, symbol: str) -> str | None:
        del symbol
        return None

    def _journal_symbols(self) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT symbol FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND intent_id IS NOT NULL
            ORDER BY symbol
            """,
            (PAPER_VENUE, self._account_fp),
        ).fetchall()
        return [str(row["symbol"]).upper() for row in rows]

    def _signed_qty(self, symbol: str) -> Decimal:
        rows = self._conn.execute(
            """
            SELECT qty_signed FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=? AND intent_id IS NOT NULL
            """,
            (PAPER_VENUE, self._account_fp, symbol.upper()),
        ).fetchall()
        total = Decimal("0")
        for row in rows:
            total += Decimal(str(row["qty_signed"]))
        return total

    def _position_stamp(self, symbol: str) -> tuple[Decimal, Decimal, int]:
        fill = self._conn.execute(
            """
            SELECT price, event_ts_ms FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND symbol=? AND intent_id IS NOT NULL
            ORDER BY trade_id DESC LIMIT 1
            """,
            (PAPER_VENUE, self._account_fp, symbol.upper()),
        ).fetchone()
        price = Decimal(str(fill["price"])) if fill is not None else Decimal("0")
        stamp_row = self._conn.execute(
            """
            SELECT stamped_at_ms FROM assist_quick_identity
            WHERE venue=? AND account_fp=? AND symbol=?
            ORDER BY stamped_at_ms DESC LIMIT 1
            """,
            (PAPER_VENUE, self._account_fp, symbol.upper()),
        ).fetchone()
        if stamp_row is not None:
            stamp = int(stamp_row["stamped_at_ms"])
        elif fill is not None:
            stamp = int(fill["event_ts_ms"] or 0)
        else:
            stamp = int(self._clock_ms())
        return price, price, stamp


def new_preview_id() -> str:
    return f"{PREVIEW_PREFIX}{uuid.uuid4().hex[:16]}"


def paper_key_fingerprints(account_fp: str) -> tuple[str, str]:
    """Deterministic non-secret paper-only trade and read fingerprints."""
    trade = _paper_fp("trade", account_fp)
    read = _paper_fp("read", account_fp)
    return trade, read


def arm_paper_account(conn: sqlite3.Connection, *, label: str, now_ms: int) -> str:
    """Owner-confirm the paper venue with paper-only fingerprints. Returns account_fp."""
    fingerprint = account_fingerprint(PAPER_VENUE, "label", label)
    trade_fp, read_fp = paper_key_fingerprints(fingerprint)
    result = set_account_label(
        conn,
        venue=PAPER_VENUE,
        label=label,
        trade_key_fp=trade_fp,
        read_key_fp=read_fp,
        now_ms=now_ms,
    )
    if not result.ok or not result.account_fp:
        raise RuntimeError(result.reason)
    return str(result.account_fp)


def paper_all_in_risk(*, qty: Decimal, entry: Decimal, stop: Decimal, fee_bps: Decimal) -> Decimal:
    """Frozen all-in risk: price risk at the stop plus both sides of the frozen fee."""
    price = qty * abs(entry - stop)
    fees = (qty * entry * fee_bps / _BPS) * Decimal(2)
    return price + fees


def paper_margin(*, qty: Decimal, entry: Decimal, leverage: int) -> Decimal:
    if leverage < 1:
        return Decimal("0")
    return (qty * entry) / Decimal(leverage)


def evaluate_paper_preview(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    admission: PaperAdmission,
    *,
    quote: PaperQuote,
    bracket: PaperBracket,
    now_ms: int,
) -> str | None:
    """Shared preview/confirm gates. None means allow."""
    missing = _preview_complete(preview)
    if missing is not None:
        return missing
    if not quick_bot_enabled_allows(conn):
        return "quick_bot_disabled"
    gate = _admission_reason(conn, preview, admission, now_ms=now_ms)
    if gate is not None:
        return gate
    return _price_and_size_reason(
        conn,
        preview,
        admission,
        quote=quote,
        bracket=bracket,
        mark=None,
        independent_last=quote.last,
        qty=_decimal(preview.get("qty")),
        side=str(preview.get("side") or ""),
        risk=_decimal(preview.get("risk")),
        margin=_decimal(preview.get("margin"), allow_zero=True),
        unit=None,
        now_ms=now_ms,
    )


def store_quick_preview(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    preview: dict[str, Any],
    confirmation_id: str,
    expires_at_ms: int,
    now_ms: int,
    symbol: str,
    admission: PaperAdmission | None = None,
    quote: PaperQuote | None = None,
    bracket: PaperBracket | None = None,
) -> str | None:
    if not preview_id.startswith(PREVIEW_PREFIX):
        raise ValueError("preview_id")
    if admission is not None:
        if quote is None or bracket is None:
            return "preview_inputs"
        refused = evaluate_paper_preview(
            conn, preview, admission, quote=quote, bracket=bracket, now_ms=now_ms
        )
        if refused is not None:
            return refused
    else:
        missing = _preview_complete(preview)
        if missing is not None:
            return missing
    detail = {
        "step": "created",
        "preview": dict(preview),
        "confirmation_id": confirmation_id,
        "expires_at_ms": int(expires_at_ms),
        "consumed": False,
    }
    _append_preview_event(conn, preview_id=preview_id, symbol=symbol, now_ms=now_ms, detail=detail)
    return None


def cancel_quick_preview(
    conn: sqlite3.Connection, *, preview_id: str, now_ms: int, symbol: str
) -> str | None:
    state = _preview_state(conn, preview_id)
    if state in {"claimed", "terminal"}:
        return "preview_claimed"
    if state == "cancelled":
        return "preview_cancelled"
    if state != "created":
        return "preview_missing"
    _append_preview_event(
        conn,
        preview_id=preview_id,
        symbol=symbol,
        now_ms=now_ms,
        detail={"step": "cancel"},
    )
    return None


def confirmed_preview(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any] | None:
    """One preview accessor. Quick ids read the event log; legacy ids keep assist_exec_intent."""
    if type(intent_id) is not str or intent_id.strip() == "":
        return None
    if intent_id.startswith(PREVIEW_PREFIX):
        return _quick_preview(conn, intent_id)
    return _legacy_preview(conn, intent_id)


def preview_dict_or_empty(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any]:
    found = confirmed_preview(conn, intent_id)
    return found if isinstance(found, dict) else {}


def quick_bot_enabled_allows(conn: sqlite3.Connection) -> bool:
    """True only when the stored toggle is ``on``. Missing, unreadable, or unknown is off."""
    try:
        stored = inert_overrides(conn)
        if "quick_bot_enabled" in stored:
            value = parse_stored_inert("quick_bot_enabled", stored["quick_bot_enabled"])
        else:
            value = inert_text("quick_bot_enabled")
    except Exception:
        return False
    return value == "on"


def build_paper_identity(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    symbol: str,
    position_gen: int,
    cfg_version: int,
) -> ExecIdentity:
    row = conn.execute(
        """
        SELECT account_fp, trade_key_fp, read_key_fp, credential_era, confirmed_by_owner
        FROM assist_quick_account WHERE venue=?
        """,
        (PAPER_VENUE,),
    ).fetchone()
    if row is None or int(row["confirmed_by_owner"]) != 1:
        raise ValueError("not_armed")
    account_fp = str(row["account_fp"])
    trade_fp, read_fp = paper_key_fingerprints(account_fp)
    if str(row["trade_key_fp"]) != trade_fp or str(row["read_key_fp"]) != read_fp:
        raise ValueError("fingerprint")
    if int(row["credential_era"]) < 0 or cfg_version < 1 or position_gen < 0:
        raise ValueError("keys")
    return ExecIdentity(
        venue=PAPER_VENUE,
        account_fp=account_fp,
        trade_key_fp=trade_fp,
        read_key_fp=read_fp,
        trade_key_id="paper-trade",
        read_key_id="paper-read",
        credential_era=int(row["credential_era"]),
        origin="quick",
        cfg_version=cfg_version,
        position_gen=position_gen,
        audit_degraded=0,
        symbol=symbol.upper(),
        intent_id=intent_id,
    )


def next_position_gen(conn: sqlite3.Connection, *, account_fp: str, symbol: str) -> int:
    row = conn.execute(
        """
        SELECT MAX(position_gen) AS gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (PAPER_VENUE, account_fp, symbol.upper()),
    ).fetchone()
    if row is None or row["gen"] is None:
        return 0
    return int(row["gen"]) + 1


def apply_paper_claim_in_tx(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    *,
    account_fp: str,
    symbol: str,
    holder: str,
    epoch: int,
    qty: Decimal,
    side: str,
    generation_start_trade_id: int,
    now_ms: int,
    risk: Decimal | None = None,
    margin: Decimal | None = None,
    unit: Decimal | None = None,
) -> str | None:
    """Stamp, unsigned fill, OPEN lifecycle, and consume confirmation. Caller holds the tx."""
    del holder, now_ms
    if not conn.in_transaction:
        raise RuntimeError("apply_paper_claim_in_tx requires an open transaction")
    fill_now = _sample_claim_clock(claim)
    if fill_now < claim.confirmed_at_ms:
        return "clock"
    _mode, healthy = guard_heartbeat_health(conn, now_ms=fill_now)
    if not healthy:
        return "guard"
    recheck = evaluate_paper_claim_prelock(
        conn,
        claim,
        symbol=symbol,
        now_ms=fill_now,
        qty=qty,
        side=side,
        risk=risk,
        margin=margin,
        unit=unit,
    )
    if recheck is not None:
        return recheck
    account = conn.execute(
        "SELECT account_fp, confirmed_by_owner, credential_era FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        return "not_armed"
    if str(account["account_fp"]) != account_fp:
        return "fingerprint"
    preview = confirmed_preview(conn, claim.preview_id)
    if preview is None:
        return "preview_missing"
    if claim.mark is None:
        return "paper_mark"
    mark = claim.mark.mark
    position_gen = next_position_gen(conn, account_fp=account_fp, symbol=symbol)
    try:
        identity = build_paper_identity(
            conn,
            intent_id=claim.preview_id,
            symbol=symbol,
            position_gen=position_gen,
            cfg_version=claim.cfg_version,
        )
    except ValueError as exc:
        return str(exc)
    stamped = stamp_intent_in_tx(conn, identity, fill_now)
    if not stamped.ok:
        return stamped.reason
    _require_paper_stamp(conn, claim.preview_id)
    fill = _write_entry_fill(
        conn,
        claim=claim,
        identity=identity,
        epoch=epoch,
        qty=qty,
        side=side,
        mark=mark,
        generation_start_trade_id=generation_start_trade_id,
        now_ms=fill_now,
        preview=preview,
    )
    if isinstance(fill, str):
        return fill
    open_paper_intent_in_tx(
        conn,
        intent_id=claim.preview_id,
        account_fp=account_fp,
        symbol=symbol,
        now_ms=fill_now,
    )
    append_event_in_tx(
        conn,
        kind=_PREVIEW_KIND,
        now_ms=fill_now,
        venue=PAPER_VENUE,
        symbol=symbol,
        epoch=epoch,
        intent_id=claim.preview_id,
        attempt_id=fill.attempt_id,
        detail={
            "step": "claim",
            "confirmation_id": claim.confirmation_id,
            "trade_id": fill.trade_id,
            "order_id": fill.order_id,
            "price": format(fill.price, "f"),
            "commission": format(fill.commission, "f"),
            "qty_signed": format(fill.qty_signed, "f"),
            "mark_ts_ms": claim.mark.source_ts_ms,
            "mark_observed_ts_ms": claim.mark.observed_ts_ms,
            "fee_bps": format(_fee_bps(conn, preview), "f"),
        },
    )
    append_event_in_tx(
        conn,
        kind=_PREVIEW_KIND,
        now_ms=fill_now,
        venue=PAPER_VENUE,
        symbol=symbol,
        epoch=epoch,
        intent_id=claim.preview_id,
        attempt_id=fill.attempt_id,
        detail={
            "step": "terminal",
            "outcome": "filled",
            "confirmation_id": claim.confirmation_id,
            "trade_id": fill.trade_id,
        },
    )
    return None


def _paper_fp(role: str, account_fp: str) -> str:
    payload = b"\x00".join(
        (_KEY_TAG, PAPER_VENUE.encode("utf-8"), role.encode("utf-8"), account_fp.encode("utf-8"))
    )
    return hashlib.sha256(payload).hexdigest()[:FP_HEX_LEN]


def _append_preview_event(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    symbol: str,
    now_ms: int,
    detail: dict[str, Any],
) -> None:
    payload = json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str)
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?, NULL, ?, ?, ?, NULL, ?, ?)
        """,
        (preview_id, PAPER_VENUE, symbol.upper(), _PREVIEW_KIND, payload, now_ms),
    )
    conn.commit()


def _preview_events(conn: sqlite3.Connection, preview_id: str) -> list[dict[str, Any]] | None:
    rows = conn.execute(
        """
        SELECT detail_json, created_at_ms FROM assist_quick_event
        WHERE intent_id=? AND kind=?
        ORDER BY id
        """,
        (preview_id, _PREVIEW_KIND),
    ).fetchall()
    found: list[dict[str, Any]] = []
    for row in rows:
        detail = _detail(row["detail_json"])
        if detail is None:
            return None
        found.append(detail)
    return found


def _preview_state(conn: sqlite3.Connection, preview_id: str) -> str:
    events = _preview_events(conn, preview_id)
    if events is None:
        return "ambiguous"
    created = 0
    claimed = False
    cancelled = False
    terminal = False
    for detail in events:
        step = str(detail.get("step") or "")
        if step == "created":
            created += 1
        elif step == "claim":
            claimed = True
        elif step == "cancel":
            cancelled = True
        elif step == "terminal":
            terminal = True
        else:
            return "ambiguous"
    if created != 1:
        return "ambiguous" if created else "missing"
    if cancelled and not claimed:
        return "cancelled"
    if terminal:
        return "terminal"
    if claimed:
        return "claimed"
    return "created"


def _quick_preview(conn: sqlite3.Connection, preview_id: str) -> dict[str, Any] | None:
    state = _preview_state(conn, preview_id)
    if state not in {"created", "claimed", "terminal"}:
        return None
    stored = _created_detail(conn, preview_id)
    if stored is None:
        return None
    preview = stored.get("preview")
    if not isinstance(preview, dict):
        return None
    return preview


def _legacy_preview(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT preview_json FROM assist_exec_intent WHERE id=?",
        (intent_id,),
    ).fetchone()
    if row is None or row["preview_json"] is None:
        return None
    try:
        found = json.loads(str(row["preview_json"]))
    except json.JSONDecodeError:
        return None
    return found if isinstance(found, dict) else None


def _created_detail(conn: sqlite3.Connection, preview_id: str) -> dict[str, Any] | None:
    events = _preview_events(conn, preview_id)
    if events is None:
        return None
    created = [item for item in events if str(item.get("step") or "") == "created"]
    if len(created) != 1:
        return None
    state = _preview_state(conn, preview_id)
    if state == "cancelled":
        return None
    detail = dict(created[0])
    if state in {"claimed", "terminal"}:
        detail["consumed"] = True
    return detail


def _detail(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        found = json.loads(str(raw))
    except json.JSONDecodeError:
        return None
    return found if isinstance(found, dict) else None


def _preview_complete(preview: dict[str, Any]) -> str | None:
    for key in _PREVIEW_REQUIRED:
        if key not in preview or preview.get(key) in (None, ""):
            return "preview_incomplete"
    if str(preview.get("origin")) != "quick":
        return "preview_incomplete"
    if str(preview.get("mode")) != "dryrun":
        return "paper_mode"
    if str(preview.get("venue")) != PAPER_VENUE:
        return "paper_claim_venue"
    if str(preview.get("entry_type")) != "market":
        return "entry_type"
    if str(preview.get("side")) not in {"long", "short"}:
        return "preview_levels"
    cfg = preview.get("cfg")
    if not isinstance(cfg, dict):
        return "preview_incomplete"
    for key in _PREVIEW_CFG_REQUIRED:
        if key not in cfg or cfg.get(key) in (None, ""):
            return "preview_incomplete"
    fee = _decimal(preview.get("fee_bps"))
    cfg_fee = _decimal(cfg.get("quick_fee_bps_per_side"))
    if fee is None or cfg_fee is None or fee != cfg_fee:
        return "fee"
    return None


def is_simulated_trade(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True for a ``qp_`` intent with a stamped paper identity and a filled entry."""
    if type(intent_id) is not str or not intent_id.startswith(PREVIEW_PREFIX):
        return False
    ident = conn.execute(
        "SELECT venue FROM assist_quick_identity WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if ident is None or str(ident["venue"]) != PAPER_VENUE:
        return False
    fill = conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND venue=? AND leg='entry'
          AND state='TERMINAL' AND terminal_outcome='FILLED'
        """,
        (intent_id, PAPER_VENUE),
    ).fetchone()
    return fill is not None


def _bind_reason(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    stored: dict[str, Any],
    preview: dict[str, Any],
    *,
    symbol: str,
    now_ms: int,
) -> str | None:
    if str(stored.get("confirmation_id") or "") != claim.confirmation_id:
        return "confirmation"
    if stored.get("consumed") is True:
        return "confirmation_consumed"
    expires = stored.get("expires_at_ms")
    if type(expires) is not int or now_ms > expires:
        return "preview_expired"
    if claim.confirmed_at_ms > expires:
        return "preview_expired"
    account = conn.execute(
        "SELECT account_fp, credential_era, confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        return "not_armed"
    checks = (
        (str(preview.get("owner")), claim.admission.owner, "owner"),
        (str(preview.get("card_id")), claim.admission.card_id, "card"),
        (str(preview.get("account_fp")), str(account["account_fp"]), "fingerprint"),
        (str(preview.get("symbol")).upper(), symbol.upper(), "preview_mismatch"),
        (str(preview.get("mode")), claim.mode, "paper_mode"),
        (str(preview.get("venue")), PAPER_VENUE, "paper_claim_venue"),
    )
    for left, right, reason in checks:
        if left != right:
            return reason
    if preview.get("card_revision") is None or int(preview["card_revision"]) != int(
        claim.admission.card_revision
    ):
        return "card"
    if preview.get("credential_era") is None or int(preview["credential_era"]) != int(
        account["credential_era"]
    ):
        return "era"
    if preview.get("cfg_version") is None or int(preview["cfg_version"]) != int(claim.cfg_version):
        return "cfg"
    if preview.get("leverage") is None or int(preview["leverage"]) != int(claim.bracket.leverage):
        return "leverage"
    return None


def _admission_reason(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    admission: PaperAdmission,
    *,
    now_ms: int,
) -> str | None:
    if admission.mode != "dryrun" or admission.quick_mode != "dryrun":
        return "paper_mode"
    route = route_for(admission.guard_mode, PAPER_VENUE, admission.assist_mode, admission.quick_mode)
    if route.kind != ROUTE_PAPER or not route.allowed:
        return "paper_route"
    if admission.guard_mode != "on" or not admission.guard_healthy:
        return "guard"
    if admission.venue_window != "closed":
        return "venue_window"
    if not admission.kill_switch_known or admission.kill_switch_engaged:
        return "kill_switch"
    if not admission.card_authorized:
        return "card"
    pause_until = admission.weekly_pause_until_ms
    if pause_until is None:
        from jarvise_assist.pause import main_week_loss_pause_until

        pause_until = main_week_loss_pause_until(conn, now_ms=now_ms)
    if pause_until is not None and pause_until > now_ms:
        return "week_loss_pause"
    symbol = str(preview.get("symbol") or "").upper()
    from jarvise_assist.quick_execute import symbol_in_quick_exec_universe

    if not symbol_in_quick_exec_universe(conn, symbol):
        return "universe"
    if admission.position_amt != 0 or admission.open_order_count != 0:
        return "symbol_not_exclusive"
    if not admission.equity.is_finite() or admission.equity <= 0:
        return "equity"
    if not admission.available.is_finite() or admission.available < 0:
        return "margin"
    return None


def guard_heartbeat_health(conn: sqlite3.Connection, *, now_ms: int) -> tuple[str, bool]:
    """Stored guard heartbeat mode and whether it is fresh at ``now_ms``."""
    try:
        row = conn.execute(
            """
            SELECT guard_mode, last_ok_ms,
                   (SELECT value FROM assist_quick_inert_setting WHERE key='quick_hb_miss_mult') AS miss_mult,
                   (SELECT value FROM assist_quick_inert_setting WHERE key='quick_guard_interval_s') AS interval_s
            FROM assist_quick_heartbeat WHERE worker='guard'
            """
        ).fetchone()
    except sqlite3.Error:
        return "", False
    if row is None:
        return "", False
    mode = str(row["guard_mode"] or "").strip().lower()
    raw_ok = row["last_ok_ms"]
    last_ok = int(raw_ok) if raw_ok is not None else 0
    if last_ok <= 0:
        return mode, False
    try:
        miss = _positive_setting(row["miss_mult"], "quick_hb_miss_mult")
        interval = _positive_setting(row["interval_s"], "quick_guard_interval_s")
    except (TypeError, ValueError):
        return mode, False
    threshold = miss * interval * _MS
    delta = now_ms - last_ok
    skew = max(threshold, _SKEW_FLOOR_MS)
    if delta < 0 and -delta > skew:
        return mode, False
    fresh = True if delta < 0 else delta < threshold
    return mode, bool(mode == "on" and fresh)


def _positive_setting(raw: object, key: str) -> int:
    if raw is None or str(raw).strip() == "":
        return inert_int(key)
    parsed = parse_stored_inert(key, str(raw))
    if type(parsed) is not int or parsed <= 0:
        raise ValueError(key)
    return parsed


def margin_insufficient_detail(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    admission: PaperAdmission,
    *,
    now_ms: int,
    exclude_intent_id: str | None = None,
) -> str:
    """``required|available`` USDT for a ``margin_insufficient`` refusal."""
    qty = _decimal(preview.get("qty"))
    entry = _decimal(preview.get("entry"))
    leverage = int(preview.get("leverage") or 0)
    account_fp = str(preview.get("account_fp") or "")
    if qty is None or entry is None or leverage < 1 or account_fp == "":
        return ""
    expected = paper_margin(qty=qty, entry=entry, leverage=leverage)
    held = _paper_held_margin(
        conn,
        account_fp=account_fp,
        exclude_intent_id=exclude_intent_id,
        now_ms=now_ms,
    )
    required = held + expected
    return f"{format(required, 'f')}|{format(admission.available, 'f')}"


def _sample_claim_clock(claim: PaperClaim) -> int:
    """Fresh clock for the fill. Never reuse the pre-read admission timestamp."""
    if claim.clock_ms is not None:
        sampled = claim.clock_ms()
        if type(sampled) is not int:
            raise TypeError("clock_ms")
        return sampled
    import time

    return int(time.time() * 1000)


def _mark_reason(claim: PaperClaim, *, symbol: str, now_ms: int) -> str | None:
    del now_ms
    mark = claim.mark
    if mark is None:
        return "paper_mark"
    if not isinstance(mark.mark, Decimal) or not mark.mark.is_finite() or mark.mark <= 0:
        return "paper_mark"
    if not isinstance(mark.last, Decimal) or not mark.last.is_finite() or mark.last <= 0:
        return "paper_mark"
    if type(mark.source_ts_ms) is not int or type(mark.observed_ts_ms) is not int:
        return "paper_mark"
    if mark.symbol.upper() != symbol.upper():
        return "paper_mark_symbol"
    if mark.source_ts_ms < claim.confirmed_at_ms or mark.observed_ts_ms < claim.confirmed_at_ms:
        return "paper_mark_preconfirm"
    return None


def _mark_reason_conn(conn: sqlite3.Connection, claim: PaperClaim, *, symbol: str, now_ms: int) -> str | None:
    base = _mark_reason(claim, symbol=symbol, now_ms=now_ms)
    if base is not None:
        return base
    mark = claim.mark
    if mark is None or not isinstance(mark.mark, Decimal) or not mark.mark.is_finite() or mark.mark <= 0:
        return "paper_mark"
    if mark.symbol.upper() != symbol.upper():
        return "paper_mark_symbol"
    if mark.observed_ts_ms < claim.confirmed_at_ms:
        return "paper_mark_preconfirm"
    max_age = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
    if mark.source_ts_ms > now_ms or now_ms - mark.source_ts_ms > max_age:
        return "paper_mark_stale"
    if mark.observed_ts_ms > now_ms or now_ms - mark.observed_ts_ms > max_age:
        return "paper_mark_stale"
    quote_reason = _quote_freshness_reason(claim.quote, now_ms=now_ms, max_age=max_age)
    if quote_reason is not None:
        return quote_reason
    if claim.quote.symbol and claim.quote.symbol.upper() != symbol.upper():
        return "paper_mark_symbol"
    return None


def _quote_freshness_reason(quote: PaperQuote, *, now_ms: int, max_age: int) -> str | None:
    """Total REST quote age at ``now_ms``: measured fetch age plus time since observation."""
    if type(quote.age_ms) is not int or quote.age_ms < 0:
        return "paper_quote_stale"
    if type(quote.observed_ts_ms) is not int or quote.observed_ts_ms <= 0:
        return "paper_quote_stale"
    if quote.observed_ts_ms > now_ms:
        return "paper_quote_stale"
    total_age = quote.age_ms + (now_ms - quote.observed_ts_ms)
    if total_age > max_age:
        return "paper_quote_stale"
    return None


def _price_and_size_reason(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    admission: PaperAdmission,
    *,
    quote: PaperQuote,
    bracket: PaperBracket,
    mark: Decimal | None,
    independent_last: Decimal,
    qty: Decimal | None,
    side: str,
    risk: Decimal | None,
    margin: Decimal | None,
    unit: Decimal | None,
    now_ms: int,
    exclude_intent_id: str | None = None,
) -> str | None:
    entry = _decimal(preview.get("entry"))
    stop = _decimal(preview.get("stop"))
    preview_qty = _decimal(preview.get("qty"))
    fee_bps = _decimal(preview.get("fee_bps"))
    preview_risk = _decimal(preview.get("risk"))
    preview_margin = _decimal(preview.get("margin"), allow_zero=True)
    leverage = int(preview.get("leverage") or 0)
    if None in {entry, stop, preview_qty, fee_bps, preview_risk} or preview_margin is None:
        return "preview_levels"
    assert entry is not None and stop is not None and preview_qty is not None
    assert fee_bps is not None and preview_risk is not None and preview_margin is not None
    if qty is None or risk is None or margin is None:
        return "amount"
    if qty != preview_qty or side != str(preview.get("side")):
        return "amount_mismatch"
    if leverage != bracket.leverage or leverage < 1:
        return "leverage"
    cfg = get_quick_config(conn)
    max_lev = int(cfg.values["quick_max_leverage"])
    if leverage > max_lev or leverage > 5:
        return "leverage"
    filters = admission.filters
    if qty < filters.min_qty or (filters.step_size > 0 and qty % filters.step_size != 0):
        return "filters"
    ref = mark if mark is not None else entry
    if qty * ref < filters.min_notional:
        return "filters"
    expected_margin = paper_margin(qty=qty, entry=entry, leverage=leverage)
    if abs(preview_margin - expected_margin) > _EPS or abs(margin - expected_margin) > _EPS:
        return "amount_mismatch"
    account_fp = str(preview.get("account_fp") or "")
    if account_fp == "":
        return "margin"
    held_margin = _paper_held_margin(
        conn,
        account_fp=account_fp,
        exclude_intent_id=exclude_intent_id,
        now_ms=now_ms,
    )
    if admission.available < held_margin + expected_margin:
        return "margin_insufficient"
    all_in = paper_all_in_risk(qty=qty, entry=entry, stop=stop, fee_bps=fee_bps)
    if abs(preview_risk - all_in) > _EPS:
        return "amount_mismatch"
    budget = admission.equity * Decimal(str(cfg.values["quick_risk_pct"])) / _PCT
    if all_in > budget + _EPS:
        return "risk_cap"
    if unit is not None and unit > 0:
        expected_u = all_in / unit
        if abs(risk - expected_u) > _EPS:
            return "amount_mismatch"
    elif abs(risk - preview_risk) > _EPS and abs(risk - all_in) > _EPS:
        return "amount_mismatch"
    thresholds = load_thresholds(conn)
    bid, ask = quote.bid, quote.ask
    last = independent_last
    if bid <= 0 or ask <= 0 or last <= 0 or ask < bid:
        return "paper_quote"
    mid = (bid + ask) / Decimal(2)
    spread_bps = ((ask - bid) / mid) * _BPS
    symbol = str(preview.get("symbol") or "")
    if spread_bps > thresholds.spread_limit(symbol) or spread_bps > thresholds.spread_hard_bps:
        return "spread"
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        return "stop_distance"
    if side == "long" and stop >= entry:
        return "stop_distance"
    if side == "short" and stop <= entry:
        return "stop_distance"
    spread_px = ask - bid
    if (spread_px / stop_distance) * _PCT > thresholds.spread_pct_of_stop:
        return "spread_stop"
    px = mark if mark is not None else last
    dev = (abs(px - last) / last) * _PCT
    if dev > thresholds.mark_last_limit(symbol):
        return "mark_last"
    slip_key = "quick_entry_slip_pct_paxg" if symbol == PAXG_SYMBOL else "quick_entry_slip_pct"
    slip_limit = Decimal(str(read_inert(conn, slip_key)))
    slip = (abs(px - entry) / entry) * _PCT
    if slip > slip_limit:
        return "entry_slip"
    chase_r = Decimal(str(cfg.values["quick_chase_r"]))
    from jarvise_assist.quick_execute import quick_chase_exceeded

    if mark is not None and quick_chase_exceeded(
        side=side, entry=entry, stop=stop, mark=mark, chase_r=chase_r
    ):
        return "chase"
    liq_reason = _liquidation_reason(conn, bracket, preview, mark=px, stop=stop)
    if liq_reason is not None:
        return liq_reason
    sla = guard_invariant_reasons(inert_overrides(conn))
    if sla:
        return "sla"
    frozen_fee = _fee_bps(conn, preview)
    if frozen_fee != fee_bps:
        return "fee"
    fee_reason = _fee_in_r_reason(conn, preview, fee_bps=frozen_fee, mark=px, stop=stop)
    if fee_reason is not None:
        return fee_reason
    return _cap_reason(
        conn,
        preview,
        admission,
        qty=qty,
        entry=entry if mark is None else mark,
        stop=stop,
        now_ms=now_ms,
    )


def _fee_in_r_reason(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    *,
    fee_bps: Decimal,
    mark: Decimal,
    stop: Decimal,
) -> str | None:
    del preview
    r_dist = abs(mark - stop)
    if r_dist <= 0:
        return "stop_distance"
    cfg = get_quick_config(conn)
    max_fee_r = Decimal(str(cfg.values["quick_max_fee_r"]))
    from jarvise_assist.sizing import round_trip_fee_rate

    fee_r = (round_trip_fee_rate(fee_bps) * mark) / r_dist
    if fee_r > max_fee_r:
        return "fee_r"
    return None


def _signed_qty(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number == 0:
        return None
    return number


def _paper_held_margin(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    exclude_intent_id: str | None,
    now_ms: int,
) -> Decimal:
    """Held isolated margin for this paper account, excluding the proposed plan."""
    from jarvise_assist.quick_live.ledger import project

    view = project(conn, PAPER_VENUE, account_fp, now_ms=now_ms)
    total = Decimal("0")
    for intent in view.intents:
        if exclude_intent_id is not None and intent.intent_id == exclude_intent_id:
            continue
        total += intent.margin
    return total


def _paper_open_risk_usdt(conn: sqlite3.Connection, *, account_fp: str) -> Decimal | None:
    rows = conn.execute(
        """
        SELECT intent_id FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND state='OPEN'
        """,
        (PAPER_VENUE, account_fp),
    ).fetchall()
    total = Decimal("0")
    for row in rows:
        intent_id = str(row["intent_id"])
        preview = confirmed_preview(conn, intent_id)
        if not isinstance(preview, dict):
            return None
        stop = _decimal(preview.get("stop"))
        if stop is None:
            return None
        fills = conn.execute(
            """
            SELECT qty_signed, price FROM assist_quick_fill
            WHERE venue=? AND account_fp=? AND intent_id=? AND leg='entry'
            """,
            (PAPER_VENUE, account_fp, intent_id),
        ).fetchall()
        qty = Decimal("0")
        notional = Decimal("0")
        for fill in fills:
            signed = _signed_qty(fill["qty_signed"])
            price = _decimal(fill["price"])
            if signed is None or price is None:
                return None
            piece = abs(signed)
            qty += piece
            notional += piece * price
        if qty <= 0:
            return None
        entry = notional / qty
        total += qty * abs(entry - stop)
    return total


def _cap_reason(
    conn: sqlite3.Connection,
    preview: dict[str, Any],
    admission: PaperAdmission,
    *,
    qty: Decimal,
    entry: Decimal,
    stop: Decimal,
    now_ms: int,
) -> str | None:
    from jarvise_assist.quick_execute import check_quick_and_portfolio_caps

    cfg = get_quick_config(conn)
    cap_pct = Decimal(str(cfg.values["quick_risk_cap_pct"]))
    new_risk = qty * abs(entry - stop)
    paper_open = _paper_open_risk_usdt(conn, account_fp=str(preview.get("account_fp") or ""))
    if paper_open is None:
        return "paper_open_risk"
    return check_quick_and_portfolio_caps(
        conn,
        balance=admission.equity,
        new_risk=new_risk + paper_open,
        positions=list(admission.main_positions),
        orders=list(admission.main_orders),
        now_ms=now_ms,
        cap_pct=cap_pct,
    )


def _liquidation_reason(
    conn: sqlite3.Connection,
    bracket: PaperBracket,
    preview: dict[str, Any],
    *,
    mark: Decimal,
    stop: Decimal,
) -> str | None:
    leverage = bracket.leverage
    if leverage < 1:
        return "leverage"
    mmr = bracket.maint_margin_ratio
    if not mmr.is_finite() or mmr < 0:
        return "bracket"
    side = str(preview.get("side") or "long")
    buffer = Decimal(str(read_inert(conn, "quick_liq_buffer_pct"))) / _PCT
    if side == "long":
        liq = mark * (Decimal(1) - (Decimal(1) / Decimal(leverage)) + mmr)
        if stop <= liq * (Decimal(1) + buffer):
            return "liquidation"
        return None
    liq = mark * (Decimal(1) + (Decimal(1) / Decimal(leverage)) - mmr)
    if stop >= liq * (Decimal(1) - buffer):
        return "liquidation"
    return None


def _require_paper_stamp(conn: sqlite3.Connection, intent_id: str) -> None:
    row = conn.execute(
        "SELECT venue FROM assist_quick_identity WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if row is None or str(row["venue"]) != PAPER_VENUE:
        raise RuntimeError("paper venue")


def _write_entry_fill(
    conn: sqlite3.Connection,
    *,
    claim: PaperClaim,
    identity: ExecIdentity,
    epoch: int,
    qty: Decimal,
    side: str,
    mark: Decimal,
    generation_start_trade_id: int,
    now_ms: int,
    preview: dict[str, Any],
) -> PaperFill | str:
    _require_paper_stamp(conn, identity.intent_id)
    fee_bps = _fee_bps(conn, preview)
    qty_signed = qty if side == "long" else -qty
    commission = (abs(qty_signed) * mark * fee_bps) / _BPS
    order_id = _next_order_id(conn, identity.account_fp, identity.symbol)
    trade_id = _next_trade_id(conn, identity.account_fp, identity.symbol, generation_start_trade_id)
    attempt_id = f"{identity.intent_id}:entry"
    client_id = planned_client_id(identity.intent_id, "en")
    spec = AttemptSpec(
        attempt_id=attempt_id,
        intent_id=identity.intent_id,
        venue=PAPER_VENUE,
        account_fp=identity.account_fp,
        symbol=identity.symbol,
        leg="entry",
        leg_gen=0,
        position_gen=identity.position_gen,
        client_order_id=client_id,
        holder="paper-entry",
        epoch=epoch,
    )
    record_unsigned_paper_entry_in_tx(conn, spec, exchange_order_id=order_id, now_ms=now_ms)
    attached = attach_ref_in_tx(
        conn,
        venue=PAPER_VENUE,
        account_fp=identity.account_fp,
        symbol=identity.symbol,
        kind="regular",
        exchange_id=order_id,
        attempt_id=attempt_id,
        intent_id=identity.intent_id,
        role="created",
        now_ms=now_ms,
    )
    if attached != "ok":
        return "order_ref"
    event_ts = claim.mark.source_ts_ms if claim.mark is not None else now_ms
    conn.execute(
        """
        INSERT INTO assist_quick_fill (
            venue, account_fp, symbol, trade_id, order_id, qty_signed, price,
            realized_pnl, commission, commission_asset, asset_price, event_ts_ms,
            intent_id, attempt_id, leg, first_seen_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            PAPER_VENUE,
            identity.account_fp,
            identity.symbol,
            trade_id,
            order_id,
            format(qty_signed, "f"),
            format(mark, "f"),
            "0",
            format(commission, "f"),
            "USDT",
            None,
            event_ts,
            identity.intent_id,
            attempt_id,
            "entry",
            now_ms,
        ),
    )
    from jarvise_assist.quick_live.ledger import attribute_in_tx

    attribute_in_tx(conn, PAPER_VENUE, identity.account_fp, identity.symbol)
    _advance_paper_watermark(
        conn,
        account_fp=identity.account_fp,
        symbol=identity.symbol,
        trade_id=trade_id,
        now_ms=now_ms,
    )
    return PaperFill(
        trade_id=trade_id,
        order_id=order_id,
        qty_signed=qty_signed,
        price=mark,
        commission=commission,
        event_ts_ms=event_ts,
        attempt_id=attempt_id,
        client_order_id=client_id,
    )


def _advance_paper_watermark(
    conn: sqlite3.Connection,
    *,
    account_fp: str,
    symbol: str,
    trade_id: int,
    now_ms: int,
) -> None:
    from jarvise_assist.quick_live.ledger import _note_watermark

    _note_watermark(
        conn,
        venue=PAPER_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        stream="trades",
        server_ts=now_ms,
        last_trade_id=trade_id,
        now_ms=now_ms,
    )
    _note_watermark(
        conn,
        venue=PAPER_VENUE,
        account_fp=account_fp,
        symbol=symbol,
        stream="positions",
        server_ts=now_ms,
        last_trade_id=None,
        now_ms=now_ms,
    )


def _next_order_id(conn: sqlite3.Connection, account_fp: str, symbol: str) -> str:
    row = conn.execute(
        """
        SELECT MAX(CAST(exchange_id AS INTEGER)) AS n FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=? AND symbol=? AND kind='regular'
        """,
        (PAPER_VENUE, account_fp, symbol),
    ).fetchone()
    current = 0 if row is None or row["n"] is None else int(row["n"])
    return str(current + 1)


def _next_trade_id(conn: sqlite3.Connection, account_fp: str, symbol: str, generation_start: int) -> int:
    row = conn.execute(
        """
        SELECT MAX(trade_id) AS n FROM assist_quick_fill
        WHERE venue=? AND account_fp=? AND symbol=?
        """,
        (PAPER_VENUE, account_fp, symbol),
    ).fetchone()
    current = 0 if row is None or row["n"] is None else int(row["n"])
    nxt = current + 1
    if nxt <= generation_start:
        return generation_start + 1
    return nxt


def _fee_bps(conn: sqlite3.Connection, preview: dict[str, Any]) -> Decimal:
    parsed = _decimal(preview.get("fee_bps"))
    if parsed is not None:
        return parsed
    cfg = preview.get("cfg")
    if isinstance(cfg, dict) and cfg.get("quick_fee_bps_per_side") is not None:
        nested = _decimal(cfg.get("quick_fee_bps_per_side"))
        if nested is not None:
            return nested
    row = conn.execute("SELECT value FROM assist_quick_config WHERE key='quick_fee_bps_per_side'").fetchone()
    if row is not None and row["value"] is not None:
        stored = _decimal(row["value"])
        if stored is not None:
            return stored
    return Decimal("6")


def _decimal(value: object, *, allow_zero: bool = False) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if allow_zero:
        return None if number < 0 else number
    if number <= 0:
        return None
    return number


def evaluate_paper_claim_prelock(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    *,
    symbol: str,
    now_ms: int,
    qty: Decimal | None = None,
    side: str | None = None,
    risk: Decimal | None = None,
    margin: Decimal | None = None,
    unit: Decimal | None = None,
) -> str | None:
    """Public/read-only checks that must finish before BEGIN IMMEDIATE. None means allow."""
    if claim.mode != "dryrun":
        return "paper_mode"
    if not quick_bot_enabled_allows(conn):
        return "quick_bot_disabled"
    stored = _created_detail(conn, claim.preview_id)
    if stored is None:
        return "preview_missing"
    preview = stored.get("preview")
    if not isinstance(preview, dict):
        return "preview_missing"
    bind = _bind_reason(conn, claim, stored, preview, symbol=symbol, now_ms=now_ms)
    if bind is not None:
        return bind
    gate = _admission_reason(conn, preview, claim.admission, now_ms=now_ms)
    if gate is not None:
        return gate
    mark_reason = _mark_reason_conn(conn, claim, symbol=symbol, now_ms=now_ms)
    if mark_reason is not None:
        return mark_reason
    independent_last = claim.quote.last if claim.mark is None else claim.mark.last
    return _price_and_size_reason(
        conn,
        preview,
        claim.admission,
        quote=claim.quote,
        bracket=claim.bracket,
        mark=None if claim.mark is None else claim.mark.mark,
        independent_last=independent_last,
        qty=qty if qty is not None else _decimal(preview.get("qty")),
        side=side if side is not None else str(preview.get("side") or ""),
        risk=risk if risk is not None else _decimal(preview.get("risk")),
        margin=margin if margin is not None else _decimal(preview.get("margin"), allow_zero=True),
        unit=unit,
        now_ms=now_ms,
        exclude_intent_id=claim.preview_id,
    )
