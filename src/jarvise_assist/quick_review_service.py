"""Read-only Quick review and preview. Never places an order or writes SQLite.

``review_symbol`` and ``preview_order`` open every database with ``mode=ro`` and
``PRAGMA query_only=ON``. They do not call ``open_db``, ``ensure_settings``,
``build_trade_client``, or any execution callback. Preview is informational and
never grants execution authority.

Preview fallbacks match the live gates. Missing ``quick_max_consec_losses``
uses ``QUICK_MAX_CONSEC_LOSSES_DEFAULT`` (2). Missing review risk cap uses
``min(quick_risk_cap_pct, portfolio_risk_cap_pct)``. Caller ``ReviewPolicy``
overrides may tighten those gates and never relax them. Stored streak ``0``
stays off. The combined portfolio cap stays independent.

The 40.0% margin hard block is stricter than the live gates and informational.

Preview ``tif`` and ``entry_type`` follow stored ``quick_entry_types``.
``market`` writes ``tif=None`` and ``entry_type="MARKET"``. ``limit`` writes
``tif="GTD"`` with ``quick_limit_ttl_min``. Preview never writes ``GTC`` and
never feeds TIF into execution.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.explore import explore_db_path
from jarvise_assist.futures import FuturesPosition, build_futures_client
from jarvise_assist.market_scan import MARKET_SCAN_MAX_AGE_MS, market_scan_db_path
from jarvise_assist.pause import is_paused
from jarvise_assist.quick_config import UNIVERSE_ORDER, get_quick_config
from jarvise_assist.quick_execute import (
    any_non_jv_open_order,
    quick_stop_buffer_ok,
    symbol_in_quick_exec_universe,
    tp1_leg_qty,
)
from jarvise_assist.quick_groups import (
    UNMAPPED_SYMBOL,
    default_corr_groups,
    group_of,
    parse_groups_text,
)
from jarvise_assist.quick_live.policy import (
    cap_u,
    concurrency_blocks,
    cost_margin_c,
    day_cap_blocks_usdt,
    group_blocks,
    load_policy_settings,
    validate_invariants,
)
from jarvise_assist.quick_live.settings_inert import inert_default
from jarvise_assist.quick_regime import quick_side_risk, quick_trend_4h
from jarvise_assist.quick_review_ledger import (
    ledger_continues,
    load_bot_ledger,
    review_key_fingerprint,
)
from jarvise_assist.quick_streak import (
    QUICK_MAX_CONSEC_LOSSES_DEFAULT,
    max_consecutive_losses,
    streak_locked,
)
from jarvise_assist.quick_tp import tp2_price, tp2_problem
from jarvise_assist.signals import build_existing_ideas
from jarvise_assist.sizing import (
    below_min_notional,
    portfolio_risk_cap_pct,
    real_stop_loss_usdt,
    round_level_to_tick,
    round_trip_fee_rate,
    size_signal,
)
from jarvise_ingest.timeframes import INTERVAL_MS
from jarvise_review.structure_gate import shadow_structure_gate

REVIEW_MARGIN_HARD_BLOCK_PCT = Decimal("40.0")
REVIEW_OPEN_POSITION_CAP = 2
QUICK_ENTRY_TYPES_DEFAULT = "market"
QUICK_LIMIT_TTL_MIN_DEFAULT = 60
PER_TRADE_RISK_MAX_PCT = Decimal("2.0")
MARGIN_CAP_AVAILABLE_FRAC = Decimal("0.95")
TP2_DEFAULT_R = Decimal(str(inert_default("quick_tp2_r")))
STREAK_MIN_R_DEFAULT = Decimal(str(inert_default("quick_streak_min_r")))


def _inert_int(key: str) -> int:
    value = inert_default(key)
    if type(value) is not int:
        raise TypeError(key)
    return value


MAX_CONCURRENT_DEFAULT = _inert_int("quick_max_concurrent")
SHADOW_BARS = 300
SHADOW_BARS_1H = 200

# qk:ex checks first, then the independent review gates.
REFUSAL_ORDER: tuple[str, ...] = (
    "policy_invalid",
    "universe",
    "paused",
    "quick_open",
    "open_watch",
    "in_flight",
    "unresolved_attempt",
    "exposure_quarantine",
    "same_side_cap",
    "non_jv_order",
    "open_position",
    "stop_wrong_side",
    "stop_far",
    "size_failed",
    "below_min_notional",
    "stop_buffer",
    "fee_r",
    "quick_cap",
    "portfolio_cap",
    "unmapped_symbol",
    "streak_lock",
    "max_concurrent",
    "group_cap",
    "day_cap",
    "review_risk_cap",
    "per_trade_risk",
    "day_loss",
    "margin_hard_block",
    "margin_cap",
    "open_positions",
    "marketable",
    "leverage_cap",
    "book",
    "missing_4h",
    "account_missing",
    "day_record_missing",
    "venue_mismatch",
)

_TEXT_TH: dict[str, str] = {
    "universe": "เหรียญนี้อยู่นอกจักรวาลที่บอทเข้าไม้ได้",
    "paused": "ระบบหลักพักอยู่ — บอทเข้าไม้ quick ไม่ได้",
    "quick_open": "มีไม้ quick เปิดอยู่บนเหรียญนี้แล้ว",
    "open_watch": "มีสถานะเฝ้าเปิดอยู่บนเหรียญนี้แล้ว",
    "in_flight": "มีคำสั่งเข้าไม้อยู่ระหว่างทางบนเหรียญนี้",
    "unresolved_attempt": "มีคำสั่งที่ยังไม่ยืนยันผลบนบัญชีหรือเหรียญนี้",
    "exposure_quarantine": "สมุด bot Quick มีความขัดแย้งที่ยังไม่เคลียร์",
    "same_side_cap": "ครบเพดานไม้ต่อฝั่งแล้ว",
    "non_jv_order": "มีออเดอร์ที่ไม่ใช่ของระบบบนเหรียญนี้",
    "open_position": "ถือ position บนเหรียญนี้อยู่แล้ว",
    "stop_wrong_side": "stop อยู่ผิดด้านของราคาเข้า",
    "stop_far": "ระยะ stop ไกลเกินเพดาน",
    "size_failed": "คำนวณขนาดไม่ได้",
    "below_min_notional": "ขนาดต่ำกว่าขั้นต่ำของกระดาน",
    "stop_buffer": "stop ใกล้ราคาเกินไป",
    "fee_r": "ค่าธรรมเนียมสูงเกินเพดาน",
    "quick_cap": "เกินเพดานความเสี่ยง quick ที่บันทึกไว้",
    "portfolio_cap": "เกินเพดานความเสี่ยงพอร์ต",
    "unmapped_symbol": "เหรียญนี้ไม่อยู่ในกลุ่มความสัมพันธ์",
    "streak_lock": "แพ้ติดกันครบเพดานแล้ว",
    "max_concurrent": "ครบจำนวนไม้ bot Quick พร้อมกันแล้ว",
    "group_cap": "ครบเพดานกลุ่มในทิศทางนี้แล้ว",
    "day_cap": "ครบเพดานขาดทุนรายวันของ bot Quick แล้ว",
    "review_risk_cap": "เกินเพดานความเสี่ยงรีวิว",
    "per_trade_risk": "ความเสี่ยงต่อไม้เกิน 2%",
    "day_loss": "นโยบายขาดทุนรายวันบล็อกไม้ใหม่",
    "margin_hard_block": "มาร์จิ้นรวมหลังปัดเศษเกินเพดานแข็ง",
    "margin_cap": "มาร์จิ้นใหม่เกินยอดที่ใช้ได้",
    "open_positions": "ไม้ bot Quick รวม pending เกิน 2",
    "settings_missing": "ไม่มีแถวตั้งค่าที่ต้องใช้",
    "policy_invalid": "นโยบายความเสี่ยงของ bot Quick ใช้ไม่ได้",
    "account_unavailable": "อ่านบัญชีไม่สำเร็จ",
    "filters_unavailable": "อ่านตัวกรองเหรียญไม่สำเร็จ",
    "stale_account": "ข้อมูลบัญชีเก่าเกินไป",
    "stale_candles": "แท่งเทียนปิดล่าสุดเก่าเกินไป",
    "shadow_unavailable": "วินิจฉัยเงาใช้ไม่ได้ — ไม่บล็อกพรีวิว",
    "shadow_reachable_r": "ที่ว่างก่อนชนแนว 4h ต่ำกว่า 1R (โหมดเงา)",
    "shadow_counter_trend": "ฝั่งนี้สวนเทรนด์ 4h",
    "shadow_adx_di_btc": "ADX/DI หรือตัวกรอง BTC ไม่ผ่านในโหมดเงา",
    "combined_warn": "ความเสี่ยงรวมฝั่งเดียวกันสูง",
    "missing_1h": "ไม่มีแท่ง 1h — รายงานว่าใช้ไม่ได้",
    "missing_4h": "ไม่มีแท่ง 4h ที่ต้องใช้",
    "marketable": "ลิมิตนี้กินราคาตลาดทันที",
    "leverage_cap": "เลเวอเรจเกินเพดาน",
    "book": "อ่านสมุดราคาไม่ได้",
    "account_missing": "ไม่มีบัญชี bot Quick ที่ยืนยันแล้ว",
    "day_record_missing": "ยังไม่มีบันทึกรายวันของ bot Quick",
    "venue_mismatch": "บัญชีที่อ่านไม่ตรงกับสมุด bot Quick",
}


class ReadOnlyFutures(Protocol):
    def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]: ...

    def position_risk(self, *, symbol: str | None = None) -> list[Any]: ...

    def mark_price(self, symbol: str) -> Decimal: ...

    def symbol_filters(self, symbol: str) -> Any: ...

    def open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]: ...

    def all_open_orders(self, *, symbol: str | None = None) -> list[dict[str, Any]]: ...

    def book_ticker(self, symbol: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class ReviewPolicy:
    """Call-time review overrides. None keeps the QM-1 default or the stored row."""

    risk_cap_pct: Decimal | None = None
    margin_hard_block_pct: Decimal | None = None
    max_consec_losses: int | None = None
    open_position_cap: int | None = None


def review_symbol(
    db_path: str | Path,
    symbol: str,
    *,
    side: str | None = None,
    entry: Decimal | str | None = None,
    stop: Decimal | str | None = None,
    leverage: int | None = None,
    risk_pct: Decimal | str | None = None,
    reader: ReadOnlyFutures | None = None,
    now_ms: int | None = None,
    policy: ReviewPolicy | None = None,
    scan_db_path: str | Path | None = None,
    venue: str | None = None,
) -> dict[str, Any]:
    """Review one symbol. Returns decision, reasons, freshness, and preview when viable."""
    preview = preview_order(
        db_path,
        symbol,
        side or "",
        entry=entry,
        stop=stop,
        leverage=leverage,
        risk_pct=risk_pct,
        reader=reader,
        now_ms=now_ms,
        policy=policy,
        scan_db_path=scan_db_path,
        require_side=False,
        venue=venue,
    )
    decision = str(preview.pop("decision"))
    reasons = list(preview.pop("reasons"))
    freshness = dict(preview.pop("freshness"))
    viable = preview.get("entry") is not None and preview.get("size") is not None
    return {
        "decision": decision,
        "reasons": reasons,
        "freshness": freshness,
        "preview": preview if viable else None,
    }


def preview_order(
    db_path: str | Path,
    symbol: str,
    side: str,
    *,
    entry: Decimal | str | None = None,
    stop: Decimal | str | None = None,
    leverage: int | None = None,
    risk_pct: Decimal | str | None = None,
    reader: ReadOnlyFutures | None = None,
    now_ms: int | None = None,
    policy: ReviewPolicy | None = None,
    scan_db_path: str | Path | None = None,
    require_side: bool = True,
    venue: str | None = None,
) -> dict[str, Any]:
    """Recalculate the 9-field preview. Never grants execution authority."""
    clock = int(now_ms if now_ms is not None else time.time() * 1000)
    path = Path(db_path)
    reasons: list[dict[str, Any]] = []
    freshness: dict[str, Any] = {"now_ms": clock, "account": "unavailable", "candles": "unavailable"}
    empty = _empty_preview(reasons, freshness, decision="unavailable")

    conn = _open_ro(path)
    if conn is None:
        reasons.append(
            _reason("settings_missing", "block", source="sqlite", text_th="เปิดฐานข้อมูลแบบอ่านอย่างเดียวไม่ได้")
        )
        return empty

    scan_conn: sqlite3.Connection | None = None
    try:
        reader_is_default = reader is None
        client = reader if reader is not None else _default_reader()
        if client is None:
            reasons.append(_reason("account_unavailable", "block", source="fapi"))
            return _empty_preview(reasons, freshness, decision="unavailable")

        try:
            wallet, available = client.usdt_wallet_and_available()
            wallet = Decimal(str(wallet))
            available = Decimal(str(available))
            positions = list(client.position_risk())
            orders = list(client.all_open_orders())
        except Exception:  # noqa: BLE001 — any account read failure is unavailable
            reasons.append(_reason("account_unavailable", "block", source="fapi"))
            return _empty_preview(reasons, freshness, decision="unavailable")
        try:
            book_px = client.book_ticker(str(symbol).upper())
            bid = Decimal(str(book_px["bidPrice"]))
            ask = Decimal(str(book_px["askPrice"]))
            if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
                raise ValueError("book")
        except Exception:  # noqa: BLE001 — bad or missing book is unavailable
            reasons.append(_reason("book", "block", source="bookTicker"))
            return _empty_preview(reasons, freshness, decision="unavailable")
        if not wallet.is_finite() or not available.is_finite():
            reasons.append(_reason("account_unavailable", "block", source="fapi"))
            return _empty_preview(reasons, freshness, decision="unavailable")
        if wallet <= 0:
            reasons.append(_reason("account_unavailable", "block", source="fapi", value=str(wallet)))
            return _empty_preview(reasons, freshness, decision="unavailable")
        live_equity = _live_equity(client, wallet, positions)
        if live_equity is None:
            reasons.append(_reason("account_unavailable", "block", source="equity"))
            return _empty_preview(reasons, freshness, decision="unavailable")
        freshness["account"] = "fresh"
        freshness["wallet"] = str(wallet)
        freshness["available"] = str(available)
        freshness["equity"] = str(live_equity)

        scan_path = Path(scan_db_path) if scan_db_path is not None else market_scan_db_path(path)
        if scan_path.is_file() and scan_path.resolve() != path.resolve():
            scan_conn = _open_ro(scan_path)

        if not _pin_read_snapshot(conn) or (scan_conn is not None and not _pin_read_snapshot(scan_conn)):
            reasons.append(_reason("settings_missing", "block", source="sqlite"))
            return _empty_preview(reasons, freshness, decision="unavailable")

        settings = _read_assist_settings(conn)
        if settings is None:
            reasons.append(_reason("settings_missing", "block", source="assist_settings"))
            return _empty_preview(reasons, freshness, decision="unavailable")

        try:
            cfg = get_quick_config(conn).values
        except sqlite3.Error:
            reasons.append(_reason("settings_missing", "block", source="assist_quick_config"))
            return _empty_preview(reasons, freshness, decision="unavailable")

        try:
            return _evaluate(
                conn,
                scan_conn,
                symbol=str(symbol).upper(),
                side=str(side).lower(),
                entry=entry,
                stop=stop,
                leverage=leverage,
                risk_pct=risk_pct,
                client=client,
                wallet=wallet,
                live_equity=live_equity,
                available=available,
                positions=positions,
                orders=orders,
                bid=bid,
                ask=ask,
                settings=settings,
                cfg=cfg,
                clock=clock,
                policy=policy or ReviewPolicy(),
                reasons=reasons,
                freshness=freshness,
                require_side=require_side,
                venue=venue,
                reader_is_default=reader_is_default,
            )
        except sqlite3.Error:
            reasons.append(_reason("settings_missing", "block", source="sqlite"))
            return _empty_preview(reasons, freshness, decision="unavailable")
    finally:
        conn.close()
        if scan_conn is not None:
            scan_conn.close()


def _evaluate(
    conn: sqlite3.Connection,
    scan_conn: sqlite3.Connection | None,
    *,
    symbol: str,
    side: str,
    entry: Decimal | str | None,
    stop: Decimal | str | None,
    leverage: int | None,
    risk_pct: Decimal | str | None,
    client: ReadOnlyFutures,
    wallet: Decimal,
    live_equity: Decimal,
    available: Decimal,
    positions: list[Any],
    orders: list[dict[str, Any]],
    bid: Decimal,
    ask: Decimal,
    settings: dict[str, Any],
    cfg: Mapping[str, Any],
    clock: int,
    policy: ReviewPolicy,
    reasons: list[dict[str, Any]],
    freshness: dict[str, Any],
    require_side: bool,
    venue: str | None,
    reader_is_default: bool,
) -> dict[str, Any]:
    universe = str(cfg.get("quick_exec_universe") or "core_explore")
    if universe not in UNIVERSE_ORDER:
        universe = "core_explore"
    if not conn.in_transaction and not _pin_read_snapshot(conn):
        reasons.append(_reason("settings_missing", "block", source="sqlite"))
        return _finish(reasons, freshness, None, market_only=False, missing_1h=False, missing_4h=True)
    if scan_conn is not None and not scan_conn.in_transaction and not _pin_read_snapshot(scan_conn):
        reasons.append(_reason("settings_missing", "block", source="sqlite"))
        return _finish(reasons, freshness, None, market_only=False, missing_1h=False, missing_4h=True)
    explore_members = _explore_symbols(conn)
    in_universe = _in_universe(conn, symbol, universe, explore_members)
    market_only = symbol not in ASSIST_SYMBOLS and symbol not in explore_members

    groups = _read_groups(conn)
    mapped = None if groups is None else group_of(symbol, groups)
    if groups is None:
        reasons.append(_reason("settings_missing", "block", source="quick_corr_groups"))
    elif mapped is None:
        reasons.append(_reason(UNMAPPED_SYMBOL, "block", source="quick_corr_groups", value=symbol))

    if not in_universe:
        reasons.append(
            _reason("universe", "block", source="quick_exec_universe", value=symbol, limit=universe)
        )

    if is_paused(settings, now_ms=clock):
        reasons.append(
            _reason(
                "paused",
                "block",
                source="assist_settings",
                value=settings.get("paused_until_ms"),
                limit=clock,
            )
        )

    ledger = load_bot_ledger(conn, now_ms=clock, venue=venue)
    reader_venue = getattr(client, "venue", None)
    mapped_venue = ledger.venue
    venue_mismatch = ledger.reason == "venue_mismatch"
    if reader_is_default and mapped_venue in {"paper", "demo"}:
        venue_mismatch = True
    if reader_venue is not None and str(reader_venue).strip().lower() != mapped_venue:
        venue_mismatch = True
    if not _reader_identity_matches(client, mapped_venue, ledger):
        venue_mismatch = True
    if venue_mismatch:
        reasons.append(_reason("venue_mismatch", "block", source="venue", value=mapped_venue))
    if not ledger.ok:
        code = (
            ledger.reason
            if ledger.reason in {"account_missing", "day_record_missing"}
            else "settings_missing"
        )
        if ledger.reason != "venue_mismatch":
            reasons.append(_reason(code, "block", source=ledger.reason or "bot_ledger"))
        if not ledger_continues(ledger.reason) and ledger.reason != "venue_mismatch":
            return _finish(
                reasons, freshness, None, market_only=market_only, missing_1h=False, missing_4h=True
            )
    same_side = dict(ledger.same_side)
    book: dict[str, Any] = {
        "count": ledger.count,
        "same_side": same_side,
        "rows": list(ledger.rows),
        "open_risk": ledger.open_risk,
    }
    if ledger.ok:
        unresolved = set(getattr(ledger, "unresolved_symbols", ()) or ())
        contradicted = set(getattr(ledger, "contradicted_symbols", ()) or ())
        unresolved_scope = str(getattr(ledger, "unresolved_scope", "account") or "account")
        quarantine_scope = str(getattr(ledger, "quarantine_scope", "symbol") or "symbol")
        pending_block = bool(unresolved) if unresolved_scope == "account" else symbol in unresolved
        if pending_block:
            reasons.append(
                _reason(
                    "unresolved_attempt",
                    "block",
                    source="quick_ledger_unresolved_scope",
                    value=sorted(unresolved),
                    limit=unresolved_scope,
                )
            )
        quarantine_block = bool(contradicted) if quarantine_scope == "account" else symbol in contradicted
        if quarantine_block:
            reasons.append(
                _reason(
                    "exposure_quarantine",
                    "block",
                    source="quick_ledger_quarantine_scope",
                    value=sorted(contradicted),
                    limit=quarantine_scope,
                )
            )

    busy = _symbol_busy(conn, symbol)
    if busy == "read_failed":
        reasons.append(_reason("settings_missing", "block", source="sqlite", value=symbol))
    elif busy:
        reasons.append(_reason(busy, "block", source="sqlite", value=symbol))

    side_cap = int(cfg.get("quick_same_side_cap") or 2)
    if side in {"long", "short"} and int(same_side.get(side, 0)) >= side_cap:
        reasons.append(
            _reason(
                "same_side_cap",
                "block",
                source="quick_same_side_cap",
                value=same_side.get(side, 0),
                limit=side_cap,
            )
        )

    if any_non_jv_open_order(orders, symbol):
        reasons.append(_reason("non_jv_order", "block", source="fapi", value=symbol))

    for pos in positions:
        if (
            str(getattr(pos, "symbol", "") or "").upper() == symbol
            and Decimal(str(getattr(pos, "qty", 0) or 0)) > 0
        ):
            reasons.append(_reason("open_position", "block", source="fapi", value=symbol))
            break

    try:
        mark = Decimal(str(client.mark_price(symbol)))
        filters = client.symbol_filters(symbol)
        tick = Decimal(str(getattr(filters, "tick_size", "0.01")))
        step = Decimal(str(getattr(filters, "step_size", "0.001")))
        min_qty = Decimal(str(getattr(filters, "min_qty", "0")))
        min_notional = Decimal(str(getattr(filters, "min_notional", "0")))
    except Exception:  # noqa: BLE001
        reasons.append(_reason("filters_unavailable", "block", source="fapi"))
        return _finish(reasons, freshness, None, market_only=market_only, missing_1h=False)

    entry_px = _dec(entry) if entry is not None else mark
    stop_px = _dec(stop)
    if entry_px is None or entry_px <= 0 or mark <= 0:
        reasons.append(_reason("size_failed", "block", source="entry", value=entry))
        return _finish(reasons, freshness, None, market_only=market_only, missing_1h=False)

    if stop_px is not None:
        stop_px = round_level_to_tick(stop_px, tick, side=side or "long", kind="stop")
    entry_px = (
        round_level_to_tick(entry_px, tick, side=side or "long", kind="target") if tick > 0 else entry_px
    )

    preview: dict[str, Any] | None = None
    missing_1h = True
    missing_4h = True
    main_path = path_of(conn)
    if _explore_symbols(conn) != explore_members:
        reasons.append(_reason("settings_missing", "block", source="assist_explore_symbols"))
        return _finish(reasons, freshness, None, market_only=market_only, missing_1h=False, missing_4h=True)
    explore_needed = symbol in explore_members
    explore_conn = _open_explore(main_path) if explore_needed else None
    if explore_needed and explore_conn is None:
        reasons.append(_reason("missing_4h", "block", source="assist-explore.db"))
        return _finish(reasons, freshness, None, market_only=market_only, missing_1h=False, missing_4h=True)
    if explore_conn is not None and not _pin_read_snapshot(explore_conn):
        explore_conn.close()
        reasons.append(_reason("missing_4h", "block", source="assist-explore.db"))
        return _finish(reasons, freshness, None, market_only=market_only, missing_1h=False, missing_4h=True)
    try:
        bars_4h, bars_1h, btc_4h, candle_state = _load_bars(
            conn, scan_conn, explore_conn, symbol, clock, explore_members
        )
        freshness["candles"] = candle_state
        missing_1h = not bars_1h
        missing_4h = not bars_4h
        if missing_4h:
            reasons.append(_reason("missing_4h", "block", source="market_technicals"))
        elif candle_state == "stale":
            reasons.append(_reason("stale_candles", "block", source="market_technicals"))

        if side not in {"long", "short"}:
            reasons.append(_reason("size_failed", "block", source="side", value=side))
        elif stop_px is None:
            reasons.append(_reason("size_failed", "block", source="stop"))
        elif side in {"long", "short"} and stop_px is not None:
            preview = _build_preview(
                conn,
                symbol=symbol,
                side=side,
                entry=entry_px,
                stop=stop_px,
                mark=mark,
                wallet=wallet,
                live_equity=live_equity,
                available=available,
                tick=tick,
                step=step,
                min_qty=min_qty,
                min_notional=min_notional,
                leverage=leverage,
                risk_pct=risk_pct,
                cfg=cfg,
                settings=settings,
                positions=positions,
                orders=orders,
                book=book,
                policy=policy,
                clock=clock,
                reasons=reasons,
                bars_4h=bars_4h,
                bars_1h=bars_1h,
                btc_4h=btc_4h,
                mapped=mapped,
                bid=bid,
                ask=ask,
                explore_conn=explore_conn,
                scan_snapshot=_review_scan_snapshot(scan_conn, clock),
                ledger=ledger,
            )
    finally:
        if explore_conn is not None:
            explore_conn.close()

    _apply_book_and_policy_gates(
        conn,
        symbol=symbol,
        side=side,
        wallet=wallet,
        cfg=cfg,
        settings=settings,
        book=book,
        policy=policy,
        clock=clock,
        preview=preview,
        reasons=reasons,
        positions=positions,
        orders=orders,
        ledger=ledger,
    )
    return _finish(
        reasons,
        freshness,
        preview,
        market_only=market_only,
        missing_1h=missing_1h,
        missing_4h=missing_4h,
    )


def _build_preview(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    side: str,
    entry: Decimal,
    stop: Decimal,
    mark: Decimal,
    wallet: Decimal,
    live_equity: Decimal,
    available: Decimal,
    tick: Decimal,
    step: Decimal,
    min_qty: Decimal,
    min_notional: Decimal,
    leverage: int | None,
    risk_pct: Decimal | str | None,
    cfg: Mapping[str, Any],
    settings: dict[str, Any],
    positions: list[Any],
    orders: list[dict[str, Any]],
    book: dict[str, Any],
    policy: ReviewPolicy,
    clock: int,
    reasons: list[dict[str, Any]],
    bars_4h: list[list[float]],
    bars_1h: list[list[float]],
    btc_4h: list[list[float]],
    mapped: str | None,
    bid: Decimal,
    ask: Decimal,
    explore_conn: sqlite3.Connection | None,
    scan_snapshot: dict[str, Any] | None,
    ledger: Any,
) -> dict[str, Any] | None:
    if (side == "long" and stop >= entry) or (side == "short" and stop <= entry):
        reasons.append(
            _reason("stop_wrong_side", "block", source="levels", value=str(stop), limit=str(entry))
        )
        return None

    far = Decimal(str(cfg.get("quick_stop_far_pct") or "20"))
    dist_pct = abs(entry - stop) / entry * Decimal("100")
    if dist_pct > far:
        reasons.append(
            _reason("stop_far", "block", source="quick_stop_far_pct", value=str(dist_pct), limit=str(far))
        )

    stored_risk = Decimal(str(cfg.get("quick_risk_pct") or "0.5"))
    frozen_risk = _frozen_risk_pct(ledger, stored_risk)
    sizing_equity = _sizing_equity(live_equity, ledger)
    counter_risk = min(Decimal(str(cfg.get("quick_counter_risk_pct") or "0.25")), frozen_risk)
    trend = quick_trend_4h(
        conn,
        symbol,
        now_ms=clock,
        explore_conn=explore_conn,
        scan_snapshot=scan_snapshot,
    )
    _counter, trend_risk = quick_side_risk(
        trend,
        side,
        {"risk_used": frozen_risk, "counter_used": counter_risk},
    )
    used_risk = _dec(risk_pct) if risk_pct is not None else trend_risk
    if used_risk is None or used_risk <= 0:
        reasons.append(_reason("size_failed", "block", source="risk_pct", value=risk_pct))
        return None
    if used_risk > PER_TRADE_RISK_MAX_PCT:
        reasons.append(
            _reason(
                "per_trade_risk",
                "block",
                source="quick_risk_pct",
                value=str(used_risk),
                limit=str(PER_TRADE_RISK_MAX_PCT),
            )
        )

    fee_bps = Decimal(str(cfg.get("quick_fee_bps_per_side") or "6"))
    sized = size_signal(
        symbol=symbol,
        side=side,
        entry=entry,
        stop=stop,
        balance=sizing_equity,
        risk_pct=used_risk,
        step_size=step,
        fee_bps_per_side=fee_bps,
    )
    if sized is None:
        reasons.append(_reason("size_failed", "block", source="size_signal"))
        return None

    lev_cap = min(int(cfg.get("quick_max_leverage") or 5), 5)
    used_lev = int(leverage) if leverage is not None else int(sized.leverage)
    if used_lev < 1 or used_lev > lev_cap:
        reasons.append(
            _reason("leverage_cap", "block", source="quick_max_leverage", value=used_lev, limit=lev_cap)
        )
        if used_lev <= 0:
            return None
    qty = sized.qty
    # Never shrink qty or raise leverage to pass a margin gate.
    if below_min_notional(qty=qty, notional=qty * entry, min_qty=min_qty, min_notional=min_notional):
        reasons.append(_reason("below_min_notional", "block", source="filters", value=str(qty)))

    buf_pct = Decimal(str(cfg.get("quick_stop_buffer_pct") or "0.1"))
    buf_ticks = int(cfg.get("quick_stop_buffer_ticks") or 2)
    if not quick_stop_buffer_ok(
        side=side, mark=mark, stop=stop, tick=tick, buffer_pct=buf_pct, buffer_ticks=buf_ticks
    ):
        reasons.append(_reason("stop_buffer", "block", source="quick_stop_buffer_pct", value=str(stop)))

    entry_kind = _preview_entry_tif(conn)
    if entry_kind is None:
        reasons.append(_reason("policy_invalid", "block", source="quick_entry_types"))
        entry_type, tif, limit_ttl = "MARKET", None, None
    else:
        entry_type, tif, limit_ttl = entry_kind
        if entry_type == "LIMIT" and (
            (side == "long" and entry >= ask) or (side == "short" and entry <= bid)
        ):
            reasons.append(
                _reason(
                    "marketable",
                    "block",
                    source="bookTicker",
                    value=str(entry),
                    limit=str(ask if side == "long" else bid),
                )
            )

    r_dist = abs(entry - stop)
    max_fee_r = Decimal(str(cfg.get("quick_max_fee_r") or "0.30"))
    fee_r = (round_trip_fee_rate(fee_bps) * entry) / r_dist if r_dist > 0 else Decimal("0")
    if r_dist <= 0 or fee_r > max_fee_r:
        reasons.append(
            _reason("fee_r", "block", source="quick_max_fee_r", value=str(fee_r), limit=str(max_fee_r))
        )

    tp1_r = Decimal(str(cfg["quick_tp1_r"] if cfg.get("quick_tp1_r") is not None else "1.0"))
    raw_pct = cfg.get("quick_tp1_close_pct")
    tp1_pct = Decimal("50") if raw_pct is None else Decimal(str(raw_pct))
    tp2_r = _read_tp2_r(conn)
    if tp2_problem(tp1_r, tp2_r) is not None:
        tp2_r = Decimal("0")
    raw_tp1 = entry + tp1_r * r_dist if side == "long" else entry - tp1_r * r_dist
    tp1 = round_level_to_tick(raw_tp1, tick, side=side, kind="target")
    tp1_qty, tp1_refuse = tp1_leg_qty(
        qty, step=step, min_qty=min_qty, min_notional=min_notional, mark=tp1, close_pct=tp1_pct
    )
    tp2: Decimal | None
    if tp2_r == 0:
        tp2 = None
    else:
        tp2 = round_level_to_tick(tp2_price(side, entry, r_dist, tp2_r), tick, side=side, kind="target")

    margin = (qty * entry) / Decimal(used_lev)
    existing_margin = _existing_initial_margin(positions)
    if existing_margin is None:
        reasons.append(_reason("account_unavailable", "block", source="position_initial_margin"))
        existing_margin = Decimal("0")
    margin_pct = (existing_margin + margin) / wallet * Decimal("100")
    hard_limit = REVIEW_MARGIN_HARD_BLOCK_PCT
    if policy.margin_hard_block_pct is not None:
        hard_limit = min(REVIEW_MARGIN_HARD_BLOCK_PCT, Decimal(str(policy.margin_hard_block_pct)))
    if margin_pct > hard_limit:
        reasons.append(
            _reason(
                "margin_hard_block",
                "block",
                source="review_margin",
                value=str(margin_pct),
                limit=str(hard_limit),
            )
        )
    if margin > available * MARGIN_CAP_AVAILABLE_FRAC:
        reasons.append(
            _reason(
                "margin_cap",
                "block",
                source="available",
                value=str(margin),
                limit=str(available * MARGIN_CAP_AVAILABLE_FRAC),
            )
        )

    new_risk = real_stop_loss_usdt(qty=qty, entry=entry, stop=stop, fee_bps_per_side=fee_bps)
    frozen_unit = Decimal(str(getattr(ledger, "day_unit", "0") or "0"))
    if frozen_unit > 0 and new_risk > frozen_unit:
        reasons.append(
            _reason(
                "per_trade_risk",
                "block",
                source="day_unit",
                value=str(new_risk),
                limit=str(frozen_unit),
            )
        )
    funding = _proposed_funding(conn, qty * entry, reasons)
    _risk_gates(
        conn,
        wallet=wallet,
        new_risk=new_risk,
        proposed_day_risk=new_risk + funding,
        open_risk=Decimal(str(book.get("open_risk") or "0")),
        cfg=cfg,
        settings=settings,
        positions=positions,
        orders=orders,
        policy=policy,
        clock=clock,
        reasons=reasons,
        venue=ledger.venue,
        ledger=ledger,
    )

    _shadow_warnings(
        side=side,
        entry=entry,
        stop=stop,
        tp2=tp2,
        bars_4h=bars_4h,
        bars_1h=bars_1h,
        btc_4h=btc_4h,
        reasons=reasons,
    )
    warn_pct = Decimal(str(cfg.get("quick_combined_risk_warn_pct") or "0"))
    same_side_risk = _same_side_risk(
        conn,
        side=side,
        positions=positions,
        orders=orders,
        wallet=wallet,
        settings=settings,
        clock=clock,
        ledger=ledger,
        reasons=reasons,
    )
    combined = same_side_risk + new_risk
    if warn_pct > 0 and wallet > 0 and (combined / wallet * Decimal("100")) > warn_pct:
        reasons.append(
            _reason(
                "combined_warn",
                "warn",
                source="quick_combined_risk_warn_pct",
                value=str(combined / wallet * Decimal("100")),
                limit=str(warn_pct),
            )
        )

    return {
        "entry": str(entry),
        "sl": str(stop),
        "tp1": None if tp1_pct <= 0 or tp1_refuse == "tp1pct_0" else str(tp1),
        "tp2": None if tp2 is None else str(tp2),
        "size": str(qty),
        "leverage": used_lev,
        "margin": str(margin),
        "margin_mode": "ISOLATED",
        "tif": tif,
        "entry_type": entry_type,
        "quick_limit_ttl_min": limit_ttl,
        "units": {
            "entry": "USDT",
            "sl": "USDT",
            "tp1": "USDT",
            "tp2": "USDT",
            "size": "qty",
            "leverage": "x",
            "margin": "USDT",
            "margin_mode": "",
            "tif": "",
        },
        "tp1_qty": None if tp1_qty is None else str(tp1_qty),
        "tp1_refuse": tp1_refuse,
        "tp2_r": str(tp2_r),
        "risk_pct": str(used_risk),
        "group": mapped,
        "blocks": [],
        "warnings": [],
        "can_submit": False,
        "refusal": None,
    }


def _apply_book_and_policy_gates(
    conn: sqlite3.Connection,
    *,
    symbol: str,
    side: str,
    wallet: Decimal,
    cfg: Mapping[str, Any],
    settings: dict[str, Any],
    book: dict[str, Any],
    policy: ReviewPolicy,
    clock: int,
    preview: dict[str, Any] | None,
    reasons: list[dict[str, Any]],
    positions: list[Any],
    orders: list[dict[str, Any]],
    ledger: Any,
) -> None:
    del positions, orders
    _apply_policy_invariants(conn, cfg=cfg, ledger=ledger, reasons=reasons)
    live_streak = _live_streak_limit(conn, reasons)
    if live_streak is None:
        max_losses = QUICK_MAX_CONSEC_LOSSES_DEFAULT
    else:
        max_losses = _effective_streak_limit(live_streak, policy.max_consec_losses)
    if ledger.lock_on:
        reasons.append(
            _reason("streak_lock", "block", source="assist_quick_streak_lock", value=1, limit=max_losses)
        )
    stored_min = _read_inert_decimal(conn, "quick_streak_min_r")
    min_r = STREAK_MIN_R_DEFAULT if stored_min is None else stored_min
    try:
        peak = max_consecutive_losses(
            list(ledger.closed),
            day_start_ms=int(ledger.day_start_ms),
            reenable_baseline_ms=int(ledger.baseline_ms),
            min_r=min_r,
        )
    except (TypeError, ValueError):
        reasons.append(_reason("settings_missing", "block", source="streak_trades"))
        peak = 0
    if live_streak is not None and streak_locked(peak, max_losses):
        reasons.append(
            _reason("streak_lock", "block", source="quick_max_consec_losses", value=peak, limit=max_losses)
        )

    max_concurrent = _read_inert_int(conn, "quick_max_concurrent")
    if max_concurrent is None:
        max_concurrent = MAX_CONCURRENT_DEFAULT
    held = int(book["count"])
    if max_concurrent >= 1 and concurrency_blocks(held, max_concurrent):
        reasons.append(
            _reason(
                "max_concurrent", "block", source="quick_max_concurrent", value=held, limit=max_concurrent
            )
        )

    open_cap = REVIEW_OPEN_POSITION_CAP
    if policy.open_position_cap is not None:
        open_cap = min(REVIEW_OPEN_POSITION_CAP, int(policy.open_position_cap))
    directional = len(book["rows"])
    if directional >= open_cap:
        reasons.append(
            _reason("open_positions", "block", source="bot_quick_book", value=directional, limit=open_cap)
        )

    groups = _read_groups(conn)
    if groups is not None and side in {"long", "short"}:
        mine = group_of(symbol, groups)
        if mine is not None:
            group_cap = _read_inert_int(conn, "quick_group_same_dir_cap") or int(
                _inert_int("quick_group_same_dir_cap")
            )
            same_side_cap = int(cfg.get("quick_same_side_cap") or 2)
            limit = min(group_cap, same_side_cap)
            if group_blocks(list(book["rows"]), symbol, side, group_cap, same_side_cap, groups):
                held_group = sum(
                    1
                    for row_symbol, row_side in book["rows"]
                    if row_side == side and group_of(row_symbol, groups) == mine
                )
                reasons.append(
                    _reason(
                        "group_cap", "block", source="quick_group_same_dir_cap", value=held_group, limit=limit
                    )
                )

    if preview is None:
        return
    live_cap = _live_review_risk_cap(cfg, settings)
    review_cap = _effective_review_risk_cap(live_cap, policy.risk_cap_pct)
    new_risk = Decimal("0")
    try:
        new_risk = abs(Decimal(str(preview["entry"])) - Decimal(str(preview["sl"]))) * Decimal(
            str(preview["size"])
        )
    except (InvalidOperation, KeyError):
        new_risk = Decimal("0")
    quick_open = Decimal(str(book.get("open_risk") or "0"))
    book_pct = (quick_open + new_risk) / wallet * Decimal("100") if wallet > 0 else Decimal("0")
    if book_pct > review_cap:
        reasons.append(
            _reason(
                "review_risk_cap", "block", source="review_policy", value=str(book_pct), limit=str(review_cap)
            )
        )


def _risk_gates(
    conn: sqlite3.Connection,
    *,
    wallet: Decimal,
    new_risk: Decimal,
    proposed_day_risk: Decimal | None = None,
    open_risk: Decimal,
    cfg: Mapping[str, Any],
    settings: dict[str, Any],
    positions: list[Any],
    orders: list[dict[str, Any]],
    policy: ReviewPolicy,
    clock: int,
    reasons: list[dict[str, Any]],
    venue: str | None = None,
    ledger: Any = None,
) -> None:
    del policy, venue
    main_pct = Decimal(str(settings["risk_pct"]))
    portfolio_cap = portfolio_risk_cap_pct(main_pct)
    try:
        typed_positions = [pos for pos in positions if isinstance(pos, FuturesPosition)]
        main_ideas = build_existing_ideas(
            conn,
            positions=typed_positions,
            orders=orders,
            balance=wallet,
            risk_pct=main_pct,
            now_ms=clock,
            include_sent_held=False,
        )
        main_open = sum((idea.risk_usdt for idea in main_ideas), Decimal("0"))
    except Exception:  # noqa: BLE001
        reasons.append(_reason("account_unavailable", "block", source="build_existing_ideas"))
        return
    quick_open = open_risk
    if main_open + quick_open + new_risk > wallet * (portfolio_cap / Decimal("100")):
        reasons.append(
            _reason(
                "portfolio_cap",
                "block",
                source="assist_settings.risk_pct",
                value=str(main_open + quick_open + new_risk),
                limit=str(wallet * portfolio_cap / Decimal("100")),
            )
        )
    if ledger is None:
        reasons.append(_reason("settings_missing", "block", source="bot_ledger"))
        return
    if not ledger.ok:
        code = (
            ledger.reason
            if ledger.reason in {"account_missing", "day_record_missing", "venue_mismatch"}
            else "settings_missing"
        )
        if not any(row["code"] == code for row in reasons):
            reasons.append(_reason(code, "block", source=ledger.reason or "day_cap"))
        return
    cap_r = _read_inert_decimal(conn, "quick_day_loss_cap_r")
    cap_pct = _read_inert_decimal(conn, "quick_day_loss_cap_pct")
    tol = _read_inert_decimal(conn, "quick_cap_tol_pct")
    proposed = new_risk if proposed_day_risk is None else proposed_day_risk
    try:
        if not ledger.day_unit.is_finite() or ledger.day_unit <= 0:
            raise ValueError("unit_usdt")
        blocked = day_cap_blocks_usdt(
            ledger.day_loss_usdt,
            ledger.open_exposure_u,
            proposed / ledger.day_unit,
            ledger.day_unit,
            ledger.day_equity,
            Decimal(str(inert_default("quick_day_loss_cap_r"))) if cap_r is None else cap_r,
            Decimal(str(inert_default("quick_day_loss_cap_pct"))) if cap_pct is None else cap_pct,
            Decimal(str(inert_default("quick_cap_tol_pct"))) if tol is None else tol,
        )
    except (ValueError, InvalidOperation, AttributeError):
        reasons.append(_reason("settings_missing", "block", source="day_cap"))
        return
    if blocked:
        reasons.append(
            _reason(
                "day_cap",
                "block",
                source="quick_day_loss_cap_r",
                value=str(ledger.day_loss_usdt),
                limit=str(cap_r if cap_r is not None else inert_default("quick_day_loss_cap_r")),
            )
        )


def _shadow_warnings(
    *,
    side: str,
    entry: Decimal,
    stop: Decimal,
    tp2: Decimal | None,
    bars_4h: list[list[float]],
    bars_1h: list[list[float]],
    btc_4h: list[list[float]],
    reasons: list[dict[str, Any]],
) -> None:
    gate = shadow_structure_gate(
        side=side,
        limit=float(entry),
        stop=float(stop),
        tp2=None if tp2 is None else float(tp2),
        symbol_4h=bars_4h,
        btc_4h=btc_4h or None,
        symbol_1h=bars_1h or None,
    )
    if gate.get("unavailable") or gate.get("status") == "unavailable":
        reasons.append(
            _reason("shadow_unavailable", "warn", source="shadow_structure_gate", value=gate.get("status"))
        )
        if not bars_1h:
            reasons.append(_reason("missing_1h", "warn", source="market_technicals"))
        return
    reach = gate.get("reachable_r")
    if reach is not None and float(reach) < 1.0:
        reasons.append(
            _reason("shadow_reachable_r", "warn", source="shadow_structure_gate", value=reach, limit=1.0)
        )
    if not gate.get("adx_pass") or not gate.get("di_gap_pass") or not gate.get("btc_pass"):
        reasons.append(
            _reason("shadow_adx_di_btc", "warn", source="shadow_structure_gate", value=gate.get("btc_filter"))
        )
    trend_up = bars_4h and bars_4h[-1][4] >= bars_4h[0][4]
    counter = (side == "short" and trend_up) or (side == "long" and not trend_up)
    if counter:
        reasons.append(_reason("shadow_counter_trend", "warn", source="4h", value=side))


def _finish(
    reasons: list[dict[str, Any]],
    freshness: dict[str, Any],
    preview: dict[str, Any] | None,
    *,
    market_only: bool,
    missing_1h: bool,
    missing_4h: bool = False,
) -> dict[str, Any]:
    blocks = [row for row in reasons if row["severity"] == "block"]
    warnings = [row for row in reasons if row["severity"] == "warn"]
    refusal = _first_refusal(blocks)
    unavailable_codes = {
        "settings_missing",
        "account_unavailable",
        "filters_unavailable",
        "missing_4h",
        "book",
    }
    stale_codes = {"stale_account", "stale_candles"}
    if missing_1h and not any(row["code"] == "missing_1h" for row in reasons):
        reasons.append(_reason("missing_1h", "warn", source="market_technicals"))
        warnings = [row for row in reasons if row["severity"] == "warn"]
        blocks = [row for row in reasons if row["severity"] == "block"]
    del market_only, missing_4h
    if any(row["code"] in unavailable_codes for row in blocks):
        decision = "unavailable"
    elif any(row["code"] in stale_codes for row in blocks):
        decision = "stale"
    elif blocks:
        decision = "fail"
    else:
        decision = "pass"

    can_submit = decision == "pass" and refusal is None and preview is not None
    if preview is not None:
        preview["blocks"] = blocks
        preview["warnings"] = warnings
        preview["can_submit"] = can_submit
        preview["refusal"] = refusal
        preview["decision"] = decision
        preview["reasons"] = reasons
        preview["freshness"] = freshness
        return preview
    out = _empty_preview(reasons, freshness, decision=decision)
    out["refusal"] = refusal
    out["can_submit"] = False
    return out


def _empty_preview(
    reasons: list[dict[str, Any]], freshness: dict[str, Any], *, decision: str
) -> dict[str, Any]:
    return {
        "entry": None,
        "sl": None,
        "tp1": None,
        "tp2": None,
        "size": None,
        "leverage": None,
        "margin": None,
        "margin_mode": "ISOLATED",
        "tif": None,
        "entry_type": "MARKET",
        "quick_limit_ttl_min": None,
        "units": {
            "entry": "USDT",
            "sl": "USDT",
            "tp1": "USDT",
            "tp2": "USDT",
            "size": "qty",
            "leverage": "x",
            "margin": "USDT",
            "margin_mode": "",
            "tif": "",
        },
        "blocks": [row for row in reasons if row["severity"] == "block"],
        "warnings": [row for row in reasons if row["severity"] == "warn"],
        "can_submit": False,
        "refusal": _first_refusal([row for row in reasons if row["severity"] == "block"]),
        "decision": decision,
        "reasons": reasons,
        "freshness": freshness,
    }


def _first_refusal(blocks: Sequence[Mapping[str, Any]]) -> str | None:
    codes = {str(row["code"]) for row in blocks}
    for code in REFUSAL_ORDER:
        if code in codes:
            return code
    if blocks:
        return str(blocks[0]["code"])
    return None


def _reason(
    code: str,
    severity: str,
    *,
    source: str,
    value: Any = None,
    limit: Any = None,
    text_th: str | None = None,
) -> dict[str, Any]:
    return {
        "code": code,
        "severity": severity,
        "text_th": text_th or _TEXT_TH.get(code, code),
        "value": None if value is None else value,
        "limit": None if limit is None else limit,
        "source": source,
    }


def _open_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    uri = "file:" + quote(path.resolve().as_posix()) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        return None
    return conn


def _pin_read_snapshot(conn: sqlite3.Connection) -> bool:
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
    except sqlite3.Error:
        return False
    return True


def _reader_api_key(client: Any) -> str | None:
    explicit = getattr(client, "api_key", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    auth = getattr(client, "_auth", None)
    key = getattr(auth, "api_key", None) if auth is not None else None
    if isinstance(key, str) and key.strip():
        return key.strip()
    return None


def _reader_identity_fp(client: Any, venue: str) -> str | None:
    explicit_raw = getattr(client, "read_key_fp", None)
    explicit = explicit_raw.strip() if isinstance(explicit_raw, str) and explicit_raw.strip() else None
    key = _reader_api_key(client)
    key_fp: str | None = None
    if key is not None:
        try:
            key_fp = review_key_fingerprint(venue, key)
        except TypeError:
            return None
    if explicit is not None and key_fp is not None and explicit != key_fp:
        return None
    if explicit is not None:
        return explicit
    return key_fp


def _reader_identity_matches(client: Any, venue: str, ledger: Any) -> bool:
    stored = str(getattr(ledger, "read_key_fp", "") or "").strip()
    proven = _reader_identity_fp(client, venue)
    if stored == "" or proven is None or proven == "":
        return False
    return stored == proven


def _default_reader() -> ReadOnlyFutures | None:
    client = build_futures_client()
    return client


def _read_assist_settings(conn: sqlite3.Connection) -> dict[str, Any] | None:
    if not _table_exists(conn, "assist_settings"):
        return None
    try:
        row = conn.execute(
            """
            SELECT risk_pct, enabled, paused_until_ms, pause_reason
            FROM assist_settings WHERE id=1
            """
        ).fetchone()
    except sqlite3.Error:
        try:
            row = conn.execute("SELECT risk_pct, enabled FROM assist_settings WHERE id=1").fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        return {
            "risk_pct": float(row[0]),
            "enabled": bool(int(row[1])),
            "paused_until_ms": None,
            "pause_reason": None,
        }
    if row is None:
        return None
    paused = row["paused_until_ms"] if "paused_until_ms" in row.keys() else None
    reason = row["pause_reason"] if "pause_reason" in row.keys() else None
    return {
        "risk_pct": float(row["risk_pct"]),
        "enabled": bool(int(row["enabled"])),
        "paused_until_ms": int(paused) if paused is not None else None,
        "pause_reason": str(reason) if reason else None,
    }


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _explore_symbols(conn: sqlite3.Connection) -> set[str]:
    if not _table_exists(conn, "assist_explore_symbols"):
        return set()
    try:
        rows = conn.execute("SELECT symbol FROM assist_explore_symbols").fetchall()
    except sqlite3.Error:
        return set()
    return {str(row[0]).upper() for row in rows}


def _in_universe(
    conn: sqlite3.Connection,
    symbol: str,
    universe: str,
    explore_members: set[str] | None = None,
) -> bool:
    try:
        return symbol_in_quick_exec_universe(conn, symbol, universe=universe)
    except sqlite3.Error:
        members = _explore_symbols(conn) if explore_members is None else explore_members
        if universe == "any":
            return True
        if universe == "core":
            return symbol in ASSIST_SYMBOLS
        return symbol in ASSIST_SYMBOLS or symbol in members


def _read_groups(conn: sqlite3.Connection) -> tuple[tuple[str, tuple[str, ...]], ...] | None:
    raw = _read_inert_text(conn, "quick_corr_groups")
    if raw is None:
        return default_corr_groups()
    try:
        return parse_groups_text(raw)
    except ValueError:
        return None


def _frozen_risk_pct(ledger: Any, fallback: Decimal) -> Decimal:
    stored = getattr(ledger, "risk_pct_frozen", None)
    if stored is not None:
        risk = Decimal(str(stored))
        if risk.is_finite() and risk > 0:
            return risk
    equity = Decimal(str(getattr(ledger, "day_equity", "0") or "0"))
    unit = Decimal(str(getattr(ledger, "day_unit", "0") or "0"))
    if equity > 0 and unit > 0:
        return unit / equity * Decimal("100")
    return fallback


def _sizing_equity(live_equity: Decimal, ledger: Any) -> Decimal:
    equity = Decimal(str(getattr(ledger, "day_equity", "0") or "0"))
    if equity > 0:
        return min(live_equity, equity)
    return live_equity


def _live_equity(client: object, wallet: Decimal, positions: list[Any]) -> Decimal | None:
    upnl = _unrealized_usdt(client, positions)
    if upnl is None or not wallet.is_finite():
        return None
    total = wallet + upnl
    if not total.is_finite() or total <= 0:
        return None
    return total


def _unrealized_usdt(client: object, positions: list[Any]) -> Decimal | None:
    cached = getattr(client, "cached_unrealized_usdt", None)
    if callable(cached):
        try:
            raw = cached()
        except Exception:  # noqa: BLE001 — missing equity evidence fails closed
            return None
        if type(raw) is not str:
            return None
        return _plain_decimal(raw)
    if not positions:
        return Decimal("0")
    total = Decimal("0")
    for row in positions:
        raw = getattr(row, "unrealized_pnl", None)
        if raw is None:
            raw = getattr(row, "unRealizedProfit", None)
        if raw is None:
            return None
        parsed = raw if isinstance(raw, Decimal) else _plain_decimal(str(raw))
        if parsed is None:
            return None
        total += parsed
    return total if total.is_finite() else None


def _plain_decimal(text: str) -> Decimal | None:
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _setting_decimal(
    conn: sqlite3.Connection,
    key: str,
    default: Decimal,
    *,
    minimum: Decimal,
    maximum: Decimal,
) -> Decimal | None:
    status, raw = _inert_status(conn, key)
    if status == "error":
        return None
    if status == "missing":
        return default
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not value.is_finite() or value < minimum or value > maximum:
        return None
    return value


def _setting_int(
    conn: sqlite3.Connection,
    key: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
) -> int | None:
    status, raw = _inert_status(conn, key)
    if status == "error":
        return None
    if status == "missing":
        return default
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return None
    if value < minimum or value > maximum:
        return None
    return value


def _apply_policy_invariants(
    conn: sqlite3.Connection,
    *,
    cfg: Mapping[str, Any],
    ledger: Any,
    reasons: list[dict[str, Any]],
) -> None:
    cap_r = _setting_decimal(
        conn,
        "quick_day_loss_cap_r",
        Decimal(str(inert_default("quick_day_loss_cap_r"))),
        minimum=Decimal("0"),
        maximum=Decimal("10"),
    )
    cap_pct = _setting_decimal(
        conn,
        "quick_day_loss_cap_pct",
        Decimal(str(inert_default("quick_day_loss_cap_pct"))),
        minimum=Decimal("0"),
        maximum=Decimal("10"),
    )
    tol = _setting_decimal(
        conn,
        "quick_cap_tol_pct",
        Decimal(str(inert_default("quick_cap_tol_pct"))),
        minimum=Decimal("0"),
        maximum=Decimal("10"),
    )
    concurrent = _setting_int(
        conn,
        "quick_max_concurrent",
        MAX_CONCURRENT_DEFAULT,
        minimum=1,
        maximum=5,
    )
    cost = _setting_decimal(
        conn,
        "quick_cost_notional_per_u",
        Decimal(str(inert_default("quick_cost_notional_per_u"))),
        minimum=Decimal("1"),
        maximum=Decimal("100"),
    )
    horizon = _setting_int(
        conn,
        "quick_funding_horizon_h",
        _inert_int("quick_funding_horizon_h"),
        minimum=0,
        maximum=24,
    )
    funding = _setting_decimal(
        conn,
        "quick_funding_est_bps_per_8h",
        Decimal(str(inert_default("quick_funding_est_bps_per_8h"))),
        minimum=Decimal("0"),
        maximum=Decimal("50"),
    )
    fee = Decimal(str(cfg.get("quick_fee_bps_per_side") or "6"))
    frozen_risk = _frozen_risk_pct(ledger, Decimal("0"))
    current_risk = _current_risk_pct(conn)
    if None in {cap_r, cap_pct, tol, concurrent, cost, horizon, funding} or current_risk is None:
        reasons.append(_reason("policy_invalid", "block", source="quick_policy"))
        return
    failed: list[str] = []
    try:
        settings = load_policy_settings(
            {
                "quick_day_loss_cap_r": str(cap_r),
                "quick_day_loss_cap_pct": str(cap_pct),
                "quick_cap_tol_pct": str(tol),
                "quick_max_concurrent": str(concurrent),
                "quick_cost_notional_per_u": str(cost),
                "quick_funding_horizon_h": str(horizon),
                "quick_funding_est_bps_per_8h": str(funding),
            }
        )
        _cap = cap_u(settings, current_risk)
        _margin = cost_margin_c(settings, fee)
        del _cap, _margin
        for risk in (current_risk, frozen_risk):
            failed.extend(validate_invariants(settings, risk, fee))
    except (InvalidOperation, ValueError, TypeError):
        reasons.append(_reason("policy_invalid", "block", source="quick_policy"))
        return
    if failed:
        reasons.append(
            _reason("policy_invalid", "block", source="quick_policy", value=",".join(dict.fromkeys(failed)))
        )


def expected_payable_funding(
    *,
    notional: Decimal,
    funding_est_bps_per_8h: Decimal,
    funding_horizon_h: int,
) -> Decimal:
    """Expected funding cost. A receipt is not a credit."""
    if notional <= 0 or funding_est_bps_per_8h <= 0 or funding_horizon_h <= 0:
        return Decimal("0")
    return notional * funding_est_bps_per_8h / Decimal("10000") * Decimal(funding_horizon_h) / Decimal("8")


def _proposed_funding(conn: sqlite3.Connection, notional: Decimal, reasons: list[dict[str, Any]]) -> Decimal:
    horizon = _setting_int(
        conn,
        "quick_funding_horizon_h",
        _inert_int("quick_funding_horizon_h"),
        minimum=0,
        maximum=24,
    )
    funding = _setting_decimal(
        conn,
        "quick_funding_est_bps_per_8h",
        Decimal(str(inert_default("quick_funding_est_bps_per_8h"))),
        minimum=Decimal("0"),
        maximum=Decimal("50"),
    )
    if horizon is None or funding is None:
        reasons.append(_reason("policy_invalid", "block", source="quick_funding"))
        return Decimal("0")
    return expected_payable_funding(
        notional=notional,
        funding_est_bps_per_8h=funding,
        funding_horizon_h=horizon,
    )


def _current_risk_pct(conn: sqlite3.Connection) -> Decimal | None:
    if not _table_exists(conn, "assist_quick_settings"):
        return None
    try:
        row = conn.execute("SELECT risk_pct FROM assist_quick_settings WHERE id=1").fetchone()
    except sqlite3.Error:
        raise
    if row is None or row[0] is None:
        return None
    try:
        value = Decimal(str(row[0]))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value < Decimal("0.05") or value > Decimal("2.0"):
        return None
    return value


def _live_streak_limit(conn: sqlite3.Connection, reasons: list[dict[str, Any]] | None = None) -> int | None:
    status, raw = _inert_status(conn, "quick_max_consec_losses")
    if status == "error":
        if reasons is not None:
            reasons.append(_reason("settings_missing", "block", source="quick_max_consec_losses"))
        return None
    if status == "missing":
        return QUICK_MAX_CONSEC_LOSSES_DEFAULT
    try:
        stored = int(str(raw))
    except (TypeError, ValueError):
        stored = None
    if stored is None or stored < 0 or stored > 20:
        if reasons is not None:
            reasons.append(_reason("policy_invalid", "block", source="quick_max_consec_losses", value=raw))
        return None
    return stored


def _effective_streak_limit(live: int, override: int | None) -> int:
    if override is None:
        return live
    wanted = int(override)
    if live == 0:
        return wanted if wanted > 0 else 0
    if wanted <= 0 or wanted > live:
        return live
    return wanted


def _live_review_risk_cap(cfg: Mapping[str, Any], settings: Mapping[str, Any]) -> Decimal:
    quick_cap = Decimal(str(cfg.get("quick_risk_cap_pct") or "1.0"))
    portfolio_cap = portfolio_risk_cap_pct(Decimal(str(settings["risk_pct"])))
    return min(quick_cap, portfolio_cap)


def _effective_review_risk_cap(live: Decimal, override: Decimal | None) -> Decimal:
    if override is None:
        return live
    wanted = Decimal(str(override))
    if wanted > live:
        return live
    return wanted


def _preview_entry_tif(conn: sqlite3.Connection) -> tuple[str, str | None, int | None] | None:
    status, raw = _setting_status(conn, "quick_entry_types")
    if status == "error":
        return None
    types = QUICK_ENTRY_TYPES_DEFAULT if status == "missing" else str(raw).strip().lower()
    parts = {part.strip() for part in types.split(",") if part.strip()}
    if not parts or not parts <= {"market", "limit"}:
        return None
    if "limit" in parts:
        ttl_status, ttl_raw = _setting_status(conn, "quick_limit_ttl_min")
        if ttl_status == "error":
            return None
        if ttl_status == "missing":
            return "LIMIT", "GTD", QUICK_LIMIT_TTL_MIN_DEFAULT
        try:
            ttl = int(str(ttl_raw))
        except (TypeError, ValueError):
            return None
        if ttl < 11 or ttl > 60:
            return None
        return "LIMIT", "GTD", ttl
    return "MARKET", None, None


def _inert_status(conn: sqlite3.Connection, key: str) -> tuple[str, str | None]:
    if not _table_exists(conn, "assist_quick_inert_setting"):
        return "missing", None
    try:
        row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return "error", None
    if row is None:
        return "missing", None
    return "ok", str(row[0])


def _setting_status(conn: sqlite3.Connection, key: str) -> tuple[str, str | None]:
    status, raw = _inert_status(conn, key)
    if status != "missing":
        return status, raw
    if not _table_exists(conn, "assist_quick_config"):
        return "missing", None
    try:
        row = conn.execute("SELECT value FROM assist_quick_config WHERE key=?", (key,)).fetchone()
    except sqlite3.Error:
        return "error", None
    if row is None:
        return "missing", None
    return "ok", str(row[0])


def _read_inert_text(conn: sqlite3.Connection, key: str) -> str | None:
    status, raw = _inert_status(conn, key)
    if status == "error":
        raise sqlite3.Error(key)
    return raw


def _read_inert_int(conn: sqlite3.Connection, key: str) -> int | None:
    raw = _read_inert_text(conn, key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _read_inert_decimal(conn: sqlite3.Connection, key: str) -> Decimal | None:
    raw = _read_inert_text(conn, key)
    if raw is None:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _read_tp2_r(conn: sqlite3.Connection) -> Decimal:
    stored = _read_inert_decimal(conn, "quick_tp2_r")
    return TP2_DEFAULT_R if stored is None else stored


def _symbol_busy(conn: sqlite3.Connection, symbol: str) -> str | None:
    if _table_exists(conn, "assist_quick_trade") and _table_exists(conn, "assist_quick_registration"):
        try:
            row = conn.execute(
                """
                SELECT 1 FROM assist_quick_trade WHERE status='open' AND UPPER(symbol)=?
                UNION
                SELECT 1 FROM assist_quick_registration WHERE status='open' AND UPPER(symbol)=?
                """,
                (symbol, symbol),
            ).fetchone()
            if row is not None:
                return "quick_open"
        except sqlite3.Error:
            return "read_failed"
    if _table_exists(conn, "assist_watch_position"):
        try:
            row = conn.execute(
                "SELECT 1 FROM assist_watch_position WHERE symbol=? AND closed_at_ms IS NULL",
                (symbol,),
            ).fetchone()
            if row is not None:
                return "open_watch"
        except sqlite3.Error:
            return "read_failed"
    if _table_exists(conn, "assist_exec_intent"):
        try:
            row = conn.execute(
                """
                SELECT 1 FROM assist_exec_intent
                WHERE kind='entry' AND UPPER(symbol)=?
                  AND status IN ('preview', 'confirmed', 'unknown', 'recovering')
                """,
                (symbol,),
            ).fetchone()
        except sqlite3.Error:
            return "read_failed"
        if row is not None:
            return "in_flight"
    return None


def _existing_initial_margin(positions: Sequence[Any]) -> Decimal | None:
    total = Decimal("0")
    for pos in positions:
        qty = Decimal(str(getattr(pos, "qty", 0) or 0))
        if qty <= 0:
            continue
        margin = getattr(pos, "position_initial_margin", None)
        if margin is None:
            return None
        total += Decimal(str(margin))
    return total


def path_of(conn: sqlite3.Connection) -> Path:
    for _seq, name, file in conn.execute("PRAGMA database_list"):
        if name == "main" and file:
            return Path(file)
    raise RuntimeError("sqlite connection has no file path")


def _open_explore(main_path: Path) -> sqlite3.Connection | None:
    path = explore_db_path(main_path)
    if not path.is_file():
        return None
    return _open_ro(path)


def _review_scan_snapshot(scan_conn: sqlite3.Connection | None, now_ms: int) -> dict[str, Any]:
    snapshot = _scan_snapshot(scan_conn, now_ms)
    if snapshot is None:
        return {"rows": []}
    return snapshot


def _scan_snapshot(scan_conn: sqlite3.Connection | None, now_ms: int) -> dict[str, Any] | None:
    if (
        scan_conn is None
        or not _table_exists(scan_conn, "scan_run")
        or not _table_exists(scan_conn, "scan_row")
    ):
        return None
    try:
        run = scan_conn.execute(
            """
            SELECT * FROM scan_run
            WHERE finished_ms IS NOT NULL AND status IN ('complete', 'partial')
            ORDER BY finished_ms DESC, run_id DESC LIMIT 1
            """
        ).fetchone()
        if run is None:
            return None
        finished = int(run["finished_ms"])
        age_ms = max(0, now_ms - finished)
        if age_ms > MARKET_SCAN_MAX_AGE_MS:
            return None
        rows = scan_conn.execute(
            "SELECT * FROM scan_row WHERE run_id=? ORDER BY rank_by_volume",
            (run["run_id"],),
        ).fetchall()
    except sqlite3.Error:
        return None
    return {**dict(run), "age_ms": age_ms, "rows": [dict(row) for row in rows]}


def _same_side_risk(
    conn: sqlite3.Connection,
    *,
    side: str,
    positions: list[Any],
    orders: list[dict[str, Any]],
    wallet: Decimal,
    settings: dict[str, Any],
    clock: int,
    ledger: Any,
    reasons: list[dict[str, Any]],
) -> Decimal:
    total = Decimal("0")
    try:
        typed = [pos for pos in positions if isinstance(pos, FuturesPosition)]
        ideas = build_existing_ideas(
            conn,
            positions=typed,
            orders=orders,
            balance=wallet,
            risk_pct=Decimal(str(settings["risk_pct"])),
            now_ms=clock,
            include_sent_held=False,
        )
        for idea in ideas:
            if str(idea.side).lower() == side:
                total += idea.risk_usdt
    except Exception:  # noqa: BLE001
        reasons.append(_reason("account_unavailable", "block", source="build_existing_ideas"))
        return Decimal("0")
    same_risk = dict(getattr(ledger, "same_side_risk", ()))
    total += Decimal(str(same_risk.get(side, "0")))
    return total


def _load_bars(
    conn: sqlite3.Connection,
    scan_conn: sqlite3.Connection | None,
    explore_conn: sqlite3.Connection | None,
    symbol: str,
    now_ms: int,
    explore_members: set[str] | None = None,
) -> tuple[list[list[float]], list[list[float]], list[list[float]], str]:
    source: sqlite3.Connection | None
    members = _explore_symbols(conn) if explore_members is None else explore_members
    if symbol in ASSIST_SYMBOLS:
        source = conn
    elif symbol in members:
        source = explore_conn
    else:
        source = scan_conn
    bars_4h = _closed_tail(source, symbol, "4h", now_ms, SHADOW_BARS)
    bars_1h = _closed_tail(source, symbol, "1h", now_ms, SHADOW_BARS_1H)
    btc_4h = _closed_tail(conn, "BTCUSDT", "4h", now_ms, SHADOW_BARS)
    state = "fresh"
    if not bars_4h:
        state = "missing"
    else:
        last_open = int(bars_4h[-1][0])
        if last_open + INTERVAL_MS["4h"] < now_ms - 2 * INTERVAL_MS["4h"]:
            state = "stale"
    return bars_4h, bars_1h, btc_4h, state


def _closed_tail(
    conn: sqlite3.Connection | None,
    symbol: str,
    timeframe: str,
    now_ms: int,
    limit: int,
) -> list[list[float]]:
    if conn is None or not _table_exists(conn, "market_technicals"):
        return []
    step = INTERVAL_MS[timeframe]
    try:
        rows = conn.execute(
            """
            SELECT timestamp, open, high, low, close, volume
            FROM market_technicals
            WHERE symbol=? AND timeframe=? AND timestamp + ? <= ?
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            (symbol, timeframe, step, now_ms, limit),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [
        [
            float(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            0.0 if row[5] is None else float(row[5]),
        ]
        for row in reversed(rows)
    ]


def _dec(value: object) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None
