"""Quick lease, attempt, and stamp writer.

The only writer of the Quick ownership tables. Short transactions, busy timeout
from ``quick_db_busy_ms``. Does not import Main execution, watch, store, or a
trade client, and does not send anything itself.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from jarvise_assist.quick_live.fence import (
    ENTRY_LEGS,
    CloseDupInputs,
    FenceSettings,
    OutcomeView,
    SendDecision,
    classify_outcome,
    decide_leg_send,
    dispatch_margin_ok,
    family_legs,
    note_dispatch_step,
    resolve_fence_settings,
    store_exchange_id,
    unknown_attention,
)
from jarvise_assist.quick_live.identity import (
    FP_HEX_LEN,
    ExecIdentity,
    account_fingerprint,
    normalise_account_label,
)
from jarvise_ingest.db import transaction

Purpose = Literal["entry", "guard"]
_VENUES = frozenset({"demo", "live", "paper"})
_PURPOSES = frozenset({"entry", "guard"})
_LEGS = frozenset({"entry", "sl", "tp1", "tp2", "close", "limit", "cancel", "trim"})
_EVENT_KINDS = frozenset(
    {
        "acquire",
        "renew",
        "release",
        "takeover",
        "handoff",
        "refusal",
        "unknown",
        "adopt",
        "reacquire",
        "degraded",
        "alert",
    }
)
_BUSY_STATES = (
    "WORKING_LIMIT",
    "EXITING",
    "SETTLING",
    "SETTLE_PENDING",
    "RELEASED_OPEN",
    "DETACHED",
    "QUARANTINED",
)
_INTENT_STATES = frozenset(
    _BUSY_STATES + ("FLAT", "OPEN", "CLEANED", "CLAIMED", "PROTECTED", "ENTRY_ATTEMPTED")
)
_PLANNED_SLOTS = (("sl0", "sl"), ("sl1", "sl"), ("c0", "close"))
_FP_SCHEME = "jvq-acctfp-v1"
_HEX = frozenset("0123456789abcdef")

_ATTEMPT_INSERT = """
INSERT INTO assist_quick_attempt (
    attempt_id, intent_id, venue, account_fp, symbol, leg, leg_gen, position_gen, epoch,
    client_order_id, state, terminal_outcome, planned_slot, planned_used,
    dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
    dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms,
    exchange_order_id, target_client_order_id, target_exchange_order_id,
    created_at_ms, updated_at_ms
) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


@dataclass(frozen=True)
class LeaseResult:
    ok: bool
    reason: str
    epoch: int | None = None
    expires_at_ms: int | None = None
    expires_mono_ms: int | None = None
    inherited_attempt_ids: tuple[str, ...] = ()
    inherited_legs: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttemptSpec:
    attempt_id: str
    intent_id: str
    venue: str
    account_fp: str
    symbol: str
    leg: str
    leg_gen: int
    position_gen: int
    client_order_id: str
    holder: str
    epoch: int
    target_client_order_id: str | None = None
    target_exchange_order_id: str | None = None


@dataclass(frozen=True)
class RecordResult:
    ok: bool
    reason: str
    attempt_id: str | None = None


@dataclass(frozen=True)
class DispatchResult:
    sent: bool
    reason: str
    attempt_id: str | None
    trace: tuple[str, ...]
    state: str | None = None


@dataclass(frozen=True)
class PlannedFlip:
    send: bool
    reason: str


@dataclass(frozen=True)
class AdoptResult:
    ok: bool
    reason: str
    attempt_id: str | None = None
    created: bool = False
    exchange_order_id: str | None = None


@dataclass(frozen=True)
class StampResult:
    ok: bool
    reason: str


@dataclass(frozen=True)
class StampCheck:
    ok: bool
    reason: str


@dataclass(frozen=True)
class AccountResult:
    ok: bool
    reason: str
    account_fp: str | None = None
    credential_era: int | None = None
    rotation_pending: int | None = None
    confirmed_by_owner: int | None = None
    normalised_label: str | None = None


def signed_payload_hash(signed: bytes) -> str:
    """sha256 of the already-signed bytes. The bytes themselves are not stored."""
    if type(signed) is not bytes:
        raise TypeError("signed payload")
    return hashlib.sha256(signed).hexdigest()


def planned_attempt_id(intent_id: str, slot: str) -> str:
    return f"{intent_id}:{slot}"


def planned_client_id(intent_id: str, slot: str) -> str:
    token = intent_id.replace("-", "")[:12] or "intent"
    return f"jv-{token}-{slot}"


def verify_stamp(
    identity: ExecIdentity,
    *,
    venue: str,
    account_fp: str,
    trade_key_id: str,
    read_key_id: str,
    credential_era: int,
    cfg_version: int,
) -> StampCheck:
    """Refuse when the built client does not match the stamp.

    Account fingerprint, key ids, credential era, and cfg version are checked.
    Trade and read key fingerprints are audit-only and are not compared.
    """
    if identity.venue != venue:
        return StampCheck(False, "venue")
    if identity.account_fp != account_fp:
        return StampCheck(False, "fingerprint")
    if identity.trade_key_id != trade_key_id or identity.read_key_id != read_key_id:
        return StampCheck(False, "key_id")
    if identity.credential_era != credential_era:
        return StampCheck(False, "credential_era")
    if identity.cfg_version != cfg_version:
        return StampCheck(False, "cfg_version")
    return StampCheck(True, "ok")


def acquire_symbol_lease(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    now_wall_ms: int,
    now_mono_ms: int,
    *,
    purpose: Purpose = "entry",
    settings: FenceSettings | None = None,
) -> LeaseResult:
    """Take the symbol lease. An entry acquire refuses while the symbol is busy.

    That busy check also applies when this holder already holds an unexpired
    lease. A restarted entry worker must not acquire again with
    ``purpose="entry"``. It resumes on the guard path: ``purpose="guard"``
    while the lease is still its own, or a guard takeover after expiry. That
    path inherits outstanding attempts and must not send those legs again.

    An unexpired lease held by someone else is refused. Every successful
    acquire, including one by the current holder, bumps the epoch and sets a
    new monotonic expiry. After expiry the new holder inherits outstanding
    attempts. RECORDED and SENT attempts from an older epoch become
    UNKNOWN_HELD in this same transaction.
    """
    settings = resolve_fence_settings(settings)
    venue_s, account_s, symbol_s, holder_s = _scope(venue, account_fp, symbol, holder)
    if purpose not in _PURPOSES:
        raise ValueError("purpose")
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    with _quick_tx(conn, settings):
        row = _lease_row(conn, venue_s, account_s, symbol_s)
        if row is not None and _row_held(row, wall) and str(row["holder_id"]) == holder_s:
            if purpose == "entry" and _busy(conn, venue_s, account_s, symbol_s):
                held_epoch = int(row["epoch"])
                _event(
                    conn,
                    kind="refusal",
                    now_ms=wall,
                    venue=venue_s,
                    symbol=symbol_s,
                    epoch=held_epoch,
                    detail={"reason": "busy", "holder": holder_s, "purpose": purpose},
                )
                return LeaseResult(False, "busy", epoch=held_epoch)
            new_epoch = int(row["epoch"]) + 1
            expires_wall = wall + settings.guard_lease_ms
            expires_mono = mono + settings.guard_lease_ms
            _promote_older_wire(conn, venue_s, account_s, symbol_s, new_epoch, wall)
            conn.execute(
                """
                UPDATE assist_quick_lease
                SET holder_id=?, epoch=?, expires_at_ms=?, expires_mono_ms=?,
                    acquired_at_ms=?, renewed_at_ms=?, released_at_ms=NULL
                WHERE venue=? AND account_fp=? AND symbol=?
                """,
                (
                    holder_s,
                    new_epoch,
                    expires_wall,
                    expires_mono,
                    wall,
                    wall,
                    venue_s,
                    account_s,
                    symbol_s,
                ),
            )
            inherited = _inherited(conn, venue_s, account_s, symbol_s)
            _event(
                conn,
                kind="reacquire",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=new_epoch,
                detail={"holder": holder_s, "purpose": purpose},
            )
            return LeaseResult(
                True,
                "reacquire",
                new_epoch,
                expires_wall,
                expires_mono,
                inherited[0],
                inherited[1],
            )
        if row is not None and _row_held(row, wall):
            _event(
                conn,
                kind="refusal",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=int(row["epoch"]),
                detail={"reason": "held", "holder": holder_s, "purpose": purpose},
            )
            return LeaseResult(False, "held", epoch=int(row["epoch"]))
        if purpose == "entry" and _busy(conn, venue_s, account_s, symbol_s):
            epoch = int(row["epoch"]) if row is not None else None
            _event(
                conn,
                kind="refusal",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=epoch,
                detail={"reason": "busy", "holder": holder_s, "purpose": purpose},
            )
            return LeaseResult(False, "busy", epoch=epoch)
        expires_wall = wall + settings.guard_lease_ms
        expires_mono = mono + settings.guard_lease_ms
        if row is None:
            conn.execute(
                """
                INSERT INTO assist_quick_lease (
                    venue, account_fp, symbol, holder_id, epoch, expires_at_ms,
                    expires_mono_ms, acquired_at_ms, renewed_at_ms, released_at_ms
                ) VALUES (?,?,?,?,1,?,?,?,?,NULL)
                """,
                (venue_s, account_s, symbol_s, holder_s, expires_wall, expires_mono, wall, wall),
            )
            _event(
                conn,
                kind="acquire",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=1,
                detail={"holder": holder_s, "purpose": purpose},
            )
            return LeaseResult(True, "acquire", 1, expires_wall, expires_mono)
        new_epoch = int(row["epoch"]) + 1
        _promote_older_wire(conn, venue_s, account_s, symbol_s, new_epoch, wall)
        inherited = _inherited(conn, venue_s, account_s, symbol_s)
        kind = "takeover" if row["holder_id"] is not None else "acquire"
        conn.execute(
            """
            UPDATE assist_quick_lease
            SET holder_id=?, epoch=?, expires_at_ms=?, expires_mono_ms=?,
                acquired_at_ms=?, renewed_at_ms=?, released_at_ms=NULL
            WHERE venue=? AND account_fp=? AND symbol=?
            """,
            (
                holder_s,
                new_epoch,
                expires_wall,
                expires_mono,
                wall,
                wall,
                venue_s,
                account_s,
                symbol_s,
            ),
        )
        detail: dict[str, object] = {
            "holder": holder_s,
            "purpose": purpose,
            "inherited": list(inherited[0]),
        }
        if kind == "takeover":
            detail["takeover_budget_s"] = settings.takeover_budget_s
        _event(
            conn,
            kind=kind,
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=new_epoch,
            detail=detail,
        )
        return LeaseResult(
            True,
            kind,
            new_epoch,
            expires_wall,
            expires_mono,
            inherited[0],
            inherited[1],
        )


def renew_lease(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    epoch: int,
    now_wall_ms: int,
    now_mono_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> LeaseResult:
    """Extend the lease only for the current holder at the current epoch."""
    settings = resolve_fence_settings(settings)
    venue_s, account_s, symbol_s, holder_s = _scope(venue, account_fp, symbol, holder)
    epoch_i = _epoch(epoch)
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    with _quick_tx(conn, settings):
        row = _lease_row(conn, venue_s, account_s, symbol_s)
        reason = _holder_epoch_reason(row, holder_s, epoch_i, wall)
        if reason is not None:
            _event(
                conn,
                kind="refusal",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=epoch_i,
                detail={"reason": reason, "holder": holder_s, "lease_renew_s": settings.lease_renew_s},
            )
            return LeaseResult(False, reason, epoch=epoch_i)
        expires_wall = wall + settings.guard_lease_ms
        expires_mono = mono + settings.guard_lease_ms
        conn.execute(
            """
            UPDATE assist_quick_lease
            SET expires_at_ms=?, expires_mono_ms=?, renewed_at_ms=?
            WHERE venue=? AND account_fp=? AND symbol=? AND holder_id=? AND epoch=?
            """,
            (expires_wall, expires_mono, wall, venue_s, account_s, symbol_s, holder_s, epoch_i),
        )
        _event(
            conn,
            kind="renew",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=epoch_i,
            detail={"holder": holder_s, "lease_renew_s": settings.lease_renew_s},
        )
        return LeaseResult(True, "renew", epoch_i, expires_wall, expires_mono)


def release_lease(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    epoch: int,
    now_wall_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> LeaseResult:
    """Drop the holder. The epoch stays so the next acquire still increases it."""
    settings = resolve_fence_settings(settings)
    venue_s, account_s, symbol_s, holder_s = _scope(venue, account_fp, symbol, holder)
    epoch_i = _epoch(epoch)
    wall = _ms(now_wall_ms, "now_wall_ms")
    with _quick_tx(conn, settings):
        row = _lease_row(conn, venue_s, account_s, symbol_s)
        if row is None:
            return LeaseResult(False, "missing")
        if row["holder_id"] is None and int(row["epoch"]) == epoch_i:
            return LeaseResult(True, "released", epoch=epoch_i)
        if str(row["holder_id"] or "") != holder_s or int(row["epoch"]) != epoch_i:
            reason = "stale_epoch" if int(row["epoch"]) != epoch_i else "not_holder"
            _event(
                conn,
                kind="refusal",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=epoch_i,
                detail={"reason": reason, "holder": holder_s},
            )
            return LeaseResult(False, reason, epoch=int(row["epoch"]))
        conn.execute(
            """
            UPDATE assist_quick_lease
            SET holder_id=NULL, expires_at_ms=NULL, expires_mono_ms=NULL, released_at_ms=?
            WHERE venue=? AND account_fp=? AND symbol=? AND epoch=?
            """,
            (wall, venue_s, account_s, symbol_s, epoch_i),
        )
        _event(
            conn,
            kind="release",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=epoch_i,
            detail={"holder": holder_s},
        )
        return LeaseResult(True, "release", epoch_i)


def transfer_lease_to_guard(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    holder: str,
    epoch: int,
    guard_holder: str,
    now_wall_ms: int,
    now_mono_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> LeaseResult:
    """Hand the lease to the guard in this transaction and bump the epoch."""
    settings = resolve_fence_settings(settings)
    venue_s, account_s, symbol_s, holder_s = _scope(venue, account_fp, symbol, holder)
    guard_s = _holder(guard_holder)
    epoch_i = _epoch(epoch)
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    with _quick_tx(conn, settings):
        row = _lease_row(conn, venue_s, account_s, symbol_s)
        reason = _holder_epoch_reason(row, holder_s, epoch_i, wall)
        if reason is not None:
            _event(
                conn,
                kind="refusal",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                epoch=epoch_i,
                detail={"reason": reason, "holder": holder_s},
            )
            return LeaseResult(False, reason, epoch=epoch_i)
        new_epoch = epoch_i + 1
        expires_wall = wall + settings.guard_lease_ms
        expires_mono = mono + settings.guard_lease_ms
        _promote_older_wire(conn, venue_s, account_s, symbol_s, new_epoch, wall)
        inherited = _inherited(conn, venue_s, account_s, symbol_s)
        conn.execute(
            """
            UPDATE assist_quick_lease
            SET holder_id=?, epoch=?, expires_at_ms=?, expires_mono_ms=?,
                acquired_at_ms=?, renewed_at_ms=?, released_at_ms=NULL
            WHERE venue=? AND account_fp=? AND symbol=? AND holder_id=? AND epoch=?
            """,
            (
                guard_s,
                new_epoch,
                expires_wall,
                expires_mono,
                wall,
                wall,
                venue_s,
                account_s,
                symbol_s,
                holder_s,
                epoch_i,
            ),
        )
        _event(
            conn,
            kind="handoff",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=new_epoch,
            detail={"holder": guard_s, "from": holder_s},
        )
        return LeaseResult(
            True,
            "handoff",
            new_epoch,
            expires_wall,
            expires_mono,
            inherited[0],
            inherited[1],
        )


def quick_symbol_busy(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> bool:
    """Busy when any Quick intent on the symbol is not flat, or a dispatch is open.

    Open dispatches are UNKNOWN_HELD, ACCEPTED_NOT_TERMINAL, RECORDED, SENT,
    and a PLANNED row whose one-shot flag is already used. ``assist_exec_intent``
    is not read. A flat position does not clear an open dispatch.
    """
    venue_s = _venue(venue)
    account_s = _account_fp(account_fp)
    symbol_s = _symbol(symbol)
    return _busy(conn, venue_s, account_s, symbol_s)


def set_intent_state(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    venue: str,
    account_fp: str,
    symbol: str,
    state: str,
    position_flat: bool,
    now_ms: int,
    origin: str = "quick",
    settings: FenceSettings | None = None,
) -> None:
    """Upsert one Quick intent's lifecycle state. Origin must be ``quick``."""
    settings = resolve_fence_settings(settings)
    if origin != "quick":
        raise ValueError("origin")
    if state not in _INTENT_STATES:
        raise ValueError("state")
    if type(position_flat) is not bool:
        raise TypeError("position_flat")
    flat = 1 if position_flat or state in {"FLAT", "CLEANED"} else 0
    wall = _ms(now_ms, "now_ms")
    intent = _text(intent_id, "intent_id")
    with _quick_tx(conn, settings):
        conn.execute(
            """
            INSERT INTO assist_quick_intent (
                intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
            ) VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(intent_id) DO UPDATE SET
                venue=excluded.venue,
                account_fp=excluded.account_fp,
                symbol=excluded.symbol,
                origin=excluded.origin,
                state=excluded.state,
                position_flat=excluded.position_flat,
                updated_at_ms=excluded.updated_at_ms
            """,
            (intent, _venue(venue), _account_fp(account_fp), _symbol(symbol), origin, state, flat, wall),
        )


def leg_send_allowed(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    leg: str,
    close: CloseDupInputs | None = None,
    settings: FenceSettings | None = None,
) -> SendDecision:
    """Read this symbol's attempts for ``leg`` and apply the replacement rule.

    Entry and limit are one family: a call for either leg sees both.
    """
    settings = resolve_fence_settings(settings)
    states = _leg_states(conn, _venue(venue), _account_fp(account_fp), _symbol(symbol), leg)
    return decide_leg_send(
        states,
        leg=leg,
        close=close,
        protective_dup_max=settings.protective_dup_max,
        close_dup_max=settings.close_dup_max,
    )


def record_attempt(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    signed: bytes,
    signed_ts_ms: int,
    recv_window_ms: int,
    now_wall_ms: int | Callable[[], int],
    now_mono_ms: int | Callable[[], int],
    with_planned: bool = False,
    close: CloseDupInputs | None = None,
    settings: FenceSettings | None = None,
) -> RecordResult:
    """Re-check the lease and persist the dispatch record in one transaction.

    ``now_wall_ms`` and ``now_mono_ms`` may be callables. They are read inside
    the transaction, after ``BEGIN IMMEDIATE`` has the write lock.

    A failed persist, a lost lease, or a blocked replacement returns not-ok.
    The caller must not send. Planned ``sl0`` / ``sl1`` / ``c0`` rows are inserted
    only with a recorded entry or limit attempt.
    """
    settings = resolve_fence_settings(settings)
    scoped = _spec(spec)
    if scoped.leg == "cancel" and _cancel_target_missing(scoped):
        return RecordResult(False, "cancel_target", scoped.attempt_id)
    signed_ts = _ms(signed_ts_ms, "signed_ts_ms")
    recv_window = _ms(recv_window_ms, "recv_window_ms")
    digest = signed_payload_hash(signed)
    if with_planned and scoped.leg not in ENTRY_LEGS:
        raise ValueError("with_planned")
    try:
        with _quick_tx(conn, settings):
            wall = _read_clock(now_wall_ms, "now_wall_ms")
            mono = _read_clock(now_mono_ms, "now_mono_ms")
            if _attempt_exists(conn, scoped.attempt_id):
                return RecordResult(False, "stale_attempt", scoped.attempt_id)
            row = _lease_row(conn, scoped.venue, scoped.account_fp, scoped.symbol)
            reason = _holder_epoch_reason(row, scoped.holder, scoped.epoch, wall)
            if reason is None and row is not None and not _margin_ok(row, mono, settings.dispatch_valid_ms):
                reason = "margin"
            if reason is not None:
                _insert_attempt(
                    conn,
                    scoped,
                    state="ABORTED",
                    now_ms=wall,
                    epoch=scoped.epoch,
                    signed_ts=signed_ts,
                    recv_window=recv_window,
                    digest=digest,
                    expires_mono=None if row is None else row["expires_mono_ms"],
                    expires_wall=None if row is None else row["expires_at_ms"],
                )
                _event(
                    conn,
                    kind="refusal",
                    now_ms=wall,
                    venue=scoped.venue,
                    symbol=scoped.symbol,
                    epoch=scoped.epoch,
                    intent_id=scoped.intent_id,
                    attempt_id=scoped.attempt_id,
                    detail={"reason": reason, "fence_margin_ms": settings.fence_margin_ms},
                )
                return RecordResult(False, reason, scoped.attempt_id)
            decision = decide_leg_send(
                _leg_states(conn, scoped.venue, scoped.account_fp, scoped.symbol, scoped.leg),
                leg=scoped.leg,
                close=close,
                protective_dup_max=settings.protective_dup_max,
                close_dup_max=settings.close_dup_max,
            )
            if not decision.allowed:
                _event(
                    conn,
                    kind="refusal",
                    now_ms=wall,
                    venue=scoped.venue,
                    symbol=scoped.symbol,
                    epoch=scoped.epoch,
                    intent_id=scoped.intent_id,
                    attempt_id=scoped.attempt_id,
                    detail={"reason": decision.reason},
                )
                return RecordResult(False, decision.reason, scoped.attempt_id)
            assert row is not None
            _insert_attempt(
                conn,
                scoped,
                state="RECORDED",
                now_ms=wall,
                epoch=scoped.epoch,
                signed_ts=signed_ts,
                recv_window=recv_window,
                digest=digest,
                expires_mono=int(row["expires_mono_ms"]),
                expires_wall=int(row["expires_at_ms"]),
            )
            if with_planned:
                _insert_planned(conn, scoped, now_ms=wall)
            return RecordResult(True, "recorded", scoped.attempt_id)
    except sqlite3.Error:
        _rollback_quietly(conn)
        return RecordResult(False, "persist_failed", spec.attempt_id)


def run_fenced_dispatch(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    build: Callable[[], bytes],
    signer: Callable[[bytes], bytes],
    sender: Callable[[bytes], OutcomeView],
    signed_ts_ms: int,
    recv_window_ms: int,
    wall_ms: Callable[[], int],
    mono_ms: Callable[[], int],
    with_planned: bool = False,
    close: CloseDupInputs | None = None,
    on_persisted: Callable[[], None] | None = None,
    settings: FenceSettings | None = None,
) -> DispatchResult:
    """Build, sign once, persist, re-check, then send the already-signed bytes.

    Swapping a step raises ``DispatchOrderError`` before the send. A failed
    persist or a failed re-check does not call ``sender``.
    """
    settings = resolve_fence_settings(settings)
    scoped = _spec(spec)
    if _attempt_exists(conn, scoped.attempt_id):
        return DispatchResult(False, "stale_attempt", scoped.attempt_id, ())
    decision = leg_send_allowed(
        conn,
        venue=scoped.venue,
        account_fp=scoped.account_fp,
        symbol=scoped.symbol,
        leg=scoped.leg,
        close=close,
        settings=settings,
    )
    if not decision.allowed:
        return DispatchResult(False, decision.reason, scoped.attempt_id, ())
    trace: list[str] = []
    note_dispatch_step(trace, "build")
    unsigned = build()
    if type(unsigned) is not bytes:
        raise TypeError("build must return bytes")
    note_dispatch_step(trace, "sign")
    signed = signer(unsigned)
    if type(signed) is not bytes:
        raise TypeError("signer must return bytes")
    note_dispatch_step(trace, "persist")
    recorded = record_attempt(
        conn,
        scoped,
        signed=signed,
        signed_ts_ms=signed_ts_ms,
        recv_window_ms=recv_window_ms,
        now_wall_ms=wall_ms,
        now_mono_ms=mono_ms,
        with_planned=with_planned,
        close=close,
        settings=settings,
    )
    if not recorded.ok:
        return DispatchResult(False, recorded.reason, recorded.attempt_id, tuple(trace))
    if on_persisted is not None:
        on_persisted()
    note_dispatch_step(trace, "recheck")
    if not _recheck(
        conn,
        scoped,
        now_wall_ms=wall_ms,
        now_mono_ms=mono_ms,
        settings=settings,
    ):
        return DispatchResult(False, "fence", scoped.attempt_id, tuple(trace))
    note_dispatch_step(trace, "send")
    try:
        view = sender(signed)
    except TimeoutError:
        view = OutcomeView(transport="timeout")
    except (ConnectionError, OSError):
        view = OutcomeView(transport="lost")
    except Exception:
        ingest_outcome(
            conn,
            scoped.attempt_id,
            OutcomeView(transport="lost"),
            now_ms=wall_ms(),
            late=False,
            settings=settings,
        )
        raise
    if not isinstance(view, OutcomeView):
        raise TypeError("sender must return OutcomeView")
    state = ingest_outcome(
        conn,
        scoped.attempt_id,
        view,
        now_ms=wall_ms(),
        late=False,
        settings=settings,
    )
    return DispatchResult(True, state, scoped.attempt_id, tuple(trace), state)


def ingest_outcome(
    conn: sqlite3.Connection,
    attempt_id: str,
    view: OutcomeView,
    *,
    now_ms: int,
    late: bool = False,
    settings: FenceSettings | None = None,
) -> str:
    """Apply a response, including one that arrived after the lease expired.

    ``late`` does not change the classification. NOT_FOUND stays UNKNOWN_HELD.
    A terminal attempt is not reopened.
    """
    settings = resolve_fence_settings(settings)
    classified = classify_outcome(view, settings.reject_codes)
    wall = _ms(now_ms, "now_ms")
    attempt = _text(attempt_id, "attempt_id")
    with _quick_tx(conn, settings):
        row = conn.execute(
            "SELECT state, created_at_ms, venue, symbol, epoch, intent_id FROM assist_quick_attempt WHERE attempt_id=?",
            (attempt,),
        ).fetchone()
        if row is None:
            return "missing"
        current = str(row["state"])
        if current == "TERMINAL":
            return current
        if current == "ACCEPTED_NOT_TERMINAL" and classified.state == "UNKNOWN_HELD":
            return current
        if current not in {"RECORDED", "SENT", "UNKNOWN_HELD", "ACCEPTED_NOT_TERMINAL", "WRITTEN_OFF"}:
            return current
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state=?, terminal_outcome=?, updated_at_ms=?
            WHERE attempt_id=? AND state<>'TERMINAL'
            """,
            (classified.state, classified.terminal_outcome, wall, attempt),
        )
        if classified.state == "UNKNOWN_HELD" and current != "UNKNOWN_HELD":
            age = wall - int(row["created_at_ms"])
            detail: dict[str, object] = dict(unknown_attention(age, settings))
            detail["late"] = late
            _event(
                conn,
                kind="unknown",
                now_ms=wall,
                venue=str(row["venue"]),
                symbol=str(row["symbol"]),
                epoch=None if row["epoch"] is None else int(row["epoch"]),
                intent_id=str(row["intent_id"]),
                attempt_id=attempt,
                detail=detail,
            )
        return classified.state


def consume_planned(
    conn: sqlite3.Connection,
    attempt_id: str,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> PlannedFlip:
    """One-shot flip of a pre-recorded protective or close row.

    There is no lease or epoch fence. Spec §3.2 keeps this path for the
    reduce-only protective fallback: the PLANNED row was committed with the
    entry, and it may still be sent when a later attempt row cannot be written.
    The conditional flip is the only gate, so a worker that has lost the lease
    may flip it.

    In this transaction ``decide_leg_send`` runs for the row's leg, including
    ``quick_protective_dup_max``. When the send is allowed, ``planned_used``
    becomes 1 and the state becomes RECORDED together. A missing identity row
    does not undo that flip: ``audit_degraded`` is set when the identity exists,
    and an event records the gap when it does not. Zero rows, a refused leg, or
    a failed commit means nothing may be sent.

    A consumed ``sl0`` stays ``RECORDED`` when the outcome ingest cannot be
    written, which is the case this fallback exists for. ``sl1`` then stays
    blocked as ``not_terminal``. That is conservative: a second protective is
    not sent while the first may still be live.
    """
    settings = resolve_fence_settings(settings)
    attempt = _text(attempt_id, "attempt_id")
    wall = _ms(now_ms, "now_ms")
    try:
        with _quick_tx(conn, settings):
            row = conn.execute(
                """
                SELECT intent_id, venue, account_fp, symbol, leg, state, planned_used
                FROM assist_quick_attempt WHERE attempt_id=?
                """,
                (attempt,),
            ).fetchone()
            if row is None or str(row["state"]) != "PLANNED" or int(row["planned_used"]) != 0:
                return PlannedFlip(False, "not_unused")
            leg = str(row["leg"])
            decision = decide_leg_send(
                _leg_states(conn, str(row["venue"]), str(row["account_fp"]), str(row["symbol"]), leg),
                leg=leg,
                close=None,
                protective_dup_max=settings.protective_dup_max,
                close_dup_max=settings.close_dup_max,
            )
            if not decision.allowed:
                return PlannedFlip(False, decision.reason)
            cur = conn.execute(
                """
                UPDATE assist_quick_attempt
                SET planned_used=1, state='RECORDED', updated_at_ms=?
                WHERE attempt_id=? AND planned_used=0 AND state='PLANNED'
                """,
                (wall, attempt),
            )
            if cur.rowcount != 1:
                return PlannedFlip(False, "not_unused")
            intent_id = str(row["intent_id"])
            flagged = conn.execute(
                "UPDATE assist_quick_identity SET audit_degraded=1 WHERE intent_id=?",
                (intent_id,),
            )
            if flagged.rowcount != 1:
                _event(
                    conn,
                    kind="degraded",
                    now_ms=wall,
                    venue=str(row["venue"]),
                    symbol=str(row["symbol"]),
                    intent_id=intent_id,
                    attempt_id=attempt,
                    detail={"audit_degraded": 1, "reason": "identity_missing"},
                )
            return PlannedFlip(True, "ok")
    except sqlite3.Error:
        _rollback_quietly(conn)
        _flag_degraded_after_failure(conn, attempt, settings)
        return PlannedFlip(False, "flip_failed")


def adopt_late_order(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    exchange_order_id: str,
    algo: bool,
    intent_id: str,
    leg: str,
    now_ms: int,
    client_order_id: str | None = None,
    attempt_id: str | None = None,
    status: str | None = None,
    settings: FenceSettings | None = None,
) -> AdoptResult:
    """Attach a materialised order to one attempt row. A second call does not insert."""
    settings = resolve_fence_settings(settings)
    venue_s = _venue(venue)
    account_s = _account_fp(account_fp)
    symbol_s = _symbol(symbol)
    stored = store_exchange_id(exchange_order_id, algo=algo)
    if leg not in _LEGS:
        raise ValueError("leg")
    wall = _ms(now_ms, "now_ms")
    intent = _text(intent_id, "intent_id")
    with _quick_tx(conn, settings):
        if leg == "cancel":
            existing = conn.execute(
                """
                SELECT attempt_id FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND symbol=? AND target_exchange_order_id=?
                """,
                (venue_s, account_s, symbol_s, stored),
            ).fetchone()
        else:
            existing = conn.execute(
                """
                SELECT attempt_id FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND symbol=? AND exchange_order_id=?
                """,
                (venue_s, account_s, symbol_s, stored),
            ).fetchone()
        if existing is not None:
            return AdoptResult(True, "exists", str(existing["attempt_id"]), False, stored)
        if client_order_id is not None:
            client = _text(client_order_id, "client_order_id")
            match = conn.execute(
                """
                SELECT attempt_id, exchange_order_id, state, leg, target_exchange_order_id
                FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND client_order_id=?
                """,
                (venue_s, account_s, client),
            ).fetchone()
            if match is not None:
                if str(match["leg"]) == "cancel":
                    return _attach_cancel_target(conn, match, stored, wall, venue_s, symbol_s, status)
                return _attach_exchange_id(conn, match, stored, wall, venue_s, symbol_s, status)
        client = client_order_id or f"adopt-{stored.replace(':', '-')}"
        new_id = attempt_id or f"adopt-{stored.replace(':', '-')}"
        if _attempt_exists(conn, new_id):
            return AdoptResult(True, "exists", new_id, False, stored)
        spec = AttemptSpec(
            attempt_id=new_id,
            intent_id=intent,
            venue=venue_s,
            account_fp=account_s,
            symbol=symbol_s,
            leg=leg,
            leg_gen=0,
            position_gen=0,
            client_order_id=client,
            holder="",
            epoch=0,
            target_exchange_order_id=stored if leg == "cancel" else None,
        )
        _insert_attempt(
            conn,
            spec,
            state="ACCEPTED_NOT_TERMINAL",
            now_ms=wall,
            epoch=None,
            exchange_order_id=None if leg == "cancel" else stored,
        )
        _event(
            conn,
            kind="adopt",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            intent_id=intent,
            attempt_id=new_id,
            detail={"exchange_order_id": stored, "created": True},
        )
        return AdoptResult(True, "adopted", new_id, True, stored)


def stamp_intent(
    conn: sqlite3.Connection,
    identity: ExecIdentity,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> StampResult:
    """Write the identity stamp. Refuses when that venue is not owner-confirmed."""
    settings = resolve_fence_settings(settings)
    wall = _ms(now_ms, "now_ms")
    if identity.origin != "quick":
        return StampResult(False, "origin")
    if identity.audit_degraded not in (0, 1) or identity.position_gen < 0:
        return StampResult(False, "identity")
    with _quick_tx(conn, settings):
        row = _account_row(conn, identity.venue)
        if row is None or int(row["confirmed_by_owner"]) != 1:
            return StampResult(False, "not_armed")
        if str(row["account_fp"]) != identity.account_fp:
            return StampResult(False, "fingerprint")
        if int(row["credential_era"]) != identity.credential_era:
            return StampResult(False, "credential_era")
        if int(row["rotation_pending"]) == 1:
            return StampResult(False, "rotation_pending")
        if (
            str(row["trade_key_fp"]) != identity.trade_key_fp
            or str(row["read_key_fp"]) != identity.read_key_fp
        ):
            return StampResult(False, "keys")
        if _identity_exists(conn, identity.intent_id):
            return StampResult(False, "exists")
        conn.execute(
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id,
                read_key_id, credential_era, origin, cfg_version, position_gen,
                audit_degraded, symbol, stamped_at_ms
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                identity.intent_id,
                identity.venue,
                identity.account_fp,
                identity.trade_key_fp,
                identity.read_key_fp,
                identity.trade_key_id,
                identity.read_key_id,
                identity.credential_era,
                identity.origin,
                identity.cfg_version,
                identity.position_gen,
                identity.audit_degraded,
                identity.symbol,
                wall,
            ),
        )
        return StampResult(True, "stamped")


def set_account_label(
    conn: sqlite3.Connection,
    *,
    venue: str,
    label: str,
    trade_key_fp: str,
    read_key_fp: str,
    now_ms: int,
    settings: FenceSettings | None = None,
) -> AccountResult:
    """Owner label for one venue. Stores the fingerprint, never the label.

    A later call with the same label keeps the stored key fingerprints. When
    the new fingerprints differ, nothing is written and the reason is
    ``already_set_keys_unchanged``.
    """
    settings = resolve_fence_settings(settings)
    venue_s = _venue(venue)
    normalised = normalise_account_label(label)
    fingerprint = account_fingerprint(venue_s, "label", normalised)
    trade_fp = _fingerprint(trade_key_fp)
    read_fp = _fingerprint(read_key_fp)
    wall = _ms(now_ms, "now_ms")
    with _quick_tx(conn, settings):
        row = _account_row(conn, venue_s)
        if row is None:
            conn.execute(
                """
                INSERT INTO assist_quick_account (
                    venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp,
                    credential_era, rotation_pending, confirmed_by_owner, confirmed_at_ms,
                    updated_at_ms
                ) VALUES (?,?, 'label', ?, ?, ?, 0, 0, 1, ?, ?)
                """,
                (venue_s, fingerprint, _FP_SCHEME, trade_fp, read_fp, wall, wall),
            )
            return _account_result(True, "created", fingerprint, 0, 0, 1, normalised)
        if str(row["account_fp"]) != fingerprint:
            return AccountResult(False, "account_fp_immutable", str(row["account_fp"]))
        if str(row["trade_key_fp"]) != trade_fp or str(row["read_key_fp"]) != read_fp:
            return _account_result(
                True,
                "already_set_keys_unchanged",
                str(row["account_fp"]),
                int(row["credential_era"]),
                int(row["rotation_pending"]),
                int(row["confirmed_by_owner"]),
                normalised,
            )
        if int(row["confirmed_by_owner"]) != 1:
            conn.execute(
                """
                UPDATE assist_quick_account
                SET confirmed_by_owner=1, confirmed_at_ms=?, updated_at_ms=?
                WHERE venue=?
                """,
                (wall, wall, venue_s),
            )
        return _account_result(
            True,
            "already",
            fingerprint,
            int(row["credential_era"]),
            int(row["rotation_pending"]),
            1,
            normalised,
        )


def bump_credential_era(
    conn: sqlite3.Connection,
    venue: str,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> AccountResult:
    """Add one to this venue's era. Accepted keys and the pending flag stay."""
    settings = resolve_fence_settings(settings)
    venue_s = _venue(venue)
    wall = _ms(now_ms, "now_ms")
    with _quick_tx(conn, settings):
        row = _account_row(conn, venue_s)
        if row is None or int(row["confirmed_by_owner"]) != 1:
            return AccountResult(False, "not_armed")
        conn.execute(
            """
            UPDATE assist_quick_account
            SET credential_era=credential_era+1, updated_at_ms=?
            WHERE venue=?
            """,
            (wall, venue_s),
        )
        fresh = _account_row(conn, venue_s)
        assert fresh is not None
        return _account_result(
            True,
            "bumped",
            str(fresh["account_fp"]),
            int(fresh["credential_era"]),
            int(fresh["rotation_pending"]),
            1,
            None,
        )


def confirm_rotation(
    conn: sqlite3.Connection,
    venue: str,
    trade_key_fp: str,
    read_key_fp: str,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> AccountResult:
    """Accept the current key fingerprints, clear pending, and bump the era."""
    settings = resolve_fence_settings(settings)
    venue_s = _venue(venue)
    trade_fp = _fingerprint(trade_key_fp)
    read_fp = _fingerprint(read_key_fp)
    wall = _ms(now_ms, "now_ms")
    with _quick_tx(conn, settings):
        row = _account_row(conn, venue_s)
        if row is None or int(row["confirmed_by_owner"]) != 1:
            return AccountResult(False, "not_armed")
        if int(row["rotation_pending"]) != 1:
            return AccountResult(False, "not_pending")
        kept = str(row["account_fp"])
        conn.execute(
            """
            UPDATE assist_quick_account
            SET rotation_pending=0, trade_key_fp=?, read_key_fp=?,
                credential_era=credential_era+1, updated_at_ms=?
            WHERE venue=?
            """,
            (trade_fp, read_fp, wall, venue_s),
        )
        fresh = _account_row(conn, venue_s)
        assert fresh is not None
        if str(fresh["account_fp"]) != kept:
            raise sqlite3.OperationalError("account_fp changed")
        return _account_result(True, "confirmed", kept, int(fresh["credential_era"]), 0, 1, None)


def observe_keys(
    conn: sqlite3.Connection,
    venue: str,
    trade_key_fp: str,
    read_key_fp: str,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> AccountResult:
    """If the fingerprints differ, mark rotation pending. Never bumps the era."""
    settings = resolve_fence_settings(settings)
    venue_s = _venue(venue)
    trade_fp = _fingerprint(trade_key_fp)
    read_fp = _fingerprint(read_key_fp)
    wall = _ms(now_ms, "now_ms")
    with _quick_tx(conn, settings):
        row = _account_row(conn, venue_s)
        if row is None or int(row["confirmed_by_owner"]) != 1:
            return AccountResult(False, "not_armed")
        same = str(row["trade_key_fp"]) == trade_fp and str(row["read_key_fp"]) == read_fp
        pending = int(row["rotation_pending"])
        if not same and pending != 1:
            conn.execute(
                "UPDATE assist_quick_account SET rotation_pending=1, updated_at_ms=? WHERE venue=?",
                (wall, venue_s),
            )
            pending = 1
        return _account_result(
            True,
            "unchanged" if same else "pending",
            str(row["account_fp"]),
            int(row["credential_era"]),
            pending,
            1,
            None,
        )


@contextmanager
def _quick_tx(conn: sqlite3.Connection, settings: FenceSettings) -> Iterator[sqlite3.Connection]:
    previous = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    conn.execute(f"PRAGMA busy_timeout = {int(settings.db_busy_ms)}")
    try:
        with transaction(conn):
            yield conn
    finally:
        conn.execute(f"PRAGMA busy_timeout = {int(previous)}")


def _rollback_quietly(conn: sqlite3.Connection) -> None:
    try:
        if conn.in_transaction:
            conn.rollback()
    except sqlite3.Error:
        return


def _recheck(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    now_wall_ms: int | Callable[[], int],
    now_mono_ms: int | Callable[[], int],
    settings: FenceSettings,
) -> bool:
    with _quick_tx(conn, settings):
        wall = _read_clock(now_wall_ms, "now_wall_ms")
        mono = _read_clock(now_mono_ms, "now_mono_ms")
        row = _lease_row(conn, spec.venue, spec.account_fp, spec.symbol)
        reason = _holder_epoch_reason(row, spec.holder, spec.epoch, wall)
        if reason is None and row is not None and not _margin_ok(row, mono, settings.dispatch_valid_ms):
            reason = "margin"
        if reason is None:
            return True
        # This worker has not sent. Takeover may already have marked the row
        # UNKNOWN_HELD; abort that too so the symbol is not stuck.
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='ABORTED', updated_at_ms=?
            WHERE attempt_id=? AND state IN ('RECORDED', 'UNKNOWN_HELD')
            """,
            (wall, spec.attempt_id),
        )
        _event(
            conn,
            kind="refusal",
            now_ms=wall,
            venue=spec.venue,
            symbol=spec.symbol,
            epoch=spec.epoch,
            intent_id=spec.intent_id,
            attempt_id=spec.attempt_id,
            detail={"reason": "fence", "fence_margin_ms": settings.fence_margin_ms, "detail": reason},
        )
        return False


def _flag_degraded_after_failure(conn: sqlite3.Connection, attempt_id: str, settings: FenceSettings) -> None:
    try:
        with _quick_tx(conn, settings):
            row = conn.execute(
                "SELECT intent_id FROM assist_quick_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                return
            conn.execute(
                "UPDATE assist_quick_identity SET audit_degraded=1 WHERE intent_id=?",
                (str(row["intent_id"]),),
            )
    except sqlite3.Error:
        _rollback_quietly(conn)


def _attach_exchange_id(
    conn: sqlite3.Connection,
    match: sqlite3.Row,
    stored: str,
    now_ms: int,
    venue: str,
    symbol: str,
    status: str | None = None,
) -> AdoptResult:
    current = match["exchange_order_id"]
    attempt_id = str(match["attempt_id"])
    if current is not None and str(current) != stored:
        return AdoptResult(False, "conflict", attempt_id, False, stored)
    if current is None:
        state = str(match["state"])
        next_state = _state_after_adopt(state, status)
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET exchange_order_id=?, state=?, updated_at_ms=?,
                planned_used=CASE WHEN ?=1 THEN 1 ELSE planned_used END
            WHERE attempt_id=? AND (exchange_order_id IS NULL OR exchange_order_id=?)
            """,
            (stored, next_state, now_ms, 1 if state == "PLANNED" else 0, attempt_id, stored),
        )
        _event(
            conn,
            kind="adopt",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            attempt_id=attempt_id,
            detail={"exchange_order_id": stored, "created": False, "state": next_state},
        )
        if state == "ABORTED":
            _event(
                conn,
                kind="alert",
                now_ms=now_ms,
                venue=venue,
                symbol=symbol,
                attempt_id=attempt_id,
                detail={"from": "ABORTED", "state": next_state, "exchange_order_id": stored},
            )
    return AdoptResult(True, "attached", attempt_id, False, stored)


def _attach_cancel_target(
    conn: sqlite3.Connection,
    match: sqlite3.Row,
    stored: str,
    now_ms: int,
    venue: str,
    symbol: str,
    status: str | None = None,
) -> AdoptResult:
    """A cancel has no exchange id of its own. The sighted id is the target."""
    attempt_id = str(match["attempt_id"])
    current = match["target_exchange_order_id"]
    if current is not None and str(current) != stored:
        return AdoptResult(False, "conflict", attempt_id, False, stored)
    if current is None:
        state = str(match["state"])
        next_state = _state_after_adopt(state, status)
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET target_exchange_order_id=?, state=?, updated_at_ms=?
            WHERE attempt_id=? AND target_exchange_order_id IS NULL
            """,
            (stored, next_state, now_ms, attempt_id),
        )
        _event(
            conn,
            kind="adopt",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            attempt_id=attempt_id,
            detail={"target_exchange_order_id": stored, "created": False, "state": next_state},
        )
    return AdoptResult(True, "attached", attempt_id, False, stored)


def _state_after_adopt(state: str, status: str | None) -> str:
    """An exchange sighting spends an unused PLANNED row and reopens an abort."""
    if state in {"ABORTED", "PLANNED"}:
        if status in {"NEW", "PARTIALLY_FILLED"}:
            return "ACCEPTED_NOT_TERMINAL"
        return "UNKNOWN_HELD"
    if state in {"UNKNOWN_HELD", "WRITTEN_OFF", "RECORDED", "SENT"}:
        return "ACCEPTED_NOT_TERMINAL"
    return state


def _insert_attempt(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    state: str,
    now_ms: int,
    epoch: int | None,
    signed_ts: int | None = None,
    recv_window: int | None = None,
    digest: str | None = None,
    expires_mono: object = None,
    expires_wall: object = None,
    exchange_order_id: str | None = None,
    planned_slot: str | None = None,
    client_order_id: str | None = None,
    leg: str | None = None,
    attempt_id: str | None = None,
) -> None:
    conn.execute(
        _ATTEMPT_INSERT,
        (
            attempt_id or spec.attempt_id,
            spec.intent_id,
            spec.venue,
            spec.account_fp,
            spec.symbol,
            leg or spec.leg,
            0 if planned_slot is not None else spec.leg_gen,
            spec.position_gen,
            epoch,
            client_order_id or spec.client_order_id,
            state,
            None,
            planned_slot,
            0,
            signed_ts,
            recv_window,
            digest,
            expires_mono,
            expires_wall,
            exchange_order_id,
            None if planned_slot is not None else spec.target_client_order_id,
            None if planned_slot is not None else spec.target_exchange_order_id,
            now_ms,
            now_ms,
        ),
    )


def _insert_planned(conn: sqlite3.Connection, spec: AttemptSpec, *, now_ms: int) -> None:
    for slot, leg in _PLANNED_SLOTS:
        _insert_attempt(
            conn,
            spec,
            state="PLANNED",
            now_ms=now_ms,
            epoch=spec.epoch,
            planned_slot=slot,
            client_order_id=planned_client_id(spec.intent_id, slot),
            leg=leg,
            attempt_id=planned_attempt_id(spec.intent_id, slot),
        )


_OPEN_DISPATCH = "('UNKNOWN_HELD', 'ACCEPTED_NOT_TERMINAL', 'RECORDED', 'SENT')"
_OPEN_DISPATCH_SQL = f"state IN {_OPEN_DISPATCH} OR (state = 'PLANNED' AND planned_used = 1)"


def _busy(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> bool:
    intent = conn.execute(
        """
        SELECT 1 FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND symbol=? AND origin='quick'
          AND position_flat=0
        LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    if intent is not None:
        return True
    # Main assist_exec_intent rows are intentionally not queried.
    attempt = conn.execute(
        f"""
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND ({_OPEN_DISPATCH_SQL})
        LIMIT 1
        """,
        (venue, account_fp, symbol),
    ).fetchone()
    return attempt is not None


def _inherited(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    rows = conn.execute(
        f"""
        SELECT attempt_id, leg FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND ({_OPEN_DISPATCH_SQL})
        ORDER BY created_at_ms, attempt_id
        """,
        (venue, account_fp, symbol),
    ).fetchall()
    return tuple(str(row["attempt_id"]) for row in rows), tuple(str(row["leg"]) for row in rows)


def _promote_older_wire(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    new_epoch: int,
    now_ms: int,
) -> None:
    """Move older-epoch RECORDED and SENT attempts to UNKNOWN_HELD before the epoch commit."""
    rows = conn.execute(
        """
        SELECT attempt_id, state, intent_id FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND epoch IS NOT NULL AND epoch < ?
          AND state IN ('RECORDED', 'SENT')
        ORDER BY created_at_ms, attempt_id
        """,
        (venue, account_fp, symbol, new_epoch),
    ).fetchall()
    for row in rows:
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='UNKNOWN_HELD', updated_at_ms=?
            WHERE attempt_id=? AND state IN ('RECORDED', 'SENT')
            """,
            (now_ms, str(row["attempt_id"])),
        )
        _event(
            conn,
            kind="unknown",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            epoch=new_epoch,
            intent_id=str(row["intent_id"]),
            attempt_id=str(row["attempt_id"]),
            detail={"promoted_from": str(row["state"]), "reason": "older_epoch"},
        )


def _leg_states(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, leg: str) -> list[str]:
    if leg not in _LEGS:
        raise ValueError("leg")
    legs = tuple(sorted(family_legs(leg)))
    marks = ",".join("?" for _ in legs)
    rows = conn.execute(
        f"""
        SELECT state, planned_used FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND leg IN ({marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (venue, account_fp, symbol, *legs),
    ).fetchall()
    states: list[str] = []
    for row in rows:
        state = str(row["state"])
        if state == "PLANNED" and int(row["planned_used"]) == 1:
            states.append("RECORDED")
        else:
            states.append(state)
    return states


def _grant(row: sqlite3.Row, reason: str, inherited: tuple[tuple[str, ...], tuple[str, ...]]) -> LeaseResult:
    return LeaseResult(
        True,
        reason,
        int(row["epoch"]),
        None if row["expires_at_ms"] is None else int(row["expires_at_ms"]),
        None if row["expires_mono_ms"] is None else int(row["expires_mono_ms"]),
        inherited[0],
        inherited[1],
    )


def _row_held(row: sqlite3.Row | None, now_wall_ms: int) -> bool:
    if row is None or row["holder_id"] is None or row["expires_at_ms"] is None:
        return False
    return int(row["expires_at_ms"]) > now_wall_ms


def _holder_epoch_reason(row: sqlite3.Row | None, holder: str, epoch: int, now_wall_ms: int) -> str | None:
    if row is None or row["holder_id"] is None:
        return "missing"
    if int(row["epoch"]) != epoch:
        return "stale_epoch"
    if str(row["holder_id"]) != holder:
        return "not_holder"
    if row["expires_at_ms"] is None or int(row["expires_at_ms"]) <= now_wall_ms:
        return "expired"
    return None


def _margin_ok(row: sqlite3.Row, now_mono_ms: int, valid_ms: int) -> bool:
    if row["expires_mono_ms"] is None:
        return False
    return dispatch_margin_ok(int(row["expires_mono_ms"]) - now_mono_ms, valid_ms)


def _lease_row(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM assist_quick_lease WHERE venue=? AND account_fp=? AND symbol=?",
        (venue, account_fp, symbol),
    ).fetchone()
    return row if isinstance(row, sqlite3.Row) else None


def _account_row(conn: sqlite3.Connection, venue: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM assist_quick_account WHERE venue=?", (venue,)).fetchone()
    return row if isinstance(row, sqlite3.Row) else None


def _attempt_exists(conn: sqlite3.Connection, attempt_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    return row is not None


def _identity_exists(conn: sqlite3.Connection, intent_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM assist_quick_identity WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    return row is not None


def _event(
    conn: sqlite3.Connection,
    *,
    kind: str,
    now_ms: int,
    venue: str | None = None,
    symbol: str | None = None,
    epoch: int | None = None,
    intent_id: str | None = None,
    attempt_id: str | None = None,
    detail: dict[str, object] | None = None,
) -> None:
    if kind not in _EVENT_KINDS:
        raise ValueError("event kind")
    payload = json.dumps(detail, sort_keys=True, separators=(",", ":")) if detail is not None else None
    conn.execute(
        """
        INSERT INTO assist_quick_event (
            intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
        ) VALUES (?,?,?,?,?,?,?,?)
        """,
        (intent_id, attempt_id, venue, symbol, kind, epoch, payload, now_ms),
    )


def _account_result(
    ok: bool,
    reason: str,
    account_fp: str | None,
    era: int | None,
    pending: int | None,
    confirmed: int | None,
    label: str | None,
) -> AccountResult:
    return AccountResult(ok, reason, account_fp, era, pending, confirmed, label)


def _spec(spec: AttemptSpec) -> AttemptSpec:
    if spec.leg not in _LEGS:
        raise ValueError("leg")
    if type(spec.leg_gen) is not int or type(spec.position_gen) is not int:
        raise TypeError("generation")
    if spec.leg_gen < 0 or spec.position_gen < 0:
        raise ValueError("generation")
    target_client = _optional_text(spec.target_client_order_id, "target_client_order_id")
    target_exchange = _optional_exchange_id(spec.target_exchange_order_id)
    if spec.leg != "cancel" and (target_client is not None or target_exchange is not None):
        raise ValueError("target")
    return AttemptSpec(
        attempt_id=_text(spec.attempt_id, "attempt_id"),
        intent_id=_text(spec.intent_id, "intent_id"),
        venue=_venue(spec.venue),
        account_fp=_account_fp(spec.account_fp),
        symbol=_symbol(spec.symbol),
        leg=spec.leg,
        leg_gen=spec.leg_gen,
        position_gen=spec.position_gen,
        client_order_id=_text(spec.client_order_id, "client_order_id"),
        holder=_holder(spec.holder),
        epoch=_epoch(spec.epoch),
        target_client_order_id=target_client,
        target_exchange_order_id=target_exchange,
    )


def _cancel_target_missing(spec: AttemptSpec) -> bool:
    return spec.target_client_order_id is None and spec.target_exchange_order_id is None


def _optional_text(value: object, name: str) -> str | None:
    if value is None:
        return None
    return _text(value, name)


def _optional_exchange_id(value: object) -> str | None:
    if value is None:
        return None
    if type(value) is not str:
        raise TypeError("target_exchange_order_id")
    return store_exchange_id(value, algo=False)


def _scope(venue: str, account_fp: str, symbol: str, holder: str) -> tuple[str, str, str, str]:
    return _venue(venue), _account_fp(account_fp), _symbol(symbol), _holder(holder)


def _venue(value: object) -> str:
    if type(value) is not str or value not in _VENUES:
        raise ValueError("venue")
    return value


def _account_fp(value: object) -> str:
    return _text(value, "account_fp")


def _symbol(value: object) -> str:
    return _text(value, "symbol").upper()


def _holder(value: object) -> str:
    text = _text(value, "holder")
    if len(text) > 128:
        raise ValueError("holder")
    return text


def _text(value: object, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise ValueError(name)
    return value.strip()


def _epoch(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("epoch")
    return value


def _ms(value: object, name: str) -> int:
    if type(value) is not int:
        raise TypeError(name)
    return value


def _read_clock(clock: int | Callable[[], int], name: str) -> int:
    """Read an int, or call a clock. Callers sample inside ``BEGIN IMMEDIATE``."""
    if isinstance(clock, int):
        return _ms(clock, name)
    return _ms(clock(), name)


def _fingerprint(value: object) -> str:
    if type(value) is not str or len(value) != FP_HEX_LEN or any(ch not in _HEX for ch in value):
        raise ValueError("invalid fingerprint")
    return value
