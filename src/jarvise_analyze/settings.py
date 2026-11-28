"""Analyzer settings. Defaults match the e9b5d70 literals. No database source.

Precedence for ``analyze_snapshot`` / ``analyze_mtf`` / ``confidence_breakdown``:
an omitted ``confidence_threshold`` uses the ``settings`` argument, then env,
then the code default. The CLI ``--confidence-threshold`` always passes a
float, and that explicit float wins over ``settings``. An explicit ``None`` is
not an omission: snapshot and MTF pass it into the legacy comparison (TypeError
on a long or short lean; no comparison when the lean is flat). The loader
reads environment variables at call time and fills anything unset from the
code default.

``JARVISE_ANALYZE_MTF`` and ``JARVISE_ANALYZE_HTF`` keep the historical parsers
and are still read at call time by ``mtf_enabled`` / ``htf_timeframe``.

Cross-layer keys have fields and no env override in this PR (wired in the
sizing/stop PR): CONFIDENCE_THRESHOLD, ATR_STOP_MULT, BASE_SIZE_PCT, MAX_SIZE_PCT.
The module-level names in ``engine.py`` stay bound to the code defaults.
Jobs and web forward every analyzer-local env name with an empty compose
default, so a blank host value stays unset and the loader keeps the code
default. Those cross-layer keys are not forwarded.

Each RSI side must be OS <= LO <= HI <= OB. An invalid side restores that
side's four code defaults. CONF_MIN > CONF_MAX (or a non-finite end) restores
both. Conflict RSI values must be finite and inside 0..100.

``CONF_RSI_CONFLICT_LONG`` / ``CONF_RSI_CONFLICT_SHORT`` default to 30 / 70, the
same numbers as ``CONF_RSI_LONG_OS`` / ``CONF_RSI_SHORT_OB``, and stay separate
keys so the chaotic-conflict predicate and the trend-confidence penalty can
move independently later. The EMA20 penalty floor is ``CONF_MIN`` (0.05), the
same literal as the trend-confidence clamp.

Plan-table omissions filled from code: CONF_INSUFFICIENT 0.1, CONF_CHAOTIC 0.25,
CONF_RANGE 0.4, CONF_NO_STACK 0.35. Shared keys match the plan (plan 0.10 is
code 0.1). EMA20 / EMA200 / RSI14 / ATR14 periods are ingest columns, not settings.

| key | default | env |
| --- | --- | --- |
| CONFIDENCE_THRESHOLD | 0.55 | none in PR1 |
| ATR_STOP_MULT | 1.5 | none in PR1 |
| RANGE_EMA_PCT | 0.015 | JARVISE_ANALYZE_RANGE_EMA_PCT |
| CHAOTIC_ATR_PCT | 0.05 | JARVISE_ANALYZE_CHAOTIC_ATR_PCT |
| HTF_ENABLED | true | JARVISE_ANALYZE_MTF |
| HTF_TF | 1d | JARVISE_ANALYZE_HTF |
| CONF_BASE | 0.6 | JARVISE_ANALYZE_CONF_BASE |
| CONF_RSI_BONUS | 0.15 | JARVISE_ANALYZE_CONF_RSI_BONUS |
| CONF_RSI_PENALTY | 0.35 | JARVISE_ANALYZE_CONF_RSI_PENALTY |
| CONF_RSI_EXTREME | 0.1 | JARVISE_ANALYZE_CONF_RSI_EXTREME |
| CONF_EMA20_PENALTY | 0.1 | JARVISE_ANALYZE_CONF_EMA20_PENALTY |
| CONF_MIN | 0.05 | JARVISE_ANALYZE_CONF_MIN |
| CONF_MAX | 0.95 | JARVISE_ANALYZE_CONF_MAX |
| CONF_RSI_LONG_LO / HI | 45 / 70 | JARVISE_ANALYZE_CONF_RSI_LONG_LO / HI |
| CONF_RSI_SHORT_LO / HI | 30 / 55 | JARVISE_ANALYZE_CONF_RSI_SHORT_LO / HI |
| CONF_RSI_LONG_OS | 30 | JARVISE_ANALYZE_CONF_RSI_LONG_OS |
| CONF_RSI_SHORT_OB | 70 | JARVISE_ANALYZE_CONF_RSI_SHORT_OB |
| CONF_RSI_LONG_OB | 75 | JARVISE_ANALYZE_CONF_RSI_LONG_OB |
| CONF_RSI_SHORT_OS | 25 | JARVISE_ANALYZE_CONF_RSI_SHORT_OS |
| CONF_RSI_CONFLICT_LONG | 30 | JARVISE_ANALYZE_CONF_RSI_CONFLICT_LONG |
| CONF_RSI_CONFLICT_SHORT | 70 | JARVISE_ANALYZE_CONF_RSI_CONFLICT_SHORT |
| CONF_INSUFFICIENT | 0.1 | JARVISE_ANALYZE_CONF_INSUFFICIENT |
| CONF_CHAOTIC | 0.25 | JARVISE_ANALYZE_CONF_CHAOTIC |
| CONF_RANGE | 0.4 | JARVISE_ANALYZE_CONF_RANGE |
| CONF_NO_STACK | 0.35 | JARVISE_ANALYZE_CONF_NO_STACK |
| BASE_SIZE_PCT | 1.5 | none in PR1 |
| MAX_SIZE_PCT | 2.0 | none in PR1 |
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final, NamedTuple

logger = logging.getLogger(__name__)

_WARNED: set[str] = set()
_TRUE = frozenset({"1", "true", "yes", "on"})

_LONG_RSI_FIELDS = (
    "conf_rsi_long_os",
    "conf_rsi_long_lo",
    "conf_rsi_long_hi",
    "conf_rsi_long_ob",
)
_SHORT_RSI_FIELDS = (
    "conf_rsi_short_os",
    "conf_rsi_short_lo",
    "conf_rsi_short_hi",
    "conf_rsi_short_ob",
)


class _Omitted:
    """Sentinel for an omitted confidence_threshold. Distinct from None."""


_UNSET: Final[_Omitted] = _Omitted()

MTF_ENV = "JARVISE_ANALYZE_MTF"
HTF_ENV = "JARVISE_ANALYZE_HTF"


class _FloatEnv(NamedTuple):
    field: str
    env_name: str
    lo: float
    hi: float


# Analyzer-local keys only. Cross-layer stop/size/floor keys are absent on purpose.
FLOAT_ENV_SPECS: tuple[_FloatEnv, ...] = (
    _FloatEnv("range_ema_pct", "JARVISE_ANALYZE_RANGE_EMA_PCT", 0.0, 1.0),
    _FloatEnv("chaotic_atr_pct", "JARVISE_ANALYZE_CHAOTIC_ATR_PCT", 0.0, 5.0),
    _FloatEnv("conf_base", "JARVISE_ANALYZE_CONF_BASE", 0.0, 1.0),
    _FloatEnv("conf_rsi_bonus", "JARVISE_ANALYZE_CONF_RSI_BONUS", 0.0, 1.0),
    _FloatEnv("conf_rsi_penalty", "JARVISE_ANALYZE_CONF_RSI_PENALTY", 0.0, 1.0),
    _FloatEnv("conf_rsi_extreme", "JARVISE_ANALYZE_CONF_RSI_EXTREME", 0.0, 1.0),
    _FloatEnv("conf_ema20_penalty", "JARVISE_ANALYZE_CONF_EMA20_PENALTY", 0.0, 1.0),
    _FloatEnv("conf_min", "JARVISE_ANALYZE_CONF_MIN", 0.0, 1.0),
    _FloatEnv("conf_max", "JARVISE_ANALYZE_CONF_MAX", 0.0, 1.0),
    _FloatEnv("conf_rsi_long_lo", "JARVISE_ANALYZE_CONF_RSI_LONG_LO", 0.0, 100.0),
    _FloatEnv("conf_rsi_long_hi", "JARVISE_ANALYZE_CONF_RSI_LONG_HI", 0.0, 100.0),
    _FloatEnv("conf_rsi_short_lo", "JARVISE_ANALYZE_CONF_RSI_SHORT_LO", 0.0, 100.0),
    _FloatEnv("conf_rsi_short_hi", "JARVISE_ANALYZE_CONF_RSI_SHORT_HI", 0.0, 100.0),
    _FloatEnv("conf_rsi_long_os", "JARVISE_ANALYZE_CONF_RSI_LONG_OS", 0.0, 100.0),
    _FloatEnv("conf_rsi_short_ob", "JARVISE_ANALYZE_CONF_RSI_SHORT_OB", 0.0, 100.0),
    _FloatEnv("conf_rsi_long_ob", "JARVISE_ANALYZE_CONF_RSI_LONG_OB", 0.0, 100.0),
    _FloatEnv("conf_rsi_short_os", "JARVISE_ANALYZE_CONF_RSI_SHORT_OS", 0.0, 100.0),
    _FloatEnv("conf_rsi_conflict_long", "JARVISE_ANALYZE_CONF_RSI_CONFLICT_LONG", 0.0, 100.0),
    _FloatEnv("conf_rsi_conflict_short", "JARVISE_ANALYZE_CONF_RSI_CONFLICT_SHORT", 0.0, 100.0),
    _FloatEnv("conf_insufficient", "JARVISE_ANALYZE_CONF_INSUFFICIENT", 0.0, 1.0),
    _FloatEnv("conf_chaotic", "JARVISE_ANALYZE_CONF_CHAOTIC", 0.0, 1.0),
    _FloatEnv("conf_range", "JARVISE_ANALYZE_CONF_RANGE", 0.0, 1.0),
    _FloatEnv("conf_no_stack", "JARVISE_ANALYZE_CONF_NO_STACK", 0.0, 1.0),
)

UNWIRED_ENV_NAMES: tuple[str, ...] = (
    "JARVISE_ANALYZE_CONFIDENCE_THRESHOLD",
    "JARVISE_ANALYZE_ATR_STOP_MULT",
    "JARVISE_ANALYZE_BASE_SIZE_PCT",
    "JARVISE_ANALYZE_MAX_SIZE_PCT",
)

ANALYZER_ENV_NAMES: tuple[str, ...] = (
    tuple(spec.env_name for spec in FLOAT_ENV_SPECS) + UNWIRED_ENV_NAMES + (MTF_ENV, HTF_ENV)
)


@dataclass(frozen=True, slots=True)
class AnalyzerSettings:
    """One frozen snapshot of analyzer thresholds.

    ``htf_enabled`` / ``htf_tf`` record the MTF env parse. ``analyze_mtf`` does
    not consult them: callers still branch on ``mtf_enabled()`` before calling it,
    and replay ``--mtf`` still ignores ``JARVISE_ANALYZE_MTF``.
    """

    confidence_threshold: float = 0.55
    atr_stop_mult: float = 1.5
    range_ema_pct: float = 0.015
    chaotic_atr_pct: float = 0.05
    htf_enabled: bool = True
    htf_tf: str = "1d"
    conf_base: float = 0.6
    conf_rsi_bonus: float = 0.15
    conf_rsi_penalty: float = 0.35
    conf_rsi_extreme: float = 0.1
    conf_ema20_penalty: float = 0.1
    conf_min: float = 0.05
    conf_max: float = 0.95
    conf_rsi_long_lo: float = 45.0
    conf_rsi_long_hi: float = 70.0
    conf_rsi_short_lo: float = 30.0
    conf_rsi_short_hi: float = 55.0
    conf_rsi_long_os: float = 30.0
    conf_rsi_short_ob: float = 70.0
    conf_rsi_long_ob: float = 75.0
    conf_rsi_short_os: float = 25.0
    conf_rsi_conflict_long: float = 30.0
    conf_rsi_conflict_short: float = 70.0
    conf_insufficient: float = 0.1
    conf_chaotic: float = 0.25
    conf_range: float = 0.4
    conf_no_stack: float = 0.35
    base_size_pct: float = 1.5
    max_size_pct: float = 2.0

    def __post_init__(self) -> None:
        for name, value in _sanity_fixes(self).items():
            object.__setattr__(self, name, value)


def _field_default(name: str) -> float:
    default = AnalyzerSettings.__dataclass_fields__[name].default
    if not isinstance(default, float):
        raise TypeError(name)
    return default


def _ordered(values: tuple[float, ...]) -> bool:
    if any(not math.isfinite(value) for value in values):
        return False
    return all(values[index] <= values[index + 1] for index in range(len(values) - 1))


def _conflict_ok(value: float) -> bool:
    return math.isfinite(value) and 0.0 <= value <= 100.0


def _sanity_fixes(cfg: AnalyzerSettings) -> dict[str, float]:
    """Restore code defaults for an invalid clamp, RSI side, or conflict bound.

    A bad RSI side restores all four of that side. Defaults themselves are
    ordered, so constructing ``AnalyzerSettings()`` does not warn or rewrite.
    """
    fixes: dict[str, float] = {}
    if not math.isfinite(cfg.conf_min) or not math.isfinite(cfg.conf_max) or cfg.conf_min > cfg.conf_max:
        conf_min = _field_default("conf_min")
        conf_max = _field_default("conf_max")
        _warn_once(
            "pair:conf_min:conf_max",
            "CONF_MIN (%s) > CONF_MAX (%s); using defaults %s and %s",
            cfg.conf_min,
            cfg.conf_max,
            conf_min,
            conf_max,
        )
        fixes["conf_min"] = conf_min
        fixes["conf_max"] = conf_max
    for token, label, names in (
        ("group:conf_rsi_long", "CONF_RSI_LONG", _LONG_RSI_FIELDS),
        ("group:conf_rsi_short", "CONF_RSI_SHORT", _SHORT_RSI_FIELDS),
    ):
        values = tuple(float(getattr(cfg, name)) for name in names)
        if _ordered(values):
            continue
        defaults = tuple(_field_default(name) for name in names)
        _warn_once(
            token,
            "%s group %s is not OS <= LO <= HI <= OB; using defaults %s",
            label,
            values,
            defaults,
        )
        fixes.update(zip(names, defaults, strict=True))
    for name, label in (
        ("conf_rsi_conflict_long", "CONF_RSI_CONFLICT_LONG"),
        ("conf_rsi_conflict_short", "CONF_RSI_CONFLICT_SHORT"),
    ):
        value = float(getattr(cfg, name))
        if _conflict_ok(value):
            continue
        default = _field_default(name)
        _warn_once(
            f"range:{name}",
            "%s (%s) is outside 0..100; using default %s",
            label,
            value,
            default,
        )
        fixes[name] = default
    return fixes


DEFAULT_ANALYZER_SETTINGS = AnalyzerSettings()


def mtf_enabled_from_env(env: Mapping[str, str]) -> bool:
    """Historical ``JARVISE_ANALYZE_MTF`` parse. Unset or blank enables."""
    raw = (env.get(MTF_ENV) or "true").strip().lower()
    return raw in _TRUE


def htf_timeframe_from_env(env: Mapping[str, str]) -> str:
    """Historical ``JARVISE_ANALYZE_HTF`` parse. Blank falls back to ``1d``."""
    default = DEFAULT_ANALYZER_SETTINGS.htf_tf
    return (env.get(HTF_ENV) or default).strip() or default


def resolve_analyzer_settings(settings: AnalyzerSettings | None) -> AnalyzerSettings:
    """Explicit settings win. Otherwise read env at call time, then code defaults."""
    if settings is not None:
        return settings
    return load_analyzer_settings()


def resolve_confidence_threshold(
    settings: AnalyzerSettings,
    confidence_threshold: float | None | _Omitted,
) -> float | None:
    """Omitted uses the settings value. Explicit ``None`` is preserved."""
    if isinstance(confidence_threshold, _Omitted):
        return settings.confidence_threshold
    return confidence_threshold


def load_analyzer_settings(env: Mapping[str, str] | None = None) -> AnalyzerSettings:
    """Load call-time env. Invalid values fall back per key and do not raise.

    Blank strings are unset. A constructed value is checked again so a direct
    ``AnalyzerSettings(...)`` and the loader share the RSI-side rules.
    """
    source: Mapping[str, str] = os.environ if env is None else env
    updates: dict[str, float] = {}
    for spec in FLOAT_ENV_SPECS:
        parsed = _read_float(source, spec)
        if parsed is not None:
            updates[spec.field] = parsed
    return _assemble(source, updates)


def _assemble(env: Mapping[str, str], updates: Mapping[str, float]) -> AnalyzerSettings:
    base = DEFAULT_ANALYZER_SETTINGS
    return replace(
        base,
        htf_enabled=mtf_enabled_from_env(env),
        htf_tf=htf_timeframe_from_env(env),
        range_ema_pct=updates.get("range_ema_pct", base.range_ema_pct),
        chaotic_atr_pct=updates.get("chaotic_atr_pct", base.chaotic_atr_pct),
        conf_base=updates.get("conf_base", base.conf_base),
        conf_rsi_bonus=updates.get("conf_rsi_bonus", base.conf_rsi_bonus),
        conf_rsi_penalty=updates.get("conf_rsi_penalty", base.conf_rsi_penalty),
        conf_rsi_extreme=updates.get("conf_rsi_extreme", base.conf_rsi_extreme),
        conf_ema20_penalty=updates.get("conf_ema20_penalty", base.conf_ema20_penalty),
        conf_min=updates.get("conf_min", base.conf_min),
        conf_max=updates.get("conf_max", base.conf_max),
        conf_rsi_long_lo=updates.get("conf_rsi_long_lo", base.conf_rsi_long_lo),
        conf_rsi_long_hi=updates.get("conf_rsi_long_hi", base.conf_rsi_long_hi),
        conf_rsi_short_lo=updates.get("conf_rsi_short_lo", base.conf_rsi_short_lo),
        conf_rsi_short_hi=updates.get("conf_rsi_short_hi", base.conf_rsi_short_hi),
        conf_rsi_long_os=updates.get("conf_rsi_long_os", base.conf_rsi_long_os),
        conf_rsi_short_ob=updates.get("conf_rsi_short_ob", base.conf_rsi_short_ob),
        conf_rsi_long_ob=updates.get("conf_rsi_long_ob", base.conf_rsi_long_ob),
        conf_rsi_short_os=updates.get("conf_rsi_short_os", base.conf_rsi_short_os),
        conf_rsi_conflict_long=updates.get("conf_rsi_conflict_long", base.conf_rsi_conflict_long),
        conf_rsi_conflict_short=updates.get("conf_rsi_conflict_short", base.conf_rsi_conflict_short),
        conf_insufficient=updates.get("conf_insufficient", base.conf_insufficient),
        conf_chaotic=updates.get("conf_chaotic", base.conf_chaotic),
        conf_range=updates.get("conf_range", base.conf_range),
        conf_no_stack=updates.get("conf_no_stack", base.conf_no_stack),
    )


def _read_float(env: Mapping[str, str], spec: _FloatEnv) -> float | None:
    """Return an override, or None to keep the code default. Never raises."""
    if spec.env_name not in env:
        return None
    raw = env[spec.env_name]
    default = float(getattr(DEFAULT_ANALYZER_SETTINGS, spec.field))
    if not isinstance(raw, str):
        _warn_once(
            f"{spec.env_name}:type",
            "%s is invalid; using default %s",
            spec.env_name,
            default,
        )
        return None
    text = raw.strip()
    if text == "":
        return None
    shown = text[:80]
    try:
        value = float(text)
    except (TypeError, ValueError):
        _warn_once(
            f"{spec.env_name}:{shown}",
            "%s=%r is invalid; using default %s",
            spec.env_name,
            shown,
            default,
        )
        return None
    if not math.isfinite(value) or value < spec.lo or value > spec.hi:
        _warn_once(
            f"{spec.env_name}:{shown}",
            "%s=%r is invalid; using default %s",
            spec.env_name,
            shown,
            default,
        )
        return None
    return value


def _warn_once(token: str, message: str, *args: object) -> None:
    if token in _WARNED:
        return
    _WARNED.add(token)
    logger.warning(message, *args)
