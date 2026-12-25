"""The protective-order contract: one answer to "may this write or transition happen now?".

Every protective venue write and every lifecycle transition of a Quick intent asks
this module, for this episode, under this ownership, on this evidence. Nothing here
opens a socket except ``snapshot`` and ``prove_terminal`` (GET only); ``barrier``,
``transition`` and ``alert_still_true`` read the database only.

Vocabulary (docs/ops/quick-live.md, "Protective-order contract"):

* **Episode token** ``(intent_id, position_gen, lifecycle, boundary_id)``. A task is
  bound to the token it was selected in. Any lifecycle change or boundary event
  (``protect_hold`` released/rearmed/detached/quarantine, ``protect_mixed_exit``
  started/done, ``protect_obligation`` open/cleared, ``protect_settle`` cleaned)
  changes it. A task that finds a different token writes nothing.
* **Final checkpoint**: complete, no venue I/O since it was taken (``io_seq``), not
  older than the re-read budget, same ledger watermark and generation.
* **Ownership class** from the final checkpoint: FLAT, FLIP, BOT_ONLY, MIXED,
  OWNER_ONLY, UNKNOWN (FLAT_KNOWN when an incomplete checkpoint saw a zero position).
* **Owned order**: a placement-leg attempt or an ``assist_quick_order_ref`` row
  (created, adopted, algo_child) of this intent on this venue, account and symbol.
  A synthetic ``cancel`` attempt never owns anything.
* **Evidence** per owned order, folded from append-only ``protect_order_evidence``
  events: SEEN_LIVE, CANCEL_REQUESTED, TERMINAL_PROVEN, ABSENT_UNPROVEN. Only an
  exact-id query that answers terminal is proof; a missing answer is never proof.
* **Cleanup obligation**: ``protect_obligation`` open/cleared events. While one is
  open nothing protective is placed, closed or trimmed, and cleanup runs first.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Any

from jarvise_assist.quick_live import repo
from jarvise_assist.quick_live.fence import OutcomeView, store_exchange_id
from jarvise_assist.quick_live.order_answer import LIVE as _LIVE
from jarvise_assist.quick_live.order_answer import TERMINAL_OUTCOME as _OUTCOME
from jarvise_assist.quick_live.order_answer import OrderAnswer, positive_id, validate_answer, validated_rows
from jarvise_assist.quick_live.repo import ingest_outcome
from jarvise_ingest.db import transaction

if TYPE_CHECKING:
    from jarvise_assist.quick_live.protect_core import Checkpoint, ProtectCtx

logger = logging.getLogger(__name__)

EVIDENCE_EVENT = "protect_order_evidence"
OBLIGATION_EVENT = "protect_obligation"
CONTRACT_EVENT = "protect_contract"
MIXED_EVENT = "protect_mixed_exit"

_MS_PER_S = 1000

# Boundary events: any of these changes the episode token.
_BOUNDARY: dict[str, frozenset[str]] = {
    "protect_hold": frozenset({"released", "rearmed", "detached", "quarantine"}),
    MIXED_EVENT: frozenset({"started", "done"}),
    OBLIGATION_EVENT: frozenset({"open", "cleared"}),
    "protect_settle": frozenset({"cleaned"}),
}
_REARM: dict[str, frozenset[str]] = {"protect_hold": frozenset({"rearmed"})}

PLACEMENT_LEGS: tuple[str, ...] = ("entry", "limit", "sl", "tp1", "tp2", "close", "trim")
_ALGO_LEGS = frozenset({"sl", "tp1", "tp2"})
_UNRESOLVED = ("RECORDED", "SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD", "WRITTEN_OFF")
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED"})
_NO_PLACE_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "CLEANED", "FLAT"})
_TERMINAL = frozenset(_OUTCOME)
_STOP_TYPES = frozenset({"STOP_MARKET", "STOP", "STOP_LOSS", "STOP_LOSS_LIMIT"})
_TP_TYPES = frozenset({"TAKE_PROFIT_MARKET", "TAKE_PROFIT"})

SEEN_LIVE = "SEEN_LIVE"
CANCEL_REQUESTED = "CANCEL_REQUESTED"
TERMINAL_PROVEN = "TERMINAL_PROVEN"
ABSENT_UNPROVEN = "ABSENT_UNPROVEN"
EXCLUDED = "EXCLUDED"

# Alerts that claim something is finished. Re-checked against the database at send time.
COMPLETION_KINDS = frozenset(
    {"mixed_exit_released", "mixed_exit_done", "released_leftover_cleared", "released"}
)
STATUS_KINDS = frozenset({"mixed_exit_waiting", "released_leftover_orders"})


# --- boundary scan and episode token -----------------------------------------------------


def _detail(raw: object) -> dict[str, Any]:
    try:
        parsed = json.loads(str(raw or "{}"))
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _newest(
    conn: sqlite3.Connection, intent_id: str, wanted: dict[str, frozenset[str]], *, after: int = 0
) -> tuple[int, str, dict[str, Any]] | None:
    """``(id, kind, detail)`` of the newest event of ``wanted`` (kind to steps), or None.

    The one boundary scan. ``boundary_id``, ``episode_start``, ``mixed_pending`` and
    ``obligation_open`` are all this scan with a different step set.
    """
    kinds = sorted(wanted)
    marks = ",".join("?" for _ in kinds)
    rows = conn.execute(
        f"""
        SELECT id, kind, detail_json FROM assist_quick_event
        WHERE intent_id=? AND kind IN ({marks}) AND id>?
        ORDER BY id DESC
        """,
        (intent_id, *kinds, after),
    ).fetchall()
    for row in rows:
        detail = _detail(row["detail_json"])
        if detail.get("step") in wanted.get(str(row["kind"]), frozenset()):
            return int(row["id"]), str(row["kind"]), detail
    return None


def boundary_id(conn: sqlite3.Connection, intent_id: str) -> int:
    """Id of the newest boundary event of the intent, 0 if none."""
    found = _newest(conn, intent_id, _BOUNDARY)
    return 0 if found is None else found[0]


def episode_start(conn: sqlite3.Connection, intent_id: str) -> int:
    """Id of the newest ``rearmed`` event: where the current episode began. 0 if none."""
    found = _newest(conn, intent_id, _REARM)
    return 0 if found is None else found[0]


def is_boundary(kind: str, step: object) -> bool:
    return step in _BOUNDARY.get(kind, frozenset())


@dataclass(frozen=True)
class EpisodeToken:
    intent_id: str
    position_gen: int
    lifecycle: str | None
    boundary_id: int


def token_for(conn: sqlite3.Connection, intent_id: str) -> EpisodeToken:
    """The episode token of ``intent_id`` as stored now. Database only."""
    state_row = conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent_id,)
    ).fetchone()
    gen_row = conn.execute(
        "SELECT position_gen FROM assist_quick_identity WHERE intent_id=?", (intent_id,)
    ).fetchone()
    lifecycle = None if state_row is None else str(state_row["state"])
    generation = 0 if gen_row is None or gen_row["position_gen"] is None else int(gen_row["position_gen"])
    return EpisodeToken(intent_id, generation, lifecycle, boundary_id(conn, intent_id))


def current_token(ctx: ProtectCtx) -> EpisodeToken:
    return token_for(ctx.conn, ctx.intent_id)


def bound_token(ctx: ProtectCtx) -> EpisodeToken:
    """The token this task is bound to. A context built without one binds on first use."""
    if ctx.bound is None:
        ctx.bound = current_token(ctx)
    return ctx.bound


def stale(ctx: ProtectCtx) -> bool:
    return current_token(ctx) != bound_token(ctx)


def mixed_pending(conn: sqlite3.Connection, intent_id: str) -> bool:
    """A mixed exit started in this episode and has not recorded done."""
    found = _newest(
        conn, intent_id, {MIXED_EVENT: frozenset({"started", "done"})}, after=episode_start(conn, intent_id)
    )
    return found is not None and found[2].get("step") == "started"


def obligation_open(conn: sqlite3.Connection, intent_id: str) -> bool:
    """True while a cleanup obligation is open. A pending mixed exit is one (O1)."""
    found = _newest(conn, intent_id, {OBLIGATION_EVENT: frozenset({"open", "cleared"})})
    if found is not None and found[2].get("step") == "open":
        return True
    return mixed_pending(conn, intent_id)


def obligation_symbols(conn: sqlite3.Connection, venue: str, account_fp: str) -> set[str]:
    """Symbols of every intent with an open obligation, in any lifecycle. Database only."""
    rows = conn.execute(
        """
        SELECT DISTINCT i.intent_id, i.symbol FROM assist_quick_intent i
        JOIN assist_quick_event e ON e.intent_id = i.intent_id
        WHERE i.venue=? AND i.account_fp=? AND e.kind IN (?, ?)
        """,
        (venue, account_fp, OBLIGATION_EVENT, MIXED_EVENT),
    ).fetchall()
    return {str(row["symbol"]) for row in rows if obligation_open(conn, str(row["intent_id"]))}


# --- ownership class --------------------------------------------------------------------


class Ownership(str, Enum):
    FLAT = "FLAT"
    FLAT_KNOWN = "FLAT_KNOWN"
    FLIP = "FLIP"
    BOT_ONLY = "BOT_ONLY"
    MIXED = "MIXED"
    OWNER_ONLY = "OWNER_ONLY"
    UNKNOWN = "UNKNOWN"


def classify(cp: Checkpoint) -> Ownership:
    """The ownership class of one checkpoint. Incomplete is UNKNOWN unless it saw a zero position."""
    if not cp.complete or cp.snap is None:
        if cp.exchange_qty is not None and cp.exchange_qty == 0:
            return Ownership.FLAT_KNOWN
        return Ownership.UNKNOWN
    if cp.exchange_qty is None:
        return Ownership.UNKNOWN
    if cp.exchange_qty == 0:
        return Ownership.FLAT
    if cp.flip:
        return Ownership.FLIP
    if cp.bot_qty > 0 and (cp.owner_qty > 0 or cp.exchange_qty > cp.bot_qty):
        return Ownership.MIXED
    if cp.bot_qty > 0:
        return Ownership.BOT_ONLY
    return Ownership.OWNER_ONLY


def is_final(ctx: ProtectCtx, cp: Checkpoint | None) -> bool:
    """Complete, no venue I/O since it was taken, and still usable (age, watermark, generation)."""
    from jarvise_assist.quick_live.protect_core import checkpoint_usable

    if cp is None or not cp.complete or cp.snap is None:
        return False
    if cp.io_seq != ctx.io_seq:
        return False
    return checkpoint_usable(ctx, cp)


# --- owned orders and evidence --------------------------------------------------------------


@dataclass(frozen=True)
class OwnedOrder:
    """One order proven to belong to this intent. ``exchange_id`` is the stored form (``algo:`` prefix)."""

    kind: str  # "algo" or "regular"
    exchange_id: str | None
    client_id: str | None
    leg: str  # a placement leg, or "algo_child" / "ref"
    attempt_id: str | None = None
    attempt_state: str | None = None
    created_ms: int = 0
    symbol: str = ""

    @property
    def key(self) -> tuple[str, str]:
        if self.exchange_id:
            return (self.kind, self.exchange_id)
        return (self.kind, f"client:{self.client_id or ''}")

    @property
    def bare_id(self) -> str | None:
        if self.exchange_id is None:
            return None
        return self.exchange_id[5:] if self.exchange_id.startswith("algo:") else self.exchange_id


def _store(raw: object, *, algo: bool) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return store_exchange_id(text, algo=algo)
    except (TypeError, ValueError):
        return None


def owned_orders(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str
) -> list[OwnedOrder]:
    """Every order this intent owns, scoped to venue, account, symbol and intent.

    Sources: placement-leg attempts (never ``cancel``, never ABORTED, never an unused
    PLANNED fallback) and ``assist_quick_order_ref`` rows (created, adopted, algo_child).
    """
    marks = ",".join("?" for _ in PLACEMENT_LEGS)
    found: dict[tuple[str, str], OwnedOrder] = {}
    attempts: dict[str, OwnedOrder] = {}
    rows = conn.execute(
        f"""
        SELECT attempt_id, leg, client_order_id, exchange_order_id, state, planned_used,
               terminal_outcome, created_at_ms
        FROM assist_quick_attempt
        WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=? AND leg IN ({marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (intent_id, venue, account_fp, symbol, *PLACEMENT_LEGS),
    ).fetchall()
    for row in rows:
        state = str(row["state"])
        if state == "ABORTED" or (state == "PLANNED" and int(row["planned_used"] or 0) == 0):
            continue
        # A clean rejection never acquired an exchange id. A rejection cannot
        # erase an order we have already sighted and bound.
        if state == "TERMINAL" and row["terminal_outcome"] == "REJECTED" and not row["exchange_order_id"]:
            continue
        leg = str(row["leg"])
        algo = leg in _ALGO_LEGS
        item = OwnedOrder(
            kind="algo" if algo else "regular",
            exchange_id=_store(row["exchange_order_id"], algo=algo),
            client_id=str(row["client_order_id"] or "") or None,
            leg=leg,
            attempt_id=str(row["attempt_id"]),
            attempt_state=state,
            created_ms=int(row["created_at_ms"] or 0),
        )
        attempts[item.attempt_id or ""] = item
        found.setdefault(item.key, item)
    refs = conn.execute(
        """
        SELECT kind, exchange_id, attempt_id, role, created_at_ms, parent_exchange_id FROM assist_quick_order_ref
        WHERE intent_id=? AND venue=? AND account_fp=? AND symbol=?
          AND role IN ('created', 'adopted', 'algo_child')
          AND NOT EXISTS (
              SELECT 1 FROM assist_quick_attempt AS a
              WHERE a.attempt_id=assist_quick_order_ref.attempt_id
                AND (a.leg='cancel' OR a.state='ABORTED'
                     OR a.venue<>assist_quick_order_ref.venue
                     OR a.account_fp<>assist_quick_order_ref.account_fp
                     OR a.symbol<>assist_quick_order_ref.symbol
                     OR a.intent_id<>assist_quick_order_ref.intent_id)
          )
        ORDER BY created_at_ms
        """,
        (intent_id, venue, account_fp, symbol),
    ).fetchall()
    for ref in refs:
        algo = str(ref["kind"]) == "algo"
        exchange = _store(ref["exchange_id"], algo=algo)
        if exchange is None:
            continue
        key = ("algo" if algo else "regular", exchange)
        if key in found:
            continue
        role = str(ref["role"])
        if role == "algo_child" and (algo or not ref["parent_exchange_id"]):
            continue
        linked = attempts.get(str(ref["attempt_id"] or ""))
        if (
            role != "algo_child"
            and linked is not None
            and linked.kind == key[0]
            and linked.exchange_id is None
        ):
            # Bind the unanswered placement once. Any other id is a separate ref.
            found.pop(linked.key, None)
            item = replace(linked, exchange_id=exchange)
            attempts[str(ref["attempt_id"])] = item
            found[item.key] = item
            continue
        found[key] = OwnedOrder(
            kind=key[0],
            exchange_id=exchange,
            client_id=None,
            leg="algo_child" if role == "algo_child" else "ref",
            attempt_id=None if role == "algo_child" else str(ref["attempt_id"]),
            created_ms=int(ref["created_at_ms"] or 0),
        )
    return [replace(item, symbol=symbol) for item in found.values()]


def ctx_owned(ctx: ProtectCtx) -> list[OwnedOrder]:
    return owned_orders(ctx.conn, ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id)


@dataclass(frozen=True)
class Match:
    order: OwnedOrder | None
    conflict: bool = False


def match_row(owned: Sequence[OwnedOrder], row: dict[str, Any], *, algo: bool) -> Match:
    """Match one venue row to an owned order: exchange id first, then a placement client id.

    A client id that matches a placement attempt whose stored exchange id differs is a
    conflict: the row is not ours.
    """
    if not owned:
        return Match(None)
    answer = validate_answer(row, owned[0].symbol, algo=algo)
    if answer is None:
        return Match(None)
    return _match_ids(owned, algo, _store(answer.exchange_id, algo=algo), answer.client_id)


def _match_ids(owned: Sequence[OwnedOrder], algo: bool, venue_id: str | None, client: str | None) -> Match:
    """Also used for a locally constructed cancel target, which is not a venue row."""
    kind = "algo" if algo else "regular"
    if venue_id is not None:
        for item in owned:
            if item.kind == kind and item.exchange_id == venue_id:
                return Match(item)
    if client:
        hits = [
            item
            for item in owned
            if item.kind == kind and item.client_id == client and item.leg not in {"algo_child", "ref"}
        ]
        if len(hits) > 1:
            return Match(None, conflict=True)
        if len(hits) == 1:
            item = hits[0]
            if item.exchange_id is None or venue_id is None:
                return Match(item)
            return Match(None, conflict=True)
    return Match(None)


@dataclass(frozen=True)
class VenueSnapshot:
    """Fresh open orders and open algo orders."""

    orders: tuple[dict[str, Any], ...]
    algos: tuple[dict[str, Any], ...]
    # Include only attempts already recorded before either half of this read.
    cancel_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Sighting:
    order: OwnedOrder
    row: dict[str, Any]
    answer: OrderAnswer


def _matches(owned: Sequence[OwnedOrder], snap: VenueSnapshot | None) -> tuple[list[Sighting], int]:
    if snap is None or not owned:
        return [], 0
    matches = []
    conflicts = 0
    for algo, rows in ((False, snap.orders), (True, snap.algos)):
        for row in rows:
            answer = validate_answer(row, owned[0].symbol, algo=algo)
            if answer is None:
                continue
            found = _match_ids(owned, algo, _store(answer.exchange_id, algo=algo), answer.client_id)
            if found.conflict:
                conflicts += 1
            elif found.order is not None:
                matches.append(Sighting(found.order, row, answer))
    return matches, conflicts


def sightings(owned: Sequence[OwnedOrder], snap: VenueSnapshot | None) -> tuple[list[Sighting], int]:
    """Owned orders live on this book, at most once per target."""
    matches, conflicts = _matches(owned, snap)
    seen = {item.order.key: item for item in matches if item.answer.status in _LIVE}
    return list(seen.values()), conflicts


def _event_matches(order: OwnedOrder, detail: dict[str, Any]) -> bool:
    if detail.get("order_kind") != order.kind:
        return False
    if order.exchange_id and detail.get("exchange_id"):
        return detail.get("exchange_id") == order.exchange_id
    return bool(order.client_id) and detail.get("client_id") == order.client_id


@dataclass
class _Facts:
    events: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    cancels: list[sqlite3.Row] = field(default_factory=list)
    children: set[tuple[str, str]] = field(default_factory=set)
    terminal_attempts: dict[str, str | None] = field(default_factory=dict)

    @property
    def child_parents(self) -> set[str]:
        return {parent for parent, _ in self.children}


def _facts(conn: sqlite3.Connection, intent_id: str) -> _Facts:
    events = [
        (int(row["id"]), _detail(row["detail_json"]))
        for row in conn.execute(
            "SELECT id, detail_json FROM assist_quick_event WHERE intent_id=? AND kind=? ORDER BY id",
            (intent_id, EVIDENCE_EVENT),
        ).fetchall()
    ]
    marks = ",".join("?" for _ in _UNRESOLVED)
    cancels = conn.execute(
        f"""
        SELECT attempt_id, target_client_order_id, target_exchange_order_id, state, created_at_ms
        FROM assist_quick_attempt
        WHERE intent_id=? AND leg='cancel' AND state IN ({marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (intent_id, *_UNRESOLVED),
    ).fetchall()
    children = {
        (str(row["parent_exchange_id"]), str(row["exchange_id"]))
        for row in conn.execute(
            """SELECT r.parent_exchange_id, r.exchange_id FROM assist_quick_order_ref r
               JOIN assist_quick_intent i USING (intent_id, venue, account_fp, symbol)
               WHERE r.intent_id=? AND r.kind='regular' AND r.role='algo_child'""",
            (intent_id,),
        )
        if positive_id(row["exchange_id"]) is not None
    }
    terminal = {
        str(row["attempt_id"]): row["exchange_order_id"]
        for row in conn.execute(
            "SELECT attempt_id, exchange_order_id FROM assist_quick_attempt WHERE intent_id=? AND state='TERMINAL'",
            (intent_id,),
        )
    }
    return _Facts(events, list(cancels), children, terminal)


def _cancel_targets(order: OwnedOrder, cancel: sqlite3.Row) -> bool:
    target_exchange = cancel["target_exchange_order_id"]
    if order.exchange_id and target_exchange is not None:
        return str(target_exchange) == order.exchange_id
    target_client = cancel["target_client_order_id"]
    return bool(order.client_id) and target_client is not None and str(target_client) == order.client_id


def _newest_evidence(order: OwnedOrder, facts: _Facts) -> dict[str, Any] | None:
    for _id, detail in reversed(facts.events):
        if _event_matches(order, detail):
            return detail
    return None


def _missing_child(order: OwnedOrder, facts: _Facts) -> bool:
    """A later parent answer cannot erase an earlier trigger."""
    return (
        order.kind == "algo"
        and order.bare_id not in facts.child_parents
        and any(
            detail.get("status") in {"TRIGGERED", "FINISHED"} and _event_matches(order, detail)
            for _, detail in facts.events
        )
    )


def fold(order: OwnedOrder, facts: _Facts, live: set[tuple[str, str]] | None) -> str:
    """Only an identified terminal placement or exact proof after the last sighting settles an order."""
    if live is not None and order.key in live:
        return SEEN_LIVE
    newest = _newest_evidence(order, facts)
    if positive_id(order.bare_id) and not _missing_child(order, facts):
        if (
            newest is None
            and order.leg in PLACEMENT_LEGS
            and order.attempt_id is not None
            and facts.terminal_attempts.get(order.attempt_id) == order.exchange_id
        ):
            return TERMINAL_PROVEN
        if (
            newest is not None
            and newest.get("step") == "proof"
            and newest.get("exchange_id") == order.exchange_id
            and newest.get("status") in _TERMINAL
            and (order.attempt_id is None or order.attempt_id in facts.terminal_attempts)
        ):
            return TERMINAL_PROVEN
    if any(_cancel_targets(order, cancel) for cancel in facts.cancels):
        return CANCEL_REQUESTED
    if newest is not None and newest.get("step") == "sighting" and live is None:
        return SEEN_LIVE
    if order.attempt_state == "ABORTED":
        return EXCLUDED
    return ABSENT_UNPROVEN


def order_evidence(
    conn: sqlite3.Connection, intent_id: str, owned: Sequence[OwnedOrder], snap: VenueSnapshot | None
) -> dict[tuple[str, str], str]:
    """Evidence state of every owned order, keyed by ``OwnedOrder.key``."""
    facts = _facts(conn, intent_id)
    live = None if snap is None else {item.order.key for item in sightings(owned, snap)[0]}
    return {order.key: fold(order, facts, live) for order in owned}


@dataclass(frozen=True)
class _EvidenceWriter:
    """Record only validated, owned answers inside the caller's transaction."""

    conn: sqlite3.Connection
    venue: str
    account_fp: str
    intent_id: str
    now_ms: int
    epoch: int | None = None

    @classmethod
    def for_task(cls, ctx: ProtectCtx) -> _EvidenceWriter:
        return cls(ctx.conn, ctx.venue, ctx.account_fp, ctx.intent_id, ctx.wall_ms(), ctx.epoch)

    def write(self, order: OwnedOrder, step: str, status: str, source: str) -> None:
        repo.append_event_in_tx(
            self.conn,
            kind=EVIDENCE_EVENT,
            now_ms=self.now_ms,
            venue=self.venue,
            symbol=order.symbol,
            epoch=self.epoch,
            intent_id=self.intent_id,
            attempt_id=order.attempt_id,
            detail={
                "step": step,
                "order_kind": order.kind,
                "exchange_id": order.exchange_id,
                "client_id": order.client_id,
                "status": status,
                "source": source,
            },
        )

    def record_ids(self, order: OwnedOrder, answer: OrderAnswer) -> OwnedOrder:
        """A child always gets its own regular-order ref, even if the parent is still live."""
        attempt_id = order.attempt_id
        if not attempt_id:
            return order

        def attach(kind: str, exchange_id: str, parent: str | None = None) -> None:
            result = repo.attach_ref_in_tx(
                self.conn,
                venue=self.venue,
                account_fp=self.account_fp,
                symbol=order.symbol,
                kind=kind,
                exchange_id=exchange_id,
                attempt_id=attempt_id,
                intent_id=self.intent_id,
                role="algo_child" if parent else "adopted",
                now_ms=self.now_ms,
                parent_exchange_id=parent,
            )
            if result != "ok":
                raise ValueError(result)

        if order.exchange_id is None or answer.child_id:
            attach(order.kind, answer.exchange_id)
            order = replace(order, exchange_id=_store(answer.exchange_id, algo=order.kind == "algo"))
        if answer.child_id:
            attach("regular", answer.child_id, answer.exchange_id)
        return order

    def observe(self, item: Sighting, facts: _Facts, source: str) -> None:
        order = self.record_ids(item.order, item.answer)
        status = item.answer.status
        if status in _LIVE:
            if (
                source == "query"
                and item.order.exchange_id is None
                and order.attempt_id
                and status in {"NEW", "PARTIALLY_FILLED"}
            ):
                repo.ingest_outcome_in_tx(
                    self.conn, order.attempt_id, OutcomeView(status=status), now_ms=self.now_ms, late=True
                )
            self.write(order, "sighting", status, source)
        elif status == "FINISHED" and not item.answer.child_id and order.bare_id not in facts.child_parents:
            self.write(order, "triggered", status, source)


def _new_observation(item: Sighting, facts: _Facts, source: str) -> bool:
    """Repeated observations add no evidence unless the status, child or proof source changed."""
    status = item.answer.status
    if item.answer.child_id and (item.answer.exchange_id, item.answer.child_id) not in facts.children:
        return True
    if status == "FINISHED":
        return item.answer.exchange_id not in facts.child_parents and not _missing_child(item.order, facts)
    if status not in _LIVE:
        return False
    newest = _newest_evidence(item.order, facts)
    return (
        newest is None
        or newest.get("step") != "sighting"
        or newest.get("status") != status
        or (source == "query" and newest.get("source") != source)
    )


# --- retained stop (ordinary release) ---------------------------------------------------


@dataclass(frozen=True)
class Release:
    event_id: int
    mixed: bool
    qty: Decimal | None
    side: str | None
    retained: tuple[str, ...]


def current_release(conn: sqlite3.Connection, intent_id: str) -> Release | None:
    """The ``released`` event of the current episode, or None."""
    found = _newest(
        conn, intent_id, {"protect_hold": frozenset({"released"})}, after=episode_start(conn, intent_id)
    )
    if found is None:
        return None
    event_id, _kind, detail = found
    qty: Decimal | None
    try:
        qty = Decimal(str(detail["released_qty"])) if detail.get("released_qty") is not None else None
    except (ArithmeticError, ValueError):
        qty = None
    retained = detail.get("retained_stop")
    clients = tuple(str(item) for item in retained) if isinstance(retained, list) else ()
    side = detail.get("released_side")
    return Release(
        event_id=event_id,
        mixed=detail.get("reason") == "mixed_exit",
        qty=qty,
        side=str(side) if side in {"long", "short"} else None,
        retained=clients,
    )


def retention_valid(conn: sqlite3.Connection, intent_id: str) -> Release | None:
    """The ordinary release whose stop may still be kept, or None.

    Valid only while: RELEASED_OPEN, an ordinary (not mixed) release in this episode,
    and no obligation opened since. Once lost it is never regained in the episode.
    """
    row = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent_id,)).fetchone()
    if row is None or str(row["state"]) != "RELEASED_OPEN":
        return None
    release = current_release(conn, intent_id)
    if release is None or release.mixed:
        return None
    lost = _newest(conn, intent_id, {OBLIGATION_EVENT: frozenset({"open"})}, after=release.event_id)
    return None if lost is not None else release


def _is_retained(order: OwnedOrder, release: Release | None) -> bool:
    return release is not None and order.leg == "sl" and (order.client_id or "") in release.retained


# --- snapshot, observe, obligation -----------------------------------------------------------


def snapshot(ctx: ProtectCtx, *, algos_only: bool = False) -> VenueSnapshot | None:
    """Observe even a partial read. Only a complete requested book can prove absence."""
    from jarvise_assist.quick_live.protect_ingest import strict_rows

    ids = frozenset(str(c["attempt_id"]) for c in _facts(ctx.conn, ctx.intent_id).cancels)
    timeout = ctx.settings.read_timeout_s
    orders, orders_ok = (
        ([], True)
        if algos_only
        else strict_rows(ctx.reader.open_orders, symbol=ctx.symbol, timeout_s=timeout)
    )
    algos, algos_ok = strict_rows(ctx.reader.open_algo_orders, symbol=ctx.symbol, timeout_s=timeout)
    if not observe(ctx, orders, algos, source="snapshot") or not (orders_ok and algos_ok):
        return None
    return VenueSnapshot(
        validated_rows(tuple(orders or ()), ctx.symbol, algo=False),
        validated_rows(tuple(algos or ()), ctx.symbol, algo=True),
        ids,
    )


def _forbidden(ctx: ProtectCtx, order: OwnedOrder, state: str | None, start: int) -> bool:
    """O4: a live owned order the current class or episode does not allow."""
    if state == "CLEANED":
        return True
    if state == "RELEASED_OPEN":
        return not _is_retained(order, retention_valid(ctx.conn, ctx.intent_id))
    if start > 0 and state in {"OPEN", "PROTECTED", "EXITING", "SETTLING", "SETTLE_PENDING"}:
        rearm = _newest(ctx.conn, ctx.intent_id, _REARM)
        if rearm is not None and "prior_orders" in rearm[2]:
            return list(order.key) in rearm[2]["prior_orders"]
        rearm_ms = _event_ms(ctx.conn, start)
        return (
            rearm_ms is not None and order.created_ms < rearm_ms and order.leg in {"tp1", "tp2", "algo_child"}
        )
    return False


def _event_ms(conn: sqlite3.Connection, event_id: int) -> int | None:
    row = conn.execute("SELECT created_at_ms FROM assist_quick_event WHERE id=?", (event_id,)).fetchone()
    return None if row is None else int(row["created_at_ms"])


def observe(
    ctx: ProtectCtx,
    orders: Iterable[dict[str, Any]] | None,
    algos: Iterable[dict[str, Any]] | None,
    *,
    exchange_qty: Decimal | None = None,
    exchange_side: str | None = None,
    owner_qty: Decimal | None = None,
    source: str = "checkpoint",
) -> bool:
    """Record sightings of owned orders and open the obligations they call for. Never raises.

    Writes a sighting when the order's state is not already SEEN_LIVE (O4 opens an
    obligation for a sighting the episode forbids). A zero venue position in a hold
    state with any owned order unproven opens ``flat_seen`` (O2).
    """
    try:
        _observe(
            ctx,
            orders,
            algos,
            exchange_qty=exchange_qty,
            exchange_side=exchange_side,
            owner_qty=owner_qty,
            source=source,
        )
        return True
    except (sqlite3.Error, ValueError, TypeError) as exc:
        logger.warning("quick contract observe failed: %s: %s", type(exc).__name__, exc)
        return False


def observe_parents(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    answers: Sequence[OrderAnswer],
    now_ms: int,
) -> None:
    """Keep trigger evidence from completed guard reads and placement read-backs."""
    with transaction(conn):
        owned = owned_orders(conn, venue, account_fp, symbol, intent_id)
        facts = _facts(conn, intent_id)
        writer = _EvidenceWriter(conn, venue, account_fp, intent_id, now_ms)
        for answer in answers:
            match = _match_ids(owned, True, _store(answer.exchange_id, algo=True), answer.client_id)
            if match.order is None:
                continue
            item = Sighting(match.order, {}, answer)
            if _new_observation(item, facts, "guard"):
                writer.observe(item, facts, "guard")


def _observe(
    ctx: ProtectCtx,
    orders: Iterable[dict[str, Any]] | None,
    algos: Iterable[dict[str, Any]] | None,
    *,
    exchange_qty: Decimal | None,
    exchange_side: str | None,
    owner_qty: Decimal | None,
    source: str,
) -> None:
    owned = ctx_owned(ctx)
    snap = VenueSnapshot(tuple(orders or ()), tuple(algos or ()))
    # Both snapshot and take_checkpoint already paid for these books. A hit
    # on an older intent opens its own obligation, never this task's authority.
    if source in {"snapshot", "checkpoint"}:
        scan_symbol_orders(
            ctx.conn,
            ctx.venue,
            ctx.account_fp,
            ctx.symbol,
            snap.orders,
            snap.algos,
            now_ms=ctx.now_ms(),
            observed_intent=ctx.intent_id,
        )
    matches, conflicts = _matches(owned, snap)
    seen = [item for item in matches if item.answer.status in _LIVE]
    facts = _facts(ctx.conn, ctx.intent_id)
    state_row = ctx.conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (ctx.intent_id,)
    ).fetchone()
    state = None if state_row is None else str(state_row["state"])
    start = episode_start(ctx.conn, ctx.intent_id)
    writes = [item for item in matches if _new_observation(item, facts, source)]
    reasons: list[str] = []
    if any(_forbidden(ctx, item.order, state, start) for item in seen):
        reasons.append("leftover_seen")
    if exchange_qty is not None and exchange_qty == 0 and state in _HOLD_STATES:
        live = {item.order.key for item in seen}
        unproven = [order for order in owned if fold(order, facts, live) not in {TERMINAL_PROVEN, EXCLUDED}]
        if unproven or writes:
            reasons.append("flat_seen")
    if state == "RELEASED_OPEN" and exchange_qty is not None:
        release = retention_valid(ctx.conn, ctx.intent_id)
        if release and (
            exchange_qty == 0
            or exchange_qty != release.qty
            or (exchange_side is not None and exchange_side != release.side)
            or (owner_qty is not None and owner_qty > 0)
        ):
            reasons.append("flat_seen" if exchange_qty == 0 else "release_mixed")
    if not writes and not reasons and not conflicts:
        return
    with transaction(ctx.conn):
        with _rebinding(ctx):
            writer = _EvidenceWriter.for_task(ctx)
            for item in writes:
                writer.observe(item, facts, source)
            if reasons and not obligation_open(ctx.conn, ctx.intent_id):
                _append(ctx, OBLIGATION_EVENT, {"step": "open", "reason": reasons[0]})
            if conflicts:
                _append(ctx, CONTRACT_EVENT, {"step": "ownership_conflict", "rows": conflicts})
    if conflicts:
        from jarvise_assist.quick_live.protect_core import notify

        notify(ctx, "ownership_conflict", once=True)


class _rebinding:
    """Follow this task's own boundary writes: rebind ``ctx.bound`` only when it was current."""

    def __init__(self, ctx: ProtectCtx) -> None:
        self.ctx = ctx
        self.was_current = False

    def __enter__(self) -> _rebinding:
        self.was_current = self.ctx.bound is None or self.ctx.bound == current_token(self.ctx)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is None and self.was_current:
            self.ctx.bound = current_token(self.ctx)


def _append(ctx: ProtectCtx, kind: str, detail: dict[str, object]) -> None:
    payload: dict[str, object] = {"generation": ctx.generation}
    payload.update(detail)
    repo.append_event_in_tx(
        ctx.conn,
        kind=kind,
        now_ms=ctx.now_ms(),
        venue=ctx.venue,
        symbol=ctx.symbol,
        epoch=ctx.epoch,
        intent_id=ctx.intent_id,
        attempt_id=None,
        detail=payload,
    )


def open_obligation(ctx: ProtectCtx, reason: str) -> bool:
    """Open a cleanup obligation (idempotent). False when the write failed."""
    try:
        with transaction(ctx.conn):
            with _rebinding(ctx):
                if not obligation_open(ctx.conn, ctx.intent_id):
                    _append(ctx, OBLIGATION_EVENT, {"step": "open", "reason": reason})
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick obligation open failed: %s", type(exc).__name__)
        return False
    return True


def append_boundary(ctx: ProtectCtx, kind: str, detail: dict[str, object]) -> None:
    """Append one boundary event of this task and follow it. A failed write raises."""
    with transaction(ctx.conn):
        with _rebinding(ctx):
            _append(ctx, kind, detail)


def emit_contract(ctx: ProtectCtx, step: str, *, attempt_id: str | None = None, **detail: object) -> None:
    from jarvise_assist.quick_live.protect_core import emit

    emit(ctx, CONTRACT_EVENT, step, attempt_id=attempt_id, **detail)


# --- transition -------------------------------------------------------------------------------


class TransitionRefused(Exception):
    """The guard table or the token compare-and-swap refused a lifecycle write."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def transition(
    ctx: ProtectCtx,
    to_state: str,
    *,
    cp: Checkpoint | None,
    reason: str,
    events: Sequence[tuple[str, dict[str, object]]] = (),
    obligation: str | None = None,
    flat: bool | None = None,
) -> EpisodeToken:
    """The only lifecycle write. One transaction: token CAS, guard table, state, events, obligation.

    Raises ``TransitionRefused`` (nothing written) when the stored ``(lifecycle,
    boundary_id)`` is not the task's bound token or the guard table refuses, and
    ``sqlite3.Error`` / ``ValueError`` when the write fails (nothing written).
    """
    bound = bound_token(ctx)
    with transaction(ctx.conn):
        now = token_for(ctx.conn, ctx.intent_id)
        position_flat = bool(flat) if flat is not None else _same_state_flat(ctx, now.lifecycle, to_state)
        if now != bound:
            raise TransitionRefused("stale_task")
        refused = _guard_table(ctx, now.lifecycle, to_state, cp=cp, obligation=obligation, reason=reason)
        if refused is not None:
            raise TransitionRefused(refused)
        repo.set_intent_state_in_tx(
            ctx.conn,
            intent_id=ctx.intent_id,
            venue=ctx.venue,
            account_fp=ctx.account_fp,
            symbol=ctx.symbol,
            state=to_state,
            position_flat=position_flat,
            now_ms=ctx.now_ms(),
        )
        if obligation == "open" and not obligation_open(ctx.conn, ctx.intent_id):
            _append(ctx, OBLIGATION_EVENT, {"step": "open", "reason": reason})
        for kind, detail in events:
            if kind == "protect_hold" and detail.get("step") == "rearmed":
                # Event ids order episodes even when the wall clock does not advance.
                orders = ctx_owned(ctx)
                states = order_evidence(ctx.conn, ctx.intent_id, orders, None)
                prior = [o.key for o in orders if states[o.key] == TERMINAL_PROVEN]
                detail = {**detail, "prior_orders": prior}
            _append(ctx, kind, detail)
        if obligation == "clear":
            found = _newest(ctx.conn, ctx.intent_id, {OBLIGATION_EVENT: frozenset({"open", "cleared"})})
            if found is not None and found[2].get("step") == "open":
                _append(ctx, OBLIGATION_EVENT, {"step": "cleared", "reason": reason})
        if to_state == "CLEANED" and ctx.venue == "paper":
            _retire_unused_paper_planned(ctx)
        # CLEANED, and OPEN out of a hold (rearm), never leave an obligation behind.
        leaving_hold = to_state == "OPEN" and now.lifecycle in _HOLD_STATES
        if (to_state == "CLEANED" or leaving_hold) and obligation_open(ctx.conn, ctx.intent_id):
            raise TransitionRefused("obligation_open")
        updated = current_token(ctx)
    ctx.bound = updated
    return updated


def _retire_unused_paper_planned(ctx: ProtectCtx) -> None:
    """Abort unused paper fallback slots in the CLEANED transaction. Never touches a used slot."""
    rows = ctx.conn.execute(
        """
        SELECT attempt_id, planned_slot, state, planned_used, exchange_order_id,
               dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
               dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
        FROM assist_quick_attempt
        WHERE intent_id=? AND venue='paper' AND planned_slot IN ('sl0', 'sl1', 'c0')
        """,
        (ctx.intent_id,),
    ).fetchall()
    retired: list[str] = []
    now = ctx.now_ms()
    for row in rows:
        if str(row["state"]) != "PLANNED" or int(row["planned_used"] or 0) != 0:
            continue
        if row["exchange_order_id"] is not None:
            continue
        if any(
            row[name] is not None
            for name in (
                "dispatch_signed_ts_ms",
                "dispatch_recv_window_ms",
                "dispatch_payload_hash",
                "dispatch_lease_expires_mono_ms",
                "dispatch_lease_expires_wall_ms",
            )
        ):
            continue
        ref = ctx.conn.execute(
            "SELECT 1 FROM assist_quick_order_ref WHERE attempt_id=?",
            (str(row["attempt_id"]),),
        ).fetchone()
        fill = ctx.conn.execute(
            "SELECT 1 FROM assist_quick_fill WHERE attempt_id=?",
            (str(row["attempt_id"]),),
        ).fetchone()
        if ref is not None or fill is not None:
            continue
        ctx.conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='ABORTED', updated_at_ms=?
            WHERE attempt_id=? AND state='PLANNED' AND planned_used=0
            """,
            (now, str(row["attempt_id"])),
        )
        retired.append(str(row["planned_slot"]))
    if retired:
        _append(ctx, "paper_planned_retire", {"slots": retired, "step": "retired"})


def _same_state_flat(ctx: ProtectCtx, current: str | None, to_state: str) -> bool:
    """A write that keeps the lifecycle keeps the stored ``position_flat``."""
    if current != to_state:
        return False
    row = ctx.conn.execute(
        "SELECT position_flat FROM assist_quick_intent WHERE intent_id=?", (ctx.intent_id,)
    ).fetchone()
    return row is not None and bool(row["position_flat"])


def _guard_table(
    ctx: ProtectCtx,
    current: str | None,
    to_state: str,
    *,
    cp: Checkpoint | None,
    obligation: str | None,
    reason: str,
) -> str | None:
    """Recheck the evidence under the same write lock as the lifecycle change."""
    from jarvise_assist.quick_live.guard_core import RESUME, decide

    clearing = obligation == "clear"
    owed = obligation_open(ctx.conn, ctx.intent_id)
    rearm = current in _HOLD_STATES and to_state == "OPEN"
    releasing = to_state == "RELEASED_OPEN" and current != to_state
    cleaning = to_state == "CLEANED" and current != to_state
    if rearm and owed:
        return "cleanup_pending"
    if (releasing or cleaning or to_state == "EXITING") and owed and not clearing:
        return "obligation_open"
    if clearing or cleaning:
        if open_evidence(ctx.conn, ctx.intent_id, keep_retained=False) or attempts_unresolved(ctx):
            return "cleanup_pending"
    if clearing and (cp is None or not cp.complete):
        # Only a known external flatten can finish the order cleanup without
        # completing the lifecycle. The owner still owes clear-external.
        if cp is None or cp.exchange_qty != 0 or current != to_state or not _needs_ack(ctx):
            return "incomplete"
        return None
    if not (
        rearm
        or releasing
        or cleaning
        or clearing
        or to_state in {"OPEN", "EXITING"}
        or obligation == "open"
        or cp is not None
    ):
        return None
    if cp is None or not is_final(ctx, cp) or cp.snap is None:
        return "reread"
    ownership = classify(cp)
    if obligation == "open" and reason == "mixed_exit":
        return None if ownership is Ownership.MIXED else "not_mixed"
    if cleaning:
        if cp.bot_qty != 0 or (current == "RELEASED_OPEN" and cp.exchange_qty != 0):
            return "residual"
    if clearing:
        if releasing and (cp.bot_qty <= 0 or cp.flip or not mixed_pending(ctx.conn, ctx.intent_id)):
            return "release_class"
        return None
    if ownership is Ownership.MIXED:
        return "mixed"
    if rearm or releasing or to_state in {"OPEN", "EXITING"}:
        if ownership is not Ownership.BOT_ONLY:
            return "ownership"
        if to_state == "EXITING" and reason in _AUTHORITY_REASONS and not _close_authority(ctx, cp):
            return "close_authority"
    if releasing or rearm:
        if releasing and RESUME not in {a.kind for a in decide(cp.snap, ctx.core)}:
            return "unprotected"
        owned = ctx_owned(ctx)
        kept = [s.order for s in sightings(owned, VenueSnapshot((), cp.algos))[0] if s.order.leg == "sl"]
        if rearm and current == "RELEASED_OPEN":
            release = retention_valid(ctx.conn, ctx.intent_id)
            kept = [o for o in kept if _is_retained(o, release)]
        if len(kept) > 1 or _facts(ctx.conn, ctx.intent_id).cancels:
            return "cleanup_pending"
        if not all_owned_proven(ctx, VenueSnapshot((), cp.algos), prove=False, keep=lambda o: o in kept):
            return "cleanup_pending"
    return None


# --- barrier ----------------------------------------------------------------------------------


class Op(str, Enum):
    PLACE_STOP = "place_stop"
    PLACE_TP = "place_tp"
    SWAP_STOP = "swap_stop"
    CLOSE = "close"
    TRIM = "trim"
    CANCEL = "cancel"


OK = "OK"
STALE_TASK = "STALE_TASK"
REREAD = "REREAD"
HANDOVER = "HANDOVER"
EVIDENCE = "EVIDENCE"
REFUSE = "REFUSE"

_NEEDS_FINAL = frozenset({Op.PLACE_STOP, Op.PLACE_TP, Op.SWAP_STOP, Op.CLOSE, Op.TRIM})
_AUTHORITY_REASONS = frozenset({"guard", "crossed"})


@dataclass(frozen=True)
class BarrierVerdict:
    kind: str
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.kind == OK


def barrier(
    ctx: ProtectCtx,
    *,
    op: Op,
    cp: Checkpoint | None,
    qty: Decimal | None,
    target: OwnedOrder | None,
    close_reason: str | None = None,
) -> BarrierVerdict:
    """Whether one venue write may be sent now. Database only, no I/O. Runs before route and fence."""
    if stale(ctx):
        return BarrierVerdict(STALE_TASK, "stale_task")
    row = ctx.conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (ctx.intent_id,)
    ).fetchone()
    lifecycle = None if row is None else str(row["state"])
    if op is Op.CANCEL:
        return _cancel_verdict(ctx, target)
    if lifecycle in _NO_PLACE_STATES:
        return BarrierVerdict(REFUSE, "lifecycle")
    if not is_final(ctx, cp) or cp is None or cp.snap is None:
        return BarrierVerdict(REREAD, "reread")
    ownership = classify(cp)
    if ownership is Ownership.MIXED:
        return BarrierVerdict(HANDOVER, "mixed")
    if ownership is Ownership.FLIP:
        return BarrierVerdict(EVIDENCE, "flip")
    if ownership is not Ownership.BOT_ONLY:
        return BarrierVerdict(REFUSE, f"class_{ownership.value.lower()}")
    if mixed_pending(ctx.conn, ctx.intent_id):
        return BarrierVerdict(HANDOVER, "mixed_exit_pending")
    if obligation_open(ctx.conn, ctx.intent_id):
        return BarrierVerdict(REFUSE, "obligation_open")
    held = cp.exchange_qty if cp.exchange_qty is not None else Decimal("0")
    if qty is None or not qty.is_finite() or qty <= 0 or qty > min(cp.bot_qty, held):
        return BarrierVerdict(REFUSE, "qty")
    if op in {Op.PLACE_TP, Op.PLACE_STOP}:
        resting = _resting_owned_qty(ctx, cp, _TP_TYPES if op is Op.PLACE_TP else _STOP_TYPES)
        if resting is None:
            return BarrierVerdict(REFUSE, "resting_qty_unknown")
        if resting + qty > cp.bot_qty:
            return BarrierVerdict(REFUSE, "tp_over_residual" if op is Op.PLACE_TP else "stop_over_residual")
    if op is Op.CLOSE and close_reason in _AUTHORITY_REASONS and not _close_authority(ctx, cp):
        return BarrierVerdict(REFUSE, "close_authority")
    return BarrierVerdict(OK, "ok")


def _close_authority(ctx: ProtectCtx, cp: Checkpoint) -> bool:
    from jarvise_assist.quick_live.guard_core import CLOSE, decide

    return cp.snap is not None and CLOSE in {item.kind for item in decide(cp.snap, ctx.core)}


def _resting_owned_qty(ctx: ProtectCtx, cp: Checkpoint, types: frozenset[str]) -> Decimal | None:
    """An absent unresolved order has unknown size. Never treat it as a free slot."""
    owned = ctx_owned(ctx)
    legs = {"sl"} if types == _STOP_TYPES else {"tp1", "tp2"}
    states = order_evidence(ctx.conn, ctx.intent_id, owned, None)
    missing = {
        o.key
        for o in owned
        if o.leg in legs
        and states[o.key] != TERMINAL_PROVEN
        # An unanswered first stop with no venue id or sighting remains subject
        # to the existing bounded protective duplicate fence.
        and not (
            o.leg == "sl"
            and o.attempt_state == "UNKNOWN_HELD"
            and o.exchange_id is None
            and states[o.key] == ABSENT_UNPROVEN
        )
    }
    total = Decimal("0")
    for row in cp.algos:
        answer = validate_answer(row, ctx.symbol, algo=True)
        if answer is None or answer.status not in _LIVE:
            continue
        kind = str(row.get("orderType") or row.get("type") or "").upper()
        if kind not in types:
            continue
        match = match_row(owned, row, algo=True)
        if match.conflict:
            return None
        if match.order is None:
            continue
        missing.discard(match.order.key)
        try:
            quantity = Decimal(str(row.get("quantity")))
            if not quantity.is_finite() or quantity <= 0:
                return None
            total += quantity
        except (ArithmeticError, ValueError):
            return None
    return None if missing else total


def _cancel_verdict(ctx: ProtectCtx, target: OwnedOrder | None) -> BarrierVerdict:
    if target is None:
        return BarrierVerdict(REFUSE, "not_owned")
    owned = ctx_owned(ctx)
    found = next((item for item in owned if item.key == target.key), None)
    if found is None and target.exchange_id is not None:
        found = next(
            (
                item
                for item in owned
                if item.kind == target.kind
                and item.exchange_id is None
                and item.client_id
                and item.client_id == target.client_id
                and item.leg not in {"algo_child", "ref"}
            ),
            None,
        )
    if found is None:
        return BarrierVerdict(REFUSE, "not_owned")
    if _is_retained(found, retention_valid(ctx.conn, ctx.intent_id)) and not obligation_open(
        ctx.conn, ctx.intent_id
    ):
        return BarrierVerdict(REFUSE, "retained_stop")
    return BarrierVerdict(OK, "ok")


def find_owned(
    ctx: ProtectCtx, *, kind: str, exchange_id: str | None, client_id: str | None
) -> OwnedOrder | None:
    """The owned order a cancel names, by exchange id first, then by placement client id."""
    algo = kind == "algo"
    found = _match_ids(ctx_owned(ctx), algo, _store(exchange_id, algo=algo), client_id).order
    if found is None:
        return None
    stored = _store(exchange_id, algo=algo)
    if found.exchange_id is None and stored is not None:
        return OwnedOrder(
            found.kind,
            stored,
            found.client_id,
            found.leg,
            found.attempt_id,
            found.attempt_state,
            found.created_ms,
        )
    return found


# --- proofs and cancels ------------------------------------------------------------------------


def query_owned(ctx: ProtectCtx, order: OwnedOrder, *, by_client: bool = False) -> str | None:
    """Resolve a placement by its recorded id. Only a validated answer carries evidence."""
    algo = order.kind == "algo"
    if by_client:
        if not order.client_id or order.exchange_id:
            return None
        lookup = {"client_algo_id" if algo else "orig_client_order_id": order.client_id}
    else:
        bare_id = positive_id(order.bare_id)
        if not bare_id:
            return None
        lookup = {"algo_id" if algo else "order_id": bare_id}
    try:
        query = ctx.reader.query_algo_order if algo else ctx.reader.query_order
        body = query(symbol=ctx.symbol, timeout_s=ctx.settings.read_timeout_s, **lookup)
    except Exception as exc:
        logger.warning("quick order query failed: %s", type(exc).__name__)
        return None
    answer = validate_answer(
        body,
        ctx.symbol,
        algo=algo,
        exchange_id=order.bare_id,
        client_id=order.client_id if by_client else None,
    )
    if answer is None:
        return None
    status = answer.status
    if status in _LIVE:
        if not observe(ctx, () if algo else [body], [body] if algo else (), source="query"):
            return None
        return status
    # A client lookup can race a live book row with the same client and a different id.
    # Observe before excluding it, then check ownership again under the write lock.
    if by_client and snapshot(ctx, algos_only=algo) is None:
        return None
    mapped = _OUTCOME[status]
    try:
        with transaction(ctx.conn):
            writer = _EvidenceWriter.for_task(ctx)
            if by_client:
                current = next((o for o in ctx_owned(ctx) if o.attempt_id == order.attempt_id), None)
                if current != order or _newest_evidence(order, _facts(ctx.conn, ctx.intent_id)):
                    # A sighting wins. Still retain a child of that same, now identified, parent.
                    if current and current.bare_id == answer.exchange_id and answer.child_id:
                        writer.record_ids(current, answer)
                    return None
            rejected_without_id = (
                by_client
                and status == "REJECTED"
                and not answer.child_id
                and order.attempt_state != "WRITTEN_OFF"
            )
            if not rejected_without_id:
                order = writer.record_ids(order, answer)
            if algo:
                facts = _facts(ctx.conn, ctx.intent_id)
                if _missing_child(order, facts):
                    return None
                if status == "FINISHED" and order.bare_id not in facts.child_parents:
                    writer.write(order, "triggered", status, "query")
                    return None
            if by_client and order.exchange_id:
                # This lookup identified the order. Commit the binding before
                # asking for terminal proof, with no network I/O under the lock.
                writer.write(order, "identified", status, "query")
            else:
                if order.leg in PLACEMENT_LEGS and order.attempt_id and order.attempt_state != "TERMINAL":
                    repo.ingest_outcome_in_tx(
                        ctx.conn,
                        order.attempt_id,
                        OutcomeView(status=mapped),
                        now_ms=ctx.wall_ms(),
                        late=True,
                    )
                if order.exchange_id:
                    writer.write(order, "proof", status, "query")
                return mapped
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick proof write failed: %s", type(exc).__name__)
        return None
    return query_owned(ctx, order)


def prove_terminal(ctx: ProtectCtx, order: OwnedOrder) -> bool:
    return query_owned(ctx, order, by_client=order.exchange_id is None) in _TERMINAL


def _mark_cancel(ctx: ProtectCtx, attempt_id: str, status: str) -> None:
    try:
        ingest_outcome(ctx.conn, attempt_id, OutcomeView(status=status), now_ms=ctx.wall_ms(), late=True)
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick cancel reconcile failed: %s", type(exc).__name__)


def reconcile_cancels(ctx: ProtectCtx, snap: VenueSnapshot | None) -> int:
    """Settle every unresolved cancel attempt by its target, never by its own synthetic id.

    Target proven terminal: the cancel is CANCELED. Target live on ``snap`` (read after
    the cancel was created): the cancel was ineffective, it is REJECTED and the target
    is free for a new cancel. Target absent and unproven: ask the venue for the target.
    Returns how many cancels were settled.
    """
    owned = ctx_owned(ctx)
    facts = _facts(ctx.conn, ctx.intent_id)
    if not facts.cancels:
        return 0
    live = None if snap is None else {item.order.key for item in sightings(owned, snap)[0]}
    settled = 0
    for cancel in facts.cancels:
        target = next((order for order in owned if _cancel_targets(order, cancel)), None)
        if target is None:
            continue
        no_cancels = replace(facts, cancels=[])
        state = fold(target, no_cancels, live)
        attempt_id = str(cancel["attempt_id"])
        if state == TERMINAL_PROVEN:
            _mark_cancel(ctx, attempt_id, "CANCELED")
            settled += 1
        elif state == SEEN_LIVE and snap is not None and attempt_id in snap.cancel_ids:
            _mark_cancel(ctx, attempt_id, "REJECTED")
            emit_contract(ctx, "cancel_ineffective", attempt_id=attempt_id, target=target.exchange_id)
            settled += 1
        elif state == ABSENT_UNPROVEN and live is not None:
            status = query_owned(ctx, target)
            if status in _TERMINAL:
                _mark_cancel(ctx, attempt_id, "CANCELED")
                settled += 1
            elif status in _LIVE:
                _mark_cancel(ctx, attempt_id, "REJECTED")
                emit_contract(ctx, "cancel_ineffective", attempt_id=attempt_id, target=target.exchange_id)
                settled += 1
    return settled


def cancel_owned(ctx: ProtectCtx, order: OwnedOrder, row: dict[str, Any] | None = None) -> Any:
    """Send one DELETE for one owned order through ``send_write`` (CANCEL, both target ids)."""
    from jarvise_assist.quick_live.protect_settle import _cancel_one

    exchange = order.bare_id
    client = order.client_id
    if row is not None:
        if order.kind == "algo":
            exchange = exchange or (str(row.get("algoId") or "") or None)
            client = client or (str(row.get("clientAlgoId") or "") or None)
        else:
            exchange = exchange or (str(row.get("orderId") or "") or None)
            client = client or (str(row.get("clientOrderId") or "") or None)
    if exchange is None:
        return None
    return _cancel_one(
        ctx, client or exchange, "algo" if order.kind == "algo" else "order", exchange, order=order
    )


def attempts_unresolved(ctx: ProtectCtx) -> bool:
    marks = ",".join("?" for _ in _UNRESOLVED)
    row = ctx.conn.execute(
        f"""
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND intent_id=? AND state IN ({marks})
        LIMIT 1
        """,
        (ctx.venue, ctx.account_fp, ctx.symbol, ctx.intent_id, *_UNRESOLVED),
    ).fetchone()
    return row is not None


def all_owned_proven(
    ctx: ProtectCtx,
    snap: VenueSnapshot | None,
    *,
    prove: bool,
    keep: Callable[[OwnedOrder], bool] | None = None,
) -> bool:
    """True only when every owned order (except ``keep``) is TERMINAL_PROVEN.

    With ``prove`` each ABSENT_UNPROVEN order is asked by exact id first. A failed
    snapshot is never proof.
    """
    if snap is None:
        return False
    owned = [order for order in ctx_owned(ctx) if keep is None or not keep(order)]
    states = order_evidence(ctx.conn, ctx.intent_id, owned, snap)
    proven = True
    for order in owned:
        state = states[order.key]
        if state in {TERMINAL_PROVEN, EXCLUDED}:
            continue
        if prove and state in {ABSENT_UNPROVEN, CANCEL_REQUESTED} and prove_terminal(ctx, order):
            continue
        proven = False
    # A parent query can discover another owned order during this very pass.
    if proven and prove:
        return all_owned_proven(ctx, snap, prove=False, keep=keep)
    return proven


def open_evidence(conn: sqlite3.Connection, intent_id: str, *, keep_retained: bool) -> list[str]:
    """Owned orders that are SEEN_LIVE, ABSENT_UNPROVEN or CANCEL_REQUESTED. Database only."""
    row = conn.execute(
        "SELECT venue, account_fp, symbol FROM assist_quick_intent WHERE intent_id=?", (intent_id,)
    ).fetchone()
    if row is None:
        return []
    owned = owned_orders(conn, str(row["venue"]), str(row["account_fp"]), str(row["symbol"]), intent_id)
    release = retention_valid(conn, intent_id) if keep_retained else None
    facts = _facts(conn, intent_id)
    found: list[str] = []
    for order in owned:
        if _is_retained(order, release):
            continue
        state = fold(order, facts, None)
        if state in {SEEN_LIVE, ABSENT_UNPROVEN, CANCEL_REQUESTED}:
            found.append(order.exchange_id or order.client_id or "?")
    return found


# --- service_obligation -------------------------------------------------------------------------


@dataclass(frozen=True)
class ServiceResult:
    """``status``: waiting, dry_run, released, cleaned, cleared, held, route, nothing, stale."""

    status: str
    detail: str = ""


def _waiting_alert(ctx: ProtectCtx) -> str:
    if mixed_pending(ctx.conn, ctx.intent_id):
        return "mixed_exit_waiting"
    return "released_leftover_orders"


def service_obligation(ctx: ProtectCtx) -> ServiceResult:
    """Do the cleanup an open obligation owes, then clear it and transition when all is proven.

    ``service_cancels`` first; only when every owned order is proven terminal and no
    attempt is unresolved does ``finish`` take a final checkpoint and clear the
    obligation in the same transaction as the resulting state (mixed release,
    CLEANED, or the same hold state).
    """
    if not obligation_open(ctx.conn, ctx.intent_id):
        return ServiceResult("nothing")
    waiting = service_cancels(ctx)
    if waiting is not None:
        return waiting
    return _finish(ctx)


def service_cancels(ctx: ProtectCtx) -> ServiceResult | None:
    """Snapshot, reconcile cancels, one DELETE per live owned target, re-read, exact-id proofs.

    None when every owned order is proven terminal, no attempt is unresolved and no
    venue row conflicts with our ids. Otherwise the waiting result (the waiting
    alert is due once). Never clears anything.
    """
    snap = snapshot(ctx)
    if snap is None:
        return _wait(ctx, "snapshot")
    sent = cancel_live(ctx, snap)
    if sent.stop is not None:
        return sent.stop
    conflicts = sent.conflicts
    if sent.sent:
        snap = snapshot(ctx)
        if snap is None:
            return _wait(ctx, "snapshot")
        reconcile_cancels(ctx, snap)
        conflicts = sightings(ctx_owned(ctx), snap)[1]
    proven = all_owned_proven(ctx, snap, prove=True)
    if proven:
        reconcile_cancels(ctx, snap)
    if not proven:
        return _wait(ctx, "unproven")
    if attempts_unresolved(ctx):
        return _wait(ctx, "attempt_unresolved")
    if conflicts:
        return _wait(ctx, "ownership_conflict")
    return None


@dataclass(frozen=True)
class CancelPass:
    sent: int
    conflicts: int
    stop: ServiceResult | None = None


def cancel_live(ctx: ProtectCtx, snap: VenueSnapshot) -> CancelPass:
    """Cancel live targets once. An exact live query survives an omitted book row."""
    retries = {
        str(row[0])
        for row in ctx.conn.execute(
            """SELECT target_exchange_order_id FROM assist_quick_attempt
               WHERE intent_id=? AND leg='cancel' AND state='TERMINAL' AND terminal_outcome='REJECTED'
               AND target_exchange_order_id IS NOT NULL""",
            (ctx.intent_id,),
        )
    }
    prior = _facts(ctx.conn, ctx.intent_id)
    reconcile_cancels(ctx, snap)
    owned = ctx_owned(ctx)
    live, conflicts = sightings(owned, snap)
    visible = {item.order.key: item for item in live}
    sent = 0
    for order in owned:
        if not ctx.route.allowed:
            continue
        status: str | None
        item = visible.get(order.key)
        if item is not None:
            status = item.answer.status
        else:
            # A DELETE freed in this pass becomes eligible on the next one.
            # Reconfirm a previous exact sighting before acting on an omitted target.
            newest = _newest_evidence(order, prior)
            if (
                order.exchange_id not in retries
                or not newest
                or newest.get("step") != "sighting"
                or newest.get("source") != "query"
                or any(_cancel_targets(order, cancel) for cancel in prior.cancels)
            ):
                continue
            status = query_owned(ctx, order)
        if status not in _LIVE or status in {"TRIGGERING", "TRIGGERED"}:
            continue
        result = cancel_owned(ctx, order, item.row if item is not None else None)
        if result is None:
            continue
        if getattr(result, "dry_run", False):
            emit_contract(ctx, "cleanup_dry_run", target=order.exchange_id)
            return CancelPass(sent, conflicts, ServiceResult("dry_run", "cancel"))
        if getattr(result, "reason", "") == "stale_task":
            return CancelPass(sent, conflicts, ServiceResult("stale", "stale_task"))
        if getattr(result, "sent", False):
            sent += 1
    return CancelPass(sent, conflicts)


def _wait(ctx: ProtectCtx, reason: str) -> ServiceResult:
    from jarvise_assist.quick_live.protect_core import notify

    emit_contract(ctx, "cleanup_wait", reason=reason)
    notify(ctx, _waiting_alert(ctx), once=True)
    return ServiceResult("waiting", reason)


def _finish(ctx: ProtectCtx) -> ServiceResult:
    """Every owned order is proven terminal: a final checkpoint decides the resulting state.

    The checkpoint reads the books again, so an order that reappeared since the
    proofs is a fresh sighting and the obligation stays open.
    """
    from jarvise_assist.quick_live.protect_close import _execution_unledgered
    from jarvise_assist.quick_live.protect_core import emit, take_checkpoint

    mark = _max_event_id(ctx.conn, ctx.intent_id)
    if mixed_pending(ctx.conn, ctx.intent_id) and any(
        order.leg in {"close", "trim"} for order in ctx_owned(ctx)
    ):
        # Scheduled cleanup must ingest the delayed fill itself. The execution
        # query is I/O, so a second, final checkpoint still follows it.
        prior = take_checkpoint(ctx)
        if not prior.complete or _execution_unledgered(ctx):
            return _wait(ctx, "execution_unledgered")
    cp = take_checkpoint(ctx)
    if order_has_open_evidence(ctx):
        return _wait(ctx, "reappeared")
    if _conflict_since(ctx.conn, ctx.intent_id, mark):
        return _wait(ctx, "ownership_conflict")
    if mixed_pending(ctx.conn, ctx.intent_id):
        return _finish_mixed(ctx, cp)
    row = ctx.conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (ctx.intent_id,)
    ).fetchone()
    state = None if row is None else str(row["state"])
    flat = cp.exchange_qty is not None and cp.exchange_qty == 0
    try:
        if state == "RELEASED_OPEN" and flat and cp.complete and not _needs_ack(ctx):
            transition(
                ctx,
                "CLEANED",
                cp=cp,
                reason="cleanup_done",
                obligation="clear",
                flat=True,
                events=(("protect_settle", {"step": "cleaned", "exchange_qty": str(cp.exchange_qty)}),),
            )
            _alert_cleared(ctx)
            return ServiceResult("cleaned")
        transition(ctx, state or "OPEN", cp=cp, reason="cleanup_done", obligation="clear")
    except TransitionRefused as refused:
        emit(ctx, CONTRACT_EVENT, "transition_refused", reason=refused.reason, to=state)
        return ServiceResult("stale" if refused.reason == "stale_task" else "held", refused.reason)
    except (sqlite3.Error, ValueError) as exc:
        logger.warning("quick obligation clear failed: %s", type(exc).__name__)
        return ServiceResult("waiting", "clear_unrecorded")
    if state == "RELEASED_OPEN" and flat and _ack_needed(ctx):
        return ServiceResult("waiting", "owner_ack_needed")
    _alert_cleared(ctx)
    return ServiceResult("cleared")


def _max_event_id(conn: sqlite3.Connection, intent_id: str) -> int:
    row = conn.execute(
        "SELECT MAX(id) AS n FROM assist_quick_event WHERE intent_id=?", (intent_id,)
    ).fetchone()
    return 0 if row is None or row["n"] is None else int(row["n"])


def _conflict_since(conn: sqlite3.Connection, intent_id: str, mark: int) -> bool:
    found = _newest(conn, intent_id, {CONTRACT_EVENT: frozenset({"ownership_conflict"})}, after=mark)
    return found is not None


def order_has_open_evidence(ctx: ProtectCtx) -> bool:
    owned = ctx_owned(ctx)
    states = order_evidence(ctx.conn, ctx.intent_id, owned, None)
    return any(state in {SEEN_LIVE, CANCEL_REQUESTED} for state in states.values())


def _alert_cleared(ctx: ProtectCtx) -> None:
    """``released_leftover_cleared`` once, only after a leftover alert of this episode was sent."""
    from jarvise_assist.quick_live.alerts import episode_alert_key
    from jarvise_assist.quick_live.protect_core import notify

    key = episode_alert_key(ctx.conn, "released_leftover_orders", ctx.symbol, ctx.intent_id, ctx.generation)
    sent = ctx.conn.execute(
        "SELECT last_sent_ms FROM assist_quick_alert_state WHERE alert_key=?", (key,)
    ).fetchone()
    if sent is not None and sent["last_sent_ms"] is not None:
        notify(ctx, "released_leftover_cleared", once=True)


def _needs_ack(ctx: ProtectCtx) -> bool:
    from jarvise_assist.quick_live.ledger import generation_closed, project

    view = project(ctx.conn, ctx.venue, ctx.account_fp)
    item = next((row for row in view.intents if row.intent_id == ctx.intent_id), None)
    return (
        item is not None
        and (item.external or item.contradicted)
        and not generation_closed(ctx.conn, ctx.intent_id)
    )


def _ack_needed(ctx: ProtectCtx) -> bool:
    """Prompt only for a known external or contradicted flatten."""
    from jarvise_assist.quick_live.protect_core import notify

    if not _needs_ack(ctx):
        return False
    command = (
        "jarvise assist quick-account clear-external "
        f"--venue {ctx.venue} --symbol {ctx.symbol} --confirm clear-external:{ctx.symbol}"
    )
    notify(ctx, "released_ack_needed", qty=command, once=True)
    return True


def _finish_mixed(ctx: ProtectCtx, cp: Checkpoint) -> ServiceResult:
    """A pending mixed exit with every owned order proven: release the position, or clean at zero."""
    from jarvise_assist.quick_live.protect_core import emit

    if not is_final(ctx, cp) or cp.flip:
        emit(ctx, MIXED_EVENT, "blocked", reason=cp.reason)
        return ServiceResult("waiting", cp.reason)
    if cp.bot_qty == 0:
        from jarvise_assist.quick_live.protect_core import notify, take_checkpoint
        from jarvise_assist.quick_live.protect_settle import _entry_accounted

        # The entry read is I/O too. Recheck ownership and every leftover after it.
        if _entry_accounted(ctx, cp.side) is not True:
            return _wait(ctx, "entry_unaccounted")
        cp = take_checkpoint(ctx)
        if not is_final(ctx, cp) or cp.bot_qty != 0 or order_has_open_evidence(ctx):
            notify(ctx, "mixed_exit_cleanup_waiting", once=True)
            return ServiceResult("waiting", "cleanup")
        try:
            transition(
                ctx,
                "CLEANED",
                cp=cp,
                reason="settled",
                obligation="clear",
                flat=cp.exchange_qty == 0,
                events=(
                    ("protect_settle", {"step": "cleaned", "exchange_qty": str(cp.exchange_qty)}),
                    (MIXED_EVENT, {"step": "done", "reason": "cleaned"}),
                ),
            )
        except (TransitionRefused, sqlite3.Error, ValueError):
            return ServiceResult("waiting", "cleanup_unrecorded")
        from jarvise_assist.quick_live.protect_mixed_exit import reconcile_notice

        reconcile_notice(ctx, "mixed_exit_done")
        return ServiceResult("cleaned")
    from jarvise_assist.quick_live.protect_mixed_exit import release_mixed

    result = release_mixed(ctx, cp)
    return ServiceResult(result.status if result.status != "done" else "released", result.detail)


def handover(ctx: ProtectCtx, cp: Checkpoint | None = None) -> str:
    """MIXED at a write or a transition: start the mixed exit (obligation + started) and service it."""
    from jarvise_assist.quick_live.protect_mixed_exit import handover_mixed

    return handover_mixed(ctx, cp).status


def scan_symbol_orders(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    orders: Iterable[dict[str, Any]] | None,
    algos: Iterable[dict[str, Any]] | None,
    *,
    now_ms: int,
    observed_intent: str | None = None,
) -> int:
    """Reopen cleanup for a live, recorded order of a CLEANED Quick intent."""
    snap = VenueSnapshot(tuple(orders or ()), tuple(algos or ()))
    if not snap.orders and not snap.algos:
        return 0
    found = 0
    rows = conn.execute(
        """
        SELECT intent_id FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND symbol=? AND origin='quick' AND state='CLEANED'
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    for row in rows:
        intent_id = str(row["intent_id"])
        # The current intent records sightings and rebinds its own token in _observe.
        if intent_id == observed_intent:
            continue
        owned = owned_orders(conn, venue, account_fp, symbol, intent_id)
        matches, _ = _matches(owned, snap)
        if not matches:
            continue
        try:
            with transaction(conn):
                facts = _facts(conn, intent_id)
                writer = _EvidenceWriter(conn, venue, account_fp, intent_id, now_ms)
                discovered = False
                for item in matches:
                    if _new_observation(item, facts, "rediscovery"):
                        writer.observe(item, facts, "rediscovery")
                        discovered = True
                    elif item.answer.status in _LIVE:
                        discovered = True
                if not discovered:
                    continue
                if obligation_open(conn, intent_id):
                    continue
                repo.append_event_in_tx(
                    conn,
                    kind=OBLIGATION_EVENT,
                    now_ms=now_ms,
                    venue=venue,
                    symbol=symbol,
                    epoch=None,
                    intent_id=intent_id,
                    attempt_id=None,
                    detail={"step": "open", "reason": "leftover_seen"},
                )
            found += 1
        except (sqlite3.Error, ValueError) as exc:
            logger.warning("quick leftover scan failed: %s", type(exc).__name__)
    return found


# --- alerts -------------------------------------------------------------------------------------


def alert_still_true(conn: sqlite3.Connection, kind: str, intent: str, boundary: int | None) -> str | None:
    """None when a completion alert is still true now; else why it is stale. Database only.

    Same episode (no boundary event since it was claimed), no obligation open, and no
    owned order SEEN_LIVE, ABSENT_UNPROVEN or CANCEL_REQUESTED.
    """
    if kind not in COMPLETION_KINDS | STATUS_KINDS or not intent:
        return None
    try:
        if boundary is None:
            return "read"
        if kind in STATUS_KINDS:
            if boundary_id(conn, intent) != boundary:
                return "episode"
            if kind == "mixed_exit_waiting" and not mixed_pending(conn, intent):
                return "episode"
            if kind == "released_leftover_orders" and not obligation_open(conn, intent):
                return "episode"
            return None
        if obligation_open(conn, intent):
            return "obligation_open"
        if boundary_id(conn, intent) != boundary:
            return "episode"
        if kind == "mixed_exit_released":
            release = current_release(conn, intent)
            row = conn.execute(
                "SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent,)
            ).fetchone()
            if release is None or not release.mixed or row is None or str(row["state"]) != "RELEASED_OPEN":
                return "episode"
        if open_evidence(conn, intent, keep_retained=(kind == "released")):
            return "evidence"
    except sqlite3.Error:
        return "read"
    return None


__all__ = [
    "COMPLETION_KINDS",
    "BarrierVerdict",
    "EpisodeToken",
    "Op",
    "OwnedOrder",
    "Ownership",
    "ServiceResult",
    "TransitionRefused",
    "VenueSnapshot",
    "alert_still_true",
    "all_owned_proven",
    "barrier",
    "boundary_id",
    "cancel_owned",
    "classify",
    "current_token",
    "episode_start",
    "handover",
    "obligation_open",
    "observe",
    "order_evidence",
    "owned_orders",
    "prove_terminal",
    "reconcile_cancels",
    "service_obligation",
    "snapshot",
    "token_for",
    "transition",
]
