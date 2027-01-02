"""Build Main evaluator inputs and format the display-only tap headline.

I/O lives here. ``evaluate()`` stays a pure function of the returned inputs.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.quick_tags import quick_symbols
from jarvise_assist.sizing import MAX_LEVERAGE
from jarvise_ingest.db import load_latest_analysis
from jarvise_review.evaluator import (
    REASON_MISSING_INPUT,
    VERDICT_NO_TRADE,
    VERDICT_PASS_A,
    VERDICT_PASS_B,
    VERDICT_WAIT,
    EvaluatorInputs,
    EvaluatorResult,
    evaluate,
)
from jarvise_review.evaluator_params import evaluator_thresholds
from jarvise_review.message import _fmt
from jarvise_review.structure_gate import H1_MS, H4_MS, wilder_atr
from jarvise_trader.account_source import liq_fee_rate_for
from jarvise_trader.settings import TraderSettings

# jobs only emits INFO for the jarvise_assist tree.
logger = logging.getLogger("jarvise_assist.evaluator_shadow")

# display-only; spec default; Main has no GTD setting; the 60 min TTL binds unless the next 4h close is less than 60 min away.
MAIN_DISPLAY_GTD_TTL_MIN = 60
_LIVE_QUICK_VENUE = "live"
_UNFILLED_QUICK_STATES = frozenset(
    {"CLAIMED", "WORKING_LIMIT", "ENTRY_ATTEMPTED", "SETTLING", "SETTLE_PENDING"}
)
_FILLED_QUICK_STATES = frozenset({"OPEN", "PROTECTED", "RELEASED_OPEN", "EXITING", "DETACHED", "QUARANTINED"})

_ICT = timezone(timedelta(hours=7))
_DETAIL_MISSING = "🧪 ตัวกรองทดลอง: ประเมินไม่ได้ (อ่านข้อมูลไม่ครบ)"
_TRIAL_LABEL = "ตัวกรองทดลอง — ยังไม่ล็อกการเข้าไม้"
_VERDICT_TH = {
    VERDICT_PASS_A: ("✅", "ผ่าน (เกรด A)"),
    VERDICT_PASS_B: ("✅", "ผ่าน (เกรด B)"),
    VERDICT_WAIT: ("⏳", "รอราคา limit"),
    VERDICT_NO_TRADE: ("⛔", "ยังไม่ควรเข้า"),
}
_REASON_TH = {
    "stale_4h": "แท่ง 4h ไม่อัปเดต",
    "stale_1h": "แท่ง 1h ไม่อัปเดต",
    "flat": "ตลาดไม่มีเทรนด์ (ADX ต่ำ)",
    "structure_counter": "โครงสร้างสวนทาง",
    "stop_inside_swing": "stop ไม่พ้น swing",
    "liq_buffer": "stop ใกล้จุด liq เกินไป",
    "main_sizing_failed": "คำนวณขนาดไม้ไม่ได้",
    "majors_mutex": "ชนไม้ major ฝั่งเดียวกัน",
    "order_infeasible": "ส่งคำสั่งตามเงื่อนไขกระดานไม่ได้",
    "reachable_r": "ที่ว่างก่อนชนแนวไม่พอ",
    "opposing_zone": "ใกล้แนวฝั่งตรงข้าม",
    "mark_chase": "ราคาวิ่งหนีจุดเข้า",
    "mid_range": "อยู่กลางกรอบ",
    "no_feasible_limit_window": "ไม่มีจุด limit ที่ผ่าน",
    "no_structural_anchor_in_window": "ไม่มีแนว swing ให้ตั้ง limit",
    "margin_cap_exceeded_at_max_lev": "margin ไม่พอแม้ใช้ leverage สูงสุด",
    "below_min_notional": "ขนาดไม้ต่ำกว่าขั้นต่ำ",
}


def _clock(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, _ICT).strftime("%H:%M")


def _dec(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    if not number.is_finite():
        return None
    return number


def _bracket_rows(payload: object, symbol: str) -> list[Mapping[str, Any]] | None:
    rows: Sequence[object]
    if isinstance(payload, Mapping):
        rows = (payload,)
    elif isinstance(payload, list):
        rows = payload
    else:
        return None
    wanted = symbol.strip().upper()
    found: list[Mapping[str, Any]] | None = None
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        row_symbol = str(row.get("symbol") or "").upper()
        if row_symbol and row_symbol != wanted:
            continue
        brackets = row.get("brackets")
        if isinstance(brackets, (str, bytes)) or not isinstance(brackets, list) or not brackets:
            return None
        parsed: list[Mapping[str, Any]] = []
        for item in brackets:
            if not isinstance(item, Mapping):
                return None
            parsed.append(item)
        found = parsed
        break
    return found


def maintenance_rate_for_notional(payload: object, *, symbol: str, notional: object) -> Decimal | None:
    """Pick the single bracket with notionalFloor <= notional < notionalCap."""
    card_notional = _dec(notional)
    if card_notional is None:
        return None
    brackets = _bracket_rows(payload, symbol)
    if brackets is None:
        return None
    matched: list[Decimal] = []
    for item in brackets:
        floor = _dec(item.get("notionalFloor"))
        cap = _dec(item.get("notionalCap"))
        rate = _dec(item.get("maintMarginRatio"))
        if floor is None or cap is None or rate is None or rate <= 0:
            return None
        if floor <= card_notional < cap:
            matched.append(rate)
    if len(matched) != 1:
        return None
    return matched[0]


def prefetch_sqlite_facts(conn: sqlite3.Connection | None, symbol: str) -> dict[str, Any]:
    """Read evaluator SQLite inputs on the calling thread."""
    tagged: frozenset[str] | None
    if conn is None:
        tagged = None
    else:
        try:
            tagged = quick_symbols(conn)
        except Exception as exc:  # noqa: BLE001 — missing Quick tables stay unknown
            logger.warning("evaluator quick_symbols failed (%s)", type(exc).__name__)
            tagged = None
    regime: str | None
    try:
        regime = _analyzer_regime(conn, symbol)
    except Exception as exc:  # noqa: BLE001 — optional context; keep the verdict
        logger.warning("evaluator analyzer_regime failed (%s)", type(exc).__name__)
        regime = None
    facts: dict[str, Any] = {"analyzer_regime": regime, "quick_symbols": tagged}
    facts.update(_prefetch_main_membership(conn))
    return facts


def _prefetch_main_membership(conn: sqlite3.Connection | None) -> dict[str, Any]:
    """Snapshot Main membership on the calling thread. The tap worker has no conn."""
    if conn is None:
        return {}
    try:
        from jarvise_assist.main_universe import (
            main_assist_symbols,
            main_universe_read_failed,
            open_watch_keys,
        )

        return {
            "main_symbols": frozenset(main_assist_symbols(conn)),
            "universe_failed": main_universe_read_failed(conn),
            "main_watch_keys": open_watch_keys(conn, in_universe=1),
            "outside_watch_keys": open_watch_keys(conn, in_universe=0),
        }
    except Exception as exc:  # noqa: BLE001 — missing universe stays unknown
        logger.warning("evaluator main universe prefetch failed (%s)", type(exc).__name__)
        return {}


def _covers_main_from_facts(
    symbol: str,
    position_side: str,
    facts: Mapping[str, Any] | None,
) -> bool | None:
    """Return coverage from a prefetch snapshot, or None when the snapshot is missing."""
    if not isinstance(facts, Mapping):
        return None
    symbols = facts.get("main_symbols")
    if not isinstance(symbols, (set, frozenset, tuple, list)):
        return None
    main_symbols = {str(item).upper() for item in symbols}
    if symbol in main_symbols:
        return True
    key = (symbol, position_side)
    main_watch = facts.get("main_watch_keys") or ()
    if key in {(str(item[0]).upper(), str(item[1] or "BOTH")) for item in main_watch}:
        return True
    if facts.get("universe_failed") is True:
        outside = facts.get("outside_watch_keys") or ()
        if key in {(str(item[0]).upper(), str(item[1] or "BOTH")) for item in outside}:
            return False
        return True
    return False


def _verified_quick_positions(positions: object) -> list[tuple[str, str, str, str]] | None:
    if isinstance(positions, (str, bytes)) or not isinstance(positions, Sequence):
        return None
    verified: list[tuple[str, str, str, str]] = []
    for item in positions:
        if not isinstance(item, Mapping):
            return None
        symbol = str(item.get("symbol") or "").strip().upper()
        venue = str(item.get("venue") or "").strip().lower()
        state = str(item.get("state") or "").strip().upper()
        side = str(item.get("side") or "").strip().lower()
        if not symbol or not venue:
            return None
        verified.append((symbol, venue, state, side))
    return verified


def _read_position_risk(futures: Any) -> list[Any] | None:
    reader = getattr(futures, "position_risk", None)
    if not callable(reader):
        return None
    try:
        return list(reader())
    except Exception as exc:  # noqa: BLE001 — keep the verdict if positionRisk is down
        logger.warning("evaluator position_risk failed (%s)", type(exc).__name__)
        return None


def _live_position_sides(rows: list[Any] | None) -> dict[str, list[str]] | None:
    """Group every returned live position by symbol. Main filtering stays later."""
    if rows is None:
        return None
    grouped: dict[str, list[str]] = {}
    for pos in rows:
        symbol = str(getattr(pos, "symbol", "") or "").upper()
        if not symbol:
            continue
        grouped.setdefault(symbol, []).append(str(getattr(pos, "side", "") or "").strip().lower())
    return grouped


def _live_snapshot_symbols(card: Mapping[str, Any]) -> frozenset[str]:
    snapshot = card.get("quick_snapshot")
    if not isinstance(snapshot, Mapping):
        return frozenset()
    verified = _verified_quick_positions(snapshot.get("positions"))
    if not verified:
        return frozenset()
    return frozenset(symbol for symbol, venue, _state, _side in verified if venue == _LIVE_QUICK_VENUE)


def _quick_open_state(
    card: Mapping[str, Any],
    tagged: frozenset[str] | None,
    live_sides: Mapping[str, Sequence[str]] | None,
) -> tuple[int | None, frozenset[str] | None, frozenset[str] | None]:
    """Count confirmed Quick fills. Intent rows alone are not open positions."""
    snapshot = card.get("quick_snapshot")
    if not isinstance(snapshot, Mapping):
        return None, None, None
    if snapshot.get("truncated") is not False:
        return None, None, None
    status = snapshot.get("status")
    if status not in {"flat", "open"}:
        return None, None, None
    verified = _verified_quick_positions(snapshot.get("positions"))
    if verified is None:
        return None, None, None
    if status == "flat":
        if verified:
            return None, None, None
        if tagged is None:
            return None, None, None
        if not tagged:
            return 0, frozenset(), frozenset()
        if live_sides is None:
            return None, None, None
        proven_flat: set[str] = set()
        for symbol in tagged:
            exchange_sides = live_sides.get(symbol, [])
            if len(exchange_sides) != 1:
                return None, None, None
            proven_flat.add(symbol)
        return len(proven_flat), frozenset(proven_flat), frozenset()
    if not verified:
        return None, None, None
    venues = {venue for _symbol, venue, _state, _side in verified}
    if venues != {_LIVE_QUICK_VENUE}:
        return None, None, None
    symbols = frozenset(symbol for symbol, _venue, _state, _side in verified)
    if tagged is None:
        return None, None, None
    if tagged - symbols:
        return None, None, None
    if live_sides is None:
        return None, None, None
    by_symbol: dict[str, list[tuple[str, str]]] = {}
    for symbol, _venue, state, side in verified:
        by_symbol.setdefault(symbol, []).append((state, side))
    proven: set[str] = set()
    unfilled: set[str] = set()
    for symbol, rows in by_symbol.items():
        if len(rows) != 1:
            return None, None, None
        state, side = rows[0]
        if not state or (state not in _UNFILLED_QUICK_STATES and state not in _FILLED_QUICK_STATES):
            return None, None, None
        if state in _UNFILLED_QUICK_STATES:
            unfilled.add(symbol)
            continue
        exchange_sides = live_sides.get(symbol, [])
        if len(exchange_sides) != 1 or not side or side != exchange_sides[0]:
            return None, None, None
        proven.add(symbol)
    return len(proven), frozenset(proven), frozenset(unfilled)


def _main_open_count(
    rows: list[Any] | None,
    *,
    tagged: frozenset[str] | None,
    proven_quick: frozenset[str] | None,
    unfilled_quick: frozenset[str] | None,
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
    sqlite_facts: Mapping[str, Any] | None = None,
) -> int | None:
    if rows is None or tagged is None:
        return None
    count = 0
    for pos in rows:
        symbol = str(getattr(pos, "symbol", "") or "").upper()
        if unfilled_quick is not None and symbol in unfilled_quick:
            count += 1
            continue
        position_side = str(getattr(pos, "position_side", "") or "BOTH")
        if conn is not None:
            from jarvise_assist.main_universe import covers_main_watch

            if not covers_main_watch(conn, symbol, position_side, now_ms=now_ms):
                continue
        else:
            covered = _covers_main_from_facts(symbol, position_side, sqlite_facts)
            if covered is None:
                if symbol not in ASSIST_SYMBOLS:
                    continue
            elif not covered:
                continue
        if proven_quick is not None and symbol in proven_quick:
            continue
        if symbol in tagged:
            if (
                unfilled_quick is not None
                and symbol in unfilled_quick
                and (proven_quick is None or symbol not in proven_quick)
            ):
                count += 1
                continue
            return None
        count += 1
    return count


def _analyzer_regime(conn: sqlite3.Connection | None, symbol: str) -> str | None:
    if conn is None:
        return None
    row = load_latest_analysis(conn, symbol, "4h")
    if row is None:
        return None
    regime = row.get("regime_state")
    if regime is None or str(regime) == "":
        return None
    return str(regime)


def strict_available_balance(rows: object) -> Decimal | None:
    """Read USDT availableBalance only. Missing or non-finite values stay None."""
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        return None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if str(row.get("asset") or "") != "USDT":
            continue
        raw = row.get("availableBalance")
        if raw is None or str(raw).strip() == "":
            return None
        return _dec(raw)
    return None


def _require_key_safe(futures: Any) -> None:
    probe = getattr(futures, "assert_key_safe", None)
    if not callable(probe):
        raise RuntimeError("assert_key_safe missing")
    probe()


def _sizing_payload(sizing: Mapping[str, Any]) -> dict[str, Any]:
    qty = sizing.get("qty")
    leverage = sizing.get("leverage")
    notional = sizing.get("notional")
    out: dict[str, Any] = {}
    if qty is not None:
        out["qty"] = _dec(qty)
    if leverage is not None:
        out["leverage"] = leverage
    if notional is not None:
        out["notional"] = _dec(notional)
    return out


def build_main_inputs(
    *,
    card: Mapping[str, Any],
    bundle: Mapping[str, Any],
    settings: TraderSettings,
    futures: Any,
    sizing: Mapping[str, Any],
    now_ms: int,
    conn: sqlite3.Connection | None = None,
    sqlite_facts: Mapping[str, Any] | None = None,
) -> EvaluatorInputs:
    """Resolve Main evaluator inputs. Missing exchange reads stay None."""
    symbol = str(card["symbol"])
    facts = dict(sqlite_facts) if sqlite_facts is not None else prefetch_sqlite_facts(conn, symbol)
    tagged = facts.get("quick_symbols")
    if tagged is not None and not isinstance(tagged, frozenset):
        tagged = frozenset(str(item).upper() for item in tagged)
    thresholds = evaluator_thresholds(settings)
    sized = _sizing_payload(sizing)
    notional = sized.get("notional")
    if notional is None:
        qty = sized.get("qty")
        entry = _dec(card.get("entry"))
        if qty is not None and entry is not None:
            notional = qty * entry
            sized["notional"] = notional

    _require_key_safe(futures)
    mark_price = _dec(futures.mark_price(symbol))
    book = futures.book_ticker(symbol)
    best_bid = _dec(book.get("bidPrice") if isinstance(book, Mapping) else None)
    best_ask = _dec(book.get("askPrice") if isinstance(book, Mapping) else None)
    filters = futures.symbol_filters(symbol)
    tick = _dec(getattr(filters, "tick_size", None))
    step = _dec(getattr(filters, "step_size", None))
    min_qty = _dec(getattr(filters, "min_qty", None))
    min_notional = _dec(getattr(filters, "min_notional", None))
    balance_reader = getattr(futures, "balance_rows", None)
    available_balance = strict_available_balance(balance_reader()) if callable(balance_reader) else None
    maintenance_rate = maintenance_rate_for_notional(
        futures.leverage_bracket(symbol),
        symbol=symbol,
        notional=notional,
    )
    liq_fee_rate = _dec(liq_fee_rate_for(symbol, settings))
    live_rows = _read_position_risk(futures)
    live_sides = _live_position_sides(live_rows)
    quick_count, proven_quick, unfilled_quick = _quick_open_state(
        card,
        tagged if isinstance(tagged, frozenset) else None,
        live_sides,
    )
    main_count = _main_open_count(
        live_rows,
        tagged=tagged if isinstance(tagged, frozenset) else None,
        proven_quick=proven_quick,
        unfilled_quick=unfilled_quick,
        conn=conn,
        now_ms=now_ms,
        sqlite_facts=facts,
    )
    live_symbols = None if live_sides is None else frozenset(live_sides)
    if quick_count is None and live_symbols is not None and _live_snapshot_symbols(card) & live_symbols:
        main_count = None

    klines = card.get("klines") if isinstance(card.get("klines"), Mapping) else {}
    symbol_4h = klines.get("symbol_4h") if isinstance(klines, Mapping) else None
    symbol_1h = klines.get("symbol_1h") if isinstance(klines, Mapping) else None
    atr_1h = None
    computed = bundle.get("computed") if isinstance(bundle, Mapping) else None
    if isinstance(computed, Mapping):
        raw_atr = computed.get("atr_1h")
        if isinstance(raw_atr, (int, float)) and not isinstance(raw_atr, bool):
            atr_1h = float(raw_atr)
    atr_4h = None
    last_4h_close_ms = None
    last_1h_close_ms = None
    if isinstance(symbol_4h, Sequence) and symbol_4h:
        atr_4h = wilder_atr(symbol_4h, int(thresholds.atr_period))
        last_4h_close_ms = int(symbol_4h[-1][0] + H4_MS)
    if isinstance(symbol_1h, Sequence) and symbol_1h:
        last_1h_close_ms = int(symbol_1h[-1][0] + H1_MS)

    entry = _dec(card.get("entry"))
    stop = _dec(card.get("stop"))
    stop_distance = abs(entry - stop) if entry is not None and stop is not None else None
    fallback_target = _dec(card.get("tp"))

    return EvaluatorInputs(
        mode="main",
        bundle=bundle,
        analyzer_regime=facts.get("analyzer_regime")
        if isinstance(facts.get("analyzer_regime"), str)
        else None,
        mark_price=mark_price,
        best_bid=best_bid,
        best_ask=best_ask,
        tick=tick,
        step=step,
        min_qty=min_qty,
        min_notional=min_notional,
        sizing=sized,
        available_balance=available_balance,
        max_leverage=Decimal(str(MAX_LEVERAGE)),
        maintenance_rate=maintenance_rate,
        liq_fee_rate=liq_fee_rate,
        quick_refusal_codes=(),
        open_counts={
            "quick": quick_count,
            "main": main_count,
        },
        now_ms=now_ms,
        symbol_4h=symbol_4h,
        atr_1h=atr_1h,
        atr_4h=atr_4h,
        last_4h_close_ms=last_4h_close_ms,
        last_1h_close_ms=last_1h_close_ms,
        thresholds=thresholds,
        gtd_ttl_min=MAIN_DISPLAY_GTD_TTL_MIN,
        next_4h_close_ms=(int(now_ms) // H4_MS + 1) * H4_MS,
        stop_distance=stop_distance,
        fallback_target=fallback_target,
    )


def evaluate_main_card(
    *,
    card: Mapping[str, Any],
    bundle: Mapping[str, Any],
    settings: TraderSettings,
    futures: Any,
    sizing: Mapping[str, Any],
    now_ms: int,
    conn: sqlite3.Connection | None = None,
    sqlite_facts: Mapping[str, Any] | None = None,
) -> EvaluatorResult | None:
    """Evaluate one Main card. Never raises."""
    if futures is None:
        return None
    try:
        return evaluate(
            build_main_inputs(
                card=card,
                bundle=bundle,
                settings=settings,
                futures=futures,
                sizing=sizing,
                now_ms=now_ms,
                conn=conn,
                sqlite_facts=sqlite_facts,
            )
        )
    except Exception as exc:  # noqa: BLE001 — never leak signed URLs or credentials
        logger.warning("evaluator main card failed (%s)", type(exc).__name__)
        return None


def format_evaluator_lines(result: EvaluatorResult | None, *, now_ms: int) -> list[str]:
    """Thai display lines for the trial filter. ``now_ms`` is unused; expiry is on the result."""
    del now_ms
    lines: list[str] = []
    missing = result is None or result.reasons == (REASON_MISSING_INPUT,)
    if missing:
        lines.append(_DETAIL_MISSING)
        lines.append(_TRIAL_LABEL)
        return lines

    assert result is not None
    icon, verdict_th = _VERDICT_TH.get(result.verdict, ("⛔", result.verdict))
    headline = f"{icon} ตัวกรองทดลอง: {verdict_th}"
    if result.reasons:
        reasons = ", ".join(_REASON_TH.get(code, code) for code in result.reasons)
        headline = f"{headline} — {reasons}"
    lines.append(headline)
    lines.append(_TRIAL_LABEL)
    suggested = result.suggested_limit
    if result.verdict == VERDICT_WAIT and isinstance(suggested, Mapping):
        expiry_ms = suggested.get("expiry_ms")
        clock = _clock(int(expiry_ms)) if isinstance(expiry_ms, (int, float)) else "n/a"
        lines.append(
            "⏳ limit แนะนำ: เข้า "
            f"{_fmt(suggested.get('entry'))} · SL {_fmt(suggested.get('stop'))} · "
            f"TP {_fmt(suggested.get('target'))} · หมดอายุ {clock} ICT"
        )
    total = result.score.get("total") if isinstance(result.score, Mapping) else None
    if isinstance(total, (int, float)) and not isinstance(total, bool):
        lines.append(f"คุณภาพ {float(total):.0f}/100")
    if "combined_open_cap" in result.display_reasons:
        lines.append("ℹ️ เปิดไม้รวมครบ 2 แล้ว (แสดงผลเท่านั้น)")
    return lines


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


def log_shadow(
    *,
    surface: str,
    ref_id: str,
    symbol: str,
    side: str,
    result: EvaluatorResult | None,
) -> None:
    """One shadow line. No DB write."""
    suggested: dict[str, Any] | None = None
    if result is not None and isinstance(result.suggested_limit, Mapping):
        suggested = {
            "entry": _jsonable(result.suggested_limit.get("entry")),
            "stop": _jsonable(result.suggested_limit.get("stop")),
            "target": _jsonable(result.suggested_limit.get("target")),
            "expiry_ms": result.suggested_limit.get("expiry_ms"),
        }
    payload = {
        "analyzer_regime": None if result is None else result.analyzer_regime,
        "display_reasons": [] if result is None else list(result.display_reasons),
        "reasons": [] if result is None else list(result.reasons),
        "ref_id": ref_id,
        "room_state": None if result is None else result.room_state,
        "score_total": None if result is None else result.score.get("total"),
        "side": side,
        "structure_state": None if result is None else result.structure_state,
        "suggested_limit": suggested,
        "surface": surface,
        "symbol": symbol,
        "verdict": None if result is None else result.verdict,
    }
    if result is not None and REASON_MISSING_INPUT in result.reasons:
        payload["missing_inputs"] = sorted(result.missing_inputs)
    logger.info("evaluator_shadow %s", json.dumps(payload, sort_keys=True, default=str))
