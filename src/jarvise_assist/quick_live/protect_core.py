"""Shared PR-4b pieces: settings, the fresh ownership checkpoint, and the one write boundary.

Nothing here opens a socket. Every venue write goes through ``send_write``,
which (1) checks the mode and venue route, (2) holds the guard lease at an
epoch, (3) hands a ``DispatchContext`` to the Quick adapter, whose fenced
dispatch persists the attempt before the signed bytes are sent. Dry-run rows
reach ``PaperAdapter`` only, and that adapter refuses every signed write.

A checkpoint (``take_checkpoint``) is the only thing that may authorise a
management write. It reads ONE symbol (``protect_ingest.read_symbol``: the
symbol's position, strict order and algo books, and at most
``quick_trades_max_pages`` trade pages), ingests exactly what it observed
through the ledger's own transaction (``ingest_symbol_read``), and is complete
only when nothing is pending or contradicted and the watermark did not move. A
stale checkpoint is refused by ``checkpoint_usable``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from typing import Any

from jarvise_assist.quick_live import protect_contract as contract
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.client import (
    DispatchContext,
    PaperAdapter,
    QuickTransportError,
    SignedWriteRefused,
    UnfencedWrite,
)
from jarvise_assist.quick_live.fence import CloseDupInputs, StopSwapProof, resolve_fence_settings
from jarvise_assist.quick_live.guard_core import (
    GuardCoreSettings,
    GuardSnapshot,
    StopView,
    WorkingView,
)
from jarvise_assist.quick_live.ledger import LedgerResult, LedgerSettings, load_ledger_settings
from jarvise_assist.quick_live.order_answer import validate_answer
from jarvise_assist.quick_live.paper_sim import confirmed_preview, is_simulated_trade
from jarvise_assist.quick_live.paper_venue import PaperVenueError, PaperVenueWriter
from jarvise_assist.quick_live.protect_gate import ROUTE_EXCHANGE, ROUTE_NONE, ROUTE_PAPER, WriteRoute
from jarvise_assist.quick_live.protect_ingest import ingest_symbol_read, read_symbol
from jarvise_assist.quick_live.repo import (
    AttemptSpec,
    acquire_symbol_lease,
    append_event_in_tx,
    inert_overrides,
    planned_client_id,
    release_lease,
    renew_lease,
)
from jarvise_assist.quick_live.repo import trade_cursor as _trade_cursor
from jarvise_assist.quick_live.settings_inert import (
    inert_default,
    inert_int,
    inert_text,
    parse_stored_inert,
)
from jarvise_assist.quick_live.transport import PreparedWrite, QuickReadError
from jarvise_assist.venue_window import BlockedWrite
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

# Unit conversions, not policy thresholds.
_MS_PER_S = 1000

# Alerts that offer the owner the release card. Release keeps the stop.
CARD_KINDS = frozenset({"owner_cancelled_stop", "unprotected_blocked", "settle_stuck", "close_failed"})
_OPEN_STATES = ("ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD")
_CLEAN_STATES = frozenset({"FLAT", "CLEANED"})
# ``read_symbol`` reasons that mean a budget ran out, not that a read failed.
_BUDGET_REASONS = frozenset({"read_budget", "trade_budget"})


def _ledger_settings(conn: sqlite3.Connection) -> LedgerSettings:
    """The ledger registry bundle with stored overrides. A bad stored value raises."""
    return load_ledger_settings(conn)


@dataclass(frozen=True)
class ProtectSettings:
    """Registry numbers the protective paths read. No literal thresholds elsewhere."""

    grace_s: int
    reread_max: int
    reread_budget_s: int
    read_timeout_s: int
    symbol_budget_s: int
    trades_max_pages: int
    trades_page_limit: int
    max_replace: int
    close_attempts: int
    close_backoff: tuple[Decimal, ...]
    write_budget_s: int
    verify_reads: int
    verify_gap_ms: int
    late_fill_action: str
    settle_alert_passes: int
    settle_max_min: int
    restore_max_parallel: int
    pass_reserve: int
    parallel: int
    alert_repeat_min: int
    lease_renew_s: int
    # ``quick_tp_retry`` (§5.1): a TP the venue rejected may get a new attempt,
    # at most ``max_replace`` rejections per leg. Owner cancels and unknown
    # outcomes are never retried.
    tp_retry: bool = True

    def backoff_before(self, attempt: int) -> Decimal:
        """Seconds to wait before close attempt ``attempt`` (1-based). Attempt 1 waits none.

        Attempt 2 uses the first list entry, attempt 3 the second, and the last
        entry repeats when the list is shorter than the attempt count.
        """
        if attempt <= 1 or not self.close_backoff:
            return Decimal("0")
        index = min(attempt - 2, len(self.close_backoff) - 1)
        return self.close_backoff[index]


_BACKOFF_KEY = "quick_close_backoff_s"

_INT_KEYS = {
    "grace_s": "quick_guard_grace_s",
    "reread_max": "quick_reread_max",
    "reread_budget_s": "quick_reread_budget_s",
    "read_timeout_s": "quick_guard_read_timeout_s",
    "symbol_budget_s": "quick_guard_symbol_budget_s",
    "trades_max_pages": "quick_trades_max_pages",
    "trades_page_limit": "quick_trades_page_limit",
    "max_replace": "quick_guard_max_replace",
    "close_attempts": "quick_close_attempts",
    "write_budget_s": "quick_protect_write_budget_s",
    "verify_reads": "quick_verify_reads",
    "verify_gap_ms": "quick_verify_gap_ms",
    "settle_alert_passes": "quick_settle_alert_passes",
    "settle_max_min": "quick_settle_max_min",
    "restore_max_parallel": "quick_restore_max_parallel",
    "pass_reserve": "quick_guard_pass_reserve",
    "parallel": "quick_guard_parallel",
    "alert_repeat_min": "quick_alert_repeat_min",
    "lease_renew_s": "quick_lease_renew_s",
}


def load_protect_settings(conn: sqlite3.Connection | None = None) -> ProtectSettings:
    """Registry defaults merged with stored overrides. A bad stored value raises."""
    stored = inert_overrides(conn) if conn is not None else {}

    def number(key: str) -> int:
        if key not in stored:
            return inert_int(key)
        parsed = parse_stored_inert(key, stored[key])
        if type(parsed) is not int:
            raise ValueError(key)
        return parsed

    late_key = "quick_late_fill_action"
    late = inert_text(late_key)
    if late_key in stored:
        parsed_late = parse_stored_inert(late_key, stored[late_key])
        if type(parsed_late) is not str:
            raise ValueError(late_key)
        late = parsed_late
    retry_key = "quick_tp_retry"
    retry = inert_text(retry_key)
    if retry_key in stored:
        parsed_retry = parse_stored_inert(retry_key, stored[retry_key])
        if type(parsed_retry) is not str:
            raise ValueError(retry_key)
        retry = parsed_retry
    values = {name: number(key) for name, key in _INT_KEYS.items()}
    return ProtectSettings(
        tp_retry=retry == "on",
        late_fill_action=late,
        close_backoff=_backoff_list(stored),
        **values,
    )


def _backoff_list(stored: dict[str, str]) -> tuple[Decimal, ...]:
    """``quick_close_backoff_s`` as waits. A bad stored value raises; it is never defaulted."""
    raw = stored[_BACKOFF_KEY] if _BACKOFF_KEY in stored else str(inert_default(_BACKOFF_KEY))
    parsed = parse_stored_inert(_BACKOFF_KEY, raw)
    if type(parsed) is not tuple or not all(isinstance(item, Decimal) for item in parsed):
        raise ValueError(_BACKOFF_KEY)
    return tuple(item for item in parsed if isinstance(item, Decimal))


def stored_intent_state(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str
) -> tuple[str | None, str | None]:
    """``(intent_id, state)`` of the newest Quick intent on the symbol that is not done."""
    row = conn.execute(
        """
        SELECT intent_id, state FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND symbol=? AND origin='quick'
          AND state NOT IN ('FLAT', 'CLEANED')
        ORDER BY updated_at_ms DESC, intent_id DESC
        LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    if row is None:
        return None, None
    return str(row["intent_id"]), str(row["state"])


def identity_row(conn: sqlite3.Connection, intent_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM assist_quick_identity WHERE intent_id=?", (intent_id,)).fetchone()


def planned_stop_level(conn: sqlite3.Connection, intent_id: str) -> Decimal | None:
    """The stop level the owner confirmed, from the entry preview. None fails closed.

    The re-place never invents a level. A missing, non-positive or unparsable
    value means no write: the guard alerts instead.
    """
    try:
        levels = demo_levels(conn, intent_id)
        if levels is not None:
            return decimal_or_none(levels.get("stop"), positive=True)
        if demo_entry_intent(conn, intent_id):
            return None
        preview = confirmed_preview(conn, intent_id)
    except sqlite3.Error:
        return None
    if not isinstance(preview, dict):
        return None
    return decimal_or_none(preview.get("stop"), positive=True)


def demo_entry_intent(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True when this demo identity was opened from a Quick demo preview."""
    identity = conn.execute(
        "SELECT venue FROM assist_quick_identity WHERE intent_id=?", (intent_id,)
    ).fetchone()
    if identity is None or str(identity["venue"]) != "demo":
        return False
    preview = conn.execute(
        """
        SELECT 1 FROM assist_quick_event
        WHERE intent_id=? AND kind='paper_preview' LIMIT 1
        """,
        (intent_id,),
    ).fetchone()
    return preview is not None


def demo_levels(conn: sqlite3.Connection, intent_id: str) -> dict[str, Any] | None:
    """Stored demo entry, stop, and target. None when the row is missing or unreadable."""
    row = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind='demo_levels'
        ORDER BY id DESC LIMIT 1
        """,
        (intent_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        detail = json.loads(str(row["detail_json"] or ""))
    except json.JSONDecodeError:
        return None
    if not isinstance(detail, dict):
        return None
    return detail


def restored_stop_level(conn: sqlite3.Connection, intent_id: str) -> Decimal | None:
    """The level a lost stop is re-placed at: the confirmed stop, or the break-even level once moved.

    A break-even move (PR-5b) is stored as a ``protect_manage`` ``be`` event with
    ``outcome`` of ``moved`` or ``already``; the newest one wins. Tighten only: a stored level that is
    not on the profit side of the confirmed stop is ignored.
    """
    planned = planned_stop_level(conn, intent_id)
    if planned is None:
        return None
    try:
        rows = conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_manage' ORDER BY id DESC",
            (intent_id,),
        ).fetchall()
    except sqlite3.Error:
        return planned
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if (
            not isinstance(detail, dict)
            or detail.get("step") != "be"
            or detail.get("outcome") not in {"moved", "already"}
        ):
            continue
        level = decimal_or_none(detail.get("level"), positive=True)
        side = detail.get("side")
        if level is None or side not in {"long", "short"}:
            return planned
        tighter = level > planned if side == "long" else level < planned
        return level if tighter else planned
    return planned


def decimal_or_none(value: object, *, positive: bool = False) -> Decimal | None:
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if positive and number <= 0:
        return None
    return number


def floor_to_step(qty: Decimal, step: Decimal) -> Decimal:
    """Round a quantity down to the lot step. A zero or negative step leaves it as is."""
    if step <= 0:
        return qty
    return (qty / step).to_integral_value(rounding=ROUND_DOWN) * step


def tick_stop(side: str, level: Decimal, tick: Decimal) -> Decimal:
    """Round to the tick toward the price: a long stop up, a short stop down.

    The stop is never loosened by rounding.
    """
    if tick <= 0:
        return level
    mode = ROUND_UP if side == "long" else ROUND_DOWN
    return (level / tick).to_integral_value(rounding=mode) * tick


def closing_side(side: str) -> str:
    return "SELL" if side == "long" else "BUY"


@dataclass(frozen=True)
class Checkpoint:
    """One fresh, exhaustive ownership checkpoint. ``complete`` is the only write permit."""

    complete: bool
    reason: str
    taken_ms: int
    snap: GuardSnapshot | None = None
    bot_qty: Decimal = Decimal("0")
    exchange_qty: Decimal | None = None
    owner_qty: Decimal = Decimal("0")
    mixed: bool = False
    flip: bool = False
    generation: int = 0
    trade_version: int | None = None
    side: str = "long"
    exchange_side: str | None = None
    mark: Decimal | None = None
    entry: Decimal | None = None
    stops: tuple[StopView, ...] = ()
    working: tuple[WorkingView, ...] = ()
    # The algo-order rows this checkpoint read and ingested (PR-5a). Take profits
    # are not stops or working orders, so the ladder reads them from here.
    algos: tuple[dict[str, Any], ...] = ()
    # ``ProtectCtx.io_seq`` when the checkpoint was finished. Any venue read after it
    # (a query, a book read, the symbol filters) makes it non-final for a write.
    io_seq: int = -1
    # Wall clock when a complete checkpoint finished. Observability only; no decision reads it.
    done_ms: int | None = None


def _incomplete(reason: str, now_ms: int, *, exchange_qty: Decimal | None = None) -> Checkpoint:
    return Checkpoint(False, reason, now_ms, exchange_qty=exchange_qty)


def _budget_breach(ctx: ProtectCtx, start: int, stage: str) -> Checkpoint:
    """The re-read ran past ``quick_reread_budget_s``. Fail closed and say so.

    The restoration bound of §3.5.9 does not hold for this symbol now, so the
    owner gets the no-proof alert instead of a silently longer wait.
    """
    emit(ctx, "protect_restore", "budget_breach", stage=stage, budget_s=ctx.settings.reread_budget_s)
    notify(ctx, "sla_no_proof")
    return Checkpoint(False, "reread_budget", start)


class ProtectCtx:
    """Everything one protective task needs. One task owns one symbol at a time.

    ``reader`` is the thread-bound guard reader (GET only). ``writer`` is a
    ``BinanceAdapter``, or a ``PaperAdapter`` for the paper route. The clocks
    and ``sleep`` are injected so tests never wait.
    """

    def __init__(
        self,
        *,
        conn: sqlite3.Connection,
        reader: Any,
        writer: Any,
        route: WriteRoute,
        venue: str,
        account_fp: str,
        symbol: str,
        intent_id: str,
        settings: ProtectSettings,
        core: GuardCoreSettings,
        alerts: Alerter,
        wall_ms: Callable[[], int] | None = None,
        mono_ms: Callable[[], int] | None = None,
        sleep: Callable[[float], None] | None = None,
        holder: str | None = None,
        immediate: bool = False,
        route_check: Callable[[], WriteRoute] | None = None,
        cards: bool = False,
        read_fan: Any = None,
        bound: contract.EpisodeToken | None = None,
    ) -> None:
        self.conn = conn
        # Every venue read this task makes (not the fenced dispatch). A checkpoint
        # records it; a later read makes that checkpoint non-final for a write.
        self._io_lock = threading.Lock()
        self.io_seq = 0
        self.cancelled_targets: set[tuple[str, str]] = set()
        # The episode token this task was selected in (``Task.token``). None binds
        # on first use. The task's own transitions move it; nothing else does.
        self.bound: contract.EpisodeToken | None = bound
        self._filters: Any = None
        self.prepared: PreparedWrite | None = None
        self.check_restore_trigger = False
        self._last_books: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None
        self._last_position: tuple[Decimal | None, str | None] = (None, None)
        # ``protect_reads.ReadFan`` or None. With it a checkpoint's base reads
        # run at the same time on thread-owned readers; None keeps them serial.
        self.read_fan = read_fan
        self.reader = reader
        self.writer = writer
        self.route = route
        self.venue = venue
        self.account_fp = account_fp
        self.symbol = symbol
        self.intent_id = intent_id
        self.settings = settings
        self.core = core
        self.alerts = alerts
        self.wall_ms: Callable[[], int] = wall_ms if wall_ms is not None else _wall
        self.mono_ms: Callable[[], int] = mono_ms if mono_ms is not None else _mono
        self.sleep: Callable[[float], None] = sleep if sleep is not None else time.sleep
        self.holder = holder if holder is not None else f"guard:{symbol}"
        self.immediate = immediate
        self.epoch: int | None = None
        self.generation = 0
        self.trade_version: int | None = None
        # Why the last price was missing in the newest checkpoint, or None.
        self.last_problem: str | None = None
        # Re-evaluated at every write boundary, so a task that outlives the
        # environment it started under cannot keep writing.
        self.route_check = route_check
        self.cards = cards
        self._identity: sqlite3.Row | None = None
        self._start_route = route

    @property
    def reader(self) -> Any:
        return self._reader

    @reader.setter
    def reader(self, value: Any) -> None:
        inner = value.inner if isinstance(value, _CountingReader) else value
        self._reader = _CountingReader(inner, self)

    def _count_read(self) -> None:
        with self._io_lock:
            self.io_seq += 1

    def prepare_writer(self) -> None:
        """Finish writer clock and exchange-info reads before the sizing checkpoint."""
        writer = unwrap_writer(self.writer)
        prepare = getattr(writer, "prepare_write", None)
        self.prepared = None
        if callable(prepare):
            self._count_read()
            self.prepared = prepare()

    def symbol_filters(self) -> Any:
        """The venue filters, read once per task and cached. A read failure raises and is not cached.

        Sizing paths call this BEFORE their final checkpoint, so the read never
        invalidates the checkpoint that authorises the write.
        """
        if self._filters is None:
            self._count_read()
            self._filters = self.writer.symbol_filters(self.symbol)
        return self._filters

    def now_ms(self) -> int:
        return self.wall_ms()

    def recheck_route(self) -> WriteRoute:
        """The route as of now. A changed kind or a refusal stops the write."""
        if self.route_check is None:
            return self.route
        fresh = self.route_check()
        self.route = fresh
        if fresh.allowed and fresh.kind != self._start_route.kind:
            return WriteRoute(ROUTE_NONE, "route_changed")
        return fresh

    def identity(self) -> sqlite3.Row | None:
        if self._identity is None:
            self._identity = identity_row(self.conn, self.intent_id)
        return self._identity


class _CountingReader:
    """The task's reader. Every call counts as one venue read on ``ProtectCtx.io_seq``."""

    def __init__(self, inner: Any, ctx: ProtectCtx) -> None:
        self.inner = inner
        self._ctx = ctx

    def _count_worker(self, reader: Any) -> _CountingReader:
        """Share only the task counter with the fan's thread-local reader."""
        return _CountingReader(reader, self._ctx)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if name.startswith("_") or not callable(attr):
            return attr
        ctx = self._ctx

        def counted(*args: Any, **kwargs: Any) -> Any:
            ctx._count_read()
            return attr(*args, **kwargs)

        return counted


def _wall() -> int:
    return int(time.time() * _MS_PER_S)


def _mono() -> int:
    return int(time.monotonic() * _MS_PER_S)


_NO_REBIND = contextlib.nullcontext()


def emit(ctx: ProtectCtx, kind: str, step: str, *, attempt_id: str | None = None, **detail: object) -> None:
    """Append one append-only event. A failed write is logged and never raises."""
    payload: dict[str, object] = {"step": step, "generation": ctx.generation}
    payload.update(detail)
    try:
        with (
            transaction(ctx.conn),
            contract._rebinding(ctx) if contract.is_boundary(kind, step) else _NO_REBIND,
        ):
            append_event_in_tx(
                ctx.conn,
                kind=kind,
                now_ms=ctx.now_ms(),
                venue=ctx.venue,
                symbol=ctx.symbol,
                epoch=ctx.epoch,
                intent_id=ctx.intent_id,
                attempt_id=attempt_id,
                detail=payload,
            )
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick protect event failed: %s: %s", type(exc).__name__, exc)


@dataclass(frozen=True)
class NoticeCtx:
    """An idle guard can deliver a notice without obtaining a venue reader, writer or lease."""

    conn: sqlite3.Connection
    alerts: Alerter
    venue: str
    symbol: str
    intent_id: str
    generation: int
    now_ms: Callable[[], int]
    epoch: int | None = None


def emit_raising(
    ctx: ProtectCtx | NoticeCtx,
    kind: str,
    step: str,
    *,
    attempt_id: str | None = None,
    only_if: Callable[[], bool] | None = None,
    **detail: object,
) -> None:
    """Check any append condition under the same write lock as the event."""
    payload: dict[str, object] = {"step": step, "generation": ctx.generation}
    payload.update(detail)
    boundary = contract.is_boundary(kind, step)
    if boundary and isinstance(ctx, NoticeCtx):
        raise ValueError("notice_boundary")
    with (
        transaction(ctx.conn),
        contract._rebinding(ctx) if boundary and isinstance(ctx, ProtectCtx) else _NO_REBIND,
    ):
        if only_if is not None and not only_if():
            return
        append_event_in_tx(
            ctx.conn,
            kind=kind,
            now_ms=ctx.now_ms(),
            venue=ctx.venue,
            symbol=ctx.symbol,
            epoch=ctx.epoch,
            intent_id=ctx.intent_id,
            attempt_id=attempt_id,
            detail=payload,
        )


def notify(ctx: ProtectCtx | NoticeCtx, kind: str, *, once: bool = False, qty: str | None = None) -> bool:
    """One Telegram line through the shared alert claim. No retry wording.

    A few kinds carry the owner's release button when ``ctx.cards`` is on. The
    button holds the generation and ledger watermark it was drawn with.
    ``True`` means Telegram delivered the message.
    """
    try:
        kwargs: dict[str, Any] = {}
        if isinstance(ctx, ProtectCtx) and ctx.cards and kind in CARD_KINDS:
            from jarvise_assist.quick_live.owner_actions import release_keyboard

            kwargs["markup"] = release_keyboard(ctx.intent_id, ctx.generation, ctx.trade_version)
        return bool(
            ctx.alerts.try_send(
                ctx.conn,
                kind=kind,
                symbol=ctx.symbol,
                intent=ctx.intent_id,
                generation=ctx.generation,
                now_ms=ctx.now_ms(),
                text=alert_text(kind, ctx.symbol, qty),
                defer=isinstance(ctx, NoticeCtx),
                once=once,
                **kwargs,
            )
        )
    except Exception as exc:
        logger.warning("quick protect alert failed: %s: %s", type(exc).__name__, exc)
        return False


def _guard_module() -> Any:
    # Imported on use: guard imports this package's pool, so a module-level
    # import here would be circular.
    from jarvise_assist.quick_live import guard

    return guard


def take_checkpoint(ctx: ProtectCtx) -> Checkpoint:
    """One checkpoint, stamped with ``io_seq`` and observed by the contract on every path.

    The orders and algo orders it read are passed to ``protect_contract.observe``
    (sightings, and the obligations a zero position or a forbidden sighting call
    for), including a read whose ingest or trade pages failed.
    """
    ctx._last_books = None
    ctx._last_position = (None, None)
    contract.bound_token(ctx)
    cp = _take_checkpoint(ctx)
    if not cp.complete:
        qty, side = ctx._last_position
        cp = replace(cp, exchange_qty=qty if qty is not None else cp.exchange_qty, exchange_side=side)
    books = ctx._last_books
    ctx._last_books = None
    if books is not None or cp.exchange_qty is not None:
        orders, algos = books if books is not None else (None, None)
        if not contract.observe(
            ctx,
            orders,
            algos,
            exchange_qty=cp.exchange_qty,
            exchange_side=cp.exchange_side,
            owner_qty=cp.owner_qty if cp.complete else None,
        ):
            cp = replace(cp, complete=False, reason="evidence_failed")
    return replace(cp, io_seq=ctx.io_seq)


def _take_checkpoint(ctx: ProtectCtx) -> Checkpoint:
    """Re-ingest every trade, then read the position and orders fresh.

    Complete only when: the ledger ingest succeeded, no trade is newer than
    the ledger watermark, the intent has no pending, conflict, external or
    overfill flag, the position is one known row, the bot quantity does not
    exceed it, and the whole read stayed inside ``quick_reread_budget_s``.
    Anything else is incomplete, and an incomplete checkpoint authorises no write.
    """
    guard = _guard_module()
    start = ctx.now_ms()
    deadline = start + ctx.settings.reread_budget_s * _MS_PER_S
    ctx.last_problem = None

    def timeout() -> int | None:
        """Seconds for the next read: the read timeout, capped by what is left of the budget."""
        left = deadline - ctx.now_ms()
        if left <= 0:
            return None
        return max(1, min(ctx.settings.read_timeout_s, -(-left // _MS_PER_S)))

    # Guard-scoped schedule (§3.5.1, §3.5.3, §3.5.9), ONE read and ONE ingest.
    # ``read_symbol`` asks the exchange clock, ``positionRisk(symbol)``,
    # strict ``openOrders(symbol)`` and ``openAlgoOrders(symbol)`` under the
    # symbol budget, then at most ``quick_trades_max_pages`` trade pages. Those
    # are the ONLY reads: no account-wide list, account figure, income, query of
    # an attempt or an algo parent. ``ingest_symbol_read`` then stores exactly
    # what was observed through the ledger's own transaction. The orders and
    # position used below are the ones that were ingested, not a second read, so
    # a trade that lands afterwards cannot be seen by one half of the
    # checkpoint and not the other. The whole checkpoint still runs under
    # ``quick_reread_budget_s``: missing it is fail-closed (no write, a
    # ``budget_breach`` event, the ``sla_no_proof`` alert).
    try:
        read = read_symbol(
            ctx.conn,
            ctx.reader,
            venue=ctx.venue,
            account_fp=ctx.account_fp,
            symbol=ctx.symbol,
            settings=ctx.settings,
            ledger_settings=_ledger_settings(ctx.conn),
            clock=ctx.mono_ms,
            now_ms=ctx.wall_ms(),
            fan=ctx.read_fan,
        )
    except Exception as exc:  # a reader or ledger fault is "no proof"
        logger.warning("quick checkpoint read failed: %s", type(exc).__name__)
        return _incomplete("read_failed", start)
    if isinstance(read, LedgerResult):
        # A position read that succeeded before a later stage (trade pages) failed
        # still observed the venue quantity: kept for cleanup, never for ownership.
        ctx._last_position = (read.observed_qty, read.observed_side)
        if read.orders is not None or read.algos is not None:
            ctx._last_books = (list(read.orders or ()), list(read.algos or ()))
        if read.reason in _BUDGET_REASONS:
            breach = _budget_breach(ctx, start, read.reason)
            return replace(breach, exchange_qty=read.observed_qty)
        return _incomplete(read.reason, start, exchange_qty=read.observed_qty)
    ctx._last_books = (list(read.orders), list(read.algos))
    _, observed, observed_side, _ = guard._position_fields(list(read.positions))
    ctx._last_position = (observed, observed_side)
    try:
        done = ingest_symbol_read(
            ctx.conn,
            read,
            venue=ctx.venue,
            account_fp=ctx.account_fp,
            now_ms=ctx.wall_ms(),
        )
    except Exception as exc:  # reader and ledger errors are all "no proof"
        logger.warning("quick checkpoint ingest failed: %s", type(exc).__name__)
        return _incomplete("ingest_error", start)
    if not done.ok:
        # Ownership stays fail-closed, but a venue quantity observed on this
        # same read is still usable for leftover cancellation (flat + lagging
        # trades is ``ledger_position_mismatch``).
        _mark, observed, _side, _entry = guard._position_fields(list(read.positions))
        return _incomplete(f"ledger_{done.reason}", start, exchange_qty=observed)
    if timeout() is None:
        return _budget_breach(ctx, start, "after_ingest")
    cursor = _trade_cursor(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
    ctx.trade_version = cursor
    positions, orders, algos = read.positions, read.orders, read.algos
    mark, qty, side, entry = guard._position_fields(list(positions))
    if qty is None:
        return _incomplete("position_unknown", start)
    stops, working = guard._parse_orders(list(orders), list(algos), now_ms=ctx.wall_ms())
    last: Decimal | None = None
    last_age_ms: int | None = None
    acquired_ms: int | None = None
    if guard._needs_last(stops):
        # An owner CONTRACT_PRICE stop is judged against the last price, as the
        # read pass does. With no fresh last that stop is not counted as cover
        # (``guard_core._reference`` returns None), which is not proof of
        # anything either way. The rest of the checkpoint is still complete, so
        # our own MARK_PRICE stop may go on top of it; the owner's stop stays.
        # Each checkpoint asks again, so this is never remembered as permanent,
        # and the owner is told every time the repeat window allows.
        # It is the one extra read, and it is paid from what is left of the
        # symbol budget; none left is "unavailable", not a wait.
        last_timeout = read.wave.timeout()
        problem: str | None = None
        if last_timeout is None:
            last = None
            problem = "symbol_budget"
        else:
            try:
                last = read.scoped.last_price(last_timeout)
            except (QuickReadError, TimeoutError, OSError, AttributeError, TypeError) as exc:
                last = None
                problem = type(exc).__name__
        if not isinstance(last, Decimal) or not last.is_finite() or last <= 0:
            last = None
            problem = problem or "no_quote"
        if last is None:
            emit(ctx, "protect_restore", "last_unavailable", reason=problem)
            notify(ctx, "stale_last")
            ctx.last_problem = problem
        else:
            acquired_ms = ctx.now_ms()
    book = guard._book_snapshot(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.wall_ms(), ctx.core)
    if book.intent_id is not None and book.intent_id != ctx.intent_id:
        return _incomplete("other_intent", start, exchange_qty=qty)
    ctx.generation = book.generation
    if book.conflict:
        # A contradicted ledger is an ownership question, not a wait.
        return _incomplete("conflict", start, exchange_qty=qty)
    if book.pending:
        return _incomplete("pending", start, exchange_qty=qty)
    if timeout() is None:
        return _budget_breach(ctx, start, "checkpoint")
    if acquired_ms is not None:
        last_age_ms = max(0, ctx.now_ms() - acquired_ms)
    flip = bool(qty > 0 and book.bot_qty > 0 and side is not None and side != book.side)
    if book.bot_qty > qty:
        return _incomplete("bot_above_position", start, exchange_qty=qty)
    restore_trigger = None
    if ctx.check_restore_trigger and ctx._filters is not None:
        level = restored_stop_level(ctx.conn, ctx.intent_id)
        if level is not None:
            restore_trigger = tick_stop(book.side, level, ctx._filters.tick_size)
    snap = GuardSnapshot(
        restore_trigger=restore_trigger,
        symbol=ctx.symbol,
        phase=book.phase,
        side=book.side,
        bot_qty=book.bot_qty,
        exchange_qty=qty,
        mark=mark,
        last=last,
        last_age_ms=last_age_ms,
        entry=entry,
        intent_id=ctx.intent_id,
        generation=book.generation,
        armed=True,
        exchange_known=True,
        checkpoint_complete=True,
        stops=tuple(stops),
        working=tuple(working),
        pending=False,
        conflict=False,
        attributed=True,
    )
    owner_qty = max(Decimal("0"), qty - book.bot_qty)
    return Checkpoint(
        complete=True,
        reason="complete",
        taken_ms=start,
        snap=snap,
        bot_qty=book.bot_qty,
        exchange_qty=qty,
        owner_qty=owner_qty,
        mixed=owner_qty > 0,
        flip=flip,
        generation=book.generation,
        trade_version=cursor,
        side=book.side,
        exchange_side=side,
        mark=mark,
        entry=entry,
        stops=tuple(stops),
        working=tuple(working),
        algos=tuple(dict(row) for row in algos if isinstance(row, dict)),
        done_ms=ctx.now_ms(),
    )


def checkpoint_usable(ctx: ProtectCtx, cp: Checkpoint) -> bool:
    """False for an incomplete, stale, or since-moved checkpoint.

    Stale means older than the re-read budget. Moved means the ledger watermark
    or the generation changed after the checkpoint was taken. The check reads
    the database only.
    """
    if not cp.complete or cp.snap is None:
        return False
    if ctx.now_ms() - cp.taken_ms > ctx.settings.reread_budget_s * _MS_PER_S:
        return False
    if _trade_cursor(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol) != cp.trade_version:
        return False
    row = ctx.conn.execute(
        """
        SELECT position_gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY position_gen DESC LIMIT 1
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol),
    ).fetchone()
    generation = 0 if row is None else int(row["position_gen"])
    return generation == cp.generation


@dataclass(frozen=True)
class WriteResult:
    """What one write attempt did. ``sent`` is true when the order may be on the wire.

    A possibly dispatched order is ``sent`` even when the answer was lost. The
    caller must never send that attempt again: the replacement rules in
    ``fence.decide_leg_send`` decide what may follow.
    """

    sent: bool
    state: str | None
    outcome: str | None
    reason: str
    attempt_id: str
    body: dict[str, Any] | None = None
    dry_run: bool = False
    code: str | None = None
    over_budget: bool = False
    # The contract barrier's verdict when it refused (``STALE_TASK``, ``REREAD``,
    # ``HANDOVER``, ``EVIDENCE``, ``REFUSE``); None when the barrier allowed the write.
    verdict: str | None = None


def attempt_row(conn: sqlite3.Connection, attempt_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT state, terminal_outcome, exchange_order_id FROM assist_quick_attempt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()


def _ensure_lease(ctx: ProtectCtx) -> str | None:
    """Hold the guard lease. Returns a refusal reason, or None when ``ctx.epoch`` is valid."""
    wall = ctx.wall_ms()
    mono = ctx.mono_ms()
    if ctx.epoch is not None:
        renewed = renew_lease(
            ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.holder, ctx.epoch, wall, mono
        )
        if renewed.ok:
            return None
    granted = acquire_symbol_lease(
        ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.holder, wall, mono, purpose="guard"
    )
    if not granted.ok or granted.epoch is None:
        return f"lease_{granted.reason}"
    ctx.epoch = granted.epoch
    return None


def release_task_lease(ctx: ProtectCtx) -> None:
    """Drop the guard lease at the end of a task. The epoch is kept for the next holder."""
    if ctx.epoch is None:
        return
    try:
        release_lease(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.holder, ctx.epoch, ctx.wall_ms())
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick protect lease release failed: %s", type(exc).__name__)
    ctx.epoch = None


_OP_LEGS = {
    contract.Op.PLACE_STOP: {"sl"},
    contract.Op.SWAP_STOP: {"sl"},
    contract.Op.PLACE_TP: {"tp1", "tp2"},
    contract.Op.CLOSE: {"close"},
    contract.Op.TRIM: {"trim"},
    contract.Op.CANCEL: {"cancel"},
}

_TIMING_OPS = frozenset({contract.Op.CLOSE, contract.Op.TRIM})


def _timing_route(kind: str) -> str:
    if kind == ROUTE_PAPER:
        return "paper"
    if kind == ROUTE_EXCHANGE:
        return "exchange"
    return "none"


def _dispatch_valid_ms(ctx: ProtectCtx) -> int | None:
    try:
        return resolve_fence_settings(None, ctx.conn).dispatch_valid_ms
    except (sqlite3.Error, ValueError):
        return None


def _emit_dispatch_timing(
    ctx: ProtectCtx,
    *,
    op: contract.Op,
    cp: Checkpoint,
    leg: str,
    attempt_id: str,
    result: WriteResult,
    route: str,
    write_start_ms: int | None,
    write_end_ms: int | None,
) -> None:
    """One close/trim timing event. Best-effort; never changes ``WriteResult``."""
    age = None if write_start_ms is None else write_start_ms - cp.taken_ms
    emit(
        ctx,
        contract.CONTRACT_EVENT,
        "dispatch_timing",
        attempt_id=attempt_id,
        op=str(op),
        leg=leg,
        route=route,
        checkpoint_taken_ms=cp.taken_ms,
        checkpoint_done_ms=cp.done_ms,
        write_start_ms=write_start_ms,
        write_end_ms=write_end_ms,
        checkpoint_age_ms=age,
        dispatch_valid_ms=_dispatch_valid_ms(ctx),
        result=result.reason,
        verdict=result.verdict,
        sent=result.sent,
        dry_run=result.dry_run,
    )


def _finish_write(
    ctx: ProtectCtx,
    *,
    op: contract.Op,
    cp: Checkpoint | None,
    leg: str,
    attempt_id: str,
    result: WriteResult,
    route: str,
    write_start_ms: int | None = None,
    write_end_ms: int | None = None,
) -> WriteResult:
    if op in _TIMING_OPS and cp is not None:
        _emit_dispatch_timing(
            ctx,
            op=op,
            cp=cp,
            leg=leg,
            attempt_id=attempt_id,
            result=result,
            route=route,
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    return result


def send_write(
    ctx: ProtectCtx,
    *,
    op: contract.Op,
    cp: Checkpoint | None,
    qty: Decimal | None,
    target: contract.OwnedOrder | None,
    leg: str,
    leg_gen: int,
    attempt_id: str,
    client_id: str,
    call: Callable[[Any, DispatchContext | None], dict[str, Any]],
    target_client_id: str | None = None,
    close_inputs: CloseDupInputs | None = None,
    swap: StopSwapProof | None = None,
    close_reason: str | None = None,
) -> WriteResult:
    """The only venue write in PR-4b.

    ``protect_contract.barrier`` runs first, for the paper route too: the task's
    episode token, a final checkpoint, the ownership class, the quantity, the
    cleanup obligation, the close authority and the cancel target (``op``, ``cp``,
    ``qty``, ``target`` are keyword-only with no default, so every caller states
    them). Then: no route, no write. Paper reaches ``PaperAdapter`` and stops
    there. On an exchange route the attempt row is written by the adapter's fenced
    dispatch before any byte is sent; this function adds the lease, the identity
    allow-list and the expected token the fence re-checks. An exception after the
    dispatch started leaves the attempt row as the record: a row that is not
    ``ABORTED`` counts as possibly sent.
    """
    verdict = contract.barrier(ctx, op=op, cp=cp, qty=qty, target=target, close_reason=close_reason)
    if not verdict.ok:
        if verdict.kind == contract.STALE_TASK:
            extra: dict[str, object] = {}
            if op in _TIMING_OPS and cp is not None:
                extra["checkpoint_taken_ms"] = cp.taken_ms
                extra["checkpoint_age_ms"] = ctx.now_ms() - cp.taken_ms
            emit(ctx, contract.CONTRACT_EVENT, "stale_task", attempt_id=attempt_id, leg=leg, **extra)
        return WriteResult(False, None, None, verdict.reason, attempt_id, verdict=verdict.kind)

    def finish(
        result: WriteResult,
        *,
        route: str,
        write_start_ms: int | None = None,
        write_end_ms: int | None = None,
    ) -> WriteResult:
        return _finish_write(
            ctx,
            op=op,
            cp=cp,
            leg=leg,
            attempt_id=attempt_id,
            result=result,
            route=route,
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )

    if leg not in _OP_LEGS[op]:
        return finish(
            WriteResult(False, None, None, "leg_mismatch", attempt_id, verdict=contract.REFUSE),
            route="none",
        )
    if (op is contract.Op.SWAP_STOP) != (swap is not None):
        return finish(
            WriteResult(False, None, None, "swap_proof", attempt_id, verdict=contract.REFUSE),
            route="none",
        )
    # The environment gate is read again here, at the write boundary, so a task
    # that outlived the route it started with cannot keep writing.
    route = ctx.recheck_route()
    route_name = _timing_route(route.kind)
    if not route.allowed:
        return finish(
            WriteResult(False, None, None, f"route_{route.reason}", attempt_id),
            route="none",
        )
    if leg in {"sl", "tp1", "tp2", "close", "trim"}:
        _intent, stored = stored_intent_state(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol)
        if stored in {"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"}:
            return finish(WriteResult(False, None, None, "lifecycle", attempt_id), route=route_name)
    paper_writer = isinstance(unwrap_writer(ctx.writer), PaperAdapter)
    if route.kind == ROUTE_PAPER:
        if not paper_writer:
            # A simulated route must never reach a signed implementation.
            return finish(
                WriteResult(False, None, None, "paper_needs_paper_adapter", attempt_id),
                route="paper",
            )
        if is_simulated_trade(ctx.conn, ctx.intent_id):
            return _send_simulated_paper(
                ctx,
                finish=finish,
                cp=cp,
                leg=leg,
                leg_gen=leg_gen,
                attempt_id=attempt_id,
                client_id=client_id,
                call=call,
                target=target,
            )
        write_start_ms = ctx.now_ms()
        try:
            call(ctx.writer, None)
        except SignedWriteRefused:
            write_end_ms = ctx.now_ms()
            return finish(
                WriteResult(False, None, None, "dry_run", attempt_id, dry_run=True),
                route="paper",
                write_start_ms=write_start_ms,
                write_end_ms=write_end_ms,
            )
        write_end_ms = ctx.now_ms()
        return finish(
            WriteResult(False, None, None, "dry_run", attempt_id, dry_run=True),
            route="paper",
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    if route.kind != ROUTE_EXCHANGE:
        return finish(WriteResult(False, None, None, "route", attempt_id), route="none")
    if paper_writer:
        return finish(
            WriteResult(False, None, None, "exchange_needs_signed_adapter", attempt_id),
            route="exchange",
        )
    refused = _ensure_lease(ctx)
    if refused is not None or ctx.epoch is None:
        return finish(WriteResult(False, None, None, refused or "lease", attempt_id), route="exchange")
    ident = ctx.identity()
    spec = AttemptSpec(
        attempt_id=attempt_id,
        intent_id=ctx.intent_id,
        venue=ctx.venue,
        account_fp=ctx.account_fp,
        symbol=ctx.symbol,
        leg=leg,
        leg_gen=leg_gen,
        position_gen=contract.bound_token(ctx).position_gen,
        client_order_id=client_id,
        holder=ctx.holder,
        epoch=ctx.epoch,
        target_client_order_id=target_client_id if op is contract.Op.CANCEL else None,
        target_exchange_order_id=(
            target.exchange_id if op is contract.Op.CANCEL and target is not None else None
        ),
        expected_lifecycle=None if ctx.bound is None else ctx.bound.lifecycle,
        expected_boundary=None if ctx.bound is None else ctx.bound.boundary_id,
        expected_trade_version=None if cp is None else cp.trade_version,
        checkpoint_taken_ms=None if cp is None else cp.taken_ms,
    )
    allow = BlockedWrite(
        origin="quick",
        venue=ctx.venue,
        expected_trade_fp=None if ident is None else str(ident["trade_key_fp"]),
        expected_read_fp=None if ident is None else str(ident["read_key_fp"]),
    )
    dispatch = DispatchContext(
        spec=spec,
        allow=allow,
        close=close_inputs,
        swap=swap,
        prepared=ctx.prepared if op in {contract.Op.CLOSE, contract.Op.TRIM} else None,
    )
    began_ms = ctx.mono_ms()
    write_start_ms = ctx.now_ms()
    try:
        body = call(ctx.writer, dispatch)
        write_end_ms = ctx.now_ms()
        if leg in {"sl", "tp1", "tp2"}:
            answer = validate_answer(body, ctx.symbol, algo=True, client_id=client_id)
            if answer is not None and answer.trigger_evidence:
                contract.observe_parents(
                    ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, (answer,), ctx.wall_ms()
                )
    except QuickTransportError as exc:
        write_end_ms = ctx.now_ms()
        if str(exc.reason) == "stale_task":
            contract.emit_contract(ctx, "stale_task", attempt_id=attempt_id, leg=leg)
            return finish(
                WriteResult(False, None, None, "stale_task", attempt_id, verdict=contract.STALE_TASK),
                route="exchange",
                write_start_ms=write_start_ms,
                write_end_ms=write_end_ms,
            )
        return finish(
            _after_error(ctx, attempt_id, exc.sent, str(exc.reason), exc.category, began_ms),
            route="exchange",
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    except UnfencedWrite:
        write_end_ms = ctx.now_ms()
        return finish(
            WriteResult(False, None, None, "unfenced", attempt_id),
            route="exchange",
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    except Exception as exc:  # the row decides whether it may be on the wire
        write_end_ms = ctx.now_ms()
        logger.warning("quick protect write failed: %s", type(exc).__name__)
        return finish(
            _after_error(ctx, attempt_id, True, type(exc).__name__, None, began_ms),
            route="exchange",
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    row = attempt_row(ctx.conn, attempt_id)
    state = None if row is None else str(row["state"])
    outcome = None if row is None or row["terminal_outcome"] is None else str(row["terminal_outcome"])
    return finish(
        WriteResult(
            True,
            state,
            outcome,
            "sent",
            attempt_id,
            body=body if isinstance(body, dict) else None,
            over_budget=_over_write_budget(ctx, began_ms),
        ),
        route="exchange",
        write_start_ms=write_start_ms,
        write_end_ms=write_end_ms,
    )


def _send_simulated_paper(
    ctx: ProtectCtx,
    *,
    finish: Callable[..., WriteResult],
    cp: Checkpoint | None,
    leg: str,
    leg_gen: int,
    attempt_id: str,
    client_id: str,
    call: Callable[[Any, DispatchContext | None], dict[str, Any]],
    target: contract.OwnedOrder | None,
) -> WriteResult:
    """Lease, local journal write, and an exchange-shaped result. Never signs."""
    refused = _ensure_lease(ctx)
    if refused is not None or ctx.epoch is None:
        return finish(WriteResult(False, None, None, refused or "lease", attempt_id), route="paper")
    began_ms = ctx.mono_ms()
    write_start_ms = ctx.now_ms()
    mark = None if cp is None else cp.mark
    writer = PaperVenueWriter(
        ctx.conn,
        account_fp=ctx.account_fp,
        intent_id=ctx.intent_id,
        symbol=ctx.symbol,
        holder=ctx.holder,
        epoch=ctx.epoch,
        attempt_id=attempt_id,
        client_id=client_id,
        leg=leg,
        leg_gen=leg_gen,
        mark=mark,
        now_ms=write_start_ms,
        target_exchange_id=None if target is None else target.exchange_id,
    )
    try:
        with transaction(ctx.conn):
            stale = _paper_write_stale(ctx, cp)
            if stale is not None:
                raise PaperVenueError(stale)
            body = call(writer, None)
        write_end_ms = ctx.now_ms()
    except PaperVenueError as exc:
        write_end_ms = ctx.now_ms()
        reason = "stale_task" if exc.reason == "stale_task" else exc.reason
        verdict = contract.STALE_TASK if reason == "stale_task" else None
        if reason == "stale_task":
            contract.emit_contract(ctx, "stale_task", attempt_id=attempt_id, leg=leg)
        return finish(
            WriteResult(False, None, None, reason, attempt_id, verdict=verdict),
            route="paper",
            write_start_ms=write_start_ms,
            write_end_ms=write_end_ms,
        )
    row = attempt_row(ctx.conn, attempt_id)
    state = None if row is None else str(row["state"])
    outcome = None if row is None or row["terminal_outcome"] is None else str(row["terminal_outcome"])
    return finish(
        WriteResult(
            True,
            state,
            outcome,
            "sent",
            attempt_id,
            body=body if isinstance(body, dict) else None,
            over_budget=_over_write_budget(ctx, began_ms),
        ),
        route="paper",
        write_start_ms=write_start_ms,
        write_end_ms=write_end_ms,
    )


def _paper_write_stale(ctx: ProtectCtx, cp: Checkpoint | None) -> str | None:
    lease = ctx.conn.execute(
        "SELECT holder_id, epoch FROM assist_quick_lease WHERE venue=? AND account_fp=? AND symbol=?",
        (ctx.venue, ctx.account_fp, ctx.symbol),
    ).fetchone()
    if lease is None or ctx.epoch is None:
        return "stale_task"
    if str(lease["holder_id"] or "") != ctx.holder or int(lease["epoch"]) != int(ctx.epoch):
        return "stale_task"
    if contract.current_token(ctx) != contract.bound_token(ctx):
        return "stale_task"
    if cp is not None and _trade_cursor(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol) != cp.trade_version:
        return "stale_task"
    return None


def _over_write_budget(ctx: ProtectCtx, began_ms: int) -> bool:
    """True when one write (dispatch persistence and send) took longer than its budget.

    The transport timeout and the lease horizon are separate numbers; this one
    only decides whether the restoration claim still holds (§3.5.9).
    """
    return ctx.mono_ms() - began_ms > ctx.settings.write_budget_s * _MS_PER_S


def unwrap_writer(writer: Any) -> Any:
    """The adapter inside a factory-owned wrapper, or the writer itself."""
    return getattr(writer, "owned_adapter", writer)


def _after_error(
    ctx: ProtectCtx,
    attempt_id: str,
    said_sent: bool,
    reason: str,
    code: str | None,
    began_ms: int | None = None,
) -> WriteResult:
    row = attempt_row(ctx.conn, attempt_id)
    state = None if row is None else str(row["state"])
    outcome = None if row is None or row["terminal_outcome"] is None else str(row["terminal_outcome"])
    if state is None or state == "ABORTED":
        possibly_sent = False
    else:
        possibly_sent = True
    if said_sent:
        possibly_sent = True
    over = began_ms is not None and _over_write_budget(ctx, began_ms)
    return WriteResult(possibly_sent, state, outcome, reason, attempt_id, code=code, over_budget=over)


def sync_attempts(ctx: ProtectCtx, legs: tuple[str, ...]) -> list[tuple[str, str, str]]:
    """Query every accepted-not-terminal or unknown placement attempt of ``legs`` and ingest the answer.

    A terminal status by query is the only thing that frees a leg for a new
    attempt (spec §3.2 item 3). A missing order, a timeout or a bad body proves
    nothing and changes nothing. Returns ``(attempt_id, leg, status)`` for each
    attempt that moved to a terminal state.

    ``cancel`` attempts are never queried here: their own client id is synthetic.
    When ``cancel`` is asked and one is unresolved, ``protect_contract.reconcile_cancels``
    settles it by its target on a fresh snapshot.
    """
    placement = tuple(leg for leg in legs if leg != "cancel")
    moved: list[tuple[str, str, str]] = []
    if placement:
        moved = _sync_placements(ctx, placement)
    if "cancel" in legs:
        unresolved = ctx.conn.execute(
            """
            SELECT 1 FROM assist_quick_attempt
            WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND leg='cancel'
              AND state IN ('ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD')
            LIMIT 1
            """,
            (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id),
        ).fetchone()
        if unresolved is not None:
            snap = contract.snapshot(ctx)
            if snap is not None:
                contract.reconcile_cancels(ctx, snap)
    return moved


def _sync_placements(ctx: ProtectCtx, legs: tuple[str, ...]) -> list[tuple[str, str, str]]:
    marks = ",".join("?" for _ in legs)
    rows = ctx.conn.execute(
        f"""
        SELECT attempt_id, leg FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=?
          AND leg IN ({marks}) AND state IN ('ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD')
        ORDER BY created_at_ms, attempt_id
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, *legs),
    ).fetchall()
    moved: list[tuple[str, str, str]] = []
    registry = {item.attempt_id: item for item in contract.ctx_owned(ctx)}
    for row in rows:
        order = registry.get(str(row["attempt_id"]))
        if order is None:
            continue
        status = contract.query_owned(ctx, order, by_client=order.exchange_id is None)
        if status in {"REJECTED", "FILLED", "EXPIRED", "CANCELED"}:
            moved.append((str(row["attempt_id"]), str(row["leg"]), status))
    return moved


def next_leg_index(
    conn: sqlite3.Connection, ctx_intent: str, venue: str, account_fp: str, tag: str, floor: int
) -> int:
    """Next free ``<tag><n>`` index for this intent, never below ``floor``.

    ``sl0``, ``sl1`` and ``c0`` belong to the PLANNED fallback rows, so a new
    attempt starts at ``floor`` (2 for stops, 1 for closes) and every attempt
    gets a distinct client id.
    """
    rows = conn.execute(
        """
        SELECT client_order_id FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND intent_id=?
        """,
        (venue, account_fp, ctx_intent),
    ).fetchall()
    highest = floor - 1
    for row in rows:
        text = str(row["client_order_id"])
        head, _sep, tail = text.rpartition("-")
        if head == "" or not tail.startswith(tag) or not tail[len(tag) :].isdigit():
            continue
        highest = max(highest, int(tail[len(tag) :]))
    return highest + 1


def leg_ids(intent_id: str, tag: str, index: int) -> tuple[str, str]:
    """``(attempt_id, client_order_id)`` for ``<tag><index>``."""
    slot = f"{tag}{index}"
    return f"{intent_id}:{slot}", planned_client_id(intent_id, slot)


@dataclass
class FailureCount:
    fails: int = 0
    reasons: list[str] = field(default_factory=list)


def replace_failures(conn: sqlite3.Connection, intent_id: str, position_gen: int) -> FailureCount:
    """Failed Quick-owned re-places or verifies since the last good one, this generation.

    Only ``protect_restore`` ``fail`` events count. An owner cancel, a refused
    send and a rejected upgrade write no ``fail`` event, so they never count.
    """
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind='protect_restore'
        ORDER BY id
        """,
        (intent_id,),
    ).fetchall()
    found = FailureCount()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict) or detail.get("generation") != position_gen:
            continue
        step = detail.get("step")
        if step == "ok":
            found = FailureCount()
        elif step == "fail":
            found.fails += 1
            found.reasons.append(str(detail.get("reason", "")))
    return found
