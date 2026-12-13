"""Pure reviewer bundle. Same rules as the Trader reference gate.

Staleness uses the bar close time: open time plus one bar. A 4h bar that
opened four to eight hours before ``as_of`` is fresh when its close is inside
``max_stale_bars`` periods.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from jarvise_review.settings_view import (
    review_float,
    review_int,
    review_symbols,
    review_text,
)
from jarvise_trader.settings import TraderSettings

H4_MS = 4 * 3600 * 1000
H1_MS = 3600 * 1000
_STOP_EPS = 1e-12
_NUMBER_KEYS = ("adx", "adx_delta3", "di_gap", "range_pos", "r", "btc")


def close_is_stale(as_of_ms: float, close_time_ms: float, bar_ms: int, max_stale_bars: int) -> bool:
    """True when the close is at least ``max_stale_bars`` periods before ``as_of``."""
    return as_of_ms - close_time_ms >= max_stale_bars * bar_ms


def wilder_atr(rows: Sequence[Sequence[float]], n: int = 14) -> float | None:
    if len(rows) < n + 1:
        return None
    tr: list[float] = []
    for i in range(1, len(rows)):
        high, low, prev_close = rows[i][2], rows[i][3], rows[i - 1][4]
        tr.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    atr = sum(tr[:n]) / n
    for value in tr[n:]:
        atr = (atr * (n - 1) + value) / n
    return atr


def wilder_adx(
    rows: Sequence[Sequence[float]], n: int = 14
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Wilder ADX / +DI / -DI. Index-aligned to ``rows``. None until defined."""
    length = len(rows)
    adx: list[float | None] = [None] * length
    pdi: list[float | None] = [None] * length
    mdi: list[float | None] = [None] * length
    if length < 2 * n + 1:
        return adx, pdi, mdi
    tr = [0.0] * length
    pdm = [0.0] * length
    mdm = [0.0] * length
    for i in range(1, length):
        high, low, prev_close = rows[i][2], rows[i][3], rows[i - 1][4]
        up = high - rows[i - 1][2]
        down = rows[i - 1][3] - low
        tr[i] = max(high - low, abs(high - prev_close), abs(low - prev_close))
        pdm[i] = up if (up > down and up > 0) else 0.0
        mdm[i] = down if (down > up and down > 0) else 0.0
    s_tr = sum(tr[1 : n + 1])
    s_p = sum(pdm[1 : n + 1])
    s_m = sum(mdm[1 : n + 1])
    dx: list[float | None] = [None] * length

    def put(i: int) -> None:
        pdi[i] = 100 * s_p / s_tr if s_tr else 0.0
        mdi[i] = 100 * s_m / s_tr if s_tr else 0.0
        total = (pdi[i] or 0.0) + (mdi[i] or 0.0)
        dx[i] = 100 * abs((pdi[i] or 0.0) - (mdi[i] or 0.0)) / total if total else 0.0

    put(n)
    for i in range(n + 1, length):
        s_tr = s_tr - s_tr / n + tr[i]
        s_p = s_p - s_p / n + pdm[i]
        s_m = s_m - s_m / n + mdm[i]
        put(i)
    defined = [value for value in dx[n : 2 * n] if value is not None]
    a = sum(defined) / n
    adx[2 * n - 1] = a
    for i in range(2 * n, length):
        a = (a * (n - 1) + (dx[i] or 0.0)) / n
        adx[i] = a
    return adx, pdi, mdi


def swings(
    rows: Sequence[Sequence[float]], k: int = 2
) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    """Confirmed fractal pivots. Bar i is confirmed only through ``len - k``."""
    highs: list[tuple[int, float]] = []
    lows: list[tuple[int, float]] = []
    for i in range(k, len(rows) - k):
        high = rows[i][2]
        low = rows[i][3]
        if all(high > rows[i - j][2] and high > rows[i + j][2] for j in range(1, k + 1)):
            highs.append((i, high))
        if all(low < rows[i - j][3] and low < rows[i + j][3] for j in range(1, k + 1)):
            lows.append((i, low))
    return highs, lows


def _r6(value: float | None) -> float | None:
    return None if value is None else round(value, 6)


def range_position_pct(entry: float, low: float, high: float, decimals: int) -> Decimal | None:
    """Percent of the way from ``low`` to ``high``, rounded half up.

    ``1.43`` between ``1.10`` and ``2.10`` is 33 exactly, so it is inside a
    33–67 band. Binary float division of those prices is just under 33.
    """
    span = Decimal(str(high)) - Decimal(str(low))
    if span <= 0:
        return None
    raw = (Decimal(str(entry)) - Decimal(str(low))) / span * Decimal(100)
    quantum = Decimal(1).scaleb(-decimals)
    return raw.quantize(quantum, rounding=ROUND_HALF_UP)


def in_mid_range(position: Decimal | None, low: float, high: float) -> bool:
    if position is None:
        return False
    return Decimal(str(low)) <= position <= Decimal(str(high))


def _numbers(
    adx: float | None = None,
    adx_delta3: float | None = None,
    di_gap: float | None = None,
    range_pos: float | None = None,
    r_value: float | None = None,
    btc: float | None = None,
) -> dict[str, float | None]:
    return {
        "adx": adx,
        "adx_delta3": adx_delta3,
        "di_gap": di_gap,
        "range_pos": range_pos,
        "r": r_value,
        "btc": btc,
    }


def _cannot(card: Mapping[str, Any], missing: list[str]) -> dict[str, Any]:
    return {
        "symbol": card.get("symbol"),
        "side": card.get("side"),
        "entry": card.get("entry"),
        "stop": card.get("stop"),
        "target": card.get("tp", card.get("target")),
        "verdict": "cannot_assess",
        "reasons": list(missing),
        "numbers": _numbers(),
        "failing": [],
        "missing": list(missing),
        "checks": {},
        "computed": {},
    }


def gate_params(settings: TraderSettings | None) -> dict[str, Any]:
    """Numeric gate inputs. Every threshold is a catalog setting."""
    return {
        "adx_period": review_int(settings, "REVIEWER_ADX_PERIOD"),
        "atr_period": review_int(settings, "REVIEWER_ATR_PERIOD"),
        "adx_min": review_float(settings, "REVIEWER_ADX_MIN"),
        "adx_rising_bars": review_int(settings, "REVIEWER_ADX_RISING_BARS"),
        "adx_rising_min": review_float(settings, "REVIEWER_ADX_RISING_MIN_DELTA"),
        "di_gap_min": review_float(settings, "REVIEWER_DI_GAP_MIN"),
        "local_range_bars": review_int(settings, "REVIEWER_LOCAL_RANGE_BARS"),
        "local_range_atr_mult": review_float(settings, "REVIEWER_LOCAL_RANGE_ATR_MULT"),
        "mid_lo": review_float(settings, "REVIEWER_MID_RANGE_PCT_LOW"),
        "mid_hi": review_float(settings, "REVIEWER_MID_RANGE_PCT_HIGH"),
        "opposing_zone_atr": review_float(settings, "REVIEWER_OPPOSING_ZONE_ATR"),
        "stop_buffer_atr": review_float(settings, "REVIEWER_STOP_BUFFER_ATR"),
        "tp_before_edge_atr": review_float(settings, "REVIEWER_TP_BEFORE_EDGE_ATR"),
        "min_r_main": review_float(settings, "REVIEWER_MIN_R_MAIN"),
        "min_r_quick": review_float(settings, "REVIEWER_MIN_R_QUICK"),
        "max_chase_r": review_float(settings, "REVIEWER_MAX_CHASE_R"),
        "btc_check_atr": review_float(settings, "REVIEWER_BTC_CHECK_ATR"),
        "btc_press_atr": review_float(settings, "REVIEWER_BTC_PRESS_ATR_1H"),
        "btc_recent_1h_bars": review_int(settings, "REVIEWER_BTC_PRESS_LOOKBACK_1H"),
        "swing_k": review_int(settings, "REVIEWER_SWING_FRACTAL_K"),
        "zone_lookback_4h": review_int(settings, "REVIEWER_ZONE_LOOKBACK_4H"),
        "btc_res_lookback_4h": review_int(settings, "REVIEWER_BTC_LEVEL_LOOKBACK_4H"),
        "min_4h_bars": review_int(settings, "REVIEWER_MIN_BARS_4H"),
        "min_1h_bars": review_int(settings, "REVIEWER_MIN_BARS_1H"),
        "max_stale_bars": review_int(settings, "REVIEWER_MAX_STALE_BARS"),
        "majors": review_symbols(settings, "REVIEWER_MAJORS_GROUP"),
        "majors_per_side": review_int(settings, "REVIEWER_MAJORS_PER_SIDE"),
        "range_pos_decimals": review_int(settings, "REVIEWER_RANGE_POS_DECIMALS"),
        "range_source": review_text(settings, "REVIEWER_RANGE_SOURCE"),
    }


def _missing_inputs(card: Mapping[str, Any], params: Mapping[str, Any]) -> list[str]:
    missing: list[str] = []
    klines = card.get("klines") or {}
    as_of = card.get("as_of_ms")
    if isinstance(as_of, bool) or not isinstance(as_of, (int, float)):
        return ["as_of_ms"]
    symbol = card["symbol"]
    majors = params["majors"]

    def check(key: str, min_bars: int, step: int) -> None:
        rows = klines.get(key) if isinstance(klines, Mapping) else None
        if not rows or len(rows) < min_bars:
            have = 0 if not rows else len(rows)
            missing.append(f"klines.{key} (need >= {min_bars} closed bars, have {have})")
            return
        last_close = rows[-1][0] + step
        if last_close > as_of:
            missing.append(f"klines.{key} last bar not closed at as_of")
        elif close_is_stale(as_of, last_close, step, int(params["max_stale_bars"])):
            missing.append(f"klines.{key} stale: last closed bar is behind as_of")

    check("symbol_4h", int(params["min_4h_bars"]), H4_MS)
    check("symbol_1h", int(params["min_1h_bars"]), H1_MS)
    if symbol != "BTCUSDT":
        check("btc_4h", int(params["min_4h_bars"]), H4_MS)
        check("btc_1h", int(params["min_1h_bars"]), H1_MS)
    if symbol in majors and card.get("account_snapshot") is None:
        missing.append("account_snapshot (needed for majors mutex)")
    return missing


def build_review_bundle(
    card: Mapping[str, Any],
    settings: TraderSettings | None = None,
    *,
    disable: Sequence[str] = (),
) -> dict[str, Any]:
    """Deterministic bundle for one card. Missing input is ``cannot_assess``."""
    params = gate_params(settings)
    if params["range_source"] != "swing_4h":
        return _cannot(card, ["range_source"])
    missing = _missing_inputs(card, params)
    if missing:
        return _cannot(card, missing)
    klines = card["klines"]
    assert isinstance(klines, Mapping)
    symbol = str(card["symbol"])
    side = str(card["side"])
    symbol_4h = klines["symbol_4h"]
    symbol_1h = klines["symbol_1h"]
    if symbol == "BTCUSDT":
        btc_4h, btc_1h = symbol_4h, symbol_1h
    else:
        btc_4h, btc_1h = klines["btc_4h"], klines["btc_1h"]
    period = int(params["adx_period"])
    adx, plus_di, minus_di = wilder_adx(symbol_4h, period)
    rising_bars = int(params["adx_rising_bars"])
    adx_last = adx[-1]
    adx_prev = adx[-1 - rising_bars]
    if adx_last is None or adx_prev is None:
        return _cannot(card, ["not enough 4h bars for ADX"])
    atr_1h = wilder_atr(symbol_1h, int(params["atr_period"]))
    if atr_1h is None:
        return _cannot(card, ["atr_1h"])
    entry = float(card["entry"])
    stop = float(card["stop"])
    target = float(card["tp"])
    is_short = side == "short"
    adx_now = float(adx_last)
    plus_now = float(plus_di[-1] or 0.0)
    minus_now = float(minus_di[-1] or 0.0)
    delta3 = adx_now - float(adx_prev)
    gap = abs(plus_now - minus_now)
    dominant_ok = (minus_now > plus_now) if is_short else (plus_now > minus_now)
    swing_highs, swing_lows = swings(symbol_4h, int(params["swing_k"]))
    last_i = len(symbol_4h) - 1
    struct_ok = False
    struct_txt = "need >=2 swing highs and >=2 swing lows"
    if len(swing_highs) >= 2 and len(swing_lows) >= 2:
        higher_high = swing_highs[-1][1] > swing_highs[-2][1]
        higher_low = swing_lows[-1][1] > swing_lows[-2][1]
        lower_high = (not higher_high) and swing_highs[-1][1] < swing_highs[-2][1]
        lower_low = (not higher_low) and swing_lows[-1][1] < swing_lows[-2][1]
        struct_ok = (lower_high and lower_low) if is_short else (higher_high and higher_low)
        struct_txt = (
            f"swingH {swing_highs[-2][1]}->{swing_highs[-1][1]}, "
            f"swingL {swing_lows[-2][1]}->{swing_lows[-1][1]}"
        )
    window = symbol_1h[-int(params["local_range_bars"]) :]
    span = max(row[2] for row in window) - min(row[3] for row in window)
    range_high = swing_highs[-1][1] if swing_highs else None
    range_low = swing_lows[-1][1] if swing_lows else None
    range_pos = None
    if range_high is not None and range_low is not None and range_high > range_low:
        range_pos = range_position_pct(entry, range_low, range_high, int(params["range_pos_decimals"]))
    lookback = last_i - int(params["zone_lookback_4h"])
    swing_k = int(params["swing_k"])
    if is_short:
        candidates = [price for i, price in swing_lows if i >= lookback and price < entry]
        edge = max(candidates) if candidates else None
        swing_ext = (
            max([price for _, price in swing_highs[-1:]] + [row[2] for row in symbol_4h[-swing_k:]])
            if swing_highs
            else None
        )
    else:
        candidates = [price for i, price in swing_highs if i >= lookback and price > entry]
        edge = min(candidates) if candidates else None
        swing_ext = (
            min([price for _, price in swing_lows[-1:]] + [row[3] for row in symbol_4h[-swing_k:]])
            if swing_lows
            else None
        )
    buffer = float(params["tp_before_edge_atr"]) * atr_1h
    if edge is None:
        reach_tp = target
    else:
        reach_tp = max(target, edge + buffer) if is_short else min(target, edge - buffer)
    risk = (stop - entry) if is_short else (entry - stop)
    reward = (entry - reach_tp) if is_short else (reach_tp - entry)
    reach_r = reward / risk if risk > 0 else None
    edge_dist = None if edge is None else abs(entry - edge)
    stop_beyond = None if swing_ext is None else ((stop - swing_ext) if is_short else (swing_ext - stop))
    last_close = float(symbol_4h[-1][4])
    if risk > 0:
        chase = ((entry - last_close) if is_short else (last_close - entry)) / risk
    else:
        chase = None
    btc: dict[str, Any] = {"applicable": False}
    btc_block = False
    if symbol != "BTCUSDT":
        atr_btc = wilder_atr(btc_1h, int(params["atr_period"]))
        if atr_btc is None:
            return _cannot(card, ["btc atr_1h"])
        btc_highs, btc_lows = swings(btc_4h, swing_k)
        blast = btc_1h[-1][4]
        zone = float(params["btc_check_atr"]) * atr_btc
        press_zone = float(params["btc_press_atr"]) * atr_btc
        level_from = len(btc_4h) - 1 - int(params["btc_res_lookback_4h"])
        recent = btc_1h[-int(params["btc_recent_1h_bars"]) :]
        if is_short:
            near = [price for i, price in btc_highs if i >= level_from and price >= blast - zone]
            level = min(near) if near else None
        else:
            near = [price for i, price in btc_lows if i >= level_from and price <= blast + zone]
            level = max(near) if near else None
        if level is None:
            touched = False
            rejected = False
        elif is_short:
            touched = any(row[2] >= level - press_zone for row in recent)
            last = btc_1h[-1]
            rejected = bool(touched and last[4] < level - press_zone and last[4] < last[1])
        else:
            touched = any(row[3] <= level + press_zone for row in recent)
            last = btc_1h[-1]
            rejected = bool(touched and last[4] > level + press_zone and last[4] > last[1])
        btc_block = bool(touched and not rejected)
        btc_adx, btc_plus, btc_minus = wilder_adx(btc_4h, period)
        if level is None:
            state = "no_level_nearby"
        elif btc_block:
            state = "pressing_no_rejection"
        elif touched:
            state = "rejected"
        else:
            state = "clear"
        plus_last = btc_plus[-1]
        minus_last = btc_minus[-1]
        btc = {
            "applicable": True,
            "level_4h": _r6(level),
            "btc_close_1h": blast,
            "atr1h": _r6(atr_btc),
            "zone": _r6(zone),
            "press_zone": _r6(press_zone),
            "touched_zone_last_bars": bool(touched),
            "rejection_close": bool(rejected),
            "blocked": btc_block,
            "state": state,
            "btc_adx_4h": _r6(None if btc_adx[-1] is None else float(btc_adx[-1])),
            "btc_4h_di_dir": "up" if (plus_last or 0.0) > (minus_last or 0.0) else "down",
            "btc_1h_last_close_change_pct": _r6(100 * (btc_1h[-1][4] / btc_1h[-4][4] - 1)),
            "mirror_assumption": (not is_short),
        }
    mutex: dict[str, Any] = {"applicable": symbol in params["majors"]}
    mutex_block = False
    if symbol in params["majors"]:
        account = card["account_snapshot"]
        assert isinstance(account, Mapping)
        same = [
            row
            for row in account.get("majors_open_or_pending", [])
            if isinstance(row, Mapping) and row.get("side") == side
        ]
        mutex_block = len(same) >= int(params["majors_per_side"])
        mutex.update(
            same_side_slots_used=len(same),
            blocking=[f"{row['symbol']}:{row['kind']}" for row in same],
            blocked=mutex_block,
        )
    skipped = set(disable)
    checks: dict[str, dict[str, Any]] = {}

    def add(check_id: str, ok: bool, value: object, threshold: str) -> None:
        checks[check_id] = {
            "pass": True if check_id in skipped else bool(ok),
            "value": value,
            "threshold": threshold,
            "skipped": check_id in skipped,
        }

    add("adx_min", adx_now >= float(params["adx_min"]), _r6(adx_now), f">= {params['adx_min']}")
    add(
        "adx_rising",
        delta3 >= float(params["adx_rising_min"]),
        _r6(delta3),
        f">= +{params['adx_rising_min']} over {params['adx_rising_bars']} bars",
    )
    add(
        "di_gap",
        dominant_ok and gap >= float(params["di_gap_min"]),
        {
            "plus_di": _r6(plus_now),
            "minus_di": _r6(minus_now),
            "gap": _r6(gap),
            "dominant_matches_side": dominant_ok,
        },
        f"gap >= {params['di_gap_min']} and dominant DI matches side",
    )
    add("structure", struct_ok, struct_txt, "LH+LL short / HH+HL long on 4h swings")
    add(
        "not_local_range",
        span > float(params["local_range_atr_mult"]) * atr_1h,
        {
            "span_24h1": _r6(span),
            "atr1h": _r6(atr_1h),
            "span_over_atr": _r6(span / atr_1h),
        },
        f"span > {params['local_range_atr_mult']}*ATR1h",
    )
    in_mid = in_mid_range(range_pos, float(params["mid_lo"]), float(params["mid_hi"]))
    range_shown = None if range_pos is None else _r6(float(range_pos))
    add(
        "not_mid_range",
        range_pos is not None and not in_mid,
        range_shown,
        f"range_pos_pct outside [{params['mid_lo']},{params['mid_hi']}]",
    )
    add(
        "opposing_zone_distance",
        edge is None or (edge_dist is not None and edge_dist >= float(params["opposing_zone_atr"]) * atr_1h),
        {
            "edge": edge,
            "dist": _r6(edge_dist),
            "atr_mult": _r6(None if edge is None or edge_dist is None else edge_dist / atr_1h),
        },
        f">= {params['opposing_zone_atr']}*ATR1h from nearest opposing 4h swing",
    )
    add(
        "stop_beyond_swing",
        stop_beyond is not None and stop_beyond >= float(params["stop_buffer_atr"]) * atr_1h - _STOP_EPS,
        {
            "swing_extreme": swing_ext,
            "stop": stop,
            "beyond": _r6(stop_beyond),
            "atr_mult": _r6(None if stop_beyond is None else stop_beyond / atr_1h),
        },
        f">= {params['stop_buffer_atr']}*ATR1h beyond swing extreme",
    )
    add(
        "reachable_r",
        reach_r is not None and reach_r >= float(params["min_r_main"]),
        _r6(reach_r),
        f">= {params['min_r_main']}",
    )
    add(
        "btc_check",
        not btc_block,
        btc.get("state", "n/a"),
        "BTC not pressing 4h level without rejection close",
    )
    add(
        "max_chase",
        chase is not None and chase <= float(params["max_chase_r"]),
        _r6(chase),
        f"<= {params['max_chase_r']}",
    )
    add(
        "majors_mutex",
        not mutex_block,
        mutex.get("blocking", "n/a"),
        f"max {params['majors_per_side']} per side among majors incl. pending",
    )
    failing = [key for key, row in checks.items() if not row["pass"]]
    btc_raw = btc.get("btc_adx_4h") if btc.get("applicable") else None
    btc_number = (
        float(btc_raw) if isinstance(btc_raw, (int, float)) and not isinstance(btc_raw, bool) else None
    )
    computed = {
        "adx_4h": _r6(adx_now),
        "adx_delta3": _r6(delta3),
        "plus_di": _r6(plus_now),
        "minus_di": _r6(minus_now),
        "di_gap": _r6(gap),
        "atr_1h": _r6(atr_1h),
        "range_high": range_high,
        "range_low": range_low,
        "range_pos": range_shown,
        "range_pos_pct": range_shown,
        "range_position_pct": range_shown,
        "local_range_span": _r6(span),
        "opposing_edge": edge,
        "swing_extreme": swing_ext,
        "reachable_tp": _r6(reach_tp),
        "risk": _r6(risk),
        "reward": _r6(reward),
        "reachable_r": _r6(reach_r),
        "chase_r": _r6(chase),
        "max_chase_r": float(params["max_chase_r"]),
        "min_r_quick": float(params["min_r_quick"]),
        "btc": btc,
        "mutex": mutex,
    }
    verdict = "reject" if failing else "pass"
    numbers = _numbers(_r6(adx_now), _r6(delta3), _r6(gap), range_shown, _r6(reach_r), btc_number)
    return {
        "symbol": symbol,
        "side": side,
        "entry": entry,
        "stop": stop,
        "target": target,
        "verdict": verdict,
        "reasons": list(failing),
        "numbers": numbers,
        "failing": failing,
        "missing": [],
        "checks": checks,
        "computed": computed,
    }


def number_keys() -> tuple[str, ...]:
    return _NUMBER_KEYS
