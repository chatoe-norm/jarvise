"""Section 6 setting catalog for the Hermes trader. Data only; no I/O.

Every key from the locked plan table is registered here. S1 does not consult
these values from Main, assist, analyze, ingest, or trade code. S7-tagged
keys keep the plan default and wait for a later wiring PR.

``LLM_MODEL`` is the sentinel ``role_routed``. There is no single model id
and no ``TRADER_ENTRY_ESCALATE_MODEL`` key. ``RISK_PCT_SOURCE`` stores the
code default 1.0 of ``assist_settings.risk_pct``; a production 3.0 is an
owner override, not this default.

Env names use ``HERMES_`` plus the upper-case key, except keys that already
start with ``HERMES_`` and the named keys ``JARVISE_ASSIST_MAX_OPEN_IDEAS``,
``LLM_BUDGET_CAP_USD_MO``, and ``LLM_BUDGET_ALERT_USD_MO``. No keys share an
env name.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

_BASE = "S1 catalog only; not consulted by live code."
_S7 = "Registered for later S7/wiring PRs; not consulted by live code in S1."

_EXPLICIT_ENV = frozenset(
    {
        "JARVISE_ASSIST_MAX_OPEN_IDEAS",
        "LLM_BUDGET_CAP_USD_MO",
        "LLM_BUDGET_ALERT_USD_MO",
    }
)

_MAJORS = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "ADAUSDT",
    "DOGEUSDT",
    "XRPUSDT",
)
# Owner order for the coin-trend mutex (BNB before SOL). Not the Hermes MUTEX_GROUP order.
_COIN_TREND_MAJORS = (
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "SOLUSDT",
    "ADAUSDT",
    "DOGEUSDT",
    "XRPUSDT",
)
_TFS = ("1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w")
_PROFILES = (
    "manager",
    "orchestrator",
    "trader",
    "reviewer",
    "researcher",
    "watcher",
    "accountant",
)
_SLOTS = tuple(f"{hour:02d}" for hour in range(24))
_EFFORT = ("low", "medium", "high")
_TTL = ("5m", "1h", "24h", "auto")

_TYPE_NAMES = {
    "bool": "bool",
    "int": "int",
    "float": "float",
    "enum": "str",
    "clock": "str",
    "model": "str",
    "token": "str",
    "hostport": "str",
    "csv_int": "tuple[int, ...]",
    "csv_float": "tuple[float, ...]",
    "csv_str": "tuple[str, ...]",
    "csv_symbol": "tuple[str, ...]",
    "path": "str",
    "symbol_rate_map": "tuple[tuple[str, float], ...]",
}


def env_name_for(key: str) -> str:
    """Env name recorded for ``key``. The loader does not read the process env."""
    if key in _EXPLICIT_ENV or key.startswith("HERMES_"):
        return key
    return "HERMES_" + key.upper()


def _note(s7: bool, extra: str) -> str:
    head = _S7 if s7 else _BASE
    if extra:
        return f"{head} {extra}"
    return head


@dataclass(frozen=True, slots=True)
class SettingSpec:
    """One locked setting: key, default, bounds, unit, type, and env name."""

    key: str
    kind: str
    default: object
    unit: str
    minimum: object | None = None
    maximum: object | None = None
    allowed: tuple[str, ...] | None = None
    env: str = ""
    notes: str = ""
    pattern: str | None = None
    item_min: float | None = None
    item_max: float | None = None
    exclusive_minimum: bool = False
    secret: bool = False

    def __post_init__(self) -> None:
        if self.env == "":
            object.__setattr__(self, "env", env_name_for(self.key))

    @property
    def type_name(self) -> str:
        """Python type name tests can print next to the plan key."""
        return _TYPE_NAMES[self.kind]


def _bool(key: str, default: bool, *, s7: bool = False, note: str = "") -> SettingSpec:
    return SettingSpec(key=key, kind="bool", default=default, unit="bool", notes=_note(s7, note))


def _int(
    key: str,
    default: int,
    lo: int,
    hi: int,
    unit: str,
    *,
    s7: bool = False,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="int",
        default=default,
        unit=unit,
        minimum=lo,
        maximum=hi,
        notes=_note(s7, note),
    )


def _float(
    key: str,
    default: float,
    lo: float,
    hi: float,
    unit: str,
    *,
    s7: bool = False,
    note: str = "",
    exclusive_minimum: bool = False,
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="float",
        default=default,
        unit=unit,
        minimum=lo,
        maximum=hi,
        notes=_note(s7, note),
        exclusive_minimum=exclusive_minimum,
    )


def _path(key: str, default: str, *, note: str = "") -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="path",
        default=default,
        unit="absolute path",
        notes=_note(False, note),
    )


def _rate_map(key: str, *, note: str = "") -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="symbol_rate_map",
        default=(),
        unit="symbol=rate pairs",
        minimum=0,
        maximum=100,
        item_min=0.0,
        item_max=0.1,
        notes=_note(False, note),
    )


def _enum(
    key: str,
    default: str,
    allowed: tuple[str, ...],
    unit: str = "enum",
    *,
    s7: bool = False,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="enum",
        default=default,
        unit=unit,
        allowed=allowed,
        notes=_note(s7, note),
    )


def _clock(key: str, default: str, *, s7: bool = False, note: str = "") -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="clock",
        default=default,
        unit="clock",
        minimum="00:00",
        maximum="23:59",
        notes=_note(s7, note),
    )


def _model(key: str, default: str, *, note: str = "") -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="model",
        default=default,
        unit="model id",
        minimum=1,
        maximum=128,
        notes=_note(False, note),
    )


def _symbols(
    key: str,
    default: tuple[str, ...],
    lo: int,
    hi: int,
    *,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="csv_symbol",
        default=default,
        unit="comma-separated list",
        minimum=lo,
        maximum=hi,
        notes=_note(False, note),
    )


def _csv_int(
    key: str,
    default: tuple[int, ...],
    lo: int,
    hi: int,
    item_min: float,
    item_max: float,
    *,
    s7: bool = False,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="csv_int",
        default=default,
        unit="comma-separated list",
        minimum=lo,
        maximum=hi,
        item_min=item_min,
        item_max=item_max,
        notes=_note(s7, note),
    )


def _csv_float(
    key: str,
    default: tuple[float, ...],
    lo: int,
    hi: int,
    item_min: float,
    item_max: float,
    *,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="csv_float",
        default=default,
        unit="comma-separated list",
        minimum=lo,
        maximum=hi,
        item_min=item_min,
        item_max=item_max,
        notes=_note(False, note),
    )


def _csv_str(
    key: str,
    default: tuple[str, ...],
    allowed: tuple[str, ...],
    lo: int,
    hi: int,
    *,
    s7: bool = False,
    note: str = "",
) -> SettingSpec:
    return SettingSpec(
        key=key,
        kind="csv_str",
        default=default,
        unit="comma-separated list",
        minimum=lo,
        maximum=hi,
        allowed=allowed,
        notes=_note(s7, note),
    )


_CATALOG_ROWS: tuple[SettingSpec, ...] = (
    _enum("HERMES_TRADER_MODE", "off", ("off", "shadow", "advice")),
    _bool("LLM_ON", False),
    _bool("TG_ADVICE_ON", False),
    _bool("TG_BUTTONS_ON", False),
    _bool("TG_Q_CMD_ON", False),
    _bool("NEWS_INPUT_ON", False),
    _bool("CHART_IMAGE_ON", False, note="Digest images stay off (D4)."),
    _enum("ASSIST_CARDS_MODE", "on", ("on", "fallback", "off")),
    _int("SHADOW_MIN_DAYS", 14, 1, 3650, "days"),
    _int("SHADOW_MIN_SETUPS", 30, 1, 100000, "setups"),
    _int("EVAL_MIN_TRADES", 30, 1, 100000, "trades"),
    _int("EVAL_BOOTSTRAP_N", 2000, 1, 1000000, "count"),
    _int("EVAL_CI_LEVEL", 95, 50, 99, "percent"),
    _float("EDGE_MIN_R", 0.15, 0.0, 10.0, "R"),
    _float("DD_TOL_R", 1.0, 0.0, 100.0, "R"),
    _int("EVAL_MIN_REGIME_EVENTS", 5, 1, 100000, "events"),
    _bool("EVAL_REQUIRE_ABS", True),
    _bool("EVAL_REQUIRE_LIFT", True),
    _int("WF_TRAIN_DAYS", 21, 1, 3650, "days"),
    _int("WF_TEST_DAYS", 7, 1, 3650, "days"),
    _int("SIM_SLIP_BPS", 2, 0, 100, "bps"),
    _enum("SIM_TF", "5m", _TFS, "timeframe"),
    _int("SIM_DECISION_LATENCY_S", 60, 0, 86400, "seconds"),
    _int("MATCH_WINDOW_MIN", 30, 0, 1440, "minutes"),
    _int("POS_STALE_MIN", 15, 1, 100000, "minutes"),
    _int("EQUITY_STALE_MIN", 360, 1, 100000, "minutes"),
    _int("DATA_STALE_BARS", 1, 0, 10000, "bars"),
    _int("ACCOUNT_SNAPSHOT_MAX_AGE_S", 120, 1, 86400, "seconds"),
    _int("MIN_BARS_4H", 70, 1, 10000, "bars"),
    _int("MIN_BARS_1H", 200, 1, 10000, "bars"),
    _int("LOOKBACK_BARS_4H", 150, 1, 10000, "bars"),
    _int(
        "EMA200_HISTORY_BARS",
        400,
        1,
        10000,
        "bars",
        note="Plan policy is 400 bars. Ingest still waits until about 661 bars before publishing EMA200.",
    ),
    _symbols(
        "AGENT_UNIVERSE",
        _MAJORS,
        1,
        50,
        note="Same seven majors as assist ASSIST_SYMBOLS.",
    ),
    _symbols("AGENT_UNIVERSE_EXTRA", (), 0, 50),
    _int("MIN_QVOL_USDT", 150000000, 0, 10**13, "USDT"),
    _int("ADX_PERIOD", 14, 1, 500, "bars"),
    _int("ADX_TREND", 25, 0, 100, "ADX"),
    _int("ADX_RANGE", 20, 0, 100, "ADX"),
    _int("EMA_FAST", 20, 1, 2000, "bars"),
    _int("EMA_MID", 50, 1, 2000, "bars"),
    _int("EMA_SLOW", 200, 1, 2000, "bars"),
    _int("EMA_SLOPE_BARS", 3, 1, 500, "bars"),
    _int("ATR_PERIOD", 14, 1, 500, "bars"),
    _float("HIGH_VOL_X", 2.0, 0.0, 100.0, "ratio"),
    _int("ATR_AVG_WINDOW", 50, 1, 5000, "bars"),
    _int("PIVOT_N_4H", 2, 1, 50, "bars"),
    _int("PIVOT_N_1H", 3, 1, 50, "bars"),
    _float("ZONE_CLUSTER_GAP_ATR", 0.5, 0.0, 50.0, "ATR"),
    _int("ZONE_MIN_TOUCHES", 2, 1, 100, "count"),
    _float("ARM_ATR", 0.5, 0.0, 50.0, "ATR"),
    _float("NEAR_LEVEL_ATR", 0.5, 0.0, 50.0, "ATR"),
    _enum("TRG_TF", "5m", _TFS, "timeframe"),
    _enum("INV_TF", "15m", _TFS, "timeframe"),
    _int("TRG_WICK_PCT", 50, 0, 100, "percent"),
    _int("TRG_RECLAIM_BARS", 6, 1, 500, "bars"),
    _float("AGENT_CHASE_R", 0.25, 0.0, 5.0, "R"),
    _enum("STOP_MODEL", "atr4h", ("atr4h",)),
    _float(
        "ATR_STOP_MULT",
        1.5,
        1.5,
        10.0,
        "ATR",
        s7=True,
        note="Live floor stays 1.5 times ATR.",
    ),
    _float("STOP_BUFFER_ATR1H", 0.75, 0.0, 20.0, "ATR"),
    _float("MAX_STOP_ATR1H", 3.0, 0.0, 50.0, "ATR"),
    _float("TARGET_R", 2.0, 0.1, 20.0, "R"),
    _csv_float("TP_R_LEVELS", (1.0, 2.0), 1, 10, 0.01, 20.0),
    _int("TP1_CLOSE_PCT", 50, 0, 100, "percent"),
    _float("REACH_K", 0.5, 0.0, 5.0, "ratio"),
    _float(
        "RISK_PCT_SOURCE",
        1.0,
        0.5,
        3.0,
        "percent",
        note=(
            "Source pointer is assist_settings.risk_pct. Code default is 1.0. "
            "Production 3.0 is an owner-set override, not this default."
        ),
    ),
    _float(
        "RISK_SCALE_MIN",
        0.5,
        math.nextafter(0.0, 1.0),
        1.0,
        "ratio",
        note="Greater than 0 and at most 1.",
    ),
    _float(
        "RISK_SCALE_MAX",
        1.0,
        math.nextafter(0.0, 1.0),
        1.0,
        "ratio",
        note="Greater than 0 and at most 1.",
    ),
    _int("MANAGE_REDUCE_PCT", 50, 0, 100, "percent"),
    _int("MAX_LEVERAGE", 5, 1, 5, "ratio"),
    _float("MARGIN_BUFFER", 0.95, 0.0, 1.0, "ratio"),
    _int("MARGIN_CAP_PCT", 50, 0, 100, "percent"),
    _int("LIQ_MULT", 2, 1, 20, "ratio"),
    _int("ASSIST_FEE_BPS_PER_SIDE", 6, 0, 100, "bps"),
    _int("FEE_MAX_R_PCT", 15, 0, 100, "percent"),
    _int("MAIN_MAX_OPEN_IDEAS", 2, 1, 100, "count", s7=True),
    _int("MAIN_PORT_RISK_MULT", 2, 0, 20, "ratio", s7=True),
    _int(
        "MAIN_PORT_RISK_CEIL_PCT",
        6,
        0,
        6,
        "percent",
        s7=True,
        note="Matches the shipped portfolio risk ceiling of 6 percent.",
    ),
    _int(
        "JARVISE_ASSIST_MAX_OPEN_IDEAS",
        2,
        1,
        100,
        "count",
        note=(
            "Shipped reader is jarvise_assist.sizing.max_open_ideas "
            "(code default 2, no upper bound). This loader does not replace that parser."
        ),
    ),
    _int("MAIN_SIDE_RISK_CAP_PCT", 6, 0, 100, "percent"),
    _int("CORR_GROUP_RISK_CAP_PCT", 6, 0, 100, "percent"),
    _int("CORR_LOOKBACK_BARS", 60, 2, 5000, "bars"),
    _float("CORR_MIN_ABS", 0.70, 0.0, 1.0, "ratio"),
    _symbols("MUTEX_GROUP", _MAJORS, 1, 50),
    _int("MUTEX_MAX_PER_SIDE", 1, 1, 20, "count"),
    _enum("TREND_MODEL", "ema_stack", ("ema_stack",), s7=True),
    _float("RANGE_EMA_PCT", 0.015, 0.0, 1.0, "ratio", s7=True),
    _float("CHAOTIC_ATR_PCT", 0.05, 0.0, 1.0, "ratio", s7=True),
    _float("CONFIDENCE_THRESHOLD", 0.55, 0.55, 1.0, "ratio", s7=True),
    _float("MAIN_CHASE_R", 0.3, 0.0, 5.0, "R", s7=True),
    _bool("HTF_ENABLED", True, s7=True),
    _enum("HTF_TF", "1d", _TFS, "timeframe", s7=True),
    _float("CONF_BASE", 0.6, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_RSI_BONUS", 0.15, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_RSI_PENALTY", 0.35, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_RSI_EXTREME", 0.10, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_EMA20_PENALTY", 0.10, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_MIN", 0.05, 0.0, 1.0, "ratio", s7=True),
    _float("CONF_MAX", 0.95, 0.0, 1.0, "ratio", s7=True),
    _int("CONF_RSI_LONG_LO", 45, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_LONG_HI", 70, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_SHORT_LO", 30, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_SHORT_HI", 55, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_LONG_OS", 30, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_SHORT_OB", 70, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_LONG_OB", 75, 0, 100, "RSI", s7=True),
    _int("CONF_RSI_SHORT_OS", 25, 0, 100, "RSI", s7=True),
    _float("BASE_SIZE_PCT", 1.5, 0.0, 100.0, "percent", s7=True),
    _float("MAX_SIZE_PCT", 2.0, 0.0, 100.0, "percent", s7=True),
    _int("IDEA_LOOKBACK_MS", 14400000, 0, 40_000_000_000, "milliseconds", s7=True),
    _int("SAME_IDEA_MS", 86400000, 0, 40_000_000_000, "milliseconds", s7=True),
    _csv_int(
        "ASSIST_HOURS",
        (0, 4, 8, 12, 16, 20),
        1,
        24,
        0,
        23,
        s7=True,
    ),
    _int("ASSIST_MINUTE", 25, 0, 59, "minutes", s7=True),
    _int(
        "ANALYSIS_PUBLISH_LAG_MS",
        4200000,
        0,
        40_000_000_000,
        "milliseconds",
        s7=True,
        note="About 70 minutes from the signal bar open.",
    ),
    _int("CLOSE_EVENT_MERGE_MS", 120000, 0, 3_600_000, "milliseconds", s7=True),
    _clock(
        "NIGHT_START",
        "23:30",
        s7=True,
        note=(
            "Used only when NIGHT_HOLD_ENABLED is true. "
            "is_night_hold uses this clock when the switch is on. "
            "The 08:20 morning batch is the fixed code constant MORNING_BATCH_CLOCK."
        ),
    ),
    _clock(
        "NIGHT_END",
        "07:30",
        s7=True,
        note=(
            "Used only when NIGHT_HOLD_ENABLED is true. "
            "Morning batch is fixed at 08:20; keep end <= 08:20. "
            "A window that contains 08:20 or is longer than NIGHT_HOLD_MAX_MINUTES "
            "resets both clocks to 23:30/07:30."
        ),
    ),
    _clock(
        "MORNING_RECHECK",
        "08:20",
        s7=True,
        note="Not wired; the 08:20 batch is a fixed schedule (code constant MORNING_BATCH_CLOCK).",
    ),
    _bool(
        "NIGHT_HOLD_ENABLED",
        False,
        note=(
            "R8 night-hold was cancelled; default false. "
            "Wired (default off): is_night_hold reads this switch. "
            "NIGHT_END must be <= 08:20, the window must not contain 08:20, "
            "and the length must not exceed NIGHT_HOLD_MAX_MINUTES, "
            "otherwise both clocks reset to the defaults and ON is kept."
        ),
    ),
    _int(
        "NIGHT_HOLD_MAX_MINUTES",
        720,
        60,
        1439,
        "minutes",
        s7=True,
        note=(
            "Longest allowed NIGHT_START..NIGHT_END window when NIGHT_HOLD_ENABLED is true. "
            "A longer window resets both clocks to 23:30/07:30. Morning batch is fixed at 08:20. "
            "A max below 480 needs a shorter custom window, otherwise the clocks and the max "
            "reset (warning on every loader call)."
        ),
    ),
    _int("PAUSE_STREAK_N", 3, 1, 100, "trades", s7=True),
    _clock("PAUSE_RESUME_AT", "08:20", s7=True),
    _bool("PAUSE_COUNT_QUICK", False),
    _bool("DAY_LOSS_COUNT_MANUAL", False),
    _int("WEEK_LOSS_R", 4, 1, 100, "R", s7=True),
    _int("DAY_LOSS_CAP_R", 3, 1, 100, "R", s7=True),
    _int("DAY_LOSS_DEEPER_R", 1, 0, 100, "R", s7=True),
    _int("quick_x4_streak_n", 2, 1, 100, "trades"),
    _float("quick_x4_day_loss_pct", 1.0, 0.0, 100.0, "percent"),
    _enum(
        "quick_x4_mode",
        "warn",
        ("warn", "block"),
        note="Default warn. block is named but not wired.",
    ),
    _int("quick_same_side_cap", 2, 1, 5, "count"),
    _enum(
        "DIGEST_SCHEDULE",
        "4h_close",
        ("4h_close",),
        note="Token for every closed 4h bar.",
    ),
    _int("DIGEST_DELAY_MIN", 10, 0, 1440, "minutes"),
    _int("MAX_TRIGGER_ALERTS_PER_DAY", 6, 0, 1000, "count"),
    _int("SCORE_PASS", 70, 0, 100, "score"),
    _int("MSG_MAX_LINES", 20, 1, 500, "count"),
    _enum(
        "LLM_MODEL",
        "role_routed",
        ("role_routed",),
        note="No single model id. Entry uses TRADER_ENTRY_MODEL and questions use TRADER_QA_MODEL.",
    ),
    _int("LLM_TIMEOUT_S", 60, 1, 600, "seconds"),
    _float("LLM_PRICE_TOL_PCT", 0.1, 0.0, 100.0, "percent"),
    _int("LLM_MAX_CALLS_PER_DAY", 100, 0, 100000, "calls"),
    _float("LLM_MAX_USD_PER_DAY", 5.0, 0.0, 10000.0, "USD"),
    _enum("REVIEW_GATE_MODE", "off", ("off", "shadow", "gate")),
    _model("REVIEW_MODEL", "anthropic/claude-opus-5.5"),
    _model("REVIEW_MODEL_COMPARE", "google/gemini-4-neon"),
    _bool("REVIEW_SHADOW_COMPARE_ON", True),
    _model("REVIEW_MODEL_FALLBACK", "google/gemini-4-carbon"),
    _bool("REVIEW_FALLBACK_ON", False),
    _bool("REVIEW_CONSENSUS_ON", False),
    _model("REVIEW_CONSENSUS_MODEL", "google/gemini-4-carbon"),
    _enum("REVIEW_CONSENSUS_RULE", "both_pass", ("both_pass",)),
    _enum(
        "REVIEW_DOWN_POLICY",
        "lock",
        ("lock", "deterministic_only", "owner_override"),
    ),
    _int("REVIEW_TTL_SEC", 180, 1, 86400, "seconds"),
    _float("REVIEW_MAX_MOVE_R", 0.15, 0.0, 5.0, "R"),
    _float("REVIEW_PRECHECK_DRIFT_R", 0.15, 0.0, 5.0, "R"),
    _float("REVIEW_FILL_ENVELOPE_R", 0.10, 0.0, 5.0, "R"),
    _int("REVIEW_MARK_MAX_AGE_MS", 3000, 0, 3_600_000, "milliseconds"),
    _int("REVIEW_MAX_OUTPUT_TOKENS", 4000, 1, 200000, "tokens"),
    _int("REVIEW_TIMEOUT_S", 45, 1, 600, "seconds"),
    _int("REVIEW_MAX_CALLS_PER_DAY", 24, 0, 100000, "calls"),
    _float("REVIEW_MAX_USD_PER_DAY", 5.0, 0.0, 10000.0, "USD"),
    _bool(
        "REVIEW_CHART_IMAGE_ON",
        True,
        note="Reviewer images default on; a review does not require an image.",
    ),
    _bool("REVIEW_IMAGE_REQUIRED", False),
    _enum("REVIEW_REASONING_EFFORT", "high", _EFFORT),
    _csv_str("REVIEW_TF_LIST", ("4h", "1h", "15m", "5m"), _TFS, 1, 8),
    _int("REVIEW_BARS_PER_TF", 80, 1, 5000, "bars"),
    _int("REVIEW_SHADOW_MIN", 30, 1, 100000, "trades"),
    _bool("HERMES_SELFIMPROVE_ON", False),
    _bool("HERMES_JOURNAL_ON", False),
    _bool("HERMES_POSTMORTEM_ON", False),
    _bool("HERMES_LESSON_PIPELINE_ON", False),
    _bool("HERMES_SHADOW_REJECT_ON", False),
    _bool("HERMES_TUNE_PROPOSE_ON", False),
    _bool("HERMES_SCORECARD_ON", False),
    _bool("HERMES_DRIFT_ON", False),
    _bool("HERMES_STALE_ORDER_ON", False),
    _bool("HERMES_KNOWLEDGE_LOOP_ON", False),
    _bool("HERMES_WEEKLY_REVIEW_ON", False),
    _enum(
        "BINANCE_RO_OWNER",
        "none",
        ("none",),
        note="D17=A locks this to none. jobs/hermes stay rejected.",
    ),
    _int("JOURNAL_POLL_SEC", 180, 1, 86400, "seconds"),
    _int("JOURNAL_CLOSE_SLA_SEC", 600, 1, 86400, "seconds"),
    _float("JOURNAL_PNL_TOL_USDT", 0.05, 0.0, 1000.0, "USDT"),
    _int("JOURNAL_MATCH_WINDOW_MIN", 15, 0, 1440, "minutes"),
    _int("JOURNAL_BACKFILL_DAYS", 7, 1, 3650, "days"),
    _int("POSTMORTEM_SLA_SEC", 900, 1, 86400, "seconds"),
    _int("POSTMORTEM_MAX_LINES", 12, 1, 500, "count"),
    _int("LESSON_REPEAT_N", 3, 1, 100, "count"),
    _int("LESSON_REPEAT_DAYS", 30, 1, 3650, "days"),
    _int("RULE_ROLLBACK_APPLY_SEC", 300, 0, 86400, "seconds"),
    _int("AUDIT_RETAIN_DAYS", 365, 1, 3650, "days"),
    _int("SI_PHASE0_DAYS", 7, 1, 3650, "days"),
    _int("SI_PHASE1_DAYS", 21, 1, 3650, "days"),
    _int("SI_JOURNAL_COVERAGE_PCT", 95, 0, 100, "percent"),
    _int("SI_SHADOW_COVERAGE_PCT", 95, 0, 100, "percent"),
    _int("TUNE_MIN_N", 20, 1, 100000, "trades"),
    _float("TUNE_MIN_LIFT_R", 0.05, 0.0, 10.0, "R"),
    _int("TUNE_MAX_DD_INCREASE_PCT", 20, 0, 100, "percent"),
    _int("TUNE_MAX_PER_WEEK", 1, 0, 52, "count"),
    _int("SCORECARD_MIN_N", 10, 1, 100000, "trades"),
    _int("DRIFT_LOOKBACK_DAYS", 30, 1, 3650, "days"),
    _int("DRIFT_REGIME_SHIFT_PP", 20, 0, 100, "percentage points"),
    _float("DRIFT_SLIP_MULT", 2.0, 0.0, 100.0, "ratio"),
    _int("DRIFT_SCORE_WINDOW_N", 20, 1, 100000, "count"),
    _int("STALE_ALERT_DEDUP_MIN", 30, 0, 1440, "minutes"),
    _int("KNOWLEDGE_REVIEW_DAYS", 30, 1, 3650, "days"),
    _int("WEEKLY_REVIEW_DOW", 0, 0, 6, "dow"),
    _clock("WEEKLY_REVIEW_AT", "18:00"),
    _bool("OVERNIGHT_BE_ADVICE_ON", False),
    _float("OVERNIGHT_BE_AT_R", 1.0, 0.0, 10.0, "R"),
    _bool("RANK_GATES_ON", False),
    _enum("RANK_MODEL", "jarvise_confidence", ("jarvise_confidence",)),
    _int("RANK_SECOND_MIN", 75, 0, 100, "score"),
    _enum("INDICATOR_BACKFILL_SOURCE", "public_klines", ("public_klines",)),
    _csv_str("INDICATOR_BACKFILL_TFS", ("1d", "4h", "1h", "15m"), _TFS, 1, 8),
    _int("INDICATOR_BACKFILL_PRE_BARS", 400, 1, 10000, "bars"),
    _int("RANK_BACKTEST_LOOKBACK_DAYS", 45, 1, 3650, "days"),
    _bool("RANK_BACKTEST_BEFORE_SHADOW", True),
    _int("OPENCLAW_BACKUP_KEEP_DAYS", 30, 1, 3650, "days"),
    _enum("HERMES_RUNTIME_MODE", "multiplex_7", ("multiplex_7", "separate_python")),
    _csv_str("HERMES_PROFILES", _PROFILES, _PROFILES, 1, 7),
    _bool("HERMES_WEB_TOOLS", False),
    _bool("HERMES_COPY_397_KANBAN_BAN", False),
    _bool("RESEARCH_FETCH_ON", True),
    SettingSpec(
        key="HERMES_EGRESS_ALLOW",
        kind="hostport",
        default="openrouter.ai:443",
        unit="host:port",
        minimum=1,
        maximum=80,
        notes=_note(False, "Host and port. Port must be 1 to 65535."),
    ),
    _bool(
        "OPENROUTER_KEY_AGENTS_SEPARATE",
        True,
        note="Flag only. This catalog does not read an API key.",
    ),
    _bool("RAM_START_GATE_ON", False),
    _float("RAM_TYPICAL_MIN_GIB", 4.0, 0.0, 128.0, "GiB"),
    _float("RAM_TYPICAL_MAX_GIB", 5.5, 0.0, 128.0, "GiB"),
    _float("RAM_PEAK_GIB", 14.0, 0.0, 128.0, "GiB"),
    _int("HOST_RAM_MAX_MIB", 16384, 1, 1_048_576, "MiB"),
    _int("HOST_CURRENT_VCPU", 4, 1, 256, "vCPU"),
    _int("HOST_CURRENT_RAM_GB", 16, 1, 1024, "GB"),
    _int("RAM_OS_MIB", 1024, 0, 1_048_576, "MiB"),
    _bool("LEARNINGYARD_IN_PRODUCTION", False),
    _int("LEARNINGYARD_MEASURED_MIB", 0, 0, 1_048_576, "MiB"),
    _int("LEARNINGYARD_RESERVE_MIN_MIB", 1536, 0, 1_048_576, "MiB"),
    _int("LEARNINGYARD_RESERVE_MIB", 2048, 0, 1_048_576, "MiB"),
    _int(
        "JARVISE_STACK_BUDGET_MIB",
        13312,
        0,
        1_048_576,
        "MiB",
        note="Default identity: 16384 - 1024 - 2048. Overrides are not cross-checked.",
    ),
    _int(
        "MEM_ALWAYS_ON_SUM_MIB",
        9796,
        0,
        1_048_576,
        "MiB",
        note="Default equals the sum of always-on MEM_LIMIT_* values.",
    ),
    _int("HOST_SPARE_MIB", 3516, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_JOBS_MIB", 512, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_WEB_MIB", 128, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_REDIS_MIB", 64, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_QDRANT_MIB", 400, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_N8N_MIB", 256, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_HERMES_MIB", 1536, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_HERMES_EGRESS_MIB", 32, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_RESEARCH_FETCH_MIB", 128, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_RESEARCH_EGRESS_MIB", 32, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_JARVISE_MCP_MIB", 64, 0, 1_048_576, "MiB"),
    _int("MEM_RESERVATION_RESEARCH_DB_MIB", 256, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_JOBS_MIB", 2500, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_WEB_MIB", 512, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_REDIS_MIB", 256, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_QDRANT_MIB", 1024, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_N8N_MIB", 768, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_HERMES_MIB", 3072, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_HERMES_EGRESS_MIB", 128, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_RESEARCH_FETCH_MIB", 384, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_RESEARCH_EGRESS_MIB", 128, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_JARVISE_MCP_MIB", 256, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_RESEARCH_DB_MIB", 768, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_RESEARCH_GRAPHQL_MIB", 0, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_WORKER_MIB", 0, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_OBS_MIB", 0, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_RESEARCH_GRAPHQL_IF_ON_MIB", 256, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_WORKER_IF_ON_MIB", 2500, 0, 1_048_576, "MiB"),
    _int("MEM_LIMIT_OBS_IF_ON_MIB", 512, 0, 1_048_576, "MiB"),
    _int("RESEARCH_DB_SHARED_BUFFERS_MIB", 128, 0, 1_048_576, "MiB"),
    _bool("HERMES_BROWSER_ON", False),
    _float("CPU_JOBS", 1.5, 0.0, 16.0, "vCPU"),
    _float("CPU_WEB", 0.5, 0.0, 16.0, "vCPU"),
    _float("CPU_REDIS", 0.5, 0.0, 16.0, "vCPU"),
    _float("CPU_QDRANT", 1.0, 0.0, 16.0, "vCPU"),
    _float("CPU_N8N", 1.0, 0.0, 16.0, "vCPU"),
    _float("CPU_HERMES", 1.5, 0.0, 16.0, "vCPU"),
    _float("CPU_HERMES_EGRESS", 0.2, 0.0, 16.0, "vCPU"),
    _float("CPU_RESEARCH_FETCH", 0.5, 0.0, 16.0, "vCPU"),
    _float("CPU_RESEARCH_EGRESS", 0.2, 0.0, 16.0, "vCPU"),
    _float("CPU_JARVISE_MCP", 0.5, 0.0, 16.0, "vCPU"),
    _float("CPU_RESEARCH_DB", 1.0, 0.0, 16.0, "vCPU"),
    _float(
        "CPU_RESEARCH_GRAPHQL",
        0.0,
        0.0,
        16.0,
        "vCPU",
        note="If enabled later the plan sketch is 0.5. Default stays 0.",
    ),
    _float(
        "CPU_WORKER",
        0.0,
        0.0,
        16.0,
        "vCPU",
        note="If enabled later the plan sketch is 1.5. Default stays 0.",
    ),
    _float(
        "CPU_OBS",
        0.0,
        0.0,
        16.0,
        "vCPU",
        note="If enabled later the plan sketch is 0.5+0.5. Default stays 0.",
    ),
    _int("CPU_SHARES_JOBS", 1024, 2, 262144, "shares"),
    _int("CPU_SHARES_WEB", 768, 2, 262144, "shares"),
    _int("CPU_SHARES_REDIS", 768, 2, 262144, "shares"),
    _int("CPU_SHARES_QDRANT", 512, 2, 262144, "shares"),
    _int("CPU_SHARES_N8N", 512, 2, 262144, "shares"),
    _int("CPU_SHARES_HERMES", 512, 2, 262144, "shares"),
    _int("CPU_SHARES_HERMES_EGRESS", 128, 2, 262144, "shares"),
    _int("CPU_SHARES_RESEARCH_FETCH", 256, 2, 262144, "shares"),
    _int("CPU_SHARES_RESEARCH_EGRESS", 128, 2, 262144, "shares"),
    _int("CPU_SHARES_JARVISE_MCP", 256, 2, 262144, "shares"),
    _int("CPU_SHARES_RESEARCH_DB", 256, 2, 262144, "shares"),
    _int("CPU_SHARES_RESEARCH_GRAPHQL", 128, 2, 262144, "shares"),
    _int("CPU_SHARES_WORKER", 256, 2, 262144, "shares"),
    _int("CPU_SHARES_OBS", 128, 2, 262144, "shares"),
    _int("OOM_SCORE_ADJ_JOBS", -500, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_WEB", -500, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_REDIS", -300, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_QDRANT", -100, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_N8N", 0, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_HERMES", 200, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_HERMES_EGRESS", 300, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_RESEARCH_FETCH", 300, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_RESEARCH_EGRESS", 300, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_JARVISE_MCP", 100, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_RESEARCH_DB", 100, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_RESEARCH_GRAPHQL", 300, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_WORKER", 200, -1000, 1000, "oom score"),
    _int("OOM_SCORE_ADJ_OBS", 200, -1000, 1000, "oom score"),
    _int("LLM_MAX_INFLIGHT_TURNS", 2, 1, 32, "count"),
    _bool("RESEARCH_BATCH_OFFPEAK_ON", True),
    _bool("WATCHER_LLM_BATCH_OFFPEAK_ON", True),
    _float("ZRAM_MIN_GIB", 1.0, 0.0, 64.0, "GiB"),
    _float("ZRAM_MAX_GIB", 2.0, 0.0, 64.0, "GiB"),
    _int("VM_SWAPPINESS_MIN", 10, 0, 200, "ratio"),
    _int("VM_SWAPPINESS_MAX", 20, 0, 200, "ratio"),
    _bool("LEARNINGYARD_PROD_MIGRATE_ON", True),
    _bool("JARVISE_OWN_VM_ON_LY_PROD", True),
    _int(
        "LLM_BUDGET_CAP_USD_MO",
        45,
        0,
        1000000,
        "USD",
        note="Month cap for reviewer LLM reservations. Owner 2026-12-14; 45 USD owner 2026-12-15 15:31 ICT.",
    ),
    _int(
        "LLM_BUDGET_ALERT_USD_MO",
        40,
        0,
        1000000,
        "USD",
        note="Alert the owner once a month when reviewer exposure reaches this.",
    ),
    _int("LLM_COST_MODERATE_USD_MO", 32, 0, 1000000, "USD"),
    _int("LLM_COST_BUSY_USD_MO", 61, 0, 1000000, "USD"),
    _int("LLM_COST_HEAVY_25_USD_MO", 126, 0, 1000000, "USD"),
    _int("ENTRY_EXIT_PACKAGE_SOFT_CAP_PER_DAY", 10, 0, 10000, "packages"),
    _model("TRADER_ENTRY_MODEL", "anthropic/claude-opus-5.5"),
    _model(
        "TRADER_ENTRY_MODEL_FALLBACK",
        "google/gemini-4-neon",
        note="Fallback only. There is no escalate model key.",
    ),
    _model("TRADER_QA_MODEL", "deepseek/deepseek-v4-pro"),
    _model("REVIEW_PROFILE_MODEL", "openai/gpt-6.2-sol"),
    _model("REVIEW_PROFILE_MODEL_FALLBACK", "openai/gpt-6.1-sol"),
    _model("ORCHESTRATOR_MODEL", "deepseek/deepseek-v4.1-flash"),
    _model("RESEARCHER_CAPTION_MODEL", "google/gemini-3.8-flash"),
    _model("WATCHER_SUMMARY_MODEL", "z-ai/glm-5.3-flash"),
    _model("ACCOUNTANT_MODEL", "deepseek/deepseek-v4-pro"),
    _model("MANAGER_MODEL", "anthropic/claude-opus-5.5"),
    _enum("TRADER_REASONING_EFFORT", "high", _EFFORT),
    _enum("REVIEW_PROFILE_REASONING_EFFORT", "high", _EFFORT),
    _enum("QA_REASONING_EFFORT", "low", _EFFORT),
    _bool("HERMES_AUTHOR_ON", True),
    _bool("SEND_OWNER_MESSAGE_ON", True),
    _int("SNAPSHOT_MAX_AGE_TRADE_S", 120, 1, 86400, "seconds"),
    _int("SNAPSHOT_MAX_AGE_QA_S", 600, 1, 86400, "seconds"),
    _int("SEND_REWRITE_MAX", 1, 0, 20, "count"),
    _int("HERMES_DOWN_TIMEOUT_S", 60, 1, 86400, "seconds"),
    _int("REVIEW_PROPOSAL_TTL_SEC", 900, 1, 86400, "seconds"),
    _bool("EVIDENCE_DB_SEPARATE", True),
    _bool("EVIDENCE_BIND_BY_WINDOW", True),
    _int("GOLDEN_QA_N", 20, 1, 10000, "count"),
    _bool("SKILL_WRITE_APPROVAL", True),
    SettingSpec(
        key="SKILL_PROMOTE_PREFIX",
        kind="token",
        default="sk:",
        unit="prefix",
        minimum=1,
        maximum=16,
        pattern=r"[A-Za-z0-9:_-]{1,16}",
        notes=_note(False, ""),
    ),
    _bool("PROMPT_CACHE_ON", True),
    _enum("PROMPT_CACHE_TTL_TRADER", "1h", _TTL),
    _enum("PROMPT_CACHE_TTL_MANAGER", "1h", _TTL),
    _enum("PROMPT_CACHE_TTL_REVIEWER", "5m", _TTL),
    _enum("PROMPT_CACHE_TTL_WATCHER", "auto", _TTL),
    _int("PROMPT_CACHE_MIN_TOKENS", 1024, 0, 1000000, "tokens"),
    _int("STICKY_SESSION_IDLE_MIN", 60, 0, 10080, "minutes"),
    _bool("RESPONSE_CACHE_ON", True),
    _int("RESPONSE_CACHE_SUMMARY_TTL_H", 24, 0, 24 * 365, "hours"),
    _csv_str("DIGEST_CACHE_SLOTS", ("07", "19"), _SLOTS, 1, 24),
    _int("SNAPSHOT_TOOL_CACHE_MAX_S", 60, 0, 86400, "seconds"),
    _int("RESEARCH_SEARCH_CACHE_MIN", 15, 0, 10080, "minutes"),
    _bool("CACHE_LIVE_PRICES", False),
    _bool("CACHE_LIVE_LEVELS", False),
    _bool("CACHE_LIVE_ENTRIES", False),
    _bool("CACHE_REVIEW_VERDICTS", False),
    _bool("CACHE_ACCT_NUMBERS", False),
    _enum(
        "COIN_TREND_GATES_MODE",
        "shadow",
        ("off", "shadow"),
        note="Shadow logs a verdict per card. off skips the work. No enforce mode.",
    ),
    _int("COIN_TREND_ADX_PERIOD", 14, 1, 500, "bars", note="Wilder ADX on closed 4h bars."),
    _float(
        "COIN_TREND_ADX_TREND_MIN",
        25.0,
        0.0,
        100.0,
        "ADX",
        note="Trend band is ADX greater than or equal to this.",
    ),
    _float(
        "COIN_TREND_ADX_SKIP_BELOW",
        20.0,
        0.0,
        100.0,
        "ADX",
        note="ADX below this skips. From this value up to the trend minimum is adx_gray.",
    ),
    _bool(
        "COIN_TREND_REQUIRE_DI_ALIGN",
        True,
        note="Fail di_against when +DI and -DI disagree with the card side.",
    ),
    _int("COIN_TREND_PIVOT_N", 2, 1, 50, "bars"),
    _bool(
        "COIN_TREND_REQUIRE_STRUCTURE",
        True,
        note="Long needs HH+HL. Short needs LH+LL.",
    ),
    _int("COIN_TREND_ATR_PERIOD", 14, 1, 500, "bars", note="Wilder ATR on closed 4h bars."),
    _int(
        "COIN_TREND_EMA_PERIOD",
        50,
        1,
        500,
        "bars",
        note="EMA on closed 4h closes. Recorded on the verdict. Not a pass/fail gate.",
    ),
    _int(
        "COIN_TREND_EMA_SLOPE_LAG",
        3,
        1,
        500,
        "bars",
        note="Bars between the last EMA and the earlier sample used for the slope sign.",
    ),
    _float("COIN_TREND_SR_BUFFER_ATR", 0.5, 0.0, 20.0, "ATR"),
    _int(
        "COIN_TREND_SR_LOOKBACK_BARS",
        60,
        1,
        5000,
        "bars",
        note="60 closed 4h bars (10 days). Older swings are ignored.",
    ),
    _int(
        "COIN_TREND_SR_MIN_TOUCHES",
        2,
        1,
        50,
        "count",
        note="A cluster needs this many swings. A single 4h swing still counts.",
    ),
    _symbols(
        "COIN_TREND_MAJORS",
        _COIN_TREND_MAJORS,
        1,
        50,
        note="Majors mutex list. BNB is before SOL.",
    ),
    _int("COIN_TREND_MAJORS_MAX_PER_SIDE", 1, 1, 20, "count"),
    _float("COIN_TREND_SCORE_W_ADX", 40.0, 0.0, 100.0, "points"),
    _float("COIN_TREND_SCORE_W_DI", 20.0, 0.0, 100.0, "points"),
    _float("COIN_TREND_SCORE_W_STRUCTURE", 25.0, 0.0, 100.0, "points"),
    _float("COIN_TREND_SCORE_W_SR", 15.0, 0.0, 100.0, "points"),
    _float(
        "COIN_TREND_REPRICE_MIN_SCORE_GAIN",
        10.0,
        0.0,
        100.0,
        "points",
        note="Default ADX weight makes ADX 25 to 50 a 10 point gain. Leverage never rises.",
    ),
    _int(
        "COIN_TREND_ATR_AVG_WINDOW",
        50,
        1,
        5000,
        "bars",
        note="Mean of ATR on this many last closed 4h bars. Log only.",
    ),
    _float(
        "COIN_TREND_RISK_CAP_PCT",
        6.0,
        0.0,
        100.0,
        "percent",
        note="Shadow risk_cap comparison. Does not change admission.",
    ),
    _float(
        "COIN_TREND_STRUCT_STOP_ATR_MULT",
        0.75,
        0.0,
        20.0,
        "ATR",
        note="1h structure stop is the last swing ± this times ATR(1h). Log only.",
    ),
    _int(
        "COIN_TREND_STRUCT_PIVOT_N_1H",
        3,
        1,
        50,
        "bars",
        note="Strict 1h pivot width for the structure-stop log. Equals are not pivots.",
    ),
    _int(
        "COIN_TREND_TARGET_ROOM_MIN_TOUCHES",
        2,
        1,
        50,
        "count",
        note="Opposing 4h level touches required before target_blocked. A single swing does not count.",
    ),
    _float(
        "COIN_TREND_TARGET_ROOM_R",
        2.0,
        0.0,
        20.0,
        "R",
        note="Far end is exclusive. A level exactly at this multiple does not block.",
    ),
    _int(
        "COIN_TREND_EMA_FAST_PERIOD",
        20,
        1,
        500,
        "bars",
        note="4h EMA for ema20_dist_atr. Log only. Not a pass/fail gate.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_BYTES",
        262144,
        1024,
        16_777_216,
        "bytes",
        note="Account-snapshot file cap. The reader refuses a larger file.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_ROWS",
        500,
        1,
        100_000,
        "rows",
        note="Cap on rows in one account-snapshot section. Extra rows are not dropped.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_LEVERAGE",
        125,
        1,
        125,
        "multiple",
        note="Highest leverage an account snapshot may record. A higher value is unknown.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_REASON_LEN",
        64,
        1,
        64,
        "characters",
        note="Longest pause-reason text an account snapshot accepts. The maximum matches AccountContext.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_DEPTH",
        8,
        1,
        32,
        "levels",
        note="Deepest JSON nesting the account-snapshot reader and the writer transport will decode.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN",
        128,
        1,
        1024,
        "characters",
        note="Longest decimal text an account snapshot accepts.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP",
        18,
        1,
        10_000,
        "exponent",
        note=(
            "Largest magnitude or decimal scale of a snapshot number. "
            "Bigger exponents are rejected before formatting or float conversion."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MARGIN_SCALE",
        8,
        0,
        18,
        "decimal places",
        note=(
            "Derived reserved margin is rounded up to this many decimal places. "
            "Input decimals keep ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS",
        5000,
        0,
        120_000,
        "ms",
        note=(
            "Largest allowed span across account-snapshot section fetch times. "
            "A wider span is incomplete. The snapshot file mode is not a catalog setting."
        ),
    ),
    _bool(
        "ACCOUNT_SNAPSHOT_WRITER_ON",
        False,
        note="S4 writer switch. Off leaves the publisher idle.",
    ),
    SettingSpec(
        key="ACCOUNT_SNAPSHOT_API_KEY",
        kind="token",
        default="",
        unit="api key id",
        minimum=1,
        maximum=256,
        pattern=r"[\x21-\x7e]{1,256}",
        secret=True,
        notes=_note(
            False,
            (
                "Writer-only API key id of the read Ed25519 key. Empty means "
                "not configured. The info log redacts a set value."
            ),
        ),
    ),
    _path(
        "ACCOUNT_SNAPSHOT_READ_KEY_PATH",
        "/opt/jarvise/secrets/binance-ed25519-prv.pem",
        note=(
            "Container path of the read Ed25519 PEM. The default is the "
            "account-snapshot mount target. Relative paths are refused."
        ),
    ),
    _enum(
        "ACCOUNT_SNAPSHOT_READER_MODE",
        "off",
        ("off", "shadow", "advice"),
        note=(
            "S4 reader mode. advice is stored and refused by the consumer, "
            "which logs advice_not_enabled_in_s4 and does nothing else."
        ),
    ),
    _bool(
        "ACCOUNT_SNAPSHOT_ALERTS_ON",
        False,
        note="Shadow alerts. Off sends nothing. Text is reason codes only.",
    ),
    _path(
        "ACCOUNT_SNAPSHOT_DIR",
        "/var/lib/jarvise/account-snapshot",
        note="Absolute directory for account_snapshot.json. Relative paths are refused.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITER_UID",
        10010,
        1000,
        65534,
        "uid",
        note=(
            "Recorded writer uid. Compose does not interpolate it. The process "
            "uid is JARVISE_UID (default 1000), the secrets owner from "
            "vps-deploy.sh, so the writer can read the read-key PEM. It shares "
            "that uid with jobs. The primary gid is ACCOUNT_SNAPSHOT_SHARED_GID."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITER_GID",
        10010,
        1000,
        65534,
        "gid",
        note=(
            "Recorded writer gid. Compose does not interpolate it and it is not "
            "the process gid. The process user is JARVISE_UID and "
            "ACCOUNT_SNAPSHOT_SHARED_GID. The writer never chgrp, so new 0640 "
            "files inherit that primary gid."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_EXPECTED_UID",
        1000,
        0,
        65534,
        "uid",
        note=(
            "File owner uid the reader requires. The default is JARVISE_UID "
            "(1000), the uid the writer process runs as. A mismatch is bad_owner."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S",
        60,
        15,
        600,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_JITTER_MS",
        2000,
        0,
        30000,
        "ms",
        note="Used by the account-snapshot writer.",
    ),
    _bool(
        "ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ",
        True,
        note="A missing second order read is incomplete. The position window is strict.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HTTP_TIMEOUT_MS",
        4000,
        500,
        30000,
        "ms",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_RECV_WINDOW_MS",
        5000,
        1000,
        60000,
        "ms",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M",
        400,
        50,
        2400,
        "weight",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_USED_WEIGHT_CEILING_1M",
        1200,
        100,
        2400,
        "weight",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_BACKOFF_MAX_S",
        600,
        30,
        3600,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_BRACKET_REFRESH_S",
        3600,
        60,
        86400,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MODE_REFRESH_S",
        600,
        60,
        86400,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_KEY_AUDIT_S",
        3600,
        300,
        86400,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_CLOCK_CHECK_S",
        300,
        30,
        3600,
        "seconds",
        note="Used by the account-snapshot writer.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_CLOCK_SKEW_MAX_MS",
        1000,
        50,
        30000,
        "ms",
        note="Used by the account-snapshot writer.",
    ),
    _enum(
        "ACCOUNT_SNAPSHOT_ON_FAIL",
        "marker",
        ("marker", "keep", "delete"),
        note=(
            "Failure policy for an unusable cycle. marker writes the marker and leaves "
            "the snapshot. keep leaves both files for writer_failed. delete writes the "
            "marker and removes the snapshot. key_unsafe, clock_skew, and rate_limited "
            "always write a marker."
        ),
    ),
    _float(
        "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT",
        0.0125,
        0.0,
        0.1,
        "fraction",
        exclusive_minimum=True,
        note="Default liquidation fee rate. Zero and negative rates are bad_liq_fee.",
    ),
    _rate_map(
        "ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL",
        note="Per-symbol liquidation fee rates. An unlisted symbol is liq_fee_estimated.",
    ),
    _float(
        "STOP_LIQ_BUFFER_PCT",
        1.0,
        0.0,
        20.0,
        "percent",
        note="Minimum stop distance from liquidation as a percent of the liquidation price.",
    ),
    _float(
        "STOP_LIQ_BUFFER_ATR_MULT",
        0.5,
        0.0,
        10.0,
        "ATR",
        note="Minimum stop distance from liquidation in 1h ATR. The caller supplies ATR.",
    ),
    _int(
        "STOP_LIQ_MIN_TICKS",
        1,
        1,
        1000,
        "ticks",
        note=(
            "When the tick size is known, covered distance must be strictly more "
            "than this many ticks. Both buffers at 0 with an unknown tick is thin."
        ),
    ),
    _float(
        "ACCOUNT_SNAPSHOT_BALANCE_TOL_USDT",
        0.01,
        0.0,
        10.0,
        "USDT",
        note="Absolute tolerance for the wallet sanity check. A miss is a warning.",
    ),
    _float(
        "ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC",
        0.000001,
        0.0,
        0.01,
        "fraction",
        note="Fractional wallet tolerance. The check uses the larger of the two tolerances.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHARED_GID",
        10011,
        1000,
        65534,
        "gid",
        note=(
            "Primary gid of the account-snapshot process and the jobs "
            "supplementary group. Directory mode 0750 and file mode 0640 let "
            "that group read. Jobs shares JARVISE_UID, so the owner-write bit "
            "is waived only because jobs mounts the volume read-only."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_FAST_INTERVAL_S",
        30,
        10,
        300,
        "seconds",
        note="Fast writer interval while an entry rests or just after a fill.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_FAST_AFTER_FILL_S",
        600,
        0,
        7200,
        "seconds",
        note="How long the fast interval stays on after a fill.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN",
        500,
        50,
        100000,
        "minutes",
        note="Shadow comparison minimum, in position-minutes. Flat time is excluded.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_DANGER_TOLERANCE",
        0,
        0,
        0,
        "count",
        note="Dangerous mismatches allowed. Zero means any mismatch fails the shadow gate.",
    ),
    _int("MUTATION_MIN_CORE_PCT", 80, 50, 100, "percent", note="Core mutation-test floor."),
    _int("MUTATION_MIN_WRITER_PCT", 70, 50, 100, "percent", note="Writer mutation-test floor."),
    _int(
        "ACCOUNT_SNAPSHOT_STALE_ALERT_S",
        300,
        60,
        86400,
        "seconds",
        note="Alert when no ok snapshot has been seen for this many seconds.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_FAIL_ALERT_COUNT",
        3,
        1,
        100,
        "count",
        note="Alert when writer_status consecutive_failures reaches this count.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_ALERT_DEDUP_MIN",
        30,
        1,
        1440,
        "minutes",
        note="Do not repeat the same alert reason set inside this window.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHADOW_RETENTION_DAYS",
        14,
        1,
        365,
        "days",
        note="Delete shadow rows older than this many days.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_R1_MIN_HOURS",
        24,
        1,
        720,
        "hours",
        note="Minimum shadow hours before a reader promotion. Unused until that gate.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS",
        7,
        1,
        90,
        "days",
        note=(
            "Minimum credited days before the report day gate passes. "
            "Credit is the sum of capped gaps after an assessed snapshot that loaded and was fresh."
        ),
    ),
    _float(
        "ACCOUNT_SNAPSHOT_OK_RATIO_MIN",
        0.95,
        0.5,
        1.0,
        "fraction",
        note="Minimum successful-read ratio. Unused until the shadow gate.",
    ),
    _float(
        "ACCOUNT_SNAPSHOT_AGREE_MIN",
        0.99,
        0.5,
        1.0,
        "fraction",
        note="Minimum position-minute agreement on set, side, qty, and coverage.",
    ),
    _path(
        "ACCOUNT_SNAPSHOT_SHADOW_DB_PATH",
        "/app/data/hermes-shadow/account_shadow.sqlite",
        note=("Separate sqlite for shadow rows. Never the main jarvise.db. A relative path is refused."),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS",
        250,
        10,
        2000,
        "ms",
        note="Stop the shadow pass when it has used this many milliseconds.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S",
        900,
        60,
        3600,
        "seconds",
        note=(
            "Cap one gap credited between shadow runs. A longer gap adds neither "
            "position-minutes nor day-gate credit."
        ),
    ),
    _float(
        "ACCOUNT_SNAPSHOT_QTY_REL_TOL",
        1e-9,
        0.0,
        1e-3,
        "fraction",
        note="Relative tolerance when the shadow compares a snapshot quantity with the watch.",
    ),
    _float(
        "ACCOUNT_SNAPSHOT_QTY_ABS_TOL",
        1e-8,
        0.0,
        1e-3,
        "quantity",
        note="Absolute tolerance when the shadow compares a snapshot quantity with the watch.",
    ),
    _float(
        "ACCOUNT_SNAPSHOT_SHADOW_SQLITE_TIMEOUT_S",
        0.05,
        0.001,
        1.0,
        "seconds",
        note="Lock wait for the shadow sqlite. The main ledger is never this file.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_STATUS_MAX_BYTES",
        4096,
        256,
        65536,
        "bytes",
        note="Largest writer_status.json the shadow consumer will read.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITER_COV_MIN",
        95,
        50,
        100,
        "percent",
        note="Writer coverage floor for a later promotion. Unused until that gate.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITER_MEM_MB",
        128,
        64,
        2048,
        "MiB",
        note="Compose mem_limit for account-snapshot, in MiB.",
    ),
    _float(
        "ACCOUNT_SNAPSHOT_WRITER_CPUS",
        0.25,
        0.05,
        2.0,
        "cpus",
        note="Compose cpus for account-snapshot.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS",
        40,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/openOrders with no symbol. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS",
        40,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/openAlgoOrders with no symbol. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT",
        5,
        1,
        2400,
        "weight",
        note="GET /fapi/v3/account. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_BALANCE",
        5,
        1,
        2400,
        "weight",
        note="GET /fapi/v3/balance. Assist watch uses it. The writer does not.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK",
        5,
        1,
        2400,
        "weight",
        note="GET /fapi/v3/positionRisk with no symbol. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG",
        5,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/symbolConfig. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_LEVERAGE_BRACKET",
        1,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/leverageBracket. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_MULTI_ASSETS",
        30,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/multiAssetsMargin. The writer does not POST.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_MODE",
        30,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/positionSide/dual. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_SERVER_TIME",
        1,
        1,
        2400,
        "weight",
        note="GET /fapi/v1/time. Request weight, not a size.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS",
        1,
        1,
        2400,
        "weight",
        note="GET /sapi/v1/account/apiRestrictions. Plan weight; re-check before relying on it.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_BACKOFF_BASE_S",
        30,
        1,
        3600,
        "seconds",
        note="First rate-limit sleep. Later sleeps multiply by the backoff factor.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_BACKOFF_FACTOR",
        2,
        2,
        8,
        "multiplier",
        note="Exponential rate-limit backoff multiplier. The cap is BACKOFF_MAX_S.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS",
        60000,
        60000,
        120000,
        "ms",
        note="Rolling window for the writer's own request-weight budget. The floor is one minute.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_MAX_CONFIG_ROWS",
        2000,
        1000,
        100_000,
        "rows",
        note=(
            "Raw row cap for symbolConfig and leverageBracket with no symbol. "
            "Rows are filtered to positions and orders before ACCOUNT_SNAPSHOT_MAX_ROWS."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_BAN_MAX_S",
        259200,
        259200,
        604800,
        "seconds",
        note=(
            "Sanity cap on a 418 or 429 Retry-After. Binance documents IP bans up to "
            "3 days, so the floor is 259200 and the cap cannot shorten a ban. The "
            "ceiling is 7 days. The default stays at the documented 3-day maximum."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S",
        30,
        1,
        3600,
        "seconds",
        note=(
            "First sleep after a failed apiRestrictions read. Later sleeps multiply "
            "by ACCOUNT_SNAPSHOT_BACKOFF_FACTOR. A parsed unsafe key does not retry."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_KEY_RETRY_MAX_S",
        600,
        30,
        86400,
        "seconds",
        note="Cap on the apiRestrictions read-failure sleep. Not used for a parsed unsafe key.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_CLOCK_STEP_MS",
        5000,
        1000,
        60_000,
        "ms",
        note=(
            "Wall-clock jump, compared with monotonic time, that forces a key audit "
            "and a clock check on that cycle. Deadlines, cache ages, and the weight "
            "window use monotonic time."
        ),
    ),
    _int(
        "ACCOUNT_SNAPSHOT_WRITER_PIDS_LIMIT",
        128,
        32,
        1024,
        "pids",
        note="Compose pids_limit for account-snapshot. Threads count toward this on Linux.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HEALTH_INTERVAL_S",
        30,
        5,
        300,
        "seconds",
        note="Compose healthcheck interval for account-snapshot.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HEALTH_TIMEOUT_S",
        5,
        1,
        30,
        "seconds",
        note="Compose healthcheck timeout for account-snapshot.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HEALTH_RETRIES",
        3,
        1,
        10,
        "count",
        note="Compose healthcheck retries for account-snapshot.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HEALTH_START_PERIOD_S",
        90,
        0,
        600,
        "seconds",
        note="Compose healthcheck start period for account-snapshot.",
    ),
    _int(
        "ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S",
        662,
        62,
        86400,
        "seconds",
        note=(
            "Healthcheck accepts last_attempt_ms no older than this. "
            "Default is the slow interval plus jitter rounded up to a second "
            "plus the backoff cap: 60 + 2 + 600. A longer ban goes stale."
        ),
    ),
    _int(
        "EVAL_WINDOW_START_MS",
        0,
        0,
        2**62,
        "ms",
        note=(
            "0 with EVAL_WINDOW_END_MS 0 means the window is "
            "RANK_BACKTEST_LOOKBACK_DAYS back from an explicit lock date. "
            "The ceiling is 2**62 ms because this helper requires a maximum. "
            "One side set and the other 0 is rejected where the window is resolved."
        ),
    ),
    _int(
        "EVAL_WINDOW_END_MS",
        0,
        0,
        2**62,
        "ms",
        note="Exclusive end of the locked eval window. See EVAL_WINDOW_START_MS.",
    ),
    _float(
        "EVAL_SENS_FEE_BPS",
        5.0,
        0.0,
        100.0,
        "bps",
        note="Sensitivity cost per side. Not the decision cell.",
    ),
    _float(
        "EVAL_SENS_SLIP_BPS",
        1.0,
        0.0,
        100.0,
        "bps",
        note="Sensitivity slippage per side. Not the decision cell.",
    ),
    _csv_str(
        "EVAL_CARD_KINDS",
        ("sent", "blocked"),
        ("sent", "blocked"),
        1,
        2,
        note="Card kinds counted in arm A. Subset of sent and blocked.",
    ),
    SettingSpec(
        key="EVAL_COHORT",
        kind="token",
        default="core7_4h_v2",
        unit="cohort",
        minimum=1,
        maximum=64,
        pattern=r"[A-Za-z0-9_]{1,64}",
        notes=_note(False, "assist_track.cohort. Do not mix cohorts."),
    ),
    _int(
        "EVAL_DECISION_STEP_MIN",
        15,
        5,
        240,
        "minutes",
        note="C0 decision grid. Must be a multiple of SIM_TF where the grid is built.",
    ),
    _enum(
        "EVAL_ENTRY_MODEL",
        "market_next_bar",
        ("market_next_bar", "native"),
        note="native is the sensitivity entry. The decision cell is market_next_bar.",
    ),
    _enum(
        "EVAL_EXIT_MODEL",
        "single_target",
        ("single_target", "native"),
        note="native is the sensitivity exit. The decision cell is single_target.",
    ),
    _bool(
        "SIM_STOP_FIRST_AMBIGUOUS",
        True,
        note="When one sim bar hits both the stop and the target, the stop fills first.",
    ),
    _int("SIM_MAX_HOLD_HOURS", 96, 1, 2160, "hours", note="Time stop. Still-open trades are censored."),
    _enum("SIM_FUNDING_MODE", "from_export", ("off", "from_export")),
    _int(
        "SIM_FUNDING_INTERVAL_H",
        8,
        1,
        24,
        "hours",
        note=(
            "UTC settlement grid: multiples of this many hours from the Unix epoch. "
            "A settlement at T is known only when that symbol has an export row with "
            "at_ms in (T - interval, T]; the latest such rate is used. A row from an "
            "earlier interval is not carried forward. That settlement is not charged, "
            "and one fresh row does not clear funding_unknown for a settlement that lacks one."
        ),
    ),
    _enum(
        "EVAL_PRICE_SOURCE_SIM",
        "binance_usdm_perp_trade",
        ("binance_spot", "binance_usdm_perp_trade", "binance_usdm_perp_mark"),
        note="Declared public kline source for the simulator and C0. Literal ids; catalog cannot import sources.",
    ),
    _enum(
        "EVAL_PRICE_SOURCE_GATES",
        "db_spot",
        ("db_spot", "binance_spot"),
        note="4h and 1h bars for gate parity. db_spot reads the ledger copy.",
    ),
    _float(
        "EVAL_SYNTH_WALLET_USDT",
        1000.0,
        1.0,
        1_000_000_000.0,
        "USDT",
        note="Synthetic wallet so S3 can size. Results stay in R.",
    ),
    _int("EVAL_EVENT_WINDOW_MIN", 240, 1, 1440, "minutes", note="Event clustering window."),
    _int("EVAL_BOOTSTRAP_BLOCK_LEN", 5, 1, 1000, "events", note="Block length for the bootstrap."),
    _int("EVAL_SEED", 1729, 0, 2**31 - 1, "seed", note="Bootstrap seed."),
    _float("EVAL_DATA_MIN_COVERAGE_PCT", 99.0, 50.0, 100.0, "percent"),
    _int(
        "EVAL_REPORT_DECIMALS",
        6,
        2,
        12,
        "digits",
        note="Report rounding. Export prices use a separate decimal rule.",
    ),
    _bool(
        "EVAL_FETCH_ON",
        False,
        note="Allows a public kline fetch only when a transport is also injected.",
    ),
    _path(
        "EVAL_STORE_PATH",
        "./data/hermes/eval.sqlite",
        note=(
            "Kline cache. Relative plan default. The path parser accepts only absolute "
            "overrides, so a relative override falls back to this default. TraderStore "
            "still refuses a file name containing jarvise or ending in .db."
        ),
    ),
    _path(
        "EVAL_INPUT_DIR",
        "./data/hermes/eval-input",
        note=(
            "Default directory for the read-only export. Relative plan default. "
            "A relative override falls back to this default."
        ),
    ),
    _path(
        "EVAL_REPORT_DIR",
        "./data/hermes/eval-reports",
        note="Report directory for a later runner. Relative plan default. A relative override falls back.",
    ),
    _float(
        "EVAL_PARITY_MIN_PCT",
        100.0,
        0.0,
        100.0,
        "percent",
        note="Parity of replayed gate codes that do not depend on the live open book.",
    ),
    _int(
        "EVAL_FETCH_CHUNK_BARS",
        5000,
        1,
        10_000,
        "bars",
        note="Chunk size for the backwards kline fetch. The ceiling matches sources.MAX_BARS. The fetcher rejects a larger chunk.",
    ),
    _int("EVAL_FETCH_PAUSE_MS", 250, 0, 60000, "ms", note="Pause between fetch chunks. 0 skips the sleep."),
    _int("EVAL_HTTP_TIMEOUT_S", 10, 1, 120, "seconds", note="Timeout for the public kline GET."),
    _int(
        "REVIEWER_ENABLED",
        0,
        0,
        1,
        "flag",
        note="0 skips the reviewer. No Hermes call and no owner message.",
    ),
    _int(
        "REVIEWER_TIMEOUT_S",
        60,
        1,
        86400,
        "seconds",
        note="Spec left this default unset. 60 matches HERMES_DOWN_TIMEOUT_S.",
    ),
    _model("REVIEWER_MODEL", "gpt-6.2-sol", note="Primary reviewer model id."),
    _model("REVIEWER_FALLBACK_MODEL", "gpt-6.1-sol", note="One retry after the primary run fails."),
    _float(
        "REVIEWER_MAX_COST_PER_RUN_USD",
        1.0,
        0.0,
        1000.0,
        "USD",
        note="Spec left this default unset. One run reserves at most 1 USD.",
    ),
    _int("REVIEWER_CLAIM_TTL_S", 600, 1, 86400, "seconds"),
    _float("REVIEWER_ADX_MIN", 25.0, 0.0, 100.0, "ADX"),
    _int("REVIEWER_ADX_RISING_BARS", 3, 1, 50, "bars"),
    _float("REVIEWER_ADX_RISING_MIN_DELTA", 1.0, 0.0, 100.0, "ADX"),
    _float("REVIEWER_DI_GAP_MIN", 5.0, 0.0, 100.0, "DI"),
    _int("REVIEWER_LOCAL_RANGE_BARS", 24, 1, 500, "bars"),
    _float("REVIEWER_LOCAL_RANGE_ATR_MULT", 3.0, 0.0, 100.0, "ATR"),
    _float("REVIEWER_MID_RANGE_PCT_LOW", 33.0, 0.0, 100.0, "percent"),
    _float("REVIEWER_MID_RANGE_PCT_HIGH", 67.0, 0.0, 100.0, "percent"),
    _float("REVIEWER_OPPOSING_ZONE_ATR", 0.5, 0.0, 50.0, "ATR"),
    _float("REVIEWER_STOP_BUFFER_ATR", 0.25, 0.0, 50.0, "ATR"),
    _float("REVIEWER_TP_BEFORE_EDGE_ATR", 0.25, 0.0, 50.0, "ATR"),
    _float("REVIEWER_MIN_R_MAIN", 1.5, 0.0, 20.0, "R"),
    _float("REVIEWER_MIN_R_QUICK", 1.2, 0.0, 20.0, "R"),
    _float("REVIEWER_MAX_CHASE_R", 0.5, 0.0, 20.0, "R"),
    _float(
        "REVIEWER_MAX_PULLBACK_ATR4H_MAIN",
        2.0,
        0.0,
        50.0,
        "ATR",
        note="Evaluator suggested-limit pullback cap, Main, in 4h ATR. Display/shadow only; no admission effect.",
    ),
    _float(
        "REVIEWER_MAX_PULLBACK_ATR1H_QUICK",
        1.5,
        0.0,
        50.0,
        "ATR",
        note="Evaluator suggested-limit pullback cap, Quick, in 1h ATR. Display/shadow only; no admission effect.",
    ),
    _float("REVIEWER_BTC_CHECK_ATR", 0.5, 0.0, 50.0, "ATR"),
    _int("REVIEWER_ATR_PERIOD", 14, 1, 500, "bars"),
    _int("REVIEWER_ADX_PERIOD", 14, 1, 500, "bars"),
    _enum("REVIEWER_RANGE_SOURCE", "swing_4h", ("swing_4h",)),
    _symbols(
        "REVIEWER_MAJORS_GROUP",
        ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "ADAUSDT", "DOGEUSDT", "XRPUSDT"),
        1,
        30,
        note="USDT pairs. The spec lists the base tickers; fixtures use these symbols.",
    ),
    _int("REVIEWER_SWING_FRACTAL_K", 2, 1, 10, "bars"),
    _float("REVIEWER_BTC_PRESS_ATR_1H", 0.5, 0.0, 50.0, "ATR"),
    _int("REVIEWER_BTC_PRESS_LOOKBACK_1H", 3, 1, 100, "bars"),
    _int("REVIEWER_MIN_BARS_4H", 120, 1, 5000, "bars"),
    _int("REVIEWER_MIN_BARS_1H", 40, 1, 5000, "bars"),
    _int("REVIEWER_MAX_STALE_BARS", 1, 1, 100, "bars"),
    _int("REVIEWER_ZONE_LOOKBACK_4H", 120, 1, 5000, "bars"),
    _int("REVIEWER_BTC_LEVEL_LOOKBACK_4H", 60, 1, 5000, "bars"),
    _int("REVIEWER_HISTORY_BARS_4H", 300, 1, 5000, "bars"),
    _int("REVIEWER_HISTORY_BARS_1H", 200, 1, 5000, "bars"),
    # LOW 6: one shared limit. Never below 64 KiB, so a full finish callback
    # (ids plus a receipt of at most 48 KiB, MAX_RECEIPT_BYTES) always fits.
    _int("REVIEWER_JOBS_MAX_BODY_BYTES", 65536, 65536, 5_000_000, "bytes"),
    _int(
        "REVIEWER_TICKET_TTL_S",
        600,
        1,
        86400,
        "seconds",
        note="HMAC ticket lifetime. Default matches REVIEWER_CLAIM_TTL_S.",
    ),
    _int("REVIEWER_MAX_CLAIM_ATTEMPTS", 3, 1, 20, "count", note="Releases that refund an unstarted run."),
    _int(
        "REVIEWER_START_AT_MS",
        0,
        0,
        4_102_444_800_000,
        "ms",
        note="0 reviews only cards younger than REVIEWER_MAX_CARD_AGE_S. Any other value is a minimum sent_at_ms.",
    ),
    _int("REVIEWER_MAX_CARD_AGE_S", 900, 1, 86400, "seconds"),
    _int("REVIEWER_RANGE_POS_DECIMALS", 6, 0, 12, "digits"),
    _int("REVIEWER_MAJORS_PER_SIDE", 1, 1, 10, "count"),
    _float(
        "REVIEWER_PRICE_GPT62_INPUT_PER_MTOK_USD",
        2.5,
        0.0,
        100_000.0,
        "USD",
        note="Catalog default USD per 1M input tokens for gpt-6.2-sol. Not a live price feed.",
    ),
    _float(
        "REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD",
        15.0,
        0.0,
        100_000.0,
        "USD",
        note="Catalog default USD per 1M output tokens for gpt-6.2-sol.",
    ),
    _float(
        "REVIEWER_PRICE_GPT61_INPUT_PER_MTOK_USD",
        1.25,
        0.0,
        100_000.0,
        "USD",
        note="Catalog default USD per 1M input tokens for gpt-6.1-sol.",
    ),
    _float(
        "REVIEWER_PRICE_GPT61_OUTPUT_PER_MTOK_USD",
        10.0,
        0.0,
        100_000.0,
        "USD",
        note="Catalog default USD per 1M output tokens for gpt-6.1-sol.",
    ),
    _int("REVIEWER_TICKET_KEY_MIN_CHARS", 16, 8, 256, "chars"),
)


def settings_catalog() -> tuple[SettingSpec, ...]:
    """Return the full section 6 catalog, in plan order."""
    return _CATALOG_ROWS
