"""Explainable confidence ladder — mirrors ``engine.analyze_snapshot`` without changing scores.

Pure function: same inputs → same ``total`` as ``confidence_score``. Thai step labels for
the owner-facing SPA. Do not import LLM / network here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from jarvise_analyze.settings import (
    _UNSET,
    AnalyzerSettings,
    _Omitted,
    resolve_analyzer_settings,
    resolve_confidence_threshold,
)

# Matches auto-decide / recommendation card "approve without doctrine" gate.
DOCTRINE_FREE_APPROVE = 0.70


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _bound(value: float) -> str:
    if math.isfinite(value) and value == math.trunc(value) and abs(value) < 1e15:
        return str(int(value))
    return format(value, "g")


def _paren(delta: float) -> str:
    """Parenthetical delta. Negative uses U+2212 so default labels stay put."""
    if delta < 0:
        return f"(−{abs(delta):.2f})"
    return f"(+{delta:.2f})"


def _rsi_conflicts(
    bullish: bool,
    bearish: bool,
    rsi: float | None,
    settings: AnalyzerSettings,
) -> bool:
    if rsi is None:
        return False
    if bullish and rsi < settings.conf_rsi_conflict_long:
        return True
    if bearish and rsi > settings.conf_rsi_conflict_short:
        return True
    return False


def _trend_steps(
    rsi: float | None,
    *,
    side: str,
    settings: AnalyzerSettings,
) -> tuple[float, list[dict[str, Any]]]:
    """Mirror ``engine._trend_confidence`` with labelled steps. Returns (base_after_rsi, steps)."""
    base = settings.conf_base
    steps: list[dict[str, Any]] = [
        {
            "label": f"ฐาน {'trend_up' if side == 'long' else 'trend_down'}",
            "delta": base,
        }
    ]
    conf = base
    if rsi is None:
        steps.append({"label": "RSI ไม่พร้อม — ไม่ปรับ", "delta": 0.0})
        return conf, steps
    if side == "long":
        if settings.conf_rsi_long_lo <= rsi <= settings.conf_rsi_long_hi:
            conf += settings.conf_rsi_bonus
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} อยู่ในโซน {_bound(settings.conf_rsi_long_lo)}–"
                        f"{_bound(settings.conf_rsi_long_hi)} {_paren(settings.conf_rsi_bonus)}"
                    ),
                    "delta": settings.conf_rsi_bonus,
                }
            )
        elif rsi < settings.conf_rsi_long_os:
            conf -= settings.conf_rsi_penalty
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} เย็นจัด (<{_bound(settings.conf_rsi_long_os)}) "
                        f"{_paren(-settings.conf_rsi_penalty)}"
                    ),
                    "delta": -settings.conf_rsi_penalty,
                }
            )
        elif rsi > settings.conf_rsi_long_ob:
            conf -= settings.conf_rsi_extreme
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} ร้อนแรง (>{_bound(settings.conf_rsi_long_ob)}) "
                        f"{_paren(-settings.conf_rsi_extreme)}"
                    ),
                    "delta": -settings.conf_rsi_extreme,
                }
            )
        else:
            steps.append(
                {
                    "label": f"RSI {rsi:.0f} นอกโซนปรับ — ไม่ปรับ",
                    "delta": 0.0,
                }
            )
    else:
        if settings.conf_rsi_short_lo <= rsi <= settings.conf_rsi_short_hi:
            conf += settings.conf_rsi_bonus
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} อยู่ในโซน {_bound(settings.conf_rsi_short_lo)}–"
                        f"{_bound(settings.conf_rsi_short_hi)} {_paren(settings.conf_rsi_bonus)}"
                    ),
                    "delta": settings.conf_rsi_bonus,
                }
            )
        elif rsi > settings.conf_rsi_short_ob:
            conf -= settings.conf_rsi_penalty
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} ร้อนแรง (>{_bound(settings.conf_rsi_short_ob)}) "
                        f"{_paren(-settings.conf_rsi_penalty)}"
                    ),
                    "delta": -settings.conf_rsi_penalty,
                }
            )
        elif rsi < settings.conf_rsi_short_os:
            conf -= settings.conf_rsi_extreme
            steps.append(
                {
                    "label": (
                        f"RSI {rsi:.0f} เย็นจัด (<{_bound(settings.conf_rsi_short_os)}) "
                        f"{_paren(-settings.conf_rsi_extreme)}"
                    ),
                    "delta": -settings.conf_rsi_extreme,
                }
            )
        else:
            steps.append(
                {
                    "label": f"RSI {rsi:.0f} นอกโซนปรับ — ไม่ปรับ",
                    "delta": 0.0,
                }
            )
    return max(settings.conf_min, min(settings.conf_max, conf)), steps


def _fixed(
    *,
    regime: str,
    side: str,
    total: float,
    label: str,
    threshold: float | None,
    insufficient: bool = False,
) -> dict[str, Any]:
    return {
        "regime": regime,
        "side": side,
        "base": total,
        "steps": [{"label": label, "delta": total}],
        "total": round(total, 4),
        "gates": {
            "flat_below": threshold,
            "doctrine_free_approve": DOCTRINE_FREE_APPROVE,
        },
        "insufficient": insufficient,
    }


def confidence_breakdown(
    candle: Mapping[str, Any],
    *,
    confidence_threshold: float | None | _Omitted = _UNSET,
    settings: AnalyzerSettings | None = None,
) -> dict[str, Any]:
    """Return a step ladder whose ``total`` matches ``analyze_snapshot`` confidence_score.

    Omitted ``confidence_threshold`` uses ``settings`` (default 0.55). An
    explicit ``None`` is stored on ``gates.flat_below`` and is not replaced
    with the default. This ladder does not compare the score to the threshold.
    """
    cfg = resolve_analyzer_settings(settings)
    threshold = resolve_confidence_threshold(cfg, confidence_threshold)
    close = _num(candle.get("close"))
    atr = _num(candle.get("atr_14"))
    rsi = _num(candle.get("rsi_14"))
    ema20 = _num(candle.get("ema_20"))
    ema200 = _num(candle.get("ema_200"))

    if close is None or atr is None or ema20 is None or ema200 is None or close <= 0:
        return _fixed(
            regime="chaotic",
            side="flat",
            total=cfg.conf_insufficient,
            label="ข้อมูลไม่ครบ (warm-up / missing) — stay flat",
            threshold=threshold,
            insufficient=True,
        )

    atr_pct = atr / close
    ema_gap_pct = abs(ema20 - ema200) / close
    bullish_stack = ema20 > ema200
    bearish_stack = ema20 < ema200

    if atr_pct >= cfg.chaotic_atr_pct and _rsi_conflicts(bullish_stack, bearish_stack, rsi, cfg):
        return _fixed(
            regime="chaotic",
            side="flat",
            total=cfg.conf_chaotic,
            label=f"Chaotic: ATR {atr_pct:.1%} + momentum conflict vs EMA stack",
            threshold=threshold,
        )

    if ema_gap_pct < cfg.range_ema_pct:
        return _fixed(
            regime="range",
            side="flat",
            total=cfg.conf_range,
            label=f"Range: EMA gap {ema_gap_pct:.2%} ของราคา — ไม่มีทิศชัด",
            threshold=threshold,
        )

    if bullish_stack:
        conf, steps = _trend_steps(rsi, side="long", settings=cfg)
        if close < ema20:
            conf = max(cfg.conf_min, conf - cfg.conf_ema20_penalty)
            steps.append(
                {
                    "label": f"ราคาปิดต่ำกว่า EMA20 {_paren(-cfg.conf_ema20_penalty)}",
                    "delta": -cfg.conf_ema20_penalty,
                }
            )
        else:
            steps.append(
                {
                    "label": "ราคาปิดอยู่เหนือหรือเท่า EMA20 — ไม่หัก",
                    "delta": 0.0,
                }
            )
        return {
            "regime": "trend_up",
            "side": "long",
            "base": cfg.conf_base,
            "steps": steps,
            "total": round(conf, 4),
            "gates": {
                "flat_below": threshold,
                "doctrine_free_approve": DOCTRINE_FREE_APPROVE,
            },
            "insufficient": False,
        }

    if bearish_stack:
        conf, steps = _trend_steps(rsi, side="short", settings=cfg)
        if close > ema20:
            conf = max(cfg.conf_min, conf - cfg.conf_ema20_penalty)
            steps.append(
                {
                    "label": f"ราคาปิดสูงกว่า EMA20 {_paren(-cfg.conf_ema20_penalty)}",
                    "delta": -cfg.conf_ema20_penalty,
                }
            )
        else:
            steps.append(
                {
                    "label": "ราคาปิดอยู่ใต้หรือเท่า EMA20 — ไม่หัก",
                    "delta": 0.0,
                }
            )
        return {
            "regime": "trend_down",
            "side": "short",
            "base": cfg.conf_base,
            "steps": steps,
            "total": round(conf, 4),
            "gates": {
                "flat_below": threshold,
                "doctrine_free_approve": DOCTRINE_FREE_APPROVE,
            },
            "insufficient": False,
        }

    return _fixed(
        regime="range",
        side="flat",
        total=cfg.conf_no_stack,
        label="ไม่มี EMA stack ชัด — treat as range / flat",
        threshold=threshold,
    )
