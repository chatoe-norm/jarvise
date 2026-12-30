"""Quick fencing decisions. Reading stored overrides is the only I/O. No network."""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from jarvise_assist.quick_live.settings_inert import (
    inert_by_name,
    inert_default,
    inert_int,
    parse_reject_codes,
    parse_stored_inert,
)
from jarvise_assist.shared_admission import MODE_KEY, normalize_stored_mode

# Fixed order before every signed write (§3.2 item 1). A swapped step is an error.
DISPATCH_ORDER: tuple[str, ...] = ("build", "sign", "persist", "recheck", "send")

TERMINAL_STATUSES: frozenset[str] = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})
ACCEPTED_STATUSES: frozenset[str] = frozenset({"NEW", "PARTIALLY_FILLED"})
UNKNOWN_CODES: frozenset[int] = frozenset({-1006, -1007})
_LEGS: frozenset[str] = frozenset(
    {"entry", "sl", "tp1", "tp2", "close", "limit", "cancel", "trim", "margin", "leverage"}
)
_IN_FLIGHT: frozenset[str] = frozenset({"RECORDED", "SENT"})
ENTRY_LEGS: frozenset[str] = frozenset({"entry", "limit"})
# Stop, take-profit, reduce-only close, trim, and cancel. Not an entry or an increase.
PROTECT_STALE_LEGS: frozenset[str] = frozenset({"sl", "tp1", "tp2", "close", "cancel", "trim"})


def family_legs(leg: str) -> frozenset[str]:
    """Legs that share one in-flight slot. Market entry and limit entry are one family."""
    if leg in ENTRY_LEGS:
        return ENTRY_LEGS
    return frozenset({leg})


class DispatchOrderError(Exception):
    """The signed-write steps were not build → sign → persist → recheck → send."""

    def __init__(self, trace: tuple[str, ...]) -> None:
        self.trace = trace
        super().__init__("dispatch order")


def note_dispatch_step(trace: list[str], name: str) -> None:
    """Append ``name`` only when it is the next step of ``DISPATCH_ORDER``."""
    if len(trace) >= len(DISPATCH_ORDER) or name != DISPATCH_ORDER[len(trace)]:
        raise DispatchOrderError((*trace, name))
    trace.append(name)


@dataclass(frozen=True)
class FenceSettings:
    """Resolved fencing numbers. Defaults come from the inert registry."""

    guard_lease_ms: int
    lease_renew_s: int
    dispatch_valid_ms: int
    fence_margin_ms: int
    takeover_budget_s: int
    protective_dup_max: int
    close_dup_max: int
    unknown_poll_s: int
    unknown_alert_s: int
    reject_codes: tuple[int, ...]
    db_busy_ms: int


_LEASE_INVARIANT = (
    "lease invariant: quick_guard_lease_s must be at least "
    "quick_dispatch_valid_ms/1000 + 2 * quick_lease_renew_s, "
    "and quick_takeover_budget_s must be shorter than quick_guard_lease_s"
)

# Seconds to milliseconds. Unit conversion, not a policy threshold.
_MS_PER_S = 1000


def load_inert_overrides(conn: sqlite3.Connection) -> dict[str, str]:
    """Read stored overrides. A missing table or a bad row fails closed."""
    try:
        rows = conn.execute("SELECT key, value FROM assist_quick_inert_setting").fetchall()
    except sqlite3.Error as exc:
        raise ValueError("inert overrides") from exc
    found: dict[str, str] = {}
    for row in rows:
        key = str(row["key"])
        if inert_by_name(key) is None:
            raise ValueError(key)
        raw = str(row["value"])
        if key == MODE_KEY:
            # Unknown or padded text fails closed as enforced. The stored
            # value is the normalized mode, which parse_stored_inert accepts.
            found[key] = normalize_stored_mode(raw)
            continue
        parse_stored_inert(key, raw)
        found[key] = raw
    return found


def _resolved_int(key: str, overrides: dict[str, str]) -> int:
    if key not in overrides:
        return inert_int(key)
    parsed = parse_stored_inert(key, overrides[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _resolved_codes(overrides: dict[str, str]) -> tuple[int, ...]:
    key = "quick_reject_codes"
    if key not in overrides:
        return parse_reject_codes(inert_default(key))
    parsed = parse_stored_inert(key, overrides[key])
    return parse_reject_codes(parsed)


def build_fence_settings(overrides: dict[str, str] | None = None) -> FenceSettings:
    """Registry defaults merged with override text. Bad text raises ValueError."""
    raw = overrides or {}
    for key, value in raw.items():
        parse_stored_inert(key, value)
    settings = FenceSettings(
        guard_lease_ms=_resolved_int("quick_guard_lease_s", raw) * _MS_PER_S,
        lease_renew_s=_resolved_int("quick_lease_renew_s", raw),
        dispatch_valid_ms=_resolved_int("quick_dispatch_valid_ms", raw),
        fence_margin_ms=_resolved_int("quick_fence_margin_ms", raw),
        takeover_budget_s=_resolved_int("quick_takeover_budget_s", raw),
        protective_dup_max=_resolved_int("quick_protective_dup_max", raw),
        close_dup_max=_resolved_int("quick_close_dup_max", raw),
        unknown_poll_s=_resolved_int("quick_unknown_poll_s", raw),
        unknown_alert_s=_resolved_int("quick_unknown_alert_s", raw),
        reject_codes=_resolved_codes(raw),
        db_busy_ms=_resolved_int("quick_db_busy_ms", raw),
    )
    return require_lease_invariant(settings)


def load_fence_settings(conn: sqlite3.Connection | None = None) -> FenceSettings:
    """Read fencing keys from the registry, then from overrides when ``conn`` is set.

    Fails closed when the merged numbers break the lease invariant or a stored
    value is not a legal setting. A bad row is never replaced with the default.
    """
    overrides = load_inert_overrides(conn) if conn is not None else None
    return build_fence_settings(overrides)


def lease_invariant_holds(settings: FenceSettings) -> bool:
    """``quick_guard_lease_s >= dispatch_valid_ms/1000 + 2 * quick_lease_renew_s``."""
    return settings.guard_lease_ms >= settings.dispatch_valid_ms + 2 * settings.lease_renew_s * _MS_PER_S


def takeover_budget_within_lease(settings: FenceSettings) -> bool:
    """``quick_takeover_budget_s * 1000 < quick_guard_lease_s * 1000``."""
    return settings.takeover_budget_s * _MS_PER_S < settings.guard_lease_ms


def require_lease_invariant(settings: FenceSettings) -> FenceSettings:
    """Return ``settings`` or raise when the lease cannot cover a dispatch plus two renewals.

    An override must also keep the takeover budget shorter than the guard lease.
    """
    if not lease_invariant_holds(settings) or not takeover_budget_within_lease(settings):
        raise ValueError(_LEASE_INVARIANT)
    return settings


def resolve_fence_settings(
    settings: FenceSettings | None = None,
    conn: sqlite3.Connection | None = None,
) -> FenceSettings:
    """Registry defaults, or a caller-supplied bundle. Both must satisfy the invariant.

    When ``settings`` is omitted and ``conn`` is set, stored overrides are merged in.
    A caller-supplied bundle is not overwritten by the table.
    """
    if settings is None:
        return load_fence_settings(conn)
    return require_lease_invariant(settings)


def renew_is_due(renewed_at_ms: int, now_ms: int, renew_s: int) -> bool:
    """True when the holder should call renew. An early renew is still valid."""
    return now_ms - renewed_at_ms >= renew_s * 1000


def dispatch_margin_ok(remaining_ms: int, valid_ms: int) -> bool:
    """Local fence: at least ``quick_dispatch_valid_ms`` left. Margin is not added."""
    return remaining_ms >= valid_ms


@dataclass(frozen=True)
class OutcomeView:
    """One send or query result. No payload bytes."""

    status: str | None = None
    code: int | None = None
    http_status: int | None = None
    not_found: bool = False
    transport: str | None = None


@dataclass(frozen=True)
class ClassifiedOutcome:
    state: str
    terminal_outcome: str | None


def classify_outcome(view: OutcomeView, reject_codes: Sequence[int]) -> ClassifiedOutcome:
    """Map a response to accepted-not-terminal, terminal, or UNKNOWN_HELD.

    NOT_FOUND, timeout, 5xx, −1006/−1007, and a lost connection stay UNKNOWN_HELD
    no matter how many times they are seen. A late success uses this same map.
    """
    if view.not_found or view.transport in {"timeout", "lost", "http_5xx"}:
        return ClassifiedOutcome("UNKNOWN_HELD", None)
    if view.http_status is not None and view.http_status >= 500:
        return ClassifiedOutcome("UNKNOWN_HELD", None)
    status = view.status.upper() if type(view.status) is str else None
    if status in TERMINAL_STATUSES:
        return ClassifiedOutcome("TERMINAL", status)
    if status in ACCEPTED_STATUSES:
        return ClassifiedOutcome("ACCEPTED_NOT_TERMINAL", None)
    if view.code in UNKNOWN_CODES:
        return ClassifiedOutcome("UNKNOWN_HELD", None)
    if view.code is not None and view.code in reject_codes:
        return ClassifiedOutcome("TERMINAL", "REJECTED")
    return ClassifiedOutcome("UNKNOWN_HELD", None)


@dataclass(frozen=True)
class CloseDupInputs:
    """Fresh-read inputs for the bounded close exception. The caller did the reads."""

    checkpoint_complete: bool
    owner_qty_zero: bool
    mixed: bool
    generation_unchanged: bool
    residual_unchanged: bool
    position_open: bool


@dataclass(frozen=True)
class SendDecision:
    allowed: bool
    reason: str


def decide_leg_send(
    states: Sequence[str],
    *,
    leg: str,
    close: CloseDupInputs | None,
    protective_dup_max: int,
    close_dup_max: int,
) -> SendDecision:
    """Whether a new attempt for ``leg`` may be recorded.

    ``entry`` and ``limit`` are one family (``ENTRY_LEGS``). ``states`` for
    either leg is every attempt of both. An UNKNOWN_HELD, accepted-not-terminal,
    RECORDED, or SENT attempt of one blocks the other. There is no duplicate
    exception for that family. A terminal attempt does not block the next one.

    Entry and TP have no duplicate exception. A protective or close duplicate is
    allowed only while earlier attempts of that leg are UNKNOWN_HELD, and only
    inside the configured extra-send bound.

    One UNKNOWN_HELD, RECORDED, or SENT trim blocks every later trim on the
    symbol. For ``cancel`` the caller (``repo._leg_states``) passes only the
    cancels of the same target, so an uncertain cancel blocks a second DELETE of
    that order and nothing else; ``protect_contract.reconcile_cancels`` settles it
    by its target.
    """
    if leg not in _LEGS:
        return SendDecision(False, "leg")
    if family_legs(leg) == ENTRY_LEGS:
        return _decide_entry_family(states)
    unknown = sum(1 for state in states if state == "UNKNOWN_HELD")
    if any(state == "ACCEPTED_NOT_TERMINAL" or state in _IN_FLIGHT for state in states):
        return SendDecision(False, "not_terminal")
    if unknown == 0:
        return SendDecision(True, "ok")
    extras = unknown - 1
    if leg == "sl":
        if extras < protective_dup_max:
            return SendDecision(True, "protective_dup")
        return SendDecision(False, "protective_dup_max")
    if leg == "close":
        return _close_dup(close, extras, close_dup_max)
    return SendDecision(False, "no_duplicate")


@dataclass(frozen=True)
class StopSwapProof:
    """One §3.6 protective stop swap: a new verified STOP_MARKET first, then cancel the old.

    This is not a duplicate or a retry of an unresolved attempt. The prior stop
    is one named attempt of ours that is accepted and resting, seen on the book
    by a fresh complete checkpoint. The new stop is reduce-only ``STOP_MARKET``
    at the same or a tighter trigger, sized at most the fresh bot residual. The
    proof is checked three times: here (pure), against the stored attempt rows
    and ledger watermark inside the record-attempt transaction, and against the
    request parameters at the payload boundary. A stop is never swapped on a
    guess: any check that fails sends nothing.

    ``owner_qty`` is the owner's share of the same venue position. While it is
    above zero, ``reduceOnly`` caps the two resting stops at the whole position,
    not at the bot residual. Only a swap that shrinks the prior stop is allowed
    then; a same-size move (break-even) would put up to twice the bot residual
    on owner quantity.
    """

    prior_attempt_id: str
    prior_client_id: str
    position_side: str
    prior_qty: Decimal
    prior_trigger: Decimal
    qty: Decimal
    trigger: Decimal
    bot_qty: Decimal
    exchange_qty: Decimal
    generation: int
    trade_version: int | None
    checkpoint_complete: bool
    owner_qty: Decimal


SWAP_ORDER_TYPE = "STOP_MARKET"


def stop_swap_problem(proof: StopSwapProof) -> str | None:
    """Why the proof itself is not a safe swap, or None. Pure."""
    if not proof.checkpoint_complete:
        return "checkpoint"
    if proof.position_side not in {"long", "short"}:
        return "side"
    if proof.prior_attempt_id == "" or proof.prior_client_id == "":
        return "prior"
    if proof.qty <= 0 or proof.bot_qty <= 0 or proof.prior_qty <= 0:
        return "qty"
    if proof.bot_qty > proof.exchange_qty:
        return "over_position"
    if proof.owner_qty < 0 or proof.owner_qty != proof.exchange_qty - proof.bot_qty:
        return "owner_mismatch"
    if proof.qty > proof.bot_qty:
        return "over_bot"
    if proof.qty > proof.prior_qty:
        return "grows"
    if proof.owner_qty > 0 and proof.qty == proof.prior_qty:
        return "mixed_move"
    if proof.position_side == "long":
        tighter = proof.trigger >= proof.prior_trigger
    else:
        tighter = proof.trigger <= proof.prior_trigger
    if not tighter:
        return "looser"
    if proof.qty == proof.prior_qty and proof.trigger == proof.prior_trigger:
        return "no_change"
    return None


def decide_stop_swap(states: Sequence[str], *, leg: str, proof: StopSwapProof | None) -> SendDecision:
    """Whether the one extra protective stop of a swap may be recorded.

    ``states`` are every ``sl`` attempt on the symbol. Allowed only when the
    proof holds, nothing is RECORDED, SENT or UNKNOWN_HELD, and exactly one stop
    is accepted-not-terminal (the prior). So at most two of our stops can rest
    at once, and a third overlapping stop is refused.
    """
    if proof is None:
        return SendDecision(False, "swap_inputs")
    if leg != "sl":
        return SendDecision(False, "swap_leg")
    problem = stop_swap_problem(proof)
    if problem is not None:
        return SendDecision(False, f"swap_{problem}")
    if any(state in _IN_FLIGHT or state == "UNKNOWN_HELD" for state in states):
        return SendDecision(False, "swap_unresolved")
    if sum(1 for state in states if state == "ACCEPTED_NOT_TERMINAL") != 1:
        return SendDecision(False, "swap_accepted_count")
    return SendDecision(True, "stop_swap")


def swap_pairs_problem(proof: StopSwapProof, pairs: Sequence[tuple[str, str]]) -> str | None:
    """Check the request parameters of a swap stop against its proof. None when they match.

    Needs ``STOP_MARKET``, the closing side, ``reduceOnly=true``,
    ``workingType=MARK_PRICE``, no ``closePosition``, and exactly the proven
    quantity and trigger.
    """
    found: dict[str, str] = {}
    for key, value in pairs:
        if key in found:
            return "duplicate_param"
        found[key] = value
    if "closePosition" in found:
        return "close_position"
    closing = "SELL" if proof.position_side == "long" else "BUY"
    if found.get("type") != SWAP_ORDER_TYPE:
        return "type"
    if found.get("side") != closing:
        return "side"
    if found.get("reduceOnly") != "true":
        return "reduce_only"
    if found.get("workingType") != "MARK_PRICE":
        return "working_type"
    try:
        qty = Decimal(found.get("quantity", ""))
        trigger = Decimal(found.get("triggerPrice", ""))
    except (ArithmeticError, ValueError):
        return "number"
    if qty != proof.qty:
        return "qty"
    if trigger != proof.trigger:
        return "trigger"
    return None


def _decide_entry_family(states: Sequence[str]) -> SendDecision:
    """One in-flight slot for market entry and limit entry."""
    if any(state == "ACCEPTED_NOT_TERMINAL" or state in _IN_FLIGHT for state in states):
        return SendDecision(False, "not_terminal")
    if any(state == "UNKNOWN_HELD" for state in states):
        return SendDecision(False, "no_duplicate")
    return SendDecision(True, "ok")


def _close_dup(close: CloseDupInputs | None, extras: int, dup_max: int) -> SendDecision:
    if close is None:
        return SendDecision(False, "close_inputs")
    if close.mixed or not close.owner_qty_zero:
        return SendDecision(False, "mixed")
    if not close.checkpoint_complete:
        return SendDecision(False, "checkpoint")
    if not close.generation_unchanged:
        return SendDecision(False, "generation")
    if not close.residual_unchanged:
        return SendDecision(False, "residual")
    if not close.position_open:
        return SendDecision(False, "position")
    if extras < dup_max:
        return SendDecision(True, "close_dup")
    return SendDecision(False, "close_dup_max")


def unknown_attention(age_ms: int, settings: FenceSettings) -> dict[str, int | bool]:
    """Poll and alert flags for an UNKNOWN_HELD attempt. No I/O."""
    return {
        "poll_s": settings.unknown_poll_s,
        "alert_s": settings.unknown_alert_s,
        "poll_due": age_ms >= settings.unknown_poll_s * 1000,
        "alert_due": age_ms >= settings.unknown_alert_s * 1000,
    }


def store_exchange_id(raw: str, *, algo: bool) -> str:
    """Decimal order id, or ``algo:`` plus the algo id. Never a doubled prefix."""
    if type(raw) is not str:
        raise TypeError("exchange id")
    text = raw.strip()
    if text.startswith("algo:"):
        rest = text[5:]
        if rest == "" or not rest.isdigit() or rest.startswith("algo:"):
            raise ValueError("exchange id")
        return text
    if not text.isdigit():
        raise ValueError("exchange id")
    if algo:
        return f"algo:{text}"
    return text
