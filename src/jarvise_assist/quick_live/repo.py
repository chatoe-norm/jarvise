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
from decimal import Decimal, InvalidOperation
from typing import Literal

from jarvise_assist.quick_live.fence import (
    ENTRY_LEGS,
    CloseDupInputs,
    FenceSettings,
    OutcomeView,
    SendDecision,
    StopSwapProof,
    build_fence_settings,
    classify_outcome,
    decide_leg_send,
    decide_stop_swap,
    dispatch_margin_ok,
    family_legs,
    load_inert_overrides,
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
from jarvise_assist.quick_live.settings_inert import (
    INVARIANT_KEY_SET,
    canonical_inert_text,
    default_inert_text,
    inert_by_name,
    inert_int,
    parse_stored_inert,
)
from jarvise_assist.quick_live.transport_settings import build_transport_settings
from jarvise_ingest.db import transaction

Purpose = Literal["entry", "guard"]
_VENUES = frozenset({"demo", "live", "paper"})
_PURPOSES = frozenset({"entry", "guard"})
_LEGS = frozenset({"entry", "sl", "tp1", "tp2", "close", "limit", "cancel", "trim", "margin", "leverage"})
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
        "setting",
        "contradiction",
        "quarantine_on",
        "quarantine_off",
        "resolve_defer",
        "owner_clear",
        "generation_flat",
        "external_settle",
        "guard_would_act",
        "sla_breach",
        # PR-4b. One kind per protective area. ``detail.step`` names the step.
        "protect_restore",
        "protect_close",
        "protect_settle",
        "protect_hold",
        "paper_stop",
        "protect_paper",
        # PR-5a take-profit ladder (``protect_ladder``).
        "protect_ladder",
        # PR-5a: the ``quick_reduction_alloc`` rule one plan froze at its first ingest.
        "alloc_rule",
        # PR-5b: the manage journal (plan, post-fill, break-even, time stop), the mark samples and
        # the sticky "threshold reached" fact (``protect_manage``).
        "protect_manage",
        "protect_mfe",
        "protect_reached",
        # Mixed exit: cancel our orders, prove the cancels, release the position.
        "protect_mixed_exit",
        # Protective-order contract (``protect_contract``): per-order sightings and
        # exact-id proofs, the durable cleanup obligation, and contract decisions
        # (stale task, suppressed alert, ineffective cancel).
        "protect_order_evidence",
        "protect_obligation",
        "protect_contract",
        # PR-E1: immutable Quick paper preview lifecycle. ``detail.step`` names the step.
        "paper_preview",
        # PR-E2: simulated paper venue journal, unused PLANNED retirement, guard-pass history.
        "paper_order",
        "paper_planned_retire",
        "guard_pass",
        # Demo entry levels remapped from the card. The created preview keeps the card levels.
        "demo_levels",
    }
)
# Binance newClientOrderId limit. Same rule as Main ``client_order_id``
# (spec §5.5). Not imported from execute.py.
CLIENT_ID_MAX = 36
# Override source label and lease holder. Length caps, not thresholds.
_SOURCE_MAX = 32
_HOLDER_MAX = 128
# Planned Quick ids use this prefix. Main uses the same ``jv-`` shape.
# Quick does not invent a second prefix. Not a threshold.
QUICK_CLIENT_PREFIX = "jv-"
# Seconds to milliseconds. Unit conversion, not a policy threshold.
_MS_PER_S = 1000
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
    # Protective writes carry the episode the task was bound to; the record
    # transaction refuses (``stale_task``) when the stored lifecycle or newest
    # boundary event moved. None (legacy callers outside protect_*) skips it.
    expected_lifecycle: str | None = None
    expected_boundary: int | None = None
    expected_trade_version: int | None = None
    checkpoint_taken_ms: int | None = None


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
class SettingResult:
    ok: bool
    reason: str
    key: str | None = None
    value: str | None = None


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
    """Main's client-id rule: strip ``aei_``, keep 12 chars, ``jv-`` prefix, 36-char cap."""
    short = intent_id.replace("aei_", "")[:12]
    return f"{QUICK_CLIENT_PREFIX}{short}-{slot}"[:CLIENT_ID_MAX]


def is_quick_client_id(client_id: str) -> bool:
    """True when ``client_id`` starts with the planned ``jv-`` prefix.

    Main can mint the same shape. Quick ownership is the attempt row, including
    an ``adopt-`` id, not this prefix.
    """
    return client_id.startswith(QUICK_CLIENT_PREFIX)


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

    ``expires_mono_ms`` is meaningful only in the process that wrote it. A new
    holder in another process must ``renew_lease`` with its own clock before
    dispatching.

    A different holder may take an expired lease only once
    ``now_wall >= expires_at_ms + quick_fence_margin_ms``. A takeover later than
    ``expires_at_ms + quick_takeover_budget_s`` is still granted and records
    ``takeover_late``.
    """
    settings = resolve_fence_settings(settings, conn)
    with _quick_tx(conn, settings):
        return acquire_symbol_lease_in_tx(
            conn,
            venue,
            account_fp,
            symbol,
            holder,
            now_wall_ms,
            now_mono_ms,
            purpose=purpose,
            settings=settings,
        )


def acquire_symbol_lease_in_tx(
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
    confirm_if_held: bool = False,
) -> LeaseResult:
    """Lease body for a transaction the caller already opened. Does not commit.

    ``confirm_if_held`` keeps the current epoch when this holder already has an
    unexpired lease, instead of the public reacquire bump. Admission uses that
    so a reserve can share the open transaction.
    """
    if not conn.in_transaction:
        raise RuntimeError("acquire_symbol_lease_in_tx requires an open transaction")
    settings = resolve_fence_settings(settings, conn)
    venue_s, account_s, symbol_s, holder_s = _scope(venue, account_fp, symbol, holder)
    if purpose not in _PURPOSES:
        raise ValueError("purpose")
    wall = _ms(now_wall_ms, "now_wall_ms")
    mono = _ms(now_mono_ms, "now_mono_ms")
    row = _lease_row(conn, venue_s, account_s, symbol_s)
    if row is not None and _row_held(row, wall) and str(row["holder_id"]) == holder_s:
        if confirm_if_held:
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
            return LeaseResult(
                True,
                "confirmed",
                int(row["epoch"]),
                int(row["expires_at_ms"]),
                int(row["expires_mono_ms"]),
            )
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
    if _blocked_by_takeover_margin(row, holder_s, wall, settings):
        epoch = int(row["epoch"]) if row is not None else None
        _event(
            conn,
            kind="refusal",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=epoch,
            detail={"reason": "takeover_margin", "holder": holder_s, "purpose": purpose},
        )
        return LeaseResult(False, "takeover_margin", epoch=epoch)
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
    if (
        kind == "takeover"
        and row is not None
        and row["holder_id"] is not None
        and str(row["holder_id"]) != holder_s
        and row["expires_at_ms"] is not None
        and wall > int(row["expires_at_ms"]) + settings.takeover_budget_s * _MS_PER_S
    ):
        _event(
            conn,
            kind="alert",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            epoch=new_epoch,
            detail={"reason": "takeover_late", "holder": holder_s},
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
    settings = resolve_fence_settings(settings, conn)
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
    settings = resolve_fence_settings(settings, conn)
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
    settings = resolve_fence_settings(settings, conn)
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


def quick_symbol_busy_in_tx(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
) -> bool:
    """Same busy check as ``quick_symbol_busy`` for a transaction the caller opened.

    Does not start a transaction and does not commit.
    """
    if not conn.in_transaction:
        raise RuntimeError("quick_symbol_busy_in_tx requires an open transaction")
    return quick_symbol_busy(conn, venue, account_fp, symbol)


def inert_overrides(conn: sqlite3.Connection) -> dict[str, str]:
    """Stored override text. A bad or unknown row raises and is never a default."""
    return load_inert_overrides(conn)


def set_inert_override(
    conn: sqlite3.Connection,
    key: str,
    value: object,
    now_ms: int,
    *,
    source: str = "cli",
    apply: bool = True,
) -> SettingResult:
    """Validate one override and, when ``apply`` is set, store it.

    The merged fence settings must still satisfy the lease invariant, and the
    merged transport settings must still satisfy the write-timeout invariant.
    An invariant key (a day-cap leg, the tolerance, the slot cap, or a
    cost-margin input) is refused with ``PolicyInvalid`` when the merged
    policy breaks ``validate_invariants`` against the current ``quick_risk_pct``
    and ``quick_fee_bps_per_side``. ``str`` of that error is ``policy_invalid``.
    On an already-invalid state, an invariant-key write that does not make
    the invariant pass is refused too. ``cap_U`` is the minimum over the
    enabled legs, so raising ``quick_day_loss_cap_r`` alone does not repair a
    seed risk of 1.0 while the percent leg is that minimum. The moves that do
    are lowering ``quick_max_concurrent``, raising ``quick_day_loss_cap_pct``
    (or the leg that is the minimum) to at least ``quick_max_concurrent``
    times ``quick_risk_pct`` at fee 6 bps and the default tolerance, or
    setting ``quick_risk_pct`` to 0.5. At fee 30 bps the margin comparison
    can still fail a percent that passes at fee 6. Reset time, groups, streak
    keys, the group cap, and every other key do not run that check. The
    visible ``quick_risk_pct`` and ``quick_fee_bps_per_side`` are not checked
    on write; a pair that fails is refused at admission. A value outside the
    registry, or a merge that breaks an invariant, raises ``ValueError`` and
    writes nothing. ``None`` raises ``ValueError`` as well.
    Clearing an override is ``clear_inert_override``. The empty display text
    of an unset decimal default stays in ``default_inert_text``.
    """
    entry = inert_by_name(key)
    if entry is None:
        return SettingResult(False, "unknown")
    if entry.key == "quick_ledger_shared_admission":
        return SettingResult(False, "locked", entry.key)
    if value is None:
        raise ValueError(entry.key)
    source_s = _source(source)
    wall = _ms(now_ms, "now_ms")
    text = canonical_inert_text(entry.key, value)
    trial = {**load_inert_overrides(conn), entry.key: text}
    _require_backoff_pair(trial)
    _require_monitor_backoff(entry.key, trial)
    _require_policy_invariants(conn, entry.key, trial)
    _require_tp_invariants(conn, entry.key, trial)
    _require_pr5b_invariants(entry.key, trial)
    merged = build_fence_settings(trial)
    build_transport_settings(trial)
    _require_guard_invariants(entry.key, trial)
    if not apply:
        return SettingResult(True, "preview", entry.key, text)
    with _quick_tx(conn, merged):
        trial = {**load_inert_overrides(conn), entry.key: text}
        _require_backoff_pair(trial)
        _require_monitor_backoff(entry.key, trial)
        _require_policy_invariants(conn, entry.key, trial)
        _require_tp_invariants(conn, entry.key, trial)
        derived = _require_pr5b_invariants(entry.key, trial)
        build_fence_settings(trial)
        build_transport_settings(trial)
        _require_guard_invariants(entry.key, trial)
        _sync_candles(conn, derived, wall)
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES (?,?,?,?)
            ON CONFLICT(key) DO UPDATE SET
                value=excluded.value,
                source=excluded.source,
                updated_at_ms=excluded.updated_at_ms
            """,
            (entry.key, text, source_s, wall),
        )
        _event(
            conn,
            kind="setting",
            now_ms=wall,
            detail={"action": "set", "key": entry.key, "source": source_s, "value": text},
        )
    return SettingResult(True, "set", entry.key, text)


def clear_inert_override(
    conn: sqlite3.Connection,
    key: str,
    now_ms: int,
    *,
    source: str = "cli",
    apply: bool = True,
) -> SettingResult:
    """Remove one override. The value in the result is the registry default.

    Clearing an invariant key is refused with ``PolicyInvalid`` when the
    restored default would break ``validate_invariants``. ``str`` of that
    error is ``policy_invalid``. A clear that leaves an already-invalid state
    invalid is refused too. Other keys do not run that check.
    """
    entry = inert_by_name(key)
    if entry is None:
        return SettingResult(False, "unknown")
    if entry.key == "quick_ledger_shared_admission":
        return SettingResult(False, "locked", entry.key)
    source_s = _source(source)
    wall = _ms(now_ms, "now_ms")
    current = load_inert_overrides(conn)
    if entry.key not in current:
        return SettingResult(False, "missing", entry.key)
    restored = default_inert_text(entry.key)
    trial = dict(current)
    del trial[entry.key]
    _require_policy_invariants(conn, entry.key, trial)
    _require_tp_invariants(conn, entry.key, trial)
    _require_pr5b_invariants(entry.key, trial)
    merged = build_fence_settings(trial)
    build_transport_settings(trial)
    _require_guard_invariants(entry.key, trial)
    if not apply:
        return SettingResult(True, "preview", entry.key, restored)
    with _quick_tx(conn, merged):
        current = load_inert_overrides(conn)
        if entry.key not in current:
            return SettingResult(False, "missing", entry.key)
        trial = dict(current)
        del trial[entry.key]
        _require_policy_invariants(conn, entry.key, trial)
        _require_tp_invariants(conn, entry.key, trial)
        derived = _require_pr5b_invariants(entry.key, trial)
        build_fence_settings(trial)
        build_transport_settings(trial)
        _require_guard_invariants(entry.key, trial)
        _sync_candles(conn, derived, wall)
        conn.execute("DELETE FROM assist_quick_inert_setting WHERE key=?", (entry.key,))
        _event(
            conn,
            kind="setting",
            now_ms=wall,
            detail={"action": "clear", "key": entry.key, "source": source_s, "value": restored},
        )
    return SettingResult(True, "clear", entry.key, restored)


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
    settings = resolve_fence_settings(settings, conn)
    if origin != "quick":
        raise ValueError("origin")
    if state not in _INTENT_STATES:
        raise ValueError("state")
    if type(position_flat) is not bool:
        raise TypeError("position_flat")
    wall = _ms(now_ms, "now_ms")
    intent = _text(intent_id, "intent_id")
    with _quick_tx(conn, settings):
        set_intent_state_in_tx(
            conn,
            intent_id=intent,
            venue=venue,
            account_fp=account_fp,
            symbol=symbol,
            state=state,
            position_flat=position_flat,
            now_ms=wall,
            origin=origin,
        )


def set_intent_state_in_tx(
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
) -> None:
    """Upsert intent state inside a caller-held transaction. Raises on a bad write."""
    if origin != "quick":
        raise ValueError("origin")
    if state not in _INTENT_STATES:
        raise ValueError("state")
    if type(position_flat) is not bool:
        raise TypeError("position_flat")
    flat = 1 if position_flat or state in {"FLAT", "CLEANED"} else 0
    wall = _ms(now_ms, "now_ms")
    intent = _text(intent_id, "intent_id")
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


def open_demo_intent_in_tx(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    account_fp: str,
    symbol: str,
    state: str,
    position_flat: bool,
    now_ms: int,
) -> None:
    """Persist a demo lifecycle row. Venue is demo. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("open_demo_intent_in_tx requires an open transaction")
    if state not in {"CLAIMED", "OPEN", "CLEANED"}:
        raise ValueError("state")
    set_intent_state_in_tx(
        conn,
        intent_id=intent_id,
        venue="demo",
        account_fp=account_fp,
        symbol=symbol,
        state=state,
        position_flat=position_flat,
        now_ms=now_ms,
    )
    if state == "CLEANED":
        retire_unused_planned_in_tx(conn, intent_id=intent_id, venue="demo", now_ms=now_ms)


def retire_unused_planned_in_tx(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    venue: str,
    now_ms: int,
) -> list[str]:
    """Abort unused fallback slots. Never touches a used slot. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("retire_unused_planned_in_tx requires an open transaction")
    rows = conn.execute(
        """
        SELECT attempt_id, planned_slot, state, planned_used, exchange_order_id,
               dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
               dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
        FROM assist_quick_attempt
        WHERE intent_id=? AND venue=? AND planned_slot IN ('sl0', 'sl1', 'c0')
        """,
        (intent_id, venue),
    ).fetchall()
    retired: list[str] = []
    wall = _ms(now_ms, "now_ms")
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
        ref = conn.execute(
            "SELECT 1 FROM assist_quick_order_ref WHERE attempt_id=?",
            (str(row["attempt_id"]),),
        ).fetchone()
        fill = conn.execute(
            "SELECT 1 FROM assist_quick_fill WHERE attempt_id=?",
            (str(row["attempt_id"]),),
        ).fetchone()
        if ref is not None or fill is not None:
            continue
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='ABORTED', updated_at_ms=?
            WHERE attempt_id=? AND state='PLANNED' AND planned_used=0
            """,
            (wall, str(row["attempt_id"])),
        )
        retired.append(str(row["planned_slot"]))
    if retired:
        append_event_in_tx(
            conn,
            kind="paper_planned_retire",
            now_ms=wall,
            venue=venue,
            intent_id=intent_id,
            detail={"slots": retired, "step": "retired"},
        )
    return retired


def open_paper_intent_in_tx(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    account_fp: str,
    symbol: str,
    now_ms: int,
) -> None:
    """Persist an OPEN paper lifecycle row. Venue is paper. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("open_paper_intent_in_tx requires an open transaction")
    set_intent_state_in_tx(
        conn,
        intent_id=intent_id,
        venue="paper",
        account_fp=account_fp,
        symbol=symbol,
        state="OPEN",
        position_flat=False,
        now_ms=now_ms,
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
    target_client: str | None = None,
    target_exchange: str | None = None,
) -> SendDecision:
    """Read this symbol's attempts for ``leg`` and apply the replacement rule.

    Entry and limit are one family: a call for either leg sees both. A cancel is
    checked against cancels of the same target only.
    """
    settings = resolve_fence_settings(settings, conn)
    states = _leg_states(
        conn,
        _venue(venue),
        _account_fp(account_fp),
        _symbol(symbol),
        leg,
        target_client=target_client,
        target_exchange=target_exchange,
    )
    return decide_leg_send(
        states,
        leg=leg,
        close=close,
        protective_dup_max=settings.protective_dup_max,
        close_dup_max=settings.close_dup_max,
    )


_FLAT_LEGS = frozenset({"sl", "tp1", "tp2", "close", "trim"})
# CANCELED and EXPIRED are absent. A terminal outcome carries no executed quantity.
_NO_FILL_OUTCOMES = frozenset({"REJECTED"})
_MAYBE_FLAT_STATES = frozenset({"SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD", "TERMINAL"})
_HOLD_INTENT = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED", "SETTLE_PENDING"})


def _flat_amount(raw: object) -> Decimal | None:
    if type(raw) is bool or raw is None:
        return None
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite():
        return None
    if number < 0:
        return -number
    return number


def _flat_maybe_sent(row: sqlite3.Row) -> bool:
    """Maybe-sent, copied from the ledger so a protective row is not a phase."""
    if str(row["leg"]) == "cancel" or str(row["state"]) == "ABORTED":
        return False
    if row["terminal_outcome"] == "REJECTED":
        return False
    if row["dispatch_signed_ts_ms"] is not None or int(row["planned_used"] or 0) != 0:
        return True
    return str(row["state"]) in _MAYBE_FLAT_STATES


def _flat_ignored(row: sqlite3.Row, checking: str | None) -> bool:
    """The attempt under test, and an unused protective slot, do not keep it open."""
    if checking is not None and str(row["attempt_id"]) == checking:
        return True
    return (
        str(row["state"]) == "PLANNED"
        and int(row["planned_used"] or 0) == 0
        and str(row["leg"]) in _FLAT_LEGS
    )


def _entry_never_filled(
    attempts: list[sqlite3.Row],
    filled: dict[str, Decimal],
    eps: Decimal,
    refs: set[str],
) -> bool:
    """Every entry attempt is a confirmed no-fill. An empty list is not this case.

    Confirmed means TERMINAL/REJECTED, or ABORTED with no order ref. ABORTED is
    written only before the order is SENT. CANCELED and EXPIRED stay unknown.
    """
    rows = [row for row in attempts if str(row["leg"]) in ENTRY_LEGS]
    if not rows:
        return False
    for row in rows:
        attempt_id = str(row["attempt_id"])
        if filled.get(attempt_id, Decimal("0")) > eps:
            return False
        state = str(row["state"])
        rejected = state == "TERMINAL" and row["terminal_outcome"] in _NO_FILL_OUTCOMES
        never_sent = state == "ABORTED" and attempt_id not in refs
        if not (rejected or never_sent):
            return False
    return True


def _entry_finished(
    row: sqlite3.Row,
    filled: dict[str, Decimal],
    eps: Decimal,
    cleared: set[str],
) -> bool:
    """TERMINAL, ABORTED with no owned fill, or owner-cleared."""
    attempt_id = str(row["attempt_id"])
    if attempt_id in cleared:
        return True
    state = str(row["state"])
    if state == "TERMINAL":
        return True
    return state == "ABORTED" and filled.get(attempt_id, Decimal("0")) <= eps


def _entry_still_open(
    attempts: list[sqlite3.Row],
    filled: dict[str, Decimal],
    eps: Decimal,
    cleared: set[str],
    checking: str | None,
) -> bool:
    """True when an entry attempt other than the one being checked is unfinished."""
    for row in attempts:
        if str(row["leg"]) not in ENTRY_LEGS:
            continue
        if checking is not None and str(row["attempt_id"]) == checking:
            continue
        if not _entry_finished(row, filled, eps, cleared):
            return True
    return False


def _order_refs_for_attempts(conn: sqlite3.Connection, attempt_ids: list[str]) -> list[sqlite3.Row]:
    """Refs for these attempts. ``attempt_id IN`` uses ``idx_assist_quick_order_ref_attempt``."""
    if not attempt_ids:
        return []
    marks = ",".join("?" for _ in attempt_ids)
    return list(
        conn.execute(
            f"""
            SELECT symbol, kind, exchange_id, attempt_id, intent_id, role
            FROM assist_quick_order_ref
            WHERE attempt_id IN ({marks})
            """,
            tuple(attempt_ids),
        )
    )


def _cleared_attempts(conn: sqlite3.Connection, intent_id: str) -> set[str]:
    return {
        str(row["attempt_id"])
        for row in conn.execute(
            """
            SELECT attempt_id FROM assist_quick_event
            WHERE intent_id=? AND kind='owner_clear' AND attempt_id IS NOT NULL
            """,
            (intent_id,),
        )
    }


def _intent_conflict_active(
    conn: sqlite3.Connection,
    intent_id: str,
    attempts: list[sqlite3.Row],
    refs: list[sqlite3.Row],
    venue: str,
    account_fp: str,
) -> bool:
    """True only while a ref conflict on this intent is still active.

    The ledger decides that. A canonical ref, or an owner-cleared algo child,
    releases the event. A raw contradiction row does not block by itself.
    """
    events = list(
        conn.execute(
            """
            SELECT id, intent_id, attempt_id, symbol, kind, detail_json
            FROM assist_quick_event
            WHERE intent_id=? AND kind IN ('contradiction', 'owner_clear')
            ORDER BY id
            """,
            (intent_id,),
        )
    )
    if not any(str(event["kind"]) == "contradiction" for event in events):
        return False
    from jarvise_assist.quick_live.ledger import _event_detail, active_ref_conflicts

    owned = list(refs)
    known = {(str(row["symbol"]), str(row["kind"]), str(row["exchange_id"])) for row in owned}
    for event in events:
        if str(event["kind"]) != "contradiction" or event["symbol"] is None:
            continue
        detail = _event_detail(event["detail_json"])
        if detail.get("op") != "ref_conflict":
            continue
        kind = detail.get("kind")
        exchange_id = detail.get("exchange_id")
        if type(kind) is not str or type(exchange_id) is not str:
            continue
        key = (str(event["symbol"]), kind, exchange_id)
        if key in known:
            continue
        known.add(key)
        row = conn.execute(
            """
            SELECT symbol, kind, exchange_id, attempt_id, intent_id, role
            FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND symbol=? AND kind=? AND exchange_id=?
            """,
            (venue, account_fp, key[0], kind, exchange_id),
        ).fetchone()
        if row is not None:
            owned.append(row)
    return intent_id in active_ref_conflicts(attempts, owned, events)


def _flat_blocked(
    conn: sqlite3.Connection,
    intent_id: str,
    attempts: list[sqlite3.Row],
    *,
    venue: str,
    account_fp: str,
    refs: list[sqlite3.Row],
    cleared: set[str],
    open_qty: Decimal,
    eps: Decimal,
    checking: str | None,
) -> bool:
    """Pending, hold, active ref-conflict, or unresolved on this intent. Overfill counts."""
    if open_qty < -eps:
        return True
    intent = conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?",
        (intent_id,),
    ).fetchone()
    if intent is not None and str(intent["state"]) in _HOLD_INTENT:
        return True
    from jarvise_assist.quick_live.ledger import resolve_ledger_settings

    if resolve_ledger_settings(None, conn).quarantine_mode == "sticky":
        latch = conn.execute(
            """
            SELECT kind FROM assist_quick_event
            WHERE intent_id=? AND kind IN ('quarantine_on', 'quarantine_off')
            ORDER BY id DESC LIMIT 1
            """,
            (intent_id,),
        ).fetchone()
        if latch is not None and str(latch["kind"]) == "quarantine_on":
            return True
    if _intent_conflict_active(conn, intent_id, attempts, refs, venue, account_fp):
        return True
    ref_ids = {str(row["attempt_id"]) for row in refs}
    for row in attempts:
        if _flat_ignored(row, checking):
            continue
        attempt_id = str(row["attempt_id"])
        if str(row["state"]) == "UNKNOWN_HELD" and attempt_id not in cleared:
            return True
        if _flat_maybe_sent(row) and attempt_id not in ref_ids and attempt_id not in cleared:
            return True
    return False


def _generation_flat(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    intent_id: str,
    leg: str,
    now_ms: int,
    attempt_id: str | None = None,
) -> bool:
    """True when a protective or close leg must not run on a flat generation.

    Cancel, entry, and limit are never refused here. ``generation_closed``
    still wins when both match. An untouched plan that is both expired and
    closed keeps the older ``plan_expired`` reason in ``record_attempt``.
    A protective leg on an untouched, TTL-expired, unclosed plan returns
    ``generation_flat`` instead of ``plan_expired``. Both refuse.

    Flat is read from this intent's attempts and fills only. A natural flat
    has ingested entry quantity above the ledger epsilon, net open quantity
    within that epsilon, every other entry attempt finished, and no pending,
    hold, active ref-conflict, or unresolved state. Finished means TERMINAL,
    ABORTED with no owned fill, or owner-cleared. Unused PLANNED protective
    and close slots, and the attempt being checked, are ignored. A never-filled
    flat is every entry attempt ended REJECTED, or ABORTED with no order ref
    (that state is written only before SENT), with ingested entry quantity
    within epsilon. The blocked check runs on that branch too. The plan TTL
    with no attempt sent is the other never-filled case.

    The stored rows are only as fresh as the feed, in both directions. A flat
    the feed has not ingested still has open quantity, so this gate allows
    the leg. A TERMINAL entry whose fills are not ingested yet is unknown,
    not flat. CANCELED and EXPIRED are that case too: the outcome carries no
    executed quantity, so a reduce-only leg is allowed. ``now_ms`` is the
    plan TTL clock. ``venue`` and ``account_fp`` select the order ref that
    owns a contested id. That ref may belong to another intent.
    """
    if leg not in _FLAT_LEGS:
        return False
    from jarvise_assist.quick_live.ledger import plan_expired, resolve_ledger_settings

    if plan_expired(conn, intent_id, now_ms=now_ms):
        return True
    eps = resolve_ledger_settings(None, conn).qty_epsilon
    attempts = list(
        conn.execute(
            """
            SELECT attempt_id, intent_id, leg, state, terminal_outcome,
                   planned_used, dispatch_signed_ts_ms
            FROM assist_quick_attempt WHERE intent_id=?
            """,
            (intent_id,),
        )
    )
    fills = list(
        conn.execute(
            """
            SELECT attempt_id, leg, qty_signed FROM assist_quick_fill WHERE intent_id=?
            """,
            (intent_id,),
        )
    )
    filled: dict[str, Decimal] = {}
    entry = Decimal("0")
    exit_qty = Decimal("0")
    for fill in fills:
        qty = _flat_amount(fill["qty_signed"])
        if qty is None:
            # Unparseable qty_signed -> not flat (fails toward allowing the leg).
            return False
        if fill["attempt_id"] is not None:
            key = str(fill["attempt_id"])
            filled[key] = filled.get(key, Decimal("0")) + qty
        name = None if fill["leg"] is None else str(fill["leg"])
        if name in ENTRY_LEGS:
            entry += qty
        elif name in _FLAT_LEGS:
            exit_qty += qty
    refs = _order_refs_for_attempts(conn, [str(row["attempt_id"]) for row in attempts])
    ref_ids = {str(row["attempt_id"]) for row in refs}
    cleared = _cleared_attempts(conn, intent_id)
    open_qty = entry - exit_qty

    def blocked() -> bool:
        return _flat_blocked(
            conn,
            intent_id,
            attempts,
            venue=venue,
            account_fp=account_fp,
            refs=refs,
            cleared=cleared,
            open_qty=open_qty,
            eps=eps,
            checking=attempt_id,
        )

    if _entry_never_filled(attempts, filled, eps, ref_ids) and entry <= eps:
        return not blocked()
    if entry <= eps:
        return False
    if open_qty > eps:
        return False
    if _entry_still_open(attempts, filled, eps, cleared, attempt_id):
        return False
    return not blocked()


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
    swap: StopSwapProof | None = None,
) -> RecordResult:
    """Re-check the lease and persist the dispatch record in one transaction.

    ``now_wall_ms`` and ``now_mono_ms`` may be callables. They are read inside
    the transaction, after ``BEGIN IMMEDIATE`` has the write lock.

    A failed persist, a lost lease, or a blocked replacement returns not-ok.
    The caller must not send. A permanently closed generation refuses every
    placement. A cancel of this intent's own recorded order is still allowed.
    Planned ``sl0`` / ``sl1`` / ``c0`` rows are inserted only with a recorded
    entry or limit attempt.
    """
    settings = resolve_fence_settings(settings, conn)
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
            from jarvise_assist.quick_live.ledger import generation_closed, plan_expired

            expired = plan_expired(conn, scoped.intent_id, now_ms=wall)
            closed = generation_closed(conn, scoped.intent_id)
            if expired and closed:
                return RecordResult(False, "plan_expired", scoped.attempt_id)
            if closed and not _closed_generation_allows_cancel(conn, scoped):
                return RecordResult(False, "generation_closed", scoped.attempt_id)
            if _token_moved(conn, scoped):
                return RecordResult(False, "stale_task", scoped.attempt_id)
            if _generation_flat(
                conn,
                venue=scoped.venue,
                account_fp=scoped.account_fp,
                intent_id=scoped.intent_id,
                leg=scoped.leg,
                now_ms=wall,
                attempt_id=scoped.attempt_id,
            ):
                return RecordResult(False, "generation_flat", scoped.attempt_id)
            if expired:
                return RecordResult(False, "plan_expired", scoped.attempt_id)
            if _attempt_exists(conn, scoped.attempt_id):
                return RecordResult(False, "stale_attempt", scoped.attempt_id)
            row = _lease_row(conn, scoped.venue, scoped.account_fp, scoped.symbol)
            reason = _holder_epoch_reason(row, scoped.holder, scoped.epoch, wall)
            mono = _read_clock(now_mono_ms, "now_mono_ms")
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
            states = _leg_states(
                conn,
                scoped.venue,
                scoped.account_fp,
                scoped.symbol,
                scoped.leg,
                target_client=scoped.target_client_order_id,
                target_exchange=scoped.target_exchange_order_id,
            )
            if swap is None:
                decision = decide_leg_send(
                    states,
                    leg=scoped.leg,
                    close=close,
                    protective_dup_max=settings.protective_dup_max,
                    close_dup_max=settings.close_dup_max,
                )
            else:
                # The §3.6 stop swap: the stored prior attempt, the generation
                # and the trade watermark must still be what the proof names.
                refused = _swap_refusal(conn, scoped, swap)
                decision = (
                    SendDecision(False, refused)
                    if refused is not None
                    else decide_stop_swap(states, leg=scoped.leg, proof=swap)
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
            if with_planned and _planned_slots_exist(conn, scoped.intent_id):
                return RecordResult(False, "planned_slot", scoped.attempt_id)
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


def abort_recorded_attempt(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    now_ms: int,
    reason: str,
    settings: FenceSettings | None = None,
) -> bool:
    """Abort one ``RECORDED`` attempt that was not handed to the socket.

    A row in any other state is left as it is. Returns True only when this
    call changed the row. No network.
    """
    settings = resolve_fence_settings(settings, conn)
    attempt = _text(attempt_id, "attempt_id")
    wall = _ms(now_ms, "now_ms")
    why = _text(reason, "reason")
    with _quick_tx(conn, settings):
        row = conn.execute(
            """
            SELECT venue, symbol, epoch, intent_id, state
            FROM assist_quick_attempt WHERE attempt_id=?
            """,
            (attempt,),
        ).fetchone()
        if row is None or str(row["state"]) != "RECORDED":
            return False
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='ABORTED', updated_at_ms=?
            WHERE attempt_id=? AND state='RECORDED'
            """,
            (wall, attempt),
        )
        _event(
            conn,
            kind="refusal",
            now_ms=wall,
            venue=str(row["venue"]),
            symbol=str(row["symbol"]),
            epoch=None if row["epoch"] is None else int(row["epoch"]),
            intent_id=str(row["intent_id"]),
            attempt_id=attempt,
            detail={"reason": why},
        )
        return True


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
    swap: StopSwapProof | None = None,
) -> DispatchResult:
    """Build, sign once, persist, re-check, then send the already-signed bytes.

    Swapping a step raises ``DispatchOrderError`` before the send. A failed
    persist or a failed re-check does not call ``sender``.
    """
    settings = resolve_fence_settings(settings, conn)
    scoped = _spec(spec)
    if _attempt_exists(conn, scoped.attempt_id):
        return DispatchResult(False, "stale_attempt", scoped.attempt_id, ())
    if swap is None:
        decision = leg_send_allowed(
            conn,
            venue=scoped.venue,
            account_fp=scoped.account_fp,
            symbol=scoped.symbol,
            leg=scoped.leg,
            close=close,
            settings=settings,
            target_client=scoped.target_client_order_id,
            target_exchange=scoped.target_exchange_order_id,
        )
    else:
        decision = decide_stop_swap(
            _leg_states(conn, scoped.venue, scoped.account_fp, scoped.symbol, scoped.leg),
            leg=scoped.leg,
            proof=swap,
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
        swap=swap,
    )
    if not recorded.ok:
        return DispatchResult(False, recorded.reason, recorded.attempt_id, tuple(trace))
    if on_persisted is not None:
        on_persisted()
    note_dispatch_step(trace, "recheck")
    blocked = _recheck(
        conn,
        scoped,
        now_wall_ms=wall_ms,
        now_mono_ms=mono_ms,
        settings=settings,
    )
    if blocked is not None:
        return DispatchResult(False, blocked, scoped.attempt_id, tuple(trace))
    note_dispatch_step(trace, "send")
    try:
        view = sender(signed)
    except TimeoutError:
        view = OutcomeView(transport="timeout")
    except (ConnectionError, OSError):
        view = OutcomeView(transport="lost")
    except Exception:
        try:
            ingest_outcome(
                conn,
                scoped.attempt_id,
                OutcomeView(transport="lost"),
                now_ms=wall_ms(),
                late=False,
                settings=settings,
            )
        except sqlite3.Error:
            _rollback_quietly(conn)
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


def _apply_outcome(
    conn: sqlite3.Connection,
    attempt: str,
    view: OutcomeView,
    *,
    now_ms: int,
    late: bool,
    settings: FenceSettings,
) -> str:
    """Outcome body. The caller already holds the transaction."""
    classified = classify_outcome(view, settings.reject_codes)
    wall = _ms(now_ms, "now_ms")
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
    settings = resolve_fence_settings(settings, conn)
    attempt = _text(attempt_id, "attempt_id")
    with _quick_tx(conn, settings):
        return _apply_outcome(conn, attempt, view, now_ms=now_ms, late=late, settings=settings)


def ingest_outcome_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    view: OutcomeView,
    *,
    now_ms: int,
    late: bool = False,
    settings: FenceSettings | None = None,
) -> str:
    """``ingest_outcome`` for a transaction the ledger already opened. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("ingest_outcome_in_tx requires an open transaction")
    settings = resolve_fence_settings(settings, conn)
    attempt = _text(attempt_id, "attempt_id")
    return _apply_outcome(conn, attempt, view, now_ms=now_ms, late=late, settings=settings)


def append_event_in_tx(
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
    """Append one event inside the caller's transaction. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("append_event_in_tx requires an open transaction")
    _event(
        conn,
        kind=kind,
        now_ms=now_ms,
        venue=venue,
        symbol=symbol,
        epoch=epoch,
        intent_id=intent_id,
        attempt_id=attempt_id,
        detail=detail,
    )


def insert_plan_in_tx(
    conn: sqlite3.Connection,
    *,
    intent_id: str,
    venue: str,
    account_fp: str,
    symbol: str,
    side: str,
    planned_qty: str,
    planned_risk_u: str,
    planned_margin: str,
    planned_algo_slots: int,
    unit_usdt: str,
    generation_start_trade_id: int,
    now_ms: int,
) -> None:
    """Insert one immutable plan. The caller holds the transaction."""
    if not conn.in_transaction:
        raise RuntimeError("insert_plan_in_tx requires an open transaction")
    if side not in {"long", "short"}:
        raise ValueError("side")
    if type(planned_algo_slots) is not int or planned_algo_slots < 0:
        raise ValueError("planned_algo_slots")
    if type(generation_start_trade_id) is not int or generation_start_trade_id < 0:
        raise ValueError("generation_start_trade_id")
    conn.execute(
        """
        INSERT INTO assist_quick_intent_plan (
            intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
            planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id,
            created_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            _text(intent_id, "intent_id"),
            _venue(venue),
            _account_fp(account_fp),
            _symbol(symbol),
            side,
            planned_qty,
            planned_risk_u,
            planned_margin,
            planned_algo_slots,
            unit_usdt,
            generation_start_trade_id,
            _ms(now_ms, "now_ms"),
        ),
    )


def _stored_canonical(stored: object) -> tuple[str, str] | None:
    """``(kind, bare id)`` from an attempt's persisted exchange id. ``None`` when empty."""
    if stored is None:
        return None
    text = str(stored).strip()
    if text.startswith("algo:"):
        kind, bare = "algo", text[5:]
    else:
        kind, bare = "regular", text
    if bare == "" or not bare.isascii() or not bare.isdigit():
        return None
    return kind, bare


def _conflict_already_recorded(
    conn: sqlite3.Connection,
    attempt_id: str,
    kind: str,
    exchange_id: str,
    role: str,
) -> bool:
    """True when this attempt already recorded this contested ref and role."""
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE attempt_id=? AND kind='contradiction'
        ORDER BY id
        """,
        (attempt_id,),
    ).fetchall()
    for row in rows:
        if row["detail_json"] is None:
            continue
        try:
            detail = json.loads(str(row["detail_json"]))
        except json.JSONDecodeError:
            continue
        if type(detail) is not dict:
            continue
        if (
            detail.get("op") == "ref_conflict"
            and detail.get("kind") == kind
            and detail.get("exchange_id") == exchange_id
            and detail.get("role") == role
        ):
            return True
    return False


def attach_ref_in_tx(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    kind: str,
    exchange_id: str,
    attempt_id: str,
    intent_id: str,
    role: str,
    now_ms: int,
    parent_exchange_id: str | None = None,
) -> str:
    """Insert one order ref. Same attempt is success. A different attempt is ``conflict``.

    The bare exchange id is stored. ``algo:`` prefixes are rejected. When ``role``
    is ``created`` or ``adopted``, the attempt's ``exchange_order_id`` is written
    if it is still empty. Does not commit.
    """
    if not conn.in_transaction:
        raise RuntimeError("attach_ref_in_tx requires an open transaction")
    if kind not in {"regular", "algo"}:
        raise ValueError("kind")
    if role not in {"created", "adopted", "algo_child"}:
        raise ValueError("role")
    venue_s = _venue(venue)
    account_s = _account_fp(account_fp)
    symbol_s = _symbol(symbol)
    attempt = _text(attempt_id, "attempt_id")
    intent = _text(intent_id, "intent_id")
    bare = exchange_id.strip() if type(exchange_id) is str else ""
    if bare == "" or bare.startswith("algo:") or not bare.isascii() or not bare.isdigit():
        return "bad_id"
    parent = None if parent_exchange_id is None else parent_exchange_id.strip()
    if parent == "":
        parent = None
    wall = _ms(now_ms, "now_ms")
    row = conn.execute(
        """
        SELECT intent_id, venue, account_fp, symbol, exchange_order_id
        FROM assist_quick_attempt WHERE attempt_id=?
        """,
        (attempt,),
    ).fetchone()
    if row is None:
        return "missing"
    if (
        str(row["intent_id"]) != intent
        or str(row["venue"]) != venue_s
        or str(row["account_fp"]) != account_s
        or str(row["symbol"]) != symbol_s
    ):
        return "mismatch"
    canonical = _stored_canonical(row["exchange_order_id"])
    if role == "algo_child":
        if parent is None or not parent.isascii() or not parent.isdigit():
            return "parent_mismatch"
        if canonical is not None and canonical != ("algo", parent):
            return "parent_mismatch"
        owner = conn.execute(
            """
            SELECT attempt_id FROM assist_quick_order_ref
            WHERE venue=? AND account_fp=? AND symbol=? AND kind='algo' AND exchange_id=?
            """,
            (venue_s, account_s, symbol_s, parent),
        ).fetchone()
        if owner is None or str(owner["attempt_id"]) != attempt:
            return "parent_mismatch"
    elif canonical is not None and canonical != (kind, bare):
        return "parent_mismatch"
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id,
            role, parent_exchange_id, created_at_ms
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(venue, account_fp, symbol, kind, exchange_id) DO NOTHING
        """,
        (venue_s, account_s, symbol_s, kind, bare, attempt, intent, role, parent, wall),
    )
    stored = conn.execute(
        """
        SELECT attempt_id FROM assist_quick_order_ref
        WHERE venue=? AND account_fp=? AND symbol=? AND kind=? AND exchange_id=?
        """,
        (venue_s, account_s, symbol_s, kind, bare),
    ).fetchone()
    if stored is None:
        return "missing"
    if str(stored["attempt_id"]) != attempt:
        if not _conflict_already_recorded(conn, attempt, kind, bare, role):
            _event(
                conn,
                kind="contradiction",
                now_ms=wall,
                venue=venue_s,
                symbol=symbol_s,
                intent_id=intent,
                attempt_id=attempt,
                detail={
                    "op": "ref_conflict",
                    "kind": kind,
                    "exchange_id": bare,
                    "role": role,
                    "other_attempt_id": str(stored["attempt_id"]),
                },
            )
        return "conflict"
    if role != "algo_child":
        wanted = store_exchange_id(bare, algo=kind == "algo")
        current = row["exchange_order_id"]
        if current is None or str(current).strip() == "":
            conn.execute(
                """
                UPDATE assist_quick_attempt
                SET exchange_order_id=?, updated_at_ms=?
                WHERE attempt_id=?
                  AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
                """,
                (wanted, wall, attempt),
            )
    return "ok"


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
    A permanently closed generation refuses the flip before the slot changes,
    including a risk-reducing leg. Otherwise the conditional flip is the send
    gate, so a worker that has lost the lease may still flip an open generation.

    In this transaction ``decide_leg_send`` runs for the row's leg, including
    ``quick_protective_dup_max``. When the send is allowed, ``planned_used``
    becomes 1 and the state becomes RECORDED together. A missing identity row
    does not undo that flip: ``audit_degraded`` is set when the identity exists,
    and an event records the gap when it does not. Zero rows, a refused leg, a
    closed generation, or a failed commit means nothing may be sent.

    A consumed ``sl0`` stays ``RECORDED`` when the outcome ingest cannot be
    written, which is the case this fallback exists for. ``sl1`` then stays
    blocked as ``not_terminal``. That is conservative: a second protective is
    not sent while the first may still be live.
    """
    settings = resolve_fence_settings(settings, conn)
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
            if row is not None and _entry_family_all_aborted(conn, str(row["intent_id"])):
                return PlannedFlip(False, "entry_aborted")
            if row is None or str(row["state"]) != "PLANNED" or int(row["planned_used"]) != 0:
                return PlannedFlip(False, "not_unused")
            from jarvise_assist.quick_live.ledger import generation_closed

            if generation_closed(conn, str(row["intent_id"])):
                return PlannedFlip(False, "generation_closed")
            if _generation_flat(
                conn,
                venue=str(row["venue"]),
                account_fp=str(row["account_fp"]),
                intent_id=str(row["intent_id"]),
                leg=str(row["leg"]),
                now_ms=wall,
                attempt_id=attempt,
            ):
                return PlannedFlip(False, "generation_flat")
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
    settings = resolve_fence_settings(settings, conn)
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
                SELECT attempt_id, exchange_order_id, state, leg, target_exchange_order_id,
                       terminal_outcome
                FROM assist_quick_attempt
                WHERE venue=? AND account_fp=? AND client_order_id=?
                """,
                (venue_s, account_s, client),
            ).fetchone()
            if match is not None:
                if str(match["leg"]) == "cancel":
                    return _attach_cancel_target(
                        conn, match, stored, wall, venue_s, symbol_s, status, settings.reject_codes
                    )
                return _attach_exchange_id(
                    conn, match, stored, wall, venue_s, symbol_s, status, settings.reject_codes
                )
        client = client_order_id or f"adopt-{stored.replace(':', '-')}"
        new_id = attempt_id or f"adopt-{stored.replace(':', '-')}"
        if _attempt_exists(conn, new_id):
            return AdoptResult(True, "exists", new_id, False, stored)
        create_state, outcome = _created_attempt_state(status, settings.reject_codes)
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
            state=create_state,
            now_ms=wall,
            epoch=None,
            exchange_order_id=None if leg == "cancel" else stored,
            terminal_outcome=outcome,
        )
        _event(
            conn,
            kind="adopt",
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            intent_id=intent,
            attempt_id=new_id,
            detail={"exchange_order_id": stored, "created": True, "state": create_state},
        )
        _alert_adoption(
            conn,
            now_ms=wall,
            venue=venue_s,
            symbol=symbol_s,
            attempt_id=new_id,
            status=status,
            before=None,
            after=create_state,
            exchange_order_id=stored,
        )
        return AdoptResult(True, "adopted", new_id, True, stored)


def stamp_intent_in_tx(
    conn: sqlite3.Connection,
    identity: ExecIdentity,
    now_ms: int,
) -> StampResult:
    """Write the identity stamp inside a caller-held transaction. Does not commit."""
    if not conn.in_transaction:
        raise RuntimeError("stamp_intent_in_tx requires an open transaction")
    wall = _ms(now_ms, "now_ms")
    if identity.origin != "quick":
        return StampResult(False, "origin")
    if identity.audit_degraded not in (0, 1) or identity.position_gen < 0:
        return StampResult(False, "identity")
    row = _account_row(conn, identity.venue)
    if row is None or int(row["confirmed_by_owner"]) != 1:
        return StampResult(False, "not_armed")
    if str(row["account_fp"]) != identity.account_fp:
        return StampResult(False, "fingerprint")
    if int(row["credential_era"]) != identity.credential_era:
        return StampResult(False, "credential_era")
    if int(row["rotation_pending"]) == 1:
        return StampResult(False, "rotation_pending")
    if str(row["trade_key_fp"]) != identity.trade_key_fp or str(row["read_key_fp"]) != identity.read_key_fp:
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


def stamp_intent(
    conn: sqlite3.Connection,
    identity: ExecIdentity,
    now_ms: int,
    *,
    settings: FenceSettings | None = None,
) -> StampResult:
    """Write the identity stamp. Refuses when that venue is not owner-confirmed."""
    settings = resolve_fence_settings(settings, conn)
    with _quick_tx(conn, settings):
        return stamp_intent_in_tx(conn, identity, now_ms)


def record_unsigned_paper_entry_in_tx(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    exchange_order_id: str,
    now_ms: int,
) -> None:
    """Persist a paper entry as TERMINAL/FILLED with every dispatch column NULL."""
    if not conn.in_transaction:
        raise RuntimeError("record_unsigned_paper_entry_in_tx requires an open transaction")
    if spec.venue != "paper" or spec.leg != "entry":
        raise ValueError("paper entry")
    wall = _ms(now_ms, "now_ms")
    _insert_attempt(
        conn,
        spec,
        state="TERMINAL",
        now_ms=wall,
        epoch=spec.epoch,
        exchange_order_id=exchange_order_id,
        terminal_outcome="FILLED",
    )
    _insert_planned(conn, spec, now_ms=wall)


def record_unsigned_paper_write_in_tx(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    exchange_order_id: str | None,
    now_ms: int,
    state: str,
    terminal_outcome: str | None = None,
) -> None:
    """Persist a paper protective/exit attempt with every dispatch column NULL."""
    if not conn.in_transaction:
        raise RuntimeError("record_unsigned_paper_write_in_tx requires an open transaction")
    if spec.venue != "paper" or spec.leg == "entry":
        raise ValueError("paper write")
    wall = _ms(now_ms, "now_ms")
    existing = conn.execute(
        "SELECT attempt_id FROM assist_quick_attempt WHERE attempt_id=?",
        (spec.attempt_id,),
    ).fetchone()
    if existing is not None:
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state=?, terminal_outcome=?, exchange_order_id=COALESCE(?, exchange_order_id),
                updated_at_ms=?
            WHERE attempt_id=?
            """,
            (state, terminal_outcome, exchange_order_id, wall, spec.attempt_id),
        )
        return
    _insert_attempt(
        conn,
        spec,
        state=state,
        now_ms=wall,
        epoch=spec.epoch,
        exchange_order_id=exchange_order_id,
        terminal_outcome=terminal_outcome,
    )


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
    settings = resolve_fence_settings(settings, conn)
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
    settings = resolve_fence_settings(settings, conn)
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
    settings = resolve_fence_settings(settings, conn)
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
    settings = resolve_fence_settings(settings, conn)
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


def trade_cursor(conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str) -> int | None:
    """Next trade id, shared by guard reads, checkpoints and dispatch fences."""
    # The ledger imports repo and stores the last ingested id, not the next id.
    from jarvise_assist.quick_live.ledger import _trade_cursor as last_trade_id

    last = last_trade_id(conn, venue, account_fp, symbol)
    return None if last is None else last + 1


def _recheck(
    conn: sqlite3.Connection,
    spec: AttemptSpec,
    *,
    now_wall_ms: int | Callable[[], int],
    now_mono_ms: int | Callable[[], int],
    settings: FenceSettings,
) -> str | None:
    """``None`` when the signed attempt may be sent. Otherwise the refusal reason.

    A permanently closed generation refuses every placement before the sender
    runs. A cancel of this intent's own recorded order is still allowed. The
    refused attempt is aborted. A flat
    generation aborts a protective or close leg the same way, with reason
    ``generation_flat``. Cancel is not that gate.
    """
    with _quick_tx(conn, settings):
        wall = _read_clock(now_wall_ms, "now_wall_ms")
        from jarvise_assist.quick_live.ledger import generation_closed

        reason: str | None = None
        if generation_closed(conn, spec.intent_id) and not _closed_generation_allows_cancel(conn, spec):
            reason = "generation_closed"
        elif _generation_flat(
            conn,
            venue=spec.venue,
            account_fp=spec.account_fp,
            intent_id=spec.intent_id,
            leg=spec.leg,
            now_ms=wall,
            attempt_id=spec.attempt_id,
        ):
            reason = "generation_flat"
        row = _lease_row(conn, spec.venue, spec.account_fp, spec.symbol)
        if reason is None:
            reason = _holder_epoch_reason(row, spec.holder, spec.epoch, wall)
        mono = _read_clock(now_mono_ms, "now_mono_ms")
        if reason is None and row is not None and not _margin_ok(row, mono, settings.dispatch_valid_ms):
            reason = "margin"
        if reason is None and spec.leg in {"close", "trim"}:
            if _token_moved(conn, spec):
                reason = "stale_task"
            elif (
                spec.checkpoint_taken_ms is not None
                and wall - spec.checkpoint_taken_ms > settings.dispatch_valid_ms
            ):
                reason = "stale_task"
            elif spec.expected_trade_version is not None:
                cursor = trade_cursor(conn, spec.venue, spec.account_fp, spec.symbol)
                if cursor != spec.expected_trade_version:
                    reason = "stale_task"
            if reason is None:
                latest = conn.execute(
                    """
                    SELECT position_gen FROM assist_quick_identity
                    WHERE venue=? AND account_fp=? AND symbol=?
                    ORDER BY position_gen DESC LIMIT 1
                    """,
                    (spec.venue, spec.account_fp, spec.symbol),
                ).fetchone()
                current_gen = 0 if latest is None else int(latest["position_gen"])
                if current_gen != spec.position_gen:
                    reason = "stale_task"
        if reason is None:
            return None
        # This worker has not sent. Takeover may already have marked the row
        # UNKNOWN_HELD; abort that too so the symbol is not stuck.
        reported = reason if reason in {"generation_closed", "generation_flat"} else "fence"
        aborted = conn.execute(
            """
            UPDATE assist_quick_attempt
            SET state='ABORTED', updated_at_ms=?
            WHERE attempt_id=? AND state IN ('RECORDED', 'UNKNOWN_HELD')
            """,
            (wall, spec.attempt_id),
        )
        if spec.leg in ENTRY_LEGS and aborted.rowcount == 1:
            conn.execute(
                """
                UPDATE assist_quick_attempt
                SET state='ABORTED', updated_at_ms=?
                WHERE intent_id=? AND state='PLANNED' AND planned_used=0
                """,
                (wall, spec.intent_id),
            )
        detail: dict[str, object] = {
            "reason": reported,
            "fence_margin_ms": settings.fence_margin_ms,
            "detail": reason,
        }
        if spec.leg in {"close", "trim"} and spec.checkpoint_taken_ms is not None:
            detail["checkpoint_taken_ms"] = spec.checkpoint_taken_ms
            detail["checkpoint_age_ms"] = wall - spec.checkpoint_taken_ms
            detail["dispatch_valid_ms"] = settings.dispatch_valid_ms
        _event(
            conn,
            kind="refusal",
            now_ms=wall,
            venue=spec.venue,
            symbol=spec.symbol,
            epoch=spec.epoch,
            intent_id=spec.intent_id,
            attempt_id=spec.attempt_id,
            detail=detail,
        )
        return reported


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


def _missing_exchange_id(value: object) -> bool:
    """NULL and blank text are both a missing exchange id."""
    if value is None:
        return True
    return str(value).strip() == ""


def _normalise_exchange_id(value: str | None) -> str | None:
    """Store a blank id as NULL. The repo is the only attempt writer."""
    if _missing_exchange_id(value):
        return None
    return str(value).strip()


def _attach_exchange_id(
    conn: sqlite3.Connection,
    match: sqlite3.Row,
    stored: str,
    now_ms: int,
    venue: str,
    symbol: str,
    status: str | None,
    reject_codes: tuple[int, ...],
) -> AdoptResult:
    current = match["exchange_order_id"]
    attempt_id = str(match["attempt_id"])
    if not _missing_exchange_id(current) and str(current).strip() != stored:
        return AdoptResult(False, "conflict", attempt_id, False, stored)
    if _missing_exchange_id(current):
        state = str(match["state"])
        next_state, outcome = _resolved_adopt_state(match, status, reject_codes)
        before = conn.total_changes
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET exchange_order_id=?, state=?, terminal_outcome=?, updated_at_ms=?,
                planned_used=CASE WHEN ?=1 THEN 1 ELSE planned_used END
            WHERE attempt_id=?
              AND (exchange_order_id IS NULL OR TRIM(exchange_order_id) = '')
            """,
            (
                stored,
                next_state,
                outcome,
                now_ms,
                1 if state == "PLANNED" else 0,
                attempt_id,
            ),
        )
        if conn.total_changes - before != 1:
            return AdoptResult(False, "not_attached", attempt_id, False, stored)
        _event(
            conn,
            kind="adopt",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            attempt_id=attempt_id,
            detail={"exchange_order_id": stored, "created": False, "state": next_state},
        )
        if state in _ADOPT_ALERT_FROM:
            _alert_adoption(
                conn,
                now_ms=now_ms,
                venue=venue,
                symbol=symbol,
                attempt_id=attempt_id,
                status=status,
                before=state,
                after=next_state,
                exchange_order_id=stored,
            )
    return AdoptResult(True, "attached", attempt_id, False, stored)


def _attach_cancel_target(
    conn: sqlite3.Connection,
    match: sqlite3.Row,
    stored: str,
    now_ms: int,
    venue: str,
    symbol: str,
    status: str | None,
    reject_codes: tuple[int, ...],
) -> AdoptResult:
    """A cancel has no exchange id of its own. The sighted id is the target."""
    attempt_id = str(match["attempt_id"])
    current = match["target_exchange_order_id"]
    if not _missing_exchange_id(current) and str(current).strip() != stored:
        return AdoptResult(False, "conflict", attempt_id, False, stored)
    if _missing_exchange_id(current):
        state = str(match["state"])
        next_state, outcome = _resolved_adopt_state(match, status, reject_codes)
        before = conn.total_changes
        conn.execute(
            """
            UPDATE assist_quick_attempt
            SET target_exchange_order_id=?, state=?, terminal_outcome=?, updated_at_ms=?
            WHERE attempt_id=?
              AND (target_exchange_order_id IS NULL OR TRIM(target_exchange_order_id) = '')
            """,
            (stored, next_state, outcome, now_ms, attempt_id),
        )
        if conn.total_changes - before != 1:
            return AdoptResult(False, "not_attached", attempt_id, False, stored)
        _event(
            conn,
            kind="adopt",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            attempt_id=attempt_id,
            detail={"target_exchange_order_id": stored, "created": False, "state": next_state},
        )
        if state in _ADOPT_ALERT_FROM:
            _alert_adoption(
                conn,
                now_ms=now_ms,
                venue=venue,
                symbol=symbol,
                attempt_id=attempt_id,
                status=status,
                before=state,
                after=next_state,
                exchange_order_id=stored,
            )
    return AdoptResult(True, "attached", attempt_id, False, stored)


_ADOPT_ALERT_FROM = frozenset({"UNKNOWN_HELD", "PLANNED", "ABORTED", "WRITTEN_OFF"})


def _adopt_next(state: str, status: str | None, reject_codes: tuple[int, ...]) -> tuple[str, str | None]:
    """Map an exchange status onto the attempt. Unknown status stays blocking."""
    classified = classify_outcome(OutcomeView(status=status), reject_codes)
    if classified.state == "TERMINAL":
        return "TERMINAL", classified.terminal_outcome
    if classified.state == "ACCEPTED_NOT_TERMINAL":
        return "ACCEPTED_NOT_TERMINAL", None
    if state in {"ABORTED", "PLANNED"}:
        return "UNKNOWN_HELD", None
    if state in _ADOPT_ALERT_FROM or state in {"RECORDED", "SENT"}:
        return "ACCEPTED_NOT_TERMINAL", None
    return state, None


def _resolved_adopt_state(
    match: sqlite3.Row,
    status: str | None,
    reject_codes: tuple[int, ...],
) -> tuple[str, str | None]:
    state = str(match["state"])
    next_state, outcome = _adopt_next(state, status, reject_codes)
    if next_state != "TERMINAL":
        return next_state, None
    if outcome is None and match["terminal_outcome"] is not None:
        return next_state, str(match["terminal_outcome"])
    return next_state, outcome


def _created_attempt_state(status: str | None, reject_codes: tuple[int, ...]) -> tuple[str, str | None]:
    """A new row has no prior state. Unknown status blocks as UNKNOWN_HELD."""
    classified = classify_outcome(OutcomeView(status=status), reject_codes)
    if classified.state == "UNKNOWN_HELD":
        return "UNKNOWN_HELD", None
    return classified.state, classified.terminal_outcome


def _alert_adoption(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    venue: str,
    symbol: str,
    attempt_id: str,
    status: str | None,
    before: str | None,
    after: str,
    exchange_order_id: str,
) -> None:
    _event(
        conn,
        kind="alert",
        now_ms=now_ms,
        venue=venue,
        symbol=symbol,
        attempt_id=attempt_id,
        detail={
            "after": after,
            "before": before,
            "exchange_order_id": exchange_order_id,
            "status": status,
        },
    )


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
    terminal_outcome: str | None = None,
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
            terminal_outcome,
            planned_slot,
            0,
            signed_ts,
            recv_window,
            digest,
            expires_mono,
            expires_wall,
            _normalise_exchange_id(exchange_order_id),
            None if planned_slot is not None else spec.target_client_order_id,
            None if planned_slot is not None else _normalise_exchange_id(spec.target_exchange_order_id),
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
        SELECT 1 FROM assist_quick_attempt AS attempt
        WHERE attempt.venue=? AND attempt.account_fp=? AND attempt.symbol=?
          AND ({_OPEN_DISPATCH_SQL})
          AND NOT (
            attempt.leg IN ('margin', 'leverage')
            AND attempt.state = 'UNKNOWN_HELD'
            AND NOT EXISTS (
                SELECT 1 FROM assist_quick_attempt AS entry
                WHERE entry.intent_id = attempt.intent_id AND entry.leg IN ('entry', 'limit')
            )
          )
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


def _leg_states(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    symbol: str,
    leg: str,
    *,
    target_client: str | None = None,
    target_exchange: str | None = None,
) -> list[str]:
    """States of every attempt in ``leg``'s family on the symbol.

    A ``cancel`` names its target, so its duplicate check sees only cancels of the
    same target (normalised exchange id, or client id): an uncertain cancel of one
    order never blocks the cancel of another.
    """
    if leg not in _LEGS:
        raise ValueError("leg")
    legs = tuple(sorted(family_legs(leg)))
    marks = ",".join("?" for _ in legs)
    rows = conn.execute(
        f"""
        SELECT intent_id, leg, state, planned_used, target_client_order_id, target_exchange_order_id
        FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=? AND leg IN ({marks})
        ORDER BY created_at_ms, attempt_id
        """,
        (venue, account_fp, symbol, *legs),
    ).fetchall()
    scoped = leg == "cancel" and (target_client is not None or target_exchange is not None)
    states: list[str] = []
    for row in rows:
        if (
            str(row["leg"]) in {"margin", "leverage"}
            and str(row["state"]) == "UNKNOWN_HELD"
            and conn.execute(
                """
                SELECT 1 FROM assist_quick_attempt
                WHERE intent_id=? AND leg IN ('entry', 'limit') LIMIT 1
                """,
                (str(row["intent_id"]),),
            ).fetchone()
            is None
        ):
            continue
        if scoped:
            same_exchange = target_exchange is not None and row["target_exchange_order_id"] == target_exchange
            same_client = target_client is not None and row["target_client_order_id"] == target_client
            if not (same_exchange or same_client):
                continue
        state = str(row["state"])
        if state == "PLANNED" and int(row["planned_used"]) == 1:
            states.append("RECORDED")
        else:
            states.append(state)
    return states


_SWAP_INTENT_STATES = frozenset({"OPEN", "PROTECTED"})
_SWAP_BUSY_STATES = ("RECORDED", "SENT", "UNKNOWN_HELD")


def _swap_refusal(conn: sqlite3.Connection, spec: AttemptSpec, proof: StopSwapProof) -> str | None:
    """Re-check a stop-swap proof against stored state. Runs inside the record transaction.

    The prior must be this intent's own accepted ``sl`` attempt on the same
    venue, account, symbol and generation, with the client id the proof names.
    The generation and the trade watermark must still be the checkpoint's. No
    cancel, close or trim of the symbol may be unresolved, no PLANNED fallback
    may be in use, and the intent must be ``OPEN`` or ``PROTECTED``. Returns a
    refusal reason, or None.
    """
    if spec.leg != "sl" or spec.client_order_id == proof.prior_client_id:
        return "swap_leg"
    prior = conn.execute(
        """
        SELECT intent_id, venue, account_fp, symbol, leg, state, client_order_id, position_gen
        FROM assist_quick_attempt WHERE attempt_id=?
        """,
        (proof.prior_attempt_id,),
    ).fetchone()
    if prior is None:
        return "swap_prior_missing"
    if (
        str(prior["intent_id"]) != spec.intent_id
        or str(prior["venue"]) != spec.venue
        or str(prior["account_fp"]) != spec.account_fp
        or str(prior["symbol"]) != spec.symbol
        or str(prior["leg"]) != "sl"
        or str(prior["client_order_id"]) != proof.prior_client_id
    ):
        return "swap_prior_identity"
    if str(prior["state"]) != "ACCEPTED_NOT_TERMINAL":
        return "swap_prior_state"
    if prior["position_gen"] is None or int(prior["position_gen"]) != spec.position_gen:
        return "swap_generation"
    latest = conn.execute(
        """
        SELECT position_gen FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol=?
        ORDER BY position_gen DESC LIMIT 1
        """,
        (spec.venue, spec.account_fp, spec.symbol),
    ).fetchone()
    current_gen = 0 if latest is None else int(latest["position_gen"])
    if current_gen != proof.generation or current_gen != spec.position_gen:
        return "swap_generation"
    cursor = trade_cursor(conn, spec.venue, spec.account_fp, spec.symbol)
    if cursor != proof.trade_version:
        return "swap_watermark"
    state = conn.execute(
        "SELECT state FROM assist_quick_intent WHERE intent_id=?", (spec.intent_id,)
    ).fetchone()
    if state is None or str(state["state"]) not in _SWAP_INTENT_STATES:
        return "swap_intent_state"
    busy_marks = ",".join("?" for _ in _SWAP_BUSY_STATES)
    busy = conn.execute(
        f"""
        SELECT 1 FROM assist_quick_attempt
        WHERE venue=? AND account_fp=? AND symbol=?
          AND (
            (leg IN ('cancel', 'close', 'trim') AND state IN ({busy_marks}))
            OR (leg='close' AND state='ACCEPTED_NOT_TERMINAL')
            OR (state='PLANNED' AND planned_used=1)
          )
        LIMIT 1
        """,
        (spec.venue, spec.account_fp, spec.symbol, *_SWAP_BUSY_STATES),
    ).fetchone()
    if busy is not None:
        return "swap_busy"
    return None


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


def _blocked_by_takeover_margin(
    row: sqlite3.Row | None,
    holder: str,
    now_wall_ms: int,
    settings: FenceSettings,
) -> bool:
    """A different holder waits until ``expires_at_ms + quick_fence_margin_ms``.

    The same holder, a released row, and the first acquire are not takeovers.
    """
    if row is None or row["holder_id"] is None or row["expires_at_ms"] is None:
        return False
    if str(row["holder_id"]) == holder:
        return False
    return now_wall_ms < int(row["expires_at_ms"]) + settings.fence_margin_ms


def _entry_family_all_aborted(conn: sqlite3.Connection, intent_id: str) -> bool:
    rows = conn.execute(
        """
        SELECT state FROM assist_quick_attempt
        WHERE intent_id=? AND leg IN ('entry', 'limit')
        """,
        (intent_id,),
    ).fetchall()
    if not rows:
        return False
    return all(str(row["state"]) == "ABORTED" for row in rows)


def _planned_slots_exist(conn: sqlite3.Connection, intent_id: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM assist_quick_attempt
        WHERE intent_id=? AND planned_slot IS NOT NULL
        LIMIT 1
        """,
        (intent_id,),
    ).fetchone()
    return row is not None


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
        expected_lifecycle=spec.expected_lifecycle,
        expected_boundary=spec.expected_boundary,
        expected_trade_version=spec.expected_trade_version,
        checkpoint_taken_ms=spec.checkpoint_taken_ms,
    )


def _cancel_target_missing(spec: AttemptSpec) -> bool:
    return spec.target_client_order_id is None and spec.target_exchange_order_id is None


def _closed_generation_allows_cancel(conn: sqlite3.Connection, spec: AttemptSpec) -> bool:
    """A closed generation may still cancel an order this intent owns.

    Owned means, on the same venue, account, symbol and intent: a placement-leg
    attempt (never a ``cancel`` attempt, whose client id is synthetic) with that
    exchange id, or with that client id and no other stored exchange id, or an
    ``assist_quick_order_ref`` row (created, adopted, algo_child) with that
    exchange id. A child order of an owned algo is known only from its ref.
    """
    if spec.leg != "cancel":
        return False
    from jarvise_assist.quick_live.protect_contract import owned_orders

    exchange = spec.target_exchange_order_id
    for order in owned_orders(conn, spec.venue, spec.account_fp, spec.symbol, spec.intent_id):
        if exchange and order.exchange_id:
            if order.exchange_id == exchange:
                return True
        elif order.client_id and order.client_id == spec.target_client_order_id:
            return True
    return False


def _token_moved(conn: sqlite3.Connection, spec: AttemptSpec) -> bool:
    """True when the protective write's expected episode no longer matches the stored one."""
    if spec.expected_lifecycle is None and spec.expected_boundary is None:
        return False
    from jarvise_assist.quick_live.protect_contract import token_for

    token = token_for(conn, spec.intent_id)
    return (
        token.position_gen != spec.position_gen
        or token.lifecycle != spec.expected_lifecycle
        or token.boundary_id != spec.expected_boundary
    )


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


def _merged_int(key: str, overrides: dict[str, str]) -> int:
    if key not in overrides:
        return inert_int(key)
    parsed = parse_stored_inert(key, overrides[key])
    if type(parsed) is not int:
        raise ValueError(key)
    return parsed


def _require_guard_invariants(key: str, overrides: dict[str, str]) -> None:
    """Refuse a guard-input write whose merged settings break a guard rule.

    The check runs only for keys the SLA and budget formulas read. A failure
    raises ``ValueError`` starting with ``guard_invariant`` and writes nothing.
    """
    from jarvise_assist.quick_live.sla import require_guard_invariants

    require_guard_invariants(key, overrides)


def _require_policy_invariants(
    conn: sqlite3.Connection,
    key: str,
    overrides: dict[str, str],
) -> None:
    """Refuse an invariant-key write whose merged settings break the cap invariants.

    Reset time, groups, streak keys, the group cap, and every non-invariant
    key return before any Quick-config read. The visible risk percent and fee
    come from ``get_quick_config``. On an already-invalid state, a write of
    one of these keys is refused unless that write makes the invariant pass.
    ``cap_U`` is the minimum over the enabled legs. Raising
    ``quick_day_loss_cap_r`` alone does not repair a seed ``quick_risk_pct``
    of 1.0 while the percent leg is that minimum. The moves that do are
    lowering ``quick_max_concurrent``, raising ``quick_day_loss_cap_pct`` (or
    the leg that is the minimum) to at least ``quick_max_concurrent`` times
    ``quick_risk_pct`` at fee 6 bps and the default tolerance, or setting
    ``quick_risk_pct`` to 0.5. At fee 30 bps the margin comparison can still
    fail. The visible risk percent and fee are not checked on write; admission
    refuses a failing pair with ``policy_invalid``.
    """
    if key not in INVARIANT_KEY_SET:
        return
    from jarvise_assist.quick_config import get_quick_config
    from jarvise_assist.quick_live.policy import (
        PolicyInvalid,
        load_policy_settings,
        validate_invariants,
    )

    view = get_quick_config(conn)
    risk = Decimal(str(view.values["quick_risk_pct"]))
    fee = Decimal(str(view.values["quick_fee_bps_per_side"]))
    settings = load_policy_settings(overrides)
    reasons = validate_invariants(settings, risk, fee)
    if reasons:
        raise PolicyInvalid(reasons, risk_pct=risk, fee_bps_per_side=fee)


def _require_tp_invariants(
    conn: sqlite3.Connection,
    key: str,
    overrides: dict[str, str],
) -> None:
    """Refuse a ``quick_tp2_r`` write (or clear) that breaks the TP2 rule against ``quick_tp1_r``.

    TP2 is 0 (off) or 0.5 to 10, and above TP1 when on. The other half of the
    rule, a ``quick_tp1_r`` write, is checked in ``quick_config.set_quick_config``.
    A failure raises ``ValueError`` starting with ``tp_invariant`` and writes nothing.
    """
    from jarvise_assist.quick_live.tp_rules import TP2_KEY, stored_tp1_r, tp2_problem

    if key != TP2_KEY:
        return
    raw = overrides.get(TP2_KEY)
    parsed = parse_stored_inert(TP2_KEY, raw if raw is not None else default_inert_text(TP2_KEY))
    if not isinstance(parsed, Decimal):
        raise ValueError(f"tp_invariant:{TP2_KEY}")
    problem = tp2_problem(stored_tp1_r(conn), parsed)
    if problem is not None:
        raise ValueError(f"tp_invariant:{problem}")


_TS_GRID_KEYS = frozenset({"quick_time_stop_minutes", "quick_time_stop_tf"})
_POSTFILL_KEYS = frozenset({"quick_postfill_trim_pct", "quick_postfill_close_pct"})
_TS_CANDLES_KEY = "quick_time_stop_candles"


def _merged_text(key: str, overrides: dict[str, str]) -> str:
    return overrides[key] if key in overrides else default_inert_text(key)


def _require_pr5b_invariants(key: str, overrides: dict[str, str]) -> int | None:
    """PR-5b rules on the merged settings. Returns the derived candle count for a grid write, else None.

    A grid write (minutes or tf) must still tile into whole bars inside 2-48
    bars and 5-720 minutes, or it is refused with ``time_stop_invariant``; the
    candle count is then re-derived from it, so no single key is stuck behind
    the other two. The postfill pair keeps close above trim (``postfill_invariant``).
    """
    from jarvise_assist.quick_live.manage_rules import grid_candles, postfill_problem

    if key in _POSTFILL_KEYS:
        trim = parse_stored_inert(
            "quick_postfill_trim_pct", _merged_text("quick_postfill_trim_pct", overrides)
        )
        close = parse_stored_inert(
            "quick_postfill_close_pct", _merged_text("quick_postfill_close_pct", overrides)
        )
        if type(trim) is not int or type(close) is not int:
            raise ValueError(f"postfill_invariant:{key}")
        problem = postfill_problem(trim, close)
        if problem is not None:
            raise ValueError(f"postfill_invariant:{problem}")
        return None
    if key not in _TS_GRID_KEYS:
        return None
    tf = parse_stored_inert("quick_time_stop_tf", _merged_text("quick_time_stop_tf", overrides))
    minutes = parse_stored_inert(
        "quick_time_stop_minutes", _merged_text("quick_time_stop_minutes", overrides)
    )
    if type(tf) is not str or type(minutes) is not int:
        raise ValueError(f"time_stop_invariant:{key}")
    return grid_candles(tf, minutes)


def _sync_candles(conn: sqlite3.Connection, candles: int | None, now_ms: int) -> None:
    """Write the derived ``quick_time_stop_candles`` in the caller's transaction (no minutes echo)."""
    if candles is None:
        return
    from jarvise_assist.quick_config import set_quick_config

    set_quick_config(
        conn,
        _TS_CANDLES_KEY,
        candles,
        source="time-stop-sync",
        now_ms=now_ms,
        commit=False,
        skip_cross_key=True,
    )


def _require_backoff_pair(overrides: dict[str, str]) -> None:
    """``quick_backoff_s`` cannot sit above ``quick_backoff_max_s``.

    Each key's own range still allows that pair. The first cooldown would
    then be shorter than the base the operator stored.
    """
    if _merged_int("quick_backoff_s", overrides) > _merged_int("quick_backoff_max_s", overrides):
        raise ValueError("quick_backoff_s")


def _require_monitor_backoff(key: str, overrides: dict[str, str]) -> None:
    """The lane restart cap cannot sit below the base.

    Both keys have ranges that allow that pair. A write of either key is
    refused when the merged cap is smaller than the merged base.
    """
    if key not in {"quick_monitor_restart_backoff_s", "quick_monitor_restart_backoff_max_s"}:
        return
    if _merged_int("quick_monitor_restart_backoff_max_s", overrides) < _merged_int(
        "quick_monitor_restart_backoff_s", overrides
    ):
        raise ValueError("guard_invariant:restart_backoff")


def _source(value: object) -> str:
    text = _text(value, "source")
    if len(text) > _SOURCE_MAX or any(ch.isspace() for ch in text):
        raise ValueError("source")
    return text


def _holder(value: object) -> str:
    text = _text(value, "holder")
    if len(text) > _HOLDER_MAX:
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
