"""Fresh-start reset of the partner ledger (epoch cutover). CLI apply only.

One ``BEGIN IMMEDIATE`` transaction seeds active partners and retires the rest
of the requested rows. Old ``partner_event`` rows stay. A retire close has
``request_id`` NULL, cash 0, and ``units_delta`` 0. ``partner_event`` allows
that (``request_id`` is nullable). Nothing here inserts ``partner_request``,
``partner_payout_fx``, or ``partner_usdt_carry``, so the close does not become
a due payout, a THB-awaiting row, or a carry row. ``verify_ledger`` exempts
the retire event id stored on ``partner_epoch_partner``.

This module does not read or write ``partner_kyc*``. KYC for a seed uses
``partner_store.deposit_kyc_required``. A live ``pending`` web command refuses
the reset unless ``--cancel-pending`` cancels it in the same transaction. A
``confirmed`` row is left alone: a finished command already wrote, and one
still running is refused inside that command's own write.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from jarvise_assist import partner_epoch as pe
from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_ledger import Refusal, plan_seed
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_ingest.db import SCHEMA_VERSION, schema_version
from jarvise_paper.feedback import record_owner_decision

logger = logging.getLogger(__name__)

RESET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONFIRM_PREFIX = "RESET PARTNER LEDGER"
_MICRO = Decimal("0.000001")
_UNIT = Decimal("0.00000001")
_HOUR_MS = 3_600_000
# Ledger tables only. Web session rows change on login and must not fail the
# backup match. Never read partner_kyc*. owner_decision_log is written by other
# paths between the backup and the lock, so it is not part of the fingerprint.
_LEDGER_COUNT_TABLES = (
    "partner",
    "partner_event",
    "partner_request",
    "partner_payout_fx",
    "partner_usdt_carry",
    "partner_epoch",
    "partner_epoch_partner",
    "partner_epoch_request",
)
_HASH_CHUNK = 1024 * 1024


class _Failpoint(Exception):
    """Test-only abort after a named step. The transaction rolls back."""


def format_seed_amount(amount: Decimal) -> str:
    """Stable USDT text for the confirm phrase and the inputs digest."""
    quantized = Decimal(amount).quantize(_UNIT, rounding="ROUND_DOWN")
    text = format(quantized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def confirm_phrase(reset_id: str, total_seed_usdt: Decimal, retire_n: int) -> str:
    """Typed confirmation. Dry-run prints this exact line."""
    total = format_seed_amount(total_seed_usdt)
    return f"{CONFIRM_PREFIX} {reset_id} {total} RETIRE {int(retire_n)}"


def _publish(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {str(key): _publish(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_publish(item) for item in value]
    return value


def _no(mode: str, reason: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"ok": False, "mode": mode, "reason": reason}
    payload.update(extra)
    return payload


def effective_allow_no_kyc(flag: bool) -> bool:
    return bool(flag) or pe.allow_no_kyc_default()


def inputs_digest(
    *,
    reset_id: str,
    seeds: list[tuple[str, Decimal]],
    retires: list[str],
    retire_default: bool,
    admin_remainder: bool,
    account_value: Decimal | None,
    cutover_at_ms: int | None,
    cancel_pending: bool,
    allow_no_kyc: bool,
    reason: str | None,
) -> str:
    """Digest of the raw inputs. Resolved rows are not included: a retry still matches."""
    body = {
        "v": 1,
        "reset_id": reset_id,
        "seeds": sorted([token, format_seed_amount(amount)] for token, amount in seeds),
        "retires": sorted(token.strip() for token in retires),
        "retire_default": bool(retire_default),
        "admin_remainder": bool(admin_remainder),
        "account_value": None if account_value is None else format_seed_amount(account_value),
        "cutover_at_ms": None if cutover_at_ms is None else int(cutover_at_ms),
        "cancel_pending": bool(cancel_pending),
        "allow_no_kyc": bool(allow_no_kyc),
        "reason": (reason or "").strip(),
        "nav_seed": format(pe.nav_seed(), "f"),
        "tolerance_usdt": format(pe.tolerance_usdt(), "f"),
        "restart_join_clock": pe.restart_join_clock(),
        "require_flat": pe.require_flat(),
        "retire_suffix": pe.retire_name_suffix(),
        "retire_name_max_len": pe.retire_name_max_len(),
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def parse_seed_token(raw: str) -> tuple[str, Decimal] | None:
    if "=" not in raw:
        return None
    key, amount_text = raw.split("=", 1)
    key = key.strip()
    if not key:
        return None
    try:
        amount = Decimal(amount_text.strip())
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite():
        return None
    return key, amount


def _exact_micro(amount: Decimal) -> Decimal | None:
    if not amount.is_finite() or amount < 0:
        return None
    try:
        micro = ps.usdt_to_micro(amount)
    except (InvalidOperation, ValueError, OverflowError):
        return None
    back = ps.usdt_from_micro(micro)
    if back != amount:
        return None
    return back


def _coerce_value(raw: Decimal, tolerance: Decimal) -> Decimal | None:
    if not raw.is_finite():
        return None
    try:
        micro = ps.usdt_to_micro(raw)
    except (InvalidOperation, ValueError, OverflowError):
        return None
    rounded = ps.usdt_from_micro(micro)
    if abs(rounded - raw) > tolerance:
        return None
    return rounded


def _resolve_partner(conn: sqlite3.Connection, token: str) -> tuple[sqlite3.Row | None, str | None]:
    text = token.strip()
    if not text:
        return None, "unknown_partner"
    row = conn.execute("SELECT * FROM partner WHERE id = ?", (text,)).fetchone()
    if row is not None:
        return row, None
    key = ps.name_key(text)
    if not key:
        return None, "unknown_partner"
    matches = [partner for partner in ps.list_partners(conn) if ps.name_key(str(partner["name"])) == key]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, "unknown_partner"
    return None, "ambiguous_partner"


def _web_approval(conn: sqlite3.Connection, partner_id: str) -> str | None:
    if not pe._table_exists(conn, "partner_web_account"):
        return None
    row = conn.execute(
        "SELECT approval_status FROM partner_web_account WHERE partner_id = ?",
        (partner_id,),
    ).fetchone()
    if row is None:
        return None
    return str(row["approval_status"] if hasattr(row, "keys") else row[0])


def _has_web_account(conn: sqlite3.Connection, partner_id: str) -> bool:
    return _web_approval(conn, partner_id) is not None


def retired_name(
    base: str,
    *,
    suffix: str,
    max_len: int,
    partner_id: str,
    taken: set[str],
) -> str | None:
    """Closed name. The suffix is never truncated. None when it cannot fit."""
    if not pe.RETIRE_NAME_CHARSET.fullmatch(suffix) or len(suffix) >= max_len:
        return None

    def fit(extra: str) -> str | None:
        room = max_len - len(suffix) - len(extra)
        if room < 1:
            return None
        candidate = base[:room] + suffix + extra
        if len(candidate) > max_len or not pe.RETIRE_NAME_CHARSET.fullmatch(candidate):
            return None
        return candidate

    primary = fit("")
    if primary is None:
        return None
    if ps.name_key(primary) not in taken:
        return primary
    if not partner_id.startswith("pt_") or len(partner_id) < 9:
        return None
    extra = "-" + partner_id[3:9]
    if not re.fullmatch(r"-[A-Za-z0-9]{6}", extra):
        return None
    alternate = fit(extra)
    if alternate is None or ps.name_key(alternate) in taken:
        return None
    return alternate


def _default_retire_ids(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """
        SELECT p.id
        FROM partner p
        WHERE p.is_admin = 0
          AND p.status = 'active'
          AND NOT EXISTS (
              SELECT 1 FROM partner_web_account w WHERE w.partner_id = p.id
          )
        ORDER BY p.id
        """
    ).fetchall()
    return [str(row["id"] if hasattr(row, "keys") else row[0]) for row in rows]


def _open_orders(client: Any) -> list[Any] | None:
    reader = getattr(client, "all_open_orders", None)
    if reader is None:
        reader = getattr(client, "open_orders", None)
    if reader is None:
        return None
    try:
        rows = reader()
    except Exception:
        logger.warning("partner reset order read failed type=%s", "Exception")
        return None
    if not isinstance(rows, list):
        return None
    return rows


def _pre_init_count(client: Any, *, cutover_at_ms: int, now_ms: int) -> int | None:
    if client is None or not hasattr(client, "income_rows"):
        return None
    from jarvise_assist.partner_audit import BINANCE_HISTORY_MS, fetch_transfers

    start = int(now_ms) - int(BINANCE_HISTORY_MS)
    fetched = fetch_transfers(client, start, int(now_ms), now_ms=int(now_ms))
    if fetched.status != "ok":
        return None
    return sum(1 for transfer in fetched.transfers if int(transfer.time_ms) < int(cutover_at_ms))


def _live_value(client: Any, *, now_ms: int) -> tuple[AccountValue | None, dict[str, Any] | None]:
    from jarvise_assist.partner_admin import _read_v

    read = _read_v(client, now_ms=int(now_ms))
    if isinstance(read, AccountValueError):
        return None, _no("dry-run", str(read.reason))
    if not isinstance(read, AccountValue):
        return None, _no("dry-run", "value_unreadable")
    return read, None


def _external_snapshot(
    client: Any, *, now_ms: int, mode: str
) -> tuple[AccountValue | None, list[Any] | None, dict[str, Any] | None]:
    """Account value, flatness, and open orders. Call this before ``BEGIN IMMEDIATE``."""
    live, err = _live_value(client, now_ms=int(now_ms))
    if err is not None or live is None:
        refusal = err if err is not None else _no(mode, "value_unreadable")
        refusal["mode"] = mode
        return None, None, refusal
    orders = _open_orders(client)
    if orders is None and pe.require_flat():
        return None, None, _no(mode, "orders_unreadable")
    return live, orders, None


def _existing_epoch(conn: sqlite3.Connection, reset_id: str) -> sqlite3.Row | None:
    if not pe._table_exists(conn, "partner_epoch"):
        return None
    return conn.execute(
        "SELECT reset_id, inputs_digest, applied_at_ms FROM partner_epoch WHERE reset_id = ?",
        (reset_id,),
    ).fetchone()


def _nav_refusal(mode: str) -> dict[str, Any] | None:
    try:
        pe.nav_seed()
    except pe.NavSeedError:
        return _no(mode, "bad_nav_seed")
    return None


def _schema_refusal(conn: sqlite3.Connection, mode: str) -> dict[str, Any] | None:
    version = schema_version(conn)
    if version != SCHEMA_VERSION:
        return _no(mode, "schema_mismatch", user_version=version, expected=SCHEMA_VERSION)
    return None


def _idempotency(
    conn: sqlite3.Connection,
    *,
    mode: str,
    reset_id: str,
    digest: str,
    now_ms: int,
) -> dict[str, Any] | None:
    existing = _existing_epoch(conn, reset_id)
    if existing is not None:
        stored = str(existing["inputs_digest"] if hasattr(existing, "keys") else existing[1])
        if stored == digest:
            return _no(mode, "already_applied", reset_id=reset_id, inputs_digest=digest)
        return _no(mode, "reset_id_conflict", reset_id=reset_id)
    if not pe._table_exists(conn, "partner_epoch"):
        return None
    row = conn.execute("SELECT MAX(applied_at_ms) AS m FROM partner_epoch").fetchone()
    latest = row["m"] if row is not None and hasattr(row, "keys") else (row[0] if row else None)
    if latest is None:
        return None
    if int(now_ms) - int(latest) < pe.min_interval_hours() * _HOUR_MS:
        return _no(mode, "reset_too_soon")
    return None


def _assign_retired_names(
    conn: sqlite3.Connection,
    retire_rows: list[sqlite3.Row],
) -> tuple[dict[str, str] | None, dict[str, Any] | None]:
    suffix = pe.retire_name_suffix()
    max_len = pe.retire_name_max_len()
    taken = {ps.name_key(str(partner["name"])) for partner in ps.list_partners(conn)}
    names: dict[str, str] = {}
    for row in sorted(retire_rows, key=lambda item: str(item["id"])):
        pid = str(row["id"])
        taken.discard(ps.name_key(str(row["name"])))
        renamed = retired_name(
            str(row["name"]),
            suffix=suffix,
            max_len=max_len,
            partner_id=pid,
            taken=taken,
        )
        if renamed is None:
            return None, _no("dry-run", "retire_name", partner_id=pid)
        names[pid] = renamed
        taken.add(ps.name_key(renamed))
    return names, None


def _evaluate(  # noqa: PLR0911 — each return is a distinct refusal the CLI maps to exit 1
    conn: sqlite3.Connection,
    *,
    reset_id: str,
    seeds: list[tuple[str, Decimal]],
    retires: list[str],
    retire_default: bool,
    admin_remainder: bool,
    account_value: Decimal | None,
    cutover_at_ms: int | None,
    cancel_pending: bool,
    allow_no_kyc: bool,
    now_ms: int,
    client: Any,
    digest: str,
    reason: str | None,
    live: AccountValue | None = None,
    orders: list[Any] | None = None,
    include_pre_init: bool = True,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    mode = "dry-run"
    if cutover_at_ms is not None and int(cutover_at_ms) > int(now_ms):
        return None, _no(mode, "cutover_in_future")
    if cutover_at_ms is not None:
        latest_cutover = pe.epoch_start_ms(conn)
        if latest_cutover is not None and int(cutover_at_ms) < int(latest_cutover):
            return None, _no(mode, "cutover_before_epoch")
    cutover = int(now_ms) if cutover_at_ms is None else int(cutover_at_ms)
    allow = effective_allow_no_kyc(allow_no_kyc)
    tolerance = pe.tolerance_usdt()
    try:
        nav = pe.nav_seed()
    except pe.NavSeedError:
        return None, _no(mode, "bad_nav_seed")

    if live is None:
        live, live_err = _live_value(client, now_ms=now_ms)
        if live_err is not None or live is None:
            return None, live_err if live_err is not None else _no(mode, "value_unreadable")
    if pe.require_flat() and int(live.open_positions) > 0:
        return None, _no(mode, "wallet_not_flat")
    if pe.require_flat():
        open_orders = orders if orders is not None else _open_orders(client)
        if open_orders is None:
            return None, _no(mode, "orders_unreadable")
        if open_orders:
            return None, _no(mode, "orders_open")
    used = _coerce_value(live.value, tolerance)
    if used is None or used <= 0:
        return None, _no(mode, "value_precision")
    source = "live"
    if account_value is not None:
        typed = _coerce_value(account_value, tolerance)
        if typed is None or abs(typed - used) > tolerance:
            return None, _no(mode, "value_mismatch")
        used = typed
        source = "override"

    for partner in ps.list_partners(conn):
        if fx.carry_balance(conn, str(partner["id"])) != 0:
            return None, _no(mode, "carry_outstanding", partner_id=str(partner["id"]))

    retire_ids: list[str] = []
    seen_retire: set[str] = set()
    if retire_default:
        for pid in _default_retire_ids(conn):
            if pid not in seen_retire:
                seen_retire.add(pid)
                retire_ids.append(pid)
    retire_rows: list[sqlite3.Row] = []
    for token in retires:
        row, err = _resolve_partner(conn, token)
        if err is not None or row is None:
            return None, _no(mode, err or "unknown_partner", token=token.strip())
        pid = str(row["id"])
        if pid in seen_retire:
            continue
        seen_retire.add(pid)
        retire_ids.append(pid)
    for pid in retire_ids:
        row = ps.get_partner(conn, pid)
        if row is None:
            return None, _no(mode, "unknown_partner", partner_id=pid)
        if int(row["is_admin"] or 0) == 1:
            return None, _no(mode, "retire_admin", partner_id=pid)
        if str(row["status"]) != "active":
            return None, _no(mode, "retire_closed", partner_id=pid)
        if _has_web_account(conn, pid):
            return None, _no(mode, "retire_has_web", partner_id=pid)
        due = conn.execute(
            """
            SELECT 1 FROM partner_request
            WHERE partner_id = ? AND payout_state = 'due'
            LIMIT 1
            """,
            (pid,),
        ).fetchone()
        if due is not None:
            return None, _no(mode, "retire_payout_due", partner_id=pid)
        retire_rows.append(row)

    if ps.payouts_due_total(conn) != 0:
        return None, _no(mode, "payouts_due")

    seed_rows: list[tuple[sqlite3.Row, Decimal]] = []
    seen_seed: set[str] = set()
    for token, amount in seeds:
        row, err = _resolve_partner(conn, token)
        if err is not None or row is None:
            return None, _no(mode, err or "unknown_partner", token=token.strip())
        pid = str(row["id"])
        if pid in seen_seed:
            return None, _no(mode, "duplicate_seed", partner_id=pid)
        seen_seed.add(pid)
        if amount < 0:
            return None, _no(mode, "amount_negative", token=token.strip())
        exact = _exact_micro(amount)
        if exact is None:
            return None, _no(mode, "bad_amount", token=token.strip())
        seed_rows.append((row, exact))

    admin = ps.admin_partner(conn)
    if admin_remainder:
        if admin is None:
            return None, _no(mode, "no_admin")
        admin_id = str(admin["id"])
        if admin_id in seen_seed:
            return None, _no(mode, "admin_seed_conflict", partner_id=admin_id)
        others = sum((amount for _row, amount in seed_rows), Decimal("0"))
        remainder = _exact_micro(used - others - ps.payouts_due_total(conn))
        if remainder is None or remainder < 0:
            return None, _no(mode, "admin_remainder_negative")
        seen_seed.add(admin_id)
        seed_rows.append((admin, remainder))

    names, name_err = _assign_retired_names(conn, retire_rows)
    if name_err is not None or names is None:
        return None, name_err if name_err is not None else _no(mode, "retire_name")

    planned: list[dict[str, Any]] = []
    for row, amount in seed_rows:
        pid = str(row["id"])
        if pid in seen_retire:
            return None, _no(mode, "retire_seeded", partner_id=pid)
        if str(row["status"]) != "active":
            return None, _no(mode, "not_active", partner_id=pid)
        approval = _web_approval(conn, pid)
        if approval is not None and approval != "approved":
            return None, _no(mode, "not_approved", partner_id=pid)
        if not allow and ps.deposit_kyc_required(conn, row):
            return None, _no(mode, "kyc_required", partner_id=pid)
        seeded = plan_seed(amount=amount, nav_seed=nav)
        if isinstance(seeded, Refusal):
            return None, _no(mode, seeded.reason, partner_id=pid)
        planned.append(
            {
                "partner_id": pid,
                "name": str(row["name"]),
                "amount": amount,
                "units": seeded.units,
                "is_admin": int(row["is_admin"] or 0) == 1,
            }
        )

    for partner in ps.list_partners(conn):
        pid = str(partner["id"])
        if int(partner["units_e8"]) > 0 and pid not in seen_seed and pid not in seen_retire:
            return None, _no(mode, "unlisted_units", partner_id=pid)

    total = sum((item["amount"] for item in planned), Decimal("0"))
    if abs(total - used) > tolerance:
        return None, _no(mode, "sum_mismatch", seed_total=format(total, "f"), account_value=format(used, "f"))

    live_pending = conn.execute(
        """
        SELECT id, partner_id FROM partner_request
        WHERE status = 'pending' AND expires_at_ms > ?
        ORDER BY id
        """,
        (int(now_ms),),
    ).fetchall()
    if live_pending and not cancel_pending:
        return None, _no(mode, "pending_request", request_id=str(live_pending[0]["id"]))
    live_web = _live_web_commands(conn, int(now_ms))
    if live_web and not cancel_pending:
        return None, _no(
            mode,
            "web_commands_pending",
            command_id=int(live_web[0]["id"]),
            web_commands=_web_command_view(live_web),
        )
    expired = conn.execute(
        """
        SELECT id, partner_id, status FROM partner_request
        WHERE status = 'pending' AND expires_at_ms <= ?
        ORDER BY id
        """,
        (int(now_ms),),
    ).fetchall()
    cancel_rows = list(expired)
    if cancel_pending:
        cancel_rows.extend(live_pending)

    phrase = confirm_phrase(reset_id, total, len(retire_rows))
    partner_view: list[dict[str, Any]] = []
    seed_by_id = {item["partner_id"]: item for item in planned}
    for partner in ps.list_partners(conn):
        pid = str(partner["id"])
        before_units = ps.units_from_e8(int(partner["units_e8"]))
        before_cost = ps.usdt_from_micro(int(partner["cost_micro"]))
        if pid in seed_by_id:
            action = "seed"
            after_units = seed_by_id[pid]["units"]
            after_cost = seed_by_id[pid]["amount"]
            after_status = "active"
            after_name = str(partner["name"])
        elif pid in names:
            action = "retire"
            after_units = Decimal("0")
            after_cost = Decimal("0")
            after_status = "closed"
            after_name = names[pid]
        else:
            action = "unchanged"
            after_units = before_units
            after_cost = before_cost
            after_status = str(partner["status"])
            after_name = str(partner["name"])
        partner_view.append(
            {
                "partner_id": pid,
                "name": str(partner["name"]),
                "action": action,
                "before_units": before_units,
                "before_cost": before_cost,
                "after_units": after_units,
                "after_cost": after_cost,
                "after_status": after_status,
                "after_name": after_name,
            }
        )

    plan = {
        "ok": True,
        "mode": mode,
        "reset_id": reset_id,
        "confirm_phrase": phrase,
        "inputs_digest": digest,
        "account_value": used,
        "account_value_source": source,
        "wallet": live.wallet,
        "unrealized": live.unrealized,
        "open_positions": int(live.open_positions),
        "nav_seed": nav,
        "tolerance_usdt": tolerance,
        "cutover_at_ms": cutover,
        "seeds": planned,
        "retires": [
            {
                "partner_id": str(row["id"]),
                "name": str(row["name"]),
                "retired_name": names[str(row["id"])],
                "before_units": ps.units_from_e8(int(row["units_e8"])),
                "before_cost": ps.usdt_from_micro(int(row["cost_micro"])),
            }
            for row in retire_rows
        ],
        "cancel_request_ids": [str(row["id"]) for row in cancel_rows],
        "cancel_web_commands": _web_command_view(live_web) if cancel_pending else [],
        "partners": partner_view,
        "settings": pe.settings_snapshot(allow_no_kyc=allow),
        "pre_init_ignored": (
            _pre_init_count(client, cutover_at_ms=cutover, now_ms=now_ms) if include_pre_init else None
        ),
        "reason": (reason or "").strip(),
        "restart_join_clock": pe.restart_join_clock(),
    }
    return plan, None


def _parse_inputs(
    *,
    reset_id: str,
    seeds: list[str],
    retires: list[str],
    account_value: str | None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not RESET_ID_RE.fullmatch(reset_id):
        return None, _no("dry-run", "bad_reset_id")
    parsed: list[tuple[str, Decimal]] = []
    for raw in seeds:
        item = parse_seed_token(raw)
        if item is None:
            return None, _no("dry-run", "bad_seed", token=str(raw))
        parsed.append(item)
    typed: Decimal | None = None
    if account_value is not None and str(account_value).strip() != "":
        try:
            typed = Decimal(str(account_value).strip())
        except (InvalidOperation, ValueError):
            return None, _no("dry-run", "bad_account_value")
        if not typed.is_finite():
            return None, _no("dry-run", "bad_account_value")
    return {"seeds": parsed, "retires": list(retires), "account_value": typed}, None


def preview_reset(
    conn: sqlite3.Connection,
    *,
    reset_id: str,
    seeds: list[str],
    retires: list[str] | None = None,
    retire_default: bool = False,
    admin_remainder: bool = False,
    account_value: str | None = None,
    cutover_at_ms: int | None = None,
    cancel_pending: bool = False,
    allow_no_kyc: bool = False,
    reason: str | None = None,
    now_ms: int,
    client: Any,
) -> dict[str, Any]:
    """Read-only preview. Caller opens the database with ``mode=ro`` for a dry-run."""
    mode = "dry-run"
    schema_err = _schema_refusal(conn, mode)
    if schema_err is not None:
        return schema_err
    nav_err = _nav_refusal(mode)
    if nav_err is not None:
        return nav_err
    parsed, err = _parse_inputs(
        reset_id=reset_id,
        seeds=seeds,
        retires=list(retires or []),
        account_value=account_value,
    )
    if err is not None or parsed is None:
        return err if err is not None else _no(mode, "bad_args")
    allow = effective_allow_no_kyc(allow_no_kyc)
    digest = inputs_digest(
        reset_id=reset_id,
        seeds=parsed["seeds"],
        retires=parsed["retires"],
        retire_default=retire_default,
        admin_remainder=admin_remainder,
        account_value=parsed["account_value"],
        cutover_at_ms=cutover_at_ms,
        cancel_pending=cancel_pending,
        allow_no_kyc=allow,
        reason=reason,
    )
    prior = _idempotency(conn, mode=mode, reset_id=reset_id, digest=digest, now_ms=now_ms)
    if prior is not None:
        return prior
    plan, plan_err = _evaluate(
        conn,
        reset_id=reset_id,
        seeds=parsed["seeds"],
        retires=parsed["retires"],
        retire_default=retire_default,
        admin_remainder=admin_remainder,
        account_value=parsed["account_value"],
        cutover_at_ms=cutover_at_ms,
        cancel_pending=cancel_pending,
        allow_no_kyc=allow_no_kyc,
        now_ms=now_ms,
        client=client,
        digest=digest,
        reason=reason,
    )
    if plan_err is not None or plan is None:
        return plan_err if plan_err is not None else _no(mode, "refused")
    return _publish(plan)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _table_fingerprint(conn: sqlite3.Connection, name: str) -> str:
    """sha256 over column order then rowid order. An update changes the digest."""
    if name not in _LEDGER_COUNT_TABLES or "kyc" in name:
        raise ValueError("not a ledger table")
    info = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
    cols = [str(row[1]) for row in info]
    digest = hashlib.sha256()
    digest.update(name.encode())
    digest.update(b"\n")
    digest.update("|".join(cols).encode())
    digest.update(b"\n")
    if cols:
        quoted = ", ".join(f'"{col}"' for col in cols)
        rows = conn.execute(f'SELECT {quoted} FROM "{name}" ORDER BY rowid').fetchall()
        for row in rows:
            for cell in row:
                if cell is None:
                    digest.update(b"\\N")
                elif isinstance(cell, bytes):
                    digest.update(b"b:")
                    digest.update(cell)
                else:
                    digest.update(str(cell).encode())
                digest.update(b"\x1f")
            digest.update(b"\n")
    return digest.hexdigest()


def _ledger_markers(conn: sqlite3.Connection) -> dict[str, str]:
    """Fingerprint of each ledger table.

    Web session, challenge, and command tables are omitted. ``partner_kyc*`` is
    never read. ``owner_decision_log`` is omitted.
    """
    markers: dict[str, str] = {}
    for name in _LEDGER_COUNT_TABLES:
        if "kyc" in name:
            continue
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        if exists is None:
            continue
        markers[name] = _table_fingerprint(conn, name)
    return markers


def _live_web_commands(conn: sqlite3.Connection, now_ms: int) -> list[sqlite3.Row]:
    """Pending web commands that have not expired.

    ``confirmed`` is not a reset blocker. A gated command that already ran stays
    ``confirmed`` until expiry, and cancelling it would say the write did not
    happen. A tap that is still between the claim and the ledger write also
    stays ``confirmed``. That write re-checks the epoch id captured before its
    external read, then the cutover and the claim, inside its own immediate
    transaction, and writes nothing if this reset commits first. A creation
    time after the cutover is not enough when the epoch id changed.
    ``dispatched`` is history. A row past ``expires_ms`` cannot be tapped.
    """
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'partner_web_commands'"
    ).fetchone()
    if exists is None:
        return []
    return list(
        conn.execute(
            """
            SELECT id, cmd, status, created_ms
            FROM partner_web_commands
            WHERE status = 'pending'
              AND expires_ms > ?
            ORDER BY id
            """,
            (int(now_ms),),
        ).fetchall()
    )


def _web_command_view(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    return [
        {
            "id": int(row["id"]),
            "cmd": str(row["cmd"]),
            "status": str(row["status"]),
            "created_ms": int(row["created_ms"]),
        }
        for row in rows
    ]


def inspect_backup(path: Path, *, now_s: float | None = None) -> dict[str, Any]:
    """Integrity, chunked sha256, and ledger markers. Does not open the live DB."""
    if not path.is_file():
        return {"ok": False, "reason": "backup_missing"}
    age_s = (time.time() if now_s is None else float(now_s)) - path.stat().st_mtime
    if age_s > pe.backup_max_age_min() * 60:
        return {"ok": False, "reason": "backup_stale", "path": str(path)}
    try:
        digest = _sha256_file(path)
    except OSError:
        return {"ok": False, "reason": "backup_corrupt", "path": str(path)}
    try:
        conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    except sqlite3.Error:
        return {"ok": False, "reason": "backup_corrupt", "path": str(path)}
    try:
        try:
            checked = conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.Error:
            return {"ok": False, "reason": "backup_corrupt", "path": str(path)}
        if checked is None or str(checked[0]) != "ok":
            return {"ok": False, "reason": "backup_corrupt", "path": str(path)}
        counts = _ledger_markers(conn)
    finally:
        conn.close()
    return {"ok": True, "path": str(path), "sha256": digest, "row_counts": counts}


def create_backup(db_path: Path, dest_dir: Path, reset_id: str, *, now_ms: int) -> dict[str, Any]:
    """SQLite online backup API. Not ``VACUUM INTO``."""
    if not RESET_ID_RE.fullmatch(reset_id):
        return {"ok": False, "reason": "bad_reset_id"}
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"partner-reset-{reset_id}-{int(now_ms)}.db"
    if dest.exists():
        return {"ok": False, "reason": "backup_exists", "path": str(dest)}
    source = sqlite3.connect(str(db_path))
    target = sqlite3.connect(str(dest))
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    info = inspect_backup(dest)
    info["path"] = str(dest)
    return info


def _backup_matches(conn: sqlite3.Connection, info: dict[str, Any]) -> dict[str, Any] | None:
    if not info.get("ok"):
        return _no("apply", str(info.get("reason") or "backup_missing"))
    live = _ledger_markers(conn)
    stored = info.get("row_counts") or {}
    if live != stored:
        return _no("apply", "backup_mismatch")
    return None


def _latest_nav_text(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT nav FROM partner_event ORDER BY rowid DESC LIMIT 1 -- partner-event: all-history"
    ).fetchone()
    if row is None:
        return None
    return str(row["nav"] if hasattr(row, "keys") else row[0])


def _pre_value_micro(units_e8: int, nav_text: str | None) -> int | None:
    if nav_text is None:
        return 0 if units_e8 == 0 else None
    try:
        nav = Decimal(nav_text)
    except InvalidOperation:
        return None
    if not nav.is_finite():
        return None
    units = ps.units_from_e8(units_e8)
    try:
        return ps.usdt_to_micro(units * nav)
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _touch(_fail_after: str | None, step: str) -> None:
    if _fail_after == step:
        raise _Failpoint(step)


def _write_reset(
    conn: sqlite3.Connection,
    plan: dict[str, Any],
    *,
    now_ms: int,
    backup: dict[str, Any],
    _fail_after: str | None,
) -> dict[str, Any]:
    floor_row = conn.execute(
        "SELECT MAX(rowid) AS r FROM partner_event -- partner-event: all-history"
    ).fetchone()
    floor = int(floor_row["r"] or 0) if floor_row is not None and floor_row["r"] is not None else 0
    cutover_event_id: str | None = None
    if floor > 0:
        id_row = conn.execute(
            "SELECT id FROM partner_event WHERE rowid = ? -- partner-event: all-history",
            (floor,),
        ).fetchone()
        if id_row is not None:
            cutover_event_id = str(id_row["id"] if hasattr(id_row, "keys") else id_row[0])
    nav = plan["nav_seed"]
    value = plan["account_value"]
    reset_id = str(plan["reset_id"])
    seeds = [dict(item) for item in plan["seeds"]]
    retires = [dict(item) for item in plan["retires"]]
    seeds.sort(key=lambda item: str(item["partner_id"]))
    retires.sort(key=lambda item: str(item["partner_id"]))
    for item in seeds:
        item["event_id"] = ps._new_event_id()
    for item in retires:
        item["event_id"] = ps._new_event_id()

    settings = dict(plan["settings"])
    settings["backup_row_counts"] = backup.get("row_counts") or {}
    settings_json = json.dumps(settings, sort_keys=True, separators=(",", ":"))
    payload = {
        "reset_id": reset_id,
        "inputs_digest": plan["inputs_digest"],
        "account_value": format(value, "f"),
        "nav_seed": format(nav, "f"),
        "backup_sha256": backup.get("sha256"),
        "seeds": [
            {
                "partner_id": item["partner_id"],
                "name": item["name"],
                "amount": format(item["amount"], "f"),
                "units": format(item["units"], "f"),
            }
            for item in seeds
        ],
        "retires": [
            {
                "partner_id": item["partner_id"],
                "name": item["name"],
                "retired_name": item["retired_name"],
            }
            for item in retires
        ],
        "partners": _publish(plan["partners"]),
    }
    record_owner_decision(
        conn,
        at_ms=int(now_ms),
        kind="partner_ledger_reset",
        reason=str(plan["reason"]),
        actor="owner",
        payload=payload,
    )
    decision_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    seed_units_e8 = sum(ps.units_to_e8(item["units"]) for item in seeds)
    conn.execute(
        """
        INSERT INTO partner_epoch (
            reset_id, cutover_event_rowid, cutover_event_id, cutover_at_ms, applied_at_ms,
            nav_seed, account_value_micro, seed_total_units_e8, restart_join_clock,
            inputs_digest, settings_json, backup_path, backup_sha256, decision_log_id, note
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            reset_id,
            floor,
            cutover_event_id,
            int(plan["cutover_at_ms"]),
            int(now_ms),
            format(nav, "f"),
            ps.usdt_to_micro(value),
            int(seed_units_e8),
            1 if plan["restart_join_clock"] else 0,
            str(plan["inputs_digest"]),
            settings_json,
            str(backup.get("path") or ""),
            str(backup.get("sha256") or ""),
            decision_id,
            str(plan["reason"]),
        ),
    )
    epoch_id = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
    _touch(_fail_after, "epoch_row")

    seed_by = {item["partner_id"]: item for item in seeds}
    retire_by = {item["partner_id"]: item for item in retires}
    nav_text = _latest_nav_text(conn)
    for partner in ps.list_partners(conn):
        pid = str(partner["id"])
        seeded = seed_by.get(pid)
        retired = retire_by.get(pid)
        conn.execute(
            """
            INSERT INTO partner_epoch_partner (
                epoch_id, partner_id, pre_units_e8, pre_cost_micro, pre_status, pre_nav,
                pre_value_micro, seed_amount_micro, seed_units_e8, seed_event_id, retired,
                pre_name, retired_name, retire_event_id, pre_telegram_bound
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                epoch_id,
                pid,
                int(partner["units_e8"]),
                int(partner["cost_micro"]),
                str(partner["status"]),
                nav_text,
                _pre_value_micro(int(partner["units_e8"]), nav_text),
                ps.usdt_to_micro(seeded["amount"]) if seeded is not None else 0,
                ps.units_to_e8(seeded["units"]) if seeded is not None else 0,
                seeded["event_id"] if seeded is not None else None,
                1 if retired is not None else 0,
                str(partner["name"]),
                retired["retired_name"] if retired is not None else None,
                retired["event_id"] if retired is not None else None,
                0 if partner["telegram_user_id"] is None else 1,
            ),
        )

    for request_id in plan["cancel_request_ids"]:
        prior = conn.execute(
            "SELECT status FROM partner_request WHERE id = ?",
            (request_id,),
        ).fetchone()
        if prior is None or str(prior["status"]) != "pending":
            return _no("apply", "pending_changed", request_id=request_id)
        conn.execute(
            """
            INSERT INTO partner_epoch_request (epoch_id, request_id, prior_status)
            VALUES (?, ?, ?)
            """,
            (epoch_id, request_id, str(prior["status"])),
        )
        updated = conn.execute(
            """
            UPDATE partner_request
            SET status = 'cancelled', decided_at_ms = ?
            WHERE id = ? AND status = 'pending'
            """,
            (int(now_ms), request_id),
        )
        if updated.rowcount != 1:
            return _no("apply", "pending_changed", request_id=request_id)

    for command in plan["cancel_web_commands"]:
        command_id = int(command["id"])
        updated = conn.execute(
            """
            UPDATE partner_web_commands
            SET status = 'cancelled', reason = ?, decided_ms = ?
            WHERE id = ? AND status = 'pending' AND expires_ms > ?
            """,
            (f"epoch_reset:{reset_id}", int(now_ms), command_id, int(now_ms)),
        )
        if updated.rowcount != 1:
            return _no("apply", "web_commands_pending", command_id=command_id)

    running = Decimal("0")
    for item in seeds:
        before = running
        running += item["units"]
        ps._update_partner(
            conn,
            item["partner_id"],
            units=item["units"],
            cost=item["amount"],
            now_ms=int(now_ms),
        )
        ps._insert_event(
            conn,
            event_id=item["event_id"],
            partner_id=item["partner_id"],
            kind="deposit",
            account_value=value,
            total_units_before=before,
            nav_value=nav,
            units_delta=item["units"],
            cost_delta=item["amount"],
            cash=item["amount"],
            fee=Decimal("0"),
            units_after=item["units"],
            cost_after=item["amount"],
            now_ms=int(now_ms),
            payouts_due=Decimal("0"),
            note=f"epoch_seed:{reset_id}",
            actor="owner_reset",
            effective_at_ms=int(plan["cutover_at_ms"]),
            origin="manual",
        )
    _touch(_fail_after, "seed_events")

    for item in retires:
        renamed = conn.execute(
            """
            UPDATE partner
            SET units_e8 = 0, cost_micro = 0, status = 'closed', name = ?,
                telegram_user_id = NULL, invite_hash = NULL, invite_expires_at_ms = NULL,
                updated_at_ms = ?
            WHERE id = ? AND status = 'active'
            """,
            (item["retired_name"], int(now_ms), item["partner_id"]),
        )
        if renamed.rowcount != 1:
            return _no("apply", "retire_name", partner_id=item["partner_id"])
        ps._insert_event(
            conn,
            event_id=item["event_id"],
            partner_id=item["partner_id"],
            kind="close",
            account_value=value,
            total_units_before=running,
            nav_value=nav,
            units_delta=Decimal("0"),
            cost_delta=Decimal("0"),
            cash=Decimal("0"),
            fee=Decimal("0"),
            units_after=Decimal("0"),
            cost_after=Decimal("0"),
            now_ms=int(now_ms),
            payouts_due=Decimal("0"),
            note=f"epoch_retire:{reset_id}",
            actor="owner_reset",
            effective_at_ms=int(plan["cutover_at_ms"]),
            origin="manual",
        )
    _touch(_fail_after, "retire_events")

    verified = ps.verify_ledger(conn)
    if not verified["ok"]:
        return _no("apply", "ledger_check_failed", mismatches=verified["mismatches"])
    total_units = ps.total_units(conn)
    if abs(total_units * nav - value) > plan["tolerance_usdt"]:
        return _no("apply", "sum_check_failed")
    for item in seeds:
        row = ps.get_partner(conn, item["partner_id"])
        if row is None:
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
        if ps.units_from_e8(int(row["units_e8"])) != item["units"]:
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
        if ps.usdt_from_micro(int(row["cost_micro"])) != item["amount"]:
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
        if str(row["status"]) != "active":
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
    for item in retires:
        row = ps.get_partner(conn, item["partner_id"])
        if row is None or str(row["status"]) != "closed":
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
        if int(row["units_e8"]) != 0 or int(row["cost_micro"]) != 0:
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
        if row["telegram_user_id"] is not None or row["invite_hash"] is not None:
            return _no("apply", "ledger_check_failed", partner_id=item["partner_id"])
    _touch(_fail_after, "verify")
    return {
        "ok": True,
        "mode": "apply",
        "reason": "applied",
        "reset_id": reset_id,
        "epoch_id": epoch_id,
        "confirm_phrase": plan["confirm_phrase"],
        "inputs_digest": plan["inputs_digest"],
        "account_value": format(value, "f"),
        "nav_seed": format(nav, "f"),
        "cutover_event_rowid": floor,
        "cutover_event_id": cutover_event_id,
        "cutover_at_ms": int(plan["cutover_at_ms"]),
        "backup_path": backup.get("path"),
        "backup_sha256": backup.get("sha256"),
        "verify_ok": True,
        "seed_count": len(seeds),
        "retire_count": len(retires),
    }


def apply_reset(
    conn: sqlite3.Connection,
    *,
    reset_id: str,
    seeds: list[str],
    retires: list[str] | None = None,
    retire_default: bool = False,
    admin_remainder: bool = False,
    account_value: str | None = None,
    cutover_at_ms: int | None = None,
    cancel_pending: bool = False,
    allow_no_kyc: bool = False,
    reason: str | None = None,
    confirm: str | None = None,
    now_ms: int,
    client: Any,
    backup_path: Path | None = None,
    _fail_after: str | None = None,
) -> dict[str, Any]:
    """Apply inside one immediate transaction. Any refusal rolls back.

    Account value, positions, and open orders are read once, immediately before
    ``BEGIN IMMEDIATE``. Backup hashing and ``integrity_check`` also run before
    the lock. The locked re-check reads the database only.
    """
    mode = "apply"
    schema_err = _schema_refusal(conn, mode)
    if schema_err is not None:
        return schema_err
    nav_err = _nav_refusal(mode)
    if nav_err is not None:
        return nav_err
    parsed, err = _parse_inputs(
        reset_id=reset_id,
        seeds=seeds,
        retires=list(retires or []),
        account_value=account_value,
    )
    if err is not None or parsed is None:
        err = err if err is not None else _no(mode, "bad_args")
        err["mode"] = mode
        return err
    allow = effective_allow_no_kyc(allow_no_kyc)
    digest = inputs_digest(
        reset_id=reset_id,
        seeds=parsed["seeds"],
        retires=parsed["retires"],
        retire_default=retire_default,
        admin_remainder=admin_remainder,
        account_value=parsed["account_value"],
        cutover_at_ms=cutover_at_ms,
        cancel_pending=cancel_pending,
        allow_no_kyc=allow,
        reason=reason,
    )
    prior = _idempotency(conn, mode=mode, reset_id=reset_id, digest=digest, now_ms=now_ms)
    if prior is not None:
        return prior
    reason_text = (reason or "").strip()
    if len(reason_text) < pe.reason_min_chars():
        return _no(mode, "reason_too_short")
    if conn.in_transaction:
        conn.commit()
    if backup_path is None:
        return _no(mode, "backup_missing")
    info = inspect_backup(Path(backup_path))
    if not info.get("ok"):
        return _no(mode, str(info.get("reason") or "backup_missing"))
    live, orders, snap_err = _external_snapshot(client, now_ms=int(now_ms), mode=mode)
    if snap_err is not None or live is None:
        return snap_err if snap_err is not None else _no(mode, "value_unreadable")
    written: dict[str, Any] = _no(mode, "aborted")
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return _no(mode, "database_locked")
        raise
    try:
        prior_locked = _idempotency(conn, mode=mode, reset_id=reset_id, digest=digest, now_ms=now_ms)
        if prior_locked is not None:
            conn.rollback()
            return prior_locked
        plan, plan_err = _evaluate(
            conn,
            reset_id=reset_id,
            seeds=parsed["seeds"],
            retires=parsed["retires"],
            retire_default=retire_default,
            admin_remainder=admin_remainder,
            account_value=parsed["account_value"],
            cutover_at_ms=cutover_at_ms,
            cancel_pending=cancel_pending,
            allow_no_kyc=allow_no_kyc,
            now_ms=now_ms,
            client=client,
            digest=digest,
            reason=reason_text,
            live=live,
            orders=orders,
            include_pre_init=False,
        )
        if plan_err is not None or plan is None:
            conn.rollback()
            refusal = plan_err if plan_err is not None else _no(mode, "refused")
            refusal["mode"] = mode
            return refusal
        if confirm is None or str(confirm) != str(plan["confirm_phrase"]):
            conn.rollback()
            return _no(mode, "bad_confirm", confirm_phrase=plan["confirm_phrase"])
        mismatch = _backup_matches(conn, info)
        if mismatch is not None:
            conn.rollback()
            return mismatch
        written = _write_reset(conn, plan, now_ms=now_ms, backup=info, _fail_after=_fail_after)
    except _Failpoint:
        conn.rollback()
        return _no(mode, "aborted")
    except sqlite3.IntegrityError:
        conn.rollback()
        logger.warning("partner reset integrity_error")
        again = _existing_epoch(conn, reset_id)
        if again is not None:
            stored = str(again["inputs_digest"] if hasattr(again, "keys") else again[1])
            if stored == digest:
                return _no(mode, "already_applied", reset_id=reset_id, inputs_digest=digest)
            return _no(mode, "reset_id_conflict", reset_id=reset_id)
        return _no(mode, "aborted")
    except Exception as exc:
        conn.rollback()
        logger.warning("partner reset aborted type=%s", type(exc).__name__)
        return _no(mode, "aborted")
    if written.get("ok"):
        conn.commit()
    else:
        conn.rollback()
    return written
