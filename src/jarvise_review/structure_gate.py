"""Shared 4h structure-gate math used by the reviewer bundle and Quick shadow.

Copied from the production reviewer bundle. Tests must not import the fixture
gate. Closed candles only; callers supply already-closed rows.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

H4_MS = 4 * 3600 * 1000
H1_MS = 3600 * 1000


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


def reachable_r_from_limit(
    *,
    side: str,
    limit: float,
    stop: float,
    symbol_4h: Sequence[Sequence[float]],
    swing_k: int = 2,
    zone_lookback_4h: int = 120,
    atr_1h: float | None = None,
    tp_before_edge_atr: float = 0.25,
    fallback_target: float | None = None,
) -> float | None:
    """Room from the tick-rounded limit to the opposing 4h swing, in stop R."""
    risk = (stop - limit) if side == "short" else (limit - stop)
    if risk <= 0:
        return None
    swing_highs, swing_lows = swings(symbol_4h, swing_k)
    last_i = len(symbol_4h) - 1
    lookback = last_i - zone_lookback_4h
    if side == "short":
        candidates = [price for i, price in swing_lows if i >= lookback and price < limit]
        edge = max(candidates) if candidates else None
    else:
        candidates = [price for i, price in swing_highs if i >= lookback and price > limit]
        edge = min(candidates) if candidates else None
    if edge is not None and atr_1h is None:
        return None
    buffer = 0.0 if atr_1h is None else tp_before_edge_atr * atr_1h
    if edge is None:
        target = fallback_target
        if target is None:
            return None
        reach_tp = target
    elif side == "short":
        reach_tp = edge + buffer if fallback_target is None else max(fallback_target, edge + buffer)
    else:
        reach_tp = edge - buffer if fallback_target is None else min(fallback_target, edge - buffer)
    reward = (limit - reach_tp) if side == "short" else (reach_tp - limit)
    return reward / risk


def shadow_structure_gate(
    *,
    side: str,
    limit: float,
    stop: float,
    tp2: float | None,
    symbol_4h: Sequence[Sequence[float]],
    btc_4h: Sequence[Sequence[float]] | None,
    symbol_1h: Sequence[Sequence[float]] | None = None,
    adx_min: float = 25.0,
    di_gap_min: float = 5.0,
    adx_period: int = 14,
) -> dict[str, Any]:
    """Shadow diagnostics for one Quick candidate. Missing bars are unavailable."""
    result: dict[str, Any] = {
        "status": "unavailable",
        "adx_4h": None,
        "di_gap": None,
        "adx_pass": False,
        "di_gap_pass": False,
        "btc_filter": "unavailable",
        "btc_pass": False,
        "reachable_r": None,
        "pass_1r": False,
        "pass_1_5r": False,
        "would_drop": False,
        "unavailable": True,
    }
    if len(symbol_4h) < 2 * adx_period + 1:
        return result
    adx, plus_di, minus_di = wilder_adx(symbol_4h, adx_period)
    if adx[-1] is None or plus_di[-1] is None or minus_di[-1] is None:
        return result
    adx_now = float(adx[-1])
    plus_now = float(plus_di[-1] or 0.0)
    minus_now = float(minus_di[-1] or 0.0)
    gap = abs(plus_now - minus_now)
    dominant_ok = (minus_now > plus_now) if side == "short" else (plus_now > minus_now)
    atr_1h = wilder_atr(symbol_1h, adx_period) if symbol_1h else None
    if atr_1h is None:
        return result
    reach = reachable_r_from_limit(
        side=side,
        limit=limit,
        stop=stop,
        symbol_4h=symbol_4h,
        atr_1h=atr_1h,
        fallback_target=tp2,
    )
    btc_state = "n/a"
    btc_pass = True
    if btc_4h is None:
        btc_state = "unavailable"
        btc_pass = False
    elif len(btc_4h) >= 2 * adx_period + 1:
        btc_adx, btc_plus, btc_minus = wilder_adx(btc_4h, adx_period)
        plus_last = btc_plus[-1]
        minus_last = btc_minus[-1]
        btc_dir_up = (plus_last or 0.0) > (minus_last or 0.0)
        aligned = (not btc_dir_up) if side == "short" else btc_dir_up
        btc_state = "aligned" if aligned else "against"
        btc_pass = aligned and btc_adx[-1] is not None
    else:
        btc_state = "unavailable"
        btc_pass = False
    adx_pass = adx_now >= adx_min
    di_pass = dominant_ok and gap >= di_gap_min
    pass_1r = reach is not None and reach >= 1.0
    pass_15 = reach is not None and reach >= 1.5
    unavailable = btc_state == "unavailable" or reach is None
    if unavailable:
        return result
    would_drop = (not adx_pass) or (not di_pass) or (not btc_pass) or (not pass_15)
    result.update(
        {
            "status": "ok",
            "adx_4h": round(adx_now, 6),
            "di_gap": round(gap, 6),
            "adx_pass": adx_pass,
            "di_gap_pass": di_pass,
            "btc_filter": btc_state,
            "btc_pass": btc_pass,
            "reachable_r": None if reach is None else round(reach, 6),
            "pass_1r": pass_1r,
            "pass_1_5r": pass_15,
            "would_drop": would_drop,
            "unavailable": False,
        }
    )
    return result
