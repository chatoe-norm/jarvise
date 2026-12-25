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
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist.quick_live.identity import FP_HEX_LEN, ExecIdentity, account_fingerprint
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
from jarvise_assist.quick_live.sla import guard_invariant_reasons

PAPER_VENUE = "paper"
PREVIEW_PREFIX = "qp_"
_KEY_TAG = b"jvq-paper-keyfp-v1"
_PREVIEW_KIND = "paper_preview"
_BPS = Decimal(10000)
_PCT = Decimal(100)


@dataclass(frozen=True)
class PaperQuote:
    bid: Decimal
    ask: Decimal
    last: Decimal
    age_ms: int


@dataclass(frozen=True)
class PaperBracket:
    leverage: int
    maint_margin_ratio: Decimal


@dataclass(frozen=True)
class PaperClaim:
    preview_id: str
    confirmation_id: str
    mark: Decimal | None
    mark_ts_ms: int
    quote: PaperQuote
    bracket: PaperBracket
    mode: str = "dryrun"
    cfg_version: int = 1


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

    def position_residual(self) -> Decimal:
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
        return total if total > 0 else -total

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


def store_quick_preview(
    conn: sqlite3.Connection,
    *,
    preview_id: str,
    preview: dict[str, Any],
    confirmation_id: str,
    expires_at_ms: int,
    now_ms: int,
    symbol: str,
) -> None:
    if not preview_id.startswith(PREVIEW_PREFIX):
        raise ValueError("preview_id")
    detail = {
        "step": "created",
        "preview": preview,
        "confirmation_id": confirmation_id,
        "expires_at_ms": int(expires_at_ms),
        "consumed": False,
    }
    _append_preview_event(conn, preview_id=preview_id, symbol=symbol, now_ms=now_ms, detail=detail)


def cancel_quick_preview(conn: sqlite3.Connection, *, preview_id: str, now_ms: int, symbol: str) -> None:
    _append_preview_event(
        conn,
        preview_id=preview_id,
        symbol=symbol,
        now_ms=now_ms,
        detail={"step": "cancel"},
    )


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
    """E3 hook. This PR leaves the gate open so fixture admission can run."""
    del conn
    return True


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


def evaluate_paper_claim_prelock(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    *,
    symbol: str,
    now_ms: int,
) -> str | None:
    """Public/read-only checks that must finish before BEGIN IMMEDIATE. None means allow."""
    if claim.mode != "dryrun":
        return "paper_mode"
    if not quick_bot_enabled_allows(conn):
        return "quick_bot_disabled"
    preview = confirmed_preview(conn, claim.preview_id)
    if preview is None:
        return "preview_missing"
    stored = _created_detail(conn, claim.preview_id)
    if stored is None:
        return "preview_missing"
    if str(stored.get("confirmation_id") or "") != claim.confirmation_id:
        return "confirmation"
    if stored.get("consumed") is True:
        return "confirmation_consumed"
    mark_reason = _mark_reason(conn, claim, now_ms=now_ms)
    if mark_reason is not None:
        return mark_reason
    return _price_and_risk_reason(conn, claim, preview, symbol=symbol)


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
) -> str | None:
    """Stamp, unsigned fill, OPEN lifecycle, and consume confirmation. Caller holds the tx."""
    del holder
    if not conn.in_transaction:
        raise RuntimeError("apply_paper_claim_in_tx requires an open transaction")
    recheck = evaluate_paper_claim_prelock(conn, claim, symbol=symbol, now_ms=now_ms)
    if recheck is not None:
        return recheck
    account = conn.execute(
        "SELECT account_fp, confirmed_by_owner FROM assist_quick_account WHERE venue=?",
        (PAPER_VENUE,),
    ).fetchone()
    if account is None or int(account["confirmed_by_owner"]) != 1:
        return "not_armed"
    if str(account["account_fp"]) != account_fp:
        return "fingerprint"
    preview = confirmed_preview(conn, claim.preview_id)
    if preview is None:
        return "preview_missing"
    mark = claim.mark
    if mark is None:
        return "paper_mark"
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
    stamped = stamp_intent_in_tx(conn, identity, now_ms)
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
        now_ms=now_ms,
        preview=preview,
    )
    if isinstance(fill, str):
        return fill
    open_paper_intent_in_tx(
        conn,
        intent_id=claim.preview_id,
        account_fp=account_fp,
        symbol=symbol,
        now_ms=now_ms,
    )
    append_event_in_tx(
        conn,
        kind=_PREVIEW_KIND,
        now_ms=now_ms,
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
            "mark_ts_ms": claim.mark_ts_ms,
            "fee_bps": format(_fee_bps(conn, preview), "f"),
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


def _quick_preview(conn: sqlite3.Connection, preview_id: str) -> dict[str, Any] | None:
    rows = conn.execute(
        """
        SELECT detail_json, created_at_ms FROM assist_quick_event
        WHERE intent_id=? AND kind=?
        ORDER BY id
        """,
        (preview_id, _PREVIEW_KIND),
    ).fetchall()
    created: list[dict[str, Any]] = []
    closed = False
    for row in rows:
        detail = _detail(row["detail_json"])
        if detail is None:
            return None
        step = str(detail.get("step") or "")
        if step in {"cancel", "terminal"}:
            closed = True
        elif step == "created":
            created.append(detail)
        elif step != "claim":
            return None
    if closed or len(created) != 1:
        return None
    detail = created[0]
    preview = detail.get("preview")
    if not isinstance(preview, dict):
        return None
    expires = detail.get("expires_at_ms")
    if type(expires) is not int:
        return None
    newest = rows[-1]["created_at_ms"] if rows else 0
    if type(newest) is int and newest > expires:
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
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind=?
        ORDER BY id
        """,
        (preview_id, _PREVIEW_KIND),
    ).fetchall()
    created: list[dict[str, Any]] = []
    claimed = False
    for row in rows:
        detail = _detail(row["detail_json"])
        if detail is None:
            return None
        step = str(detail.get("step") or "")
        if step == "created":
            created.append(detail)
        elif step == "claim":
            claimed = True
        elif step in {"cancel", "terminal"}:
            return None
    if len(created) != 1:
        return None
    detail = dict(created[0])
    if claimed:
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


def _mark_reason(conn: sqlite3.Connection, claim: PaperClaim, *, now_ms: int) -> str | None:
    mark = claim.mark
    if mark is None or not isinstance(mark, Decimal) or not mark.is_finite() or mark <= 0:
        return "paper_mark"
    max_age = int(read_inert(conn, "quick_quote_max_age_rest_ms"))
    if claim.mark_ts_ms > now_ms or now_ms - claim.mark_ts_ms > max_age:
        return "paper_mark_stale"
    if claim.quote.age_ms > max_age:
        return "paper_quote_stale"
    return None


def _price_and_risk_reason(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    preview: dict[str, Any],
    *,
    symbol: str,
) -> str | None:
    mark = claim.mark
    if mark is None:
        return "paper_mark"
    entry = _decimal(preview.get("entry"))
    stop = _decimal(preview.get("stop"))
    if entry is None or stop is None:
        return "preview_levels"
    thresholds = load_thresholds(conn)
    bid, ask, last = claim.quote.bid, claim.quote.ask, claim.quote.last
    if bid <= 0 or ask <= 0 or last <= 0 or ask < bid:
        return "paper_quote"
    mid = (bid + ask) / Decimal(2)
    spread_bps = ((ask - bid) / mid) * _BPS
    if spread_bps > thresholds.spread_limit(symbol) or spread_bps > thresholds.spread_hard_bps:
        return "spread"
    stop_distance = abs(entry - stop)
    if stop_distance <= 0:
        return "stop_distance"
    spread_px = ask - bid
    if (spread_px / stop_distance) * _PCT > thresholds.spread_pct_of_stop:
        return "spread_stop"
    dev = (abs(mark - last) / last) * _PCT
    if dev > thresholds.mark_last_limit(symbol):
        return "mark_last"
    slip_key = "quick_entry_slip_pct_paxg" if symbol == PAXG_SYMBOL else "quick_entry_slip_pct"
    slip_limit = Decimal(str(read_inert(conn, slip_key)))
    slip = (abs(mark - entry) / entry) * _PCT
    if slip > slip_limit:
        return "entry_slip"
    liq_reason = _liquidation_reason(conn, claim, preview, mark=mark, stop=stop)
    if liq_reason is not None:
        return liq_reason
    sla = guard_invariant_reasons(inert_overrides(conn))
    if sla:
        return "sla"
    return None


def _liquidation_reason(
    conn: sqlite3.Connection,
    claim: PaperClaim,
    preview: dict[str, Any],
    *,
    mark: Decimal,
    stop: Decimal,
) -> str | None:
    leverage = claim.bracket.leverage
    if leverage < 1:
        return "leverage"
    mmr = claim.bracket.maint_margin_ratio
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
            claim.mark_ts_ms,
            identity.intent_id,
            attempt_id,
            "entry",
            now_ms,
        ),
    )
    # ledger imports this module, so the fill attribution helper stays a late import.
    from jarvise_assist.quick_live.ledger import attribute_in_tx

    attribute_in_tx(conn, PAPER_VENUE, identity.account_fp, identity.symbol)
    return PaperFill(
        trade_id=trade_id,
        order_id=order_id,
        qty_signed=qty_signed,
        price=mark,
        commission=commission,
        event_ts_ms=claim.mark_ts_ms,
        attempt_id=attempt_id,
        client_order_id=client_id,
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
    cfg = preview.get("cfg")
    if isinstance(cfg, dict) and cfg.get("quick_fee_bps_per_side") is not None:
        parsed = _decimal(cfg.get("quick_fee_bps_per_side"))
        if parsed is not None:
            return parsed
    row = conn.execute("SELECT value FROM assist_quick_config WHERE key='quick_fee_bps_per_side'").fetchone()
    if row is not None and row["value"] is not None:
        parsed = _decimal(row["value"])
        if parsed is not None:
            return parsed
    return Decimal("6")


def _decimal(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number
