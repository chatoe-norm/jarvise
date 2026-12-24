"""Pure coverage and reconcile decisions. No I/O and no order placement.

``decide`` returns the actions a later PR would execute. This module does not
execute them.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

REPLACE_STOP = "REPLACE_STOP"
CLOSE = "CLOSE"
SETTLE = "SETTLE"
RESUME = "RESUME"
QUERY = "QUERY"
ALERT_ONLY = "ALERT_ONLY"

_TERMINAL = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})
_HOLD_PHASES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED"})
_OPEN_PHASES = frozenset({"OPEN", "WORKING", "WORKING_LIMIT"})


@dataclass(frozen=True)
class GuardCoreSettings:
    """Coverage switches. Numbers come from the inert registry."""

    accept_owner_stop: bool
    accept_owner_trigger: frozenset[str]
    accept_price_protect: bool
    last_price_max_age_ms: int
    grace_s: int


@dataclass(frozen=True)
class StopView:
    """One resting stop or stop-like order. ``owner`` is false for a Quick id."""

    order_id: str
    order_type: str
    side: str
    reduce_only: bool
    close_position: bool
    qty: Decimal | None
    trigger: Decimal
    working_type: str
    price_protect: bool
    owner: bool


@dataclass(frozen=True)
class WorkingView:
    """A non-stop working order, or a stop already classified as expired."""

    order_id: str
    expired: bool
    query_status: str | None = None
    executed_qty: str | None = None


@dataclass(frozen=True)
class AttemptView:
    """An attempt the guard may query. The state is not changed here."""

    attempt_id: str
    state: str
    query_status: str | None = None
    executed_qty: str | None = None


@dataclass(frozen=True)
class GuardSnapshot:
    """Facts already read. ``exchange_known`` false means no exchange read."""

    symbol: str
    phase: str
    side: str
    bot_qty: Decimal
    exchange_qty: Decimal | None
    mark: Decimal | None = None
    last: Decimal | None = None
    last_age_ms: int | None = None
    entry: Decimal | None = None
    intent_id: str | None = None
    generation: int = 0
    armed: bool = True
    registered: bool = True
    exchange_known: bool = True
    checkpoint_complete: bool = True
    stops: tuple[StopView, ...] = ()
    working: tuple[WorkingView, ...] = ()
    attempts: tuple[AttemptView, ...] = ()
    pending: bool = False
    conflict: bool = False
    # PR-4b only. True when a complete fresh ownership checkpoint (ledger ingest
    # to the end, nothing pending or contradicted) attributed the position. An
    # exchange size above the bot quantity is then the owner's, not an
    # unexplained gap. The default keeps the alert-only rule unchanged.
    attributed: bool = False
    # The side of the exchange position and the side the ledger proved for the
    # bot, carried separately (``side`` above is the one coverage is judged on and
    # is not changed). Both None when unknown. ``side_mismatch`` reads them.
    exchange_side: str | None = None
    bot_side: str | None = None
    # Only the protective restore path supplies a confirmed, tick-rounded
    # replacement trigger. It never counts as resting cover.
    restore_trigger: Decimal | None = None


SIDE_MISMATCH = "side_mismatch"


def side_mismatch(snap: GuardSnapshot) -> bool:
    """True when the bot holds quantity on one side and the venue shows the other.

    This is a CLAIM from one read, whatever ``decide`` says about coverage (a
    position can look covered and still be the owner's opposite trade). It never
    acts by itself: it only asks the protective task to look twice.
    """
    return bool(
        snap.intent_id is not None
        and snap.bot_qty > 0
        and snap.exchange_qty is not None
        and snap.exchange_qty > 0
        and snap.exchange_side is not None
        and snap.bot_side is not None
        and snap.exchange_side != snap.bot_side
    )


@dataclass(frozen=True)
class GuardAction:
    kind: str
    symbol: str
    reason: str
    intent_id: str | None = None
    generation: int = 0


def _action(snap: GuardSnapshot, kind: str, reason: str) -> GuardAction:
    return GuardAction(kind, snap.symbol, reason, snap.intent_id, snap.generation)


def _terminal_text(status: str | None, qty: str | None) -> str | None:
    if status is None or status.upper() not in _TERMINAL:
        return None
    shown = qty if qty is not None and qty != "" else "0"
    return f"would mark TERMINAL ({status.upper()}, {shown})"


def _attempt_actions(snap: GuardSnapshot) -> list[GuardAction]:
    found: list[GuardAction] = []
    for attempt in snap.attempts:
        if attempt.state not in {"ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD"}:
            continue
        text = _terminal_text(attempt.query_status, attempt.executed_qty)
        reason = text if text is not None else "query"
        found.append(_action(snap, QUERY, reason))
    return found


def _closing_side(side: str) -> str | None:
    if side == "long":
        return "SELL"
    if side == "short":
        return "BUY"
    return None


def _reference(stop: StopView, snap: GuardSnapshot, settings: GuardCoreSettings) -> Decimal | None:
    """Price the trigger is compared with. None means this stop is not counted."""
    owner_contract = stop.owner and stop.working_type == "CONTRACT_PRICE"
    if owner_contract:
        if snap.last is None or snap.last_age_ms is None:
            return None
        if snap.last_age_ms > settings.last_price_max_age_ms:
            return None
        return snap.last
    if snap.mark is None:
        return None
    return snap.mark


def _crossed(side: str, trigger: Decimal, ref: Decimal) -> bool:
    if side == "long":
        return trigger >= ref
    return trigger <= ref


def _stop_alert(stop: StopView, settings: GuardCoreSettings, snap: GuardSnapshot) -> str | None:
    if stop.order_type != "STOP_MARKET":
        return "stop_limit"
    if stop.owner and not settings.accept_owner_stop:
        return "owner_stop"
    if stop.price_protect and not settings.accept_price_protect:
        return "price_protect"
    if stop.owner:
        source = "mark" if stop.working_type == "MARK_PRICE" else "last"
        if stop.working_type == "CONTRACT_PRICE":
            source = "last"
        elif stop.working_type != "MARK_PRICE":
            return "owner_stop"
        if source not in settings.accept_owner_trigger:
            return "owner_stop"
        if source == "last" and (
            snap.last is None or snap.last_age_ms is None or snap.last_age_ms > settings.last_price_max_age_ms
        ):
            return "stale_last"
    return None


def _covers(stop: StopView, snap: GuardSnapshot, settings: GuardCoreSettings) -> str:
    """``covers``, ``crossed``, or ``ignore``."""
    if stop.order_type != "STOP_MARKET":
        return "ignore"
    if stop.working_type not in {"MARK_PRICE", "CONTRACT_PRICE"}:
        return "ignore"
    need = _closing_side(snap.side)
    if need is None or stop.side.upper() != need:
        return "ignore"
    owner_close = stop.owner and stop.close_position
    if not stop.reduce_only and not owner_close and not stop.close_position:
        return "ignore"
    if stop.close_position and not stop.owner and not stop.reduce_only:
        return "ignore"
    if stop.owner and not settings.accept_owner_stop:
        return "ignore"
    if stop.price_protect and not settings.accept_price_protect:
        return "ignore"
    if stop.owner:
        if stop.working_type == "MARK_PRICE" and "mark" not in settings.accept_owner_trigger:
            return "ignore"
        if stop.working_type == "CONTRACT_PRICE" and "last" not in settings.accept_owner_trigger:
            return "ignore"
        if stop.working_type not in {"MARK_PRICE", "CONTRACT_PRICE"}:
            return "ignore"
    ref = _reference(stop, snap, settings)
    if ref is None:
        return "ignore"
    if not stop.close_position:
        # A reduce-only size is not proof when the ledger shows no bot quantity.
        if snap.bot_qty <= 0 or stop.qty is None or stop.qty < snap.bot_qty:
            return "ignore"
    if _crossed(snap.side, stop.trigger, ref):
        return "crossed"
    return "covers"


def _coverage_alerts(snap: GuardSnapshot, settings: GuardCoreSettings) -> list[GuardAction]:
    reasons: list[str] = []
    for stop in snap.stops:
        reason = _stop_alert(stop, settings, snap)
        if reason is not None and reason not in reasons:
            reasons.append(reason)
    return [_action(snap, ALERT_ONLY, reason) for reason in reasons]


def _live_working(snap: GuardSnapshot) -> bool:
    if any(not item.expired for item in snap.working):
        return True
    return False


def _expiry_action(snap: GuardSnapshot) -> GuardAction | None:
    expired = [item for item in snap.working if item.expired]
    if not expired:
        return None
    for item in expired:
        text = _terminal_text(item.query_status, item.executed_qty)
        if text is not None:
            return _action(snap, SETTLE, text)
    return _action(snap, QUERY, "expiry_not_proof")


def _blocks_resume(snap: GuardSnapshot) -> bool:
    """True when a covered answer would outrun what this pass can prove.

    Full trade attribution is deferred. Until then a checkpoint is complete
    only when the trade read proved there was nothing new, the ledger has no
    pending or conflict flag, and the exchange quantity is not above the
    ledger's bot quantity.
    """
    if snap.pending or snap.conflict or not snap.checkpoint_complete:
        return True
    # An open exchange size with no bot quantity is not owned, even when a
    # closePosition stop would otherwise look like coverage.
    if snap.exchange_qty is not None and snap.exchange_qty > 0 and snap.bot_qty <= 0:
        return True
    if snap.attributed:
        return False
    return snap.bot_qty > 0 and snap.exchange_qty is not None and snap.exchange_qty > snap.bot_qty


def _exchange_above_covering_qty(snap: GuardSnapshot, classes: list[str]) -> bool:
    """True when covering reduce-only size leaves exchange units naked.

    A covering ``close_position`` stop covers the book. Otherwise the largest
    covering quantity is compared with ``exchange_qty`` by the same strict
    less-than ``_covers`` uses. This module has no ledger epsilon. An equal
    quantity still counts as covered.
    """
    exchange = snap.exchange_qty
    if exchange is None or not exchange > 0:
        return False
    covering = [stop for stop, kind in zip(snap.stops, classes, strict=True) if kind == "covers"]
    if any(stop.close_position for stop in covering):
        return False
    quantities = [stop.qty for stop in covering if stop.qty is not None]
    if not quantities:
        return False
    return max(quantities) < exchange


def decide(snap: GuardSnapshot, settings: GuardCoreSettings) -> tuple[GuardAction, ...]:
    """Planned actions for one symbol. Nothing here reads or writes."""
    if not snap.armed:
        if snap.registered and snap.exchange_qty is not None and snap.exchange_qty != 0:
            return (_action(snap, ALERT_ONLY, "unarmed"),)
        return ()
    if not snap.exchange_known:
        return (_action(snap, ALERT_ONLY, "paper_no_exchange"),)
    actions = _attempt_actions(snap)
    if snap.phase in _HOLD_PHASES:
        if snap.exchange_qty == 0:
            actions.append(_action(snap, SETTLE, "released_flat"))
            return tuple(actions)
        actions.append(_action(snap, ALERT_ONLY, "quarantine"))
        if snap.exchange_qty is None:
            return tuple(actions)
    elif snap.phase == "SETTLE_PENDING":
        actions.append(_action(snap, QUERY, "re-query"))
        if snap.exchange_qty is None or snap.exchange_qty == 0:
            return tuple(actions)
    expiry = _expiry_action(snap)
    if expiry is not None:
        actions.append(expiry)
        # A flat book can stop at the expiry report. An open position still
        # needs the coverage check, including a partly filled expired entry.
        if snap.exchange_qty == 0 and expiry.kind in {SETTLE, QUERY}:
            return tuple(actions)
    if snap.exchange_qty is None:
        actions.append(_action(snap, ALERT_ONLY, "read_failed"))
        return tuple(actions)
    if snap.exchange_qty == 0 and snap.phase in _OPEN_PHASES:
        if _live_working(snap):
            actions.append(_action(snap, RESUME, "working_order"))
        else:
            actions.append(_action(snap, SETTLE, "book_flat"))
        return tuple(actions)
    if snap.exchange_qty == 0:
        return tuple(actions)
    alerts = _coverage_alerts(snap, settings)
    classes = [_covers(stop, snap, settings) for stop in snap.stops]
    covered = "covers" in classes
    crossed = "crossed" in classes
    if covered and not _blocks_resume(snap):
        actions.append(_action(snap, RESUME, "covered"))
        return tuple(actions + alerts)
    if _blocks_resume(snap):
        if covered:
            # A stop exists. The blocked resume is an incomplete checkpoint,
            # not a missing stop. Units above a reduce-only stop are still
            # naked, so that alert stays immediate and skips the grace.
            actions.append(_action(snap, ALERT_ONLY, "incomplete_checkpoint"))
            if _exchange_above_covering_qty(snap, classes):
                actions.append(_action(snap, ALERT_ONLY, "unprotected"))
            return tuple(actions + alerts)
        if snap.bot_qty <= 0:
            actions.append(_action(snap, ALERT_ONLY, "no_bot_qty"))
            return tuple(actions + alerts)
        actions.append(_action(snap, ALERT_ONLY, "incomplete_checkpoint"))
        actions.append(_action(snap, ALERT_ONLY, "unprotected"))
        return tuple(actions + alerts)
    if snap.bot_qty <= 0:
        actions.append(_action(snap, ALERT_ONLY, "no_bot_qty"))
        return tuple(actions + alerts)
    if crossed or (
        snap.restore_trigger is not None
        and snap.mark is not None
        and _crossed(snap.side, snap.restore_trigger, snap.mark)
    ):
        actions.append(_action(snap, CLOSE, "crossed"))
    else:
        actions.append(_action(snap, REPLACE_STOP, f"would re-place after {settings.grace_s}s"))
    return tuple(actions + alerts)
