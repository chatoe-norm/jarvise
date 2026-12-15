"""SQLite persistence for the unit/NAV partner ledger.

Money: USDT as INTEGER micro (×1e6), units as INTEGER ×1e8.
Every write runs inside ``jarvise_ingest.db.transaction``. No HTTP, no Telegram.

Callers pass the raw futures-wallet value. The store uses
``V_pool = account_value - payouts_due_total`` for NAV so confirmed-but-unpaid
cash does not inflate everyone else's mark.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import sqlite3
import unicodedata
import uuid
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any

from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_kyc as pk
from jarvise_assist.partner_ledger import (
    ClosePlan,
    ConvertPlan,
    DepositPlan,
    OwnerDepositPlan,
    OwnerRedeemPlan,
    Refusal,
    WithdrawPlan,
    nav,
    plan_adjust_cost,
    plan_close,
    plan_convert,
    plan_deposit,
    plan_owner_deposit,
    plan_owner_redeem,
    plan_withdraw_profit,
    value_of,
)
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

MICRO_SCALE = Decimal("1000000")
UNIT_SCALE = Decimal("100000000")
BPS = Decimal("10000")
USDT_QUANT = Decimal("0.000001")

REQUEST_TTL_MS = 86_400_000
INVITE_TTL_MS = 86_400_000
REQUEST_TTL_HOURS_DEFAULT = 24
INVITE_TTL_HOURS_DEFAULT = 24
MIN_DEPOSIT_USDT = Decimal("100")
MIN_CONVERT_SHARE_USDT = Decimal("10")
MIN_WITHDRAW_CASH_USDT = Decimal("10")
CLOSE_MIN_DAYS_DEFAULT = 30
FEE_DEFAULT_BPS = 5000
MAX_DEPOSIT_THB = Decimal("10000000")
FX_SPREAD_BPS_DEFAULT = 0
MS_PER_HOUR = 3_600_000
_REQUEST_KINDS = frozenset({"deposit", "convert", "withdraw_profit", "close"})
_REQUEST_SOURCES = frozenset({"admin", "portal"})
_CANCEL_ON_CONFIRM = frozenset({"no_profit", "below_min"})


class _OwnerWriteRefused(Exception):
    """Raised inside a transaction when owner write breaks verify_ledger."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload
        super().__init__(str(payload.get("reason", "ledger_check_failed")))


def usdt_to_micro(value: Decimal) -> int:
    return int((Decimal(value) * MICRO_SCALE).to_integral_value())


def usdt_from_micro(micro: int) -> Decimal:
    return Decimal(int(micro)) / MICRO_SCALE


def units_to_e8(value: Decimal) -> int:
    return int((Decimal(value) * UNIT_SCALE).to_integral_value())


def units_from_e8(e8: int) -> Decimal:
    return Decimal(int(e8)) / UNIT_SCALE


def _new_partner_id() -> str:
    return f"pt_{uuid.uuid4().hex[:16]}"


def _new_event_id() -> str:
    return f"pe_{uuid.uuid4().hex[:16]}"


def _new_request_id() -> str:
    return f"pr_{uuid.uuid4().hex[:16]}"


def new_request_id() -> str:
    """Public request id generator (callers that name files after the request)."""
    return _new_request_id()


def fee_rate_from_bps(bps: int) -> Decimal:
    return Decimal(int(bps)) / BPS


FEE_DEFAULT_KEY = "fee_default_bps"
MIN_CONVERT_KEY = "min_convert_share_usdt"
MIN_WITHDRAW_KEY = "min_withdraw_cash_usdt"
MIN_DEPOSIT_KEY = "min_deposit_usdt"
CLOSE_DAYS_KEY = "close_min_days"
REQUEST_TTL_KEY = "request_ttl_hours"
INVITE_TTL_KEY = "invite_ttl_hours"
MAX_DEPOSIT_KEY = "max_deposit_thb"
FX_SPREAD_KEY = "fx_spread_bps"
TELEGRAM_PARTNER_KEY = "telegram_partner_enabled"
TELEGRAM_PARTNER_DEFAULT = "1"
_BACKFILL_KEY = "_fee_override_backfilled"
FEE_CHANGE_NOTE = "fee change crystallize"
PUBLIC_SETTING_KEYS = (
    FEE_DEFAULT_KEY,
    MIN_CONVERT_KEY,
    MIN_WITHDRAW_KEY,
    MIN_DEPOSIT_KEY,
    CLOSE_DAYS_KEY,
    REQUEST_TTL_KEY,
    INVITE_TTL_KEY,
    MAX_DEPOSIT_KEY,
    FX_SPREAD_KEY,
)
_LIMIT_KIND_KEY = {
    "convert": MIN_CONVERT_KEY,
    "withdraw": MIN_WITHDRAW_KEY,
    "deposit": MIN_DEPOSIT_KEY,
    "close": CLOSE_DAYS_KEY,
    "request": REQUEST_TTL_KEY,
    "invite": INVITE_TTL_KEY,
    "maxthb": MAX_DEPOSIT_KEY,
    "spread": FX_SPREAD_KEY,
    "telegram": TELEGRAM_PARTNER_KEY,
}
LIMIT_KINDS = frozenset(_LIMIT_KIND_KEY)
_LIMIT_INT_KINDS = frozenset({"close", "request", "invite", "maxthb", "spread"})
_TELEGRAM_ON = frozenset({"1", "true", "yes", "on"})
_TELEGRAM_OFF = frozenset({"0", "false", "no", "off"})
_LIMIT_KIND_BOUNDS: dict[str, tuple[int, int]] = {
    "close": (0, 365),
    "request": (1, 168),
    "invite": (1, 168),
    "maxthb": (1000, 10_000_000),
    "spread": (0, 500),
}


class _SettingAbort(Exception):
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result


def bps_percent_text(bps: int) -> str:
    """3000 → ``30``, 3050 → ``30.5``. Trailing zeros are dropped."""
    text = f"{Decimal(int(bps)) / Decimal(100):.2f}"
    return text.rstrip("0").rstrip(".")


def _setting_raw(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT value FROM partner_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        raise ValueError(key)
    return str(row["value"])


def _require_fee_bps(raw: str) -> int:
    value = int(str(raw).strip())
    if value < 0 or value > 9000:
        raise ValueError("fee_bps")
    return value


def _require_usdt_limit(raw: str, *, low: Decimal, high: Decimal) -> Decimal:
    value = Decimal(str(raw).strip())
    if not value.is_finite() or value < low or value > high:
        raise ValueError("usdt_limit")
    return value


def _require_int_limit(raw: str, *, low: int, high: int) -> int:
    value = int(str(raw).strip())
    if value < low or value > high:
        raise ValueError("int_limit")
    return value


def fee_default_bps(conn: sqlite3.Connection) -> int:
    try:
        return _require_fee_bps(_setting_raw(conn, FEE_DEFAULT_KEY))
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning("partner_settings %s missing or invalid; using %s", FEE_DEFAULT_KEY, FEE_DEFAULT_BPS)
        return FEE_DEFAULT_BPS


def min_convert_share_usdt(conn: sqlite3.Connection) -> Decimal:
    try:
        return _require_usdt_limit(
            _setting_raw(conn, MIN_CONVERT_KEY), low=Decimal("1"), high=Decimal("1000")
        )
    except (ValueError, TypeError, InvalidOperation, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            MIN_CONVERT_KEY,
            MIN_CONVERT_SHARE_USDT,
        )
        return MIN_CONVERT_SHARE_USDT


def min_withdraw_cash_usdt(conn: sqlite3.Connection) -> Decimal:
    try:
        return _require_usdt_limit(
            _setting_raw(conn, MIN_WITHDRAW_KEY), low=Decimal("1"), high=Decimal("1000")
        )
    except (ValueError, TypeError, InvalidOperation, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            MIN_WITHDRAW_KEY,
            MIN_WITHDRAW_CASH_USDT,
        )
        return MIN_WITHDRAW_CASH_USDT


def min_deposit_usdt(conn: sqlite3.Connection) -> Decimal:
    try:
        return _require_usdt_limit(
            _setting_raw(conn, MIN_DEPOSIT_KEY), low=Decimal("10"), high=Decimal("10000")
        )
    except (ValueError, TypeError, InvalidOperation, sqlite3.Error):
        logger.warning("partner_settings %s missing or invalid; using %s", MIN_DEPOSIT_KEY, MIN_DEPOSIT_USDT)
        return MIN_DEPOSIT_USDT


def close_min_days(conn: sqlite3.Connection) -> int:
    try:
        return _require_int_limit(_setting_raw(conn, CLOSE_DAYS_KEY), low=0, high=365)
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            CLOSE_DAYS_KEY,
            CLOSE_MIN_DAYS_DEFAULT,
        )
        return CLOSE_MIN_DAYS_DEFAULT


def request_ttl_hours(conn: sqlite3.Connection) -> int:
    try:
        return _require_int_limit(_setting_raw(conn, REQUEST_TTL_KEY), low=1, high=168)
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            REQUEST_TTL_KEY,
            REQUEST_TTL_HOURS_DEFAULT,
        )
        return REQUEST_TTL_HOURS_DEFAULT


def invite_ttl_hours(conn: sqlite3.Connection) -> int:
    try:
        return _require_int_limit(_setting_raw(conn, INVITE_TTL_KEY), low=1, high=168)
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            INVITE_TTL_KEY,
            INVITE_TTL_HOURS_DEFAULT,
        )
        return INVITE_TTL_HOURS_DEFAULT


def request_ttl_ms(conn: sqlite3.Connection) -> int:
    return int(request_ttl_hours(conn)) * MS_PER_HOUR


def invite_ttl_ms(conn: sqlite3.Connection) -> int:
    return int(invite_ttl_hours(conn)) * MS_PER_HOUR


def max_deposit_thb(conn: sqlite3.Connection) -> Decimal:
    try:
        value = _require_int_limit(_setting_raw(conn, MAX_DEPOSIT_KEY), low=1000, high=10_000_000)
        return Decimal(value)
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning("partner_settings %s missing or invalid; using %s", MAX_DEPOSIT_KEY, MAX_DEPOSIT_THB)
        return MAX_DEPOSIT_THB


def get_telegram_partner_enabled(conn: sqlite3.Connection) -> bool:
    """Partner-facing Telegram is on unless a valid stored row says off.

    A missing row is the normal state until the first confirmed
    ``p limits telegram`` and logs at DEBUG. A stored value that is not on
    or off logs a warning. Both stay enabled. A database error stays enabled
    and logs a warning. Read at call time; nothing here is cached.
    """
    try:
        raw = _setting_raw(conn, TELEGRAM_PARTNER_KEY).strip().lower()
    except ValueError:
        logger.debug(
            "partner_settings %s missing; using %s",
            TELEGRAM_PARTNER_KEY,
            TELEGRAM_PARTNER_DEFAULT,
        )
        return True
    except (TypeError, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            TELEGRAM_PARTNER_KEY,
            TELEGRAM_PARTNER_DEFAULT,
        )
        return True
    if raw in _TELEGRAM_ON:
        return True
    if raw in _TELEGRAM_OFF:
        return False
    logger.warning(
        "partner_settings %s missing or invalid; using %s",
        TELEGRAM_PARTNER_KEY,
        TELEGRAM_PARTNER_DEFAULT,
    )
    return True


def fx_spread_bps(conn: sqlite3.Connection) -> int:
    try:
        return _require_int_limit(_setting_raw(conn, FX_SPREAD_KEY), low=0, high=500)
    except (ValueError, TypeError, sqlite3.Error):
        logger.warning(
            "partner_settings %s missing or invalid; using %s",
            FX_SPREAD_KEY,
            FX_SPREAD_BPS_DEFAULT,
        )
        return FX_SPREAD_BPS_DEFAULT


def effective_fee_bps(conn: sqlite3.Connection, row: sqlite3.Row) -> int:
    """Admin is 0. An override wins. Otherwise the live default."""
    if int(row["is_admin"] or 0) == 1:
        return 0
    override = row["fee_rate_override_bps"]
    if override is not None:
        return _require_fee_bps(str(override))
    return fee_default_bps(conn)


def fee_is_override(row: sqlite3.Row) -> bool:
    return int(row["is_admin"] or 0) == 0 and row["fee_rate_override_bps"] is not None


def _row_fee_rate(conn: sqlite3.Connection, row: sqlite3.Row) -> Decimal:
    return fee_rate_from_bps(effective_fee_bps(conn, row))


def canonical_fee_percent(raw: str) -> int | None:
    """Percent with at most two decimal places, as integer bps. ``30`` → 3000."""
    text = str(raw).strip()
    if not re.fullmatch(r"(?:0|[1-9]\d{0,2})(?:\.\d{1,2})?", text):
        return None
    bps = int((Decimal(text) * 100).to_integral_value())
    if bps < 0 or bps > 9000:
        return None
    return bps


def canonical_limit_value(kind: str, raw: str) -> str | None:
    """Canonical setting text, or None when the kind or the value is out of range."""
    key = _LIMIT_KIND_KEY.get(kind)
    if key is None:
        return None
    text = str(raw).strip()
    if kind == "telegram":
        folded = text.lower()
        if folded in _TELEGRAM_ON:
            return "1"
        if folded in _TELEGRAM_OFF:
            return "0"
        return None
    try:
        if kind in _LIMIT_INT_KINDS:
            low, high = _LIMIT_KIND_BOUNDS[kind]
            if kind == "maxthb":
                if not re.fullmatch(r"(?:0|[1-9]\d{0,9})", text):
                    return None
            elif kind == "spread":
                if not re.fullmatch(r"(?:0|[1-9]\d{0,2})", text):
                    return None
            else:
                if not re.fullmatch(r"(?:0|[1-9]\d{0,2})", text):
                    return None
            return str(_require_int_limit(text, low=low, high=high))
        if not re.fullmatch(r"(?:0|[1-9]\d{0,8})(?:\.\d{1,6})?", text):
            return None
        amount = Decimal(text)
        if kind == "deposit":
            _require_usdt_limit(text, low=Decimal("10"), high=Decimal("10000"))
        else:
            _require_usdt_limit(text, low=Decimal("1"), high=Decimal("1000"))
    except (ValueError, InvalidOperation):
        return None
    rendered = format(amount, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def _log_setting(
    conn: sqlite3.Connection,
    *,
    key: str,
    partner_id: str | None,
    old_value: str | None,
    new_value: str | None,
    source: str,
    now_ms: int,
) -> None:
    conn.execute(
        """
        INSERT INTO partner_settings_log (key, partner_id, old_value, new_value, source, at_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (key, partner_id, old_value, new_value, source, int(now_ms)),
    )


def settings_snapshot(conn: sqlite3.Connection, *, log_limit: int = 50) -> dict[str, Any]:
    """The live partner condition settings and the latest log rows. No Telegram id."""
    settings = {
        "fee_default_bps": fee_default_bps(conn),
        "min_convert_share_usdt": format(min_convert_share_usdt(conn), "f"),
        "min_withdraw_cash_usdt": format(min_withdraw_cash_usdt(conn), "f"),
        "min_deposit_usdt": format(min_deposit_usdt(conn), "f"),
        "close_min_days": close_min_days(conn),
        "request_ttl_hours": request_ttl_hours(conn),
        "invite_ttl_hours": invite_ttl_hours(conn),
        "max_deposit_thb": format(max_deposit_thb(conn), "f"),
        "fx_spread_bps": fx_spread_bps(conn),
        "telegram_partner_enabled": get_telegram_partner_enabled(conn),
    }
    cap = max(1, min(int(log_limit), 50))
    rows = conn.execute(
        """
        SELECT l.id, l.key, l.partner_id, p.name AS partner_name,
               l.old_value, l.new_value, l.source, l.at_ms
        FROM partner_settings_log l
        LEFT JOIN partner p ON p.id = l.partner_id
        ORDER BY l.at_ms DESC, l.id DESC
        LIMIT ?
        """,
        (cap,),
    ).fetchall()
    log = [
        {
            "id": int(row["id"]),
            "key": str(row["key"]),
            "partner_id": None if row["partner_id"] is None else str(row["partner_id"]),
            "partner_name": None if row["partner_name"] is None else str(row["partner_name"]),
            "old_value": None if row["old_value"] is None else str(row["old_value"]),
            "new_value": None if row["new_value"] is None else str(row["new_value"]),
            "source": str(row["source"]),
            "at_ms": int(row["at_ms"]),
        }
        for row in rows
    ]
    return {"settings": settings, "log": log}


def _partner_profit(conn: sqlite3.Connection, row: sqlite3.Row, account_value: Decimal) -> Decimal | Refusal:
    bad = _bad_number(account_value)
    if bad:
        return Refusal("bad_number")
    v_raw = _q_usdt(Decimal(account_value))
    n = nav(_pool_value(v_raw, payouts_due_total(conn)), total_units(conn))
    if isinstance(n, Refusal):
        return n
    valued = value_of(
        units=units_from_e8(int(row["units_e8"])),
        cost=usdt_from_micro(int(row["cost_micro"])),
        fee_rate=_row_fee_rate(conn, row),
        nav=n,
    )
    return valued.profit


def _fee_target_rows(
    conn: sqlite3.Connection, *, mode: str, partner_id: str | None
) -> list[sqlite3.Row] | dict[str, Any]:
    if mode == "default":
        return [
            row
            for row in list_partners(conn)
            if int(row["is_admin"] or 0) == 0 and row["fee_rate_override_bps"] is None
        ]
    if mode != "partner" or not partner_id:
        return {"ok": False, "reason": "bad_args"}
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    if int(row["is_admin"] or 0) == 1:
        return {"ok": False, "reason": "admin_fee_fixed"}
    return [row]


def _new_fee_bps(conn: sqlite3.Connection, row: sqlite3.Row, *, mode: str, new_bps: int | None) -> int:
    if mode == "partner" and new_bps is None:
        return fee_default_bps(conn)
    if new_bps is None:
        raise ValueError("fee_bps")
    return _require_fee_bps(str(new_bps))


def describe_fee_change(
    conn: sqlite3.Connection,
    *,
    mode: str,
    partner_id: str | None,
    new_bps: int | None,
    account_value: Decimal,
) -> dict[str, Any]:
    """Preview only. Numbers match ``plan_convert`` at the rate still in force."""
    targets = _fee_target_rows(conn, mode=mode, partner_id=partner_id)
    if isinstance(targets, dict):
        return targets
    lines: list[dict[str, Any]] = []
    for row in targets:
        try:
            old_bps = effective_fee_bps(conn, row)
            new_rate = _new_fee_bps(conn, row, mode=mode, new_bps=new_bps)
        except ValueError:
            return {"ok": False, "reason": "bad_fee"}
        item: dict[str, Any] = {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "status": str(row["status"]),
            "telegram_user_id": row["telegram_user_id"],
            "is_admin": int(row["is_admin"] or 0),
            "old_bps": old_bps,
            "new_bps": new_rate,
            "profit": None,
            "fee": None,
            "fee_units": None,
            "cost_after": None,
            "settle": False,
        }
        if str(row["status"]) == "active" and old_bps != new_rate:
            profit = _partner_profit(conn, row, account_value)
            if isinstance(profit, Refusal):
                return {"ok": False, "reason": profit.reason}
            item["profit"] = profit
            if profit > 0:
                v_raw = _q_usdt(Decimal(account_value))
                n = nav(_pool_value(v_raw, payouts_due_total(conn)), total_units(conn))
                if isinstance(n, Refusal):
                    return {"ok": False, "reason": n.reason}
                plan = plan_convert(
                    units=units_from_e8(int(row["units_e8"])),
                    cost=usdt_from_micro(int(row["cost_micro"])),
                    fee_rate=fee_rate_from_bps(old_bps),
                    nav=n,
                )
                if isinstance(plan, Refusal):
                    if plan.reason != "no_profit":
                        return {"ok": False, "reason": plan.reason}
                else:
                    item["settle"] = True
                    item["fee"] = plan.fee
                    item["fee_units"] = plan.fee_units
                    item["cost_after"] = plan.cost_after
        lines.append(item)
    return {"ok": True, "lines": lines}


def _claim_setting_row(
    conn: sqlite3.Connection, *, row_id: int, token_hash: str, now_ms: int
) -> sqlite3.Row | None:
    cur = conn.execute(
        """
        UPDATE partner_web_commands
        SET status = 'confirmed', decided_ms = ?
        WHERE id = ? AND status = 'pending' AND expires_ms > ? AND token_hash = ?
        """,
        (int(now_ms), int(row_id), int(now_ms), token_hash),
    )
    if int(cur.rowcount) != 1:
        return None
    return conn.execute("SELECT * FROM partner_web_commands WHERE id = ?", (int(row_id),)).fetchone()


def _setting_source(row: sqlite3.Row) -> str:
    source = str(row["reason"] or "admin")
    return source if source in ("admin", "web") else "admin"


def commit_fee_change(
    conn: sqlite3.Connection,
    *,
    row_id: int,
    token_hash: str,
    account_value: Decimal,
    now_ms: int,
    mode: str,
    partner_id: str | None,
    new_bps: int | None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    """Claim the pending row, settle accrued profit, then store the new rate. One transaction.

    ``expected_epoch_id`` is the epoch captured before the account read. None
    means there was no epoch. A different id now refuses ``stale_epoch`` and
    writes nothing, including the claim.
    """
    try:
        with transaction(conn):
            changed = _changed_epoch_refusal(conn, expected_epoch_id)
            if changed is not None:
                raise _SettingAbort(changed)
            claimed = _claim_setting_row(conn, row_id=row_id, token_hash=token_hash, now_ms=now_ms)
            if claimed is None:
                return {"ok": False, "reason": "closed"}
            from jarvise_assist.partner_epoch import command_before_cutover

            if command_before_cutover(conn, int(claimed["created_ms"])):
                raise _SettingAbort({"ok": False, "reason": "stale_epoch"})
            applied = _write_fee_change(
                conn,
                account_value=account_value,
                now_ms=now_ms,
                mode=mode,
                partner_id=partner_id,
                new_bps=new_bps,
                source=_setting_source(claimed),
            )
            if not applied.get("ok"):
                raise _SettingAbort(applied)
            return applied
    except _SettingAbort as exc:
        return exc.result


def _write_fee_change(
    conn: sqlite3.Connection,
    *,
    account_value: Decimal,
    now_ms: int,
    mode: str,
    partner_id: str | None,
    new_bps: int | None,
    source: str,
) -> dict[str, Any]:
    targets = _fee_target_rows(conn, mode=mode, partner_id=partner_id)
    if isinstance(targets, dict):
        return targets
    notices: list[dict[str, Any]] = []
    try:
        if mode == "default":
            stored_new = _require_fee_bps(str(new_bps))
        elif new_bps is None:
            stored_new = None
        else:
            stored_new = _require_fee_bps(str(new_bps))
    except ValueError:
        return {"ok": False, "reason": "bad_fee"}
    for row in targets:
        current = get_partner(conn, str(row["id"]))
        if current is None:
            return {"ok": False, "reason": "not_found"}
        old_bps = effective_fee_bps(conn, current)
        new_rate = fee_default_bps(conn) if stored_new is None else stored_new
        rate_changed = old_bps != new_rate
        active = str(current["status"]) == "active"
        settled_ok = False
        if active and rate_changed:
            profit = _partner_profit(conn, current, account_value)
            if isinstance(profit, Refusal):
                return {"ok": False, "reason": profit.reason}
            if profit > 0:
                settled = _apply_convert_tx(
                    conn,
                    str(current["id"]),
                    account_value,
                    now_ms,
                    note=FEE_CHANGE_NOTE,
                )
                if not settled.get("ok") and settled.get("reason") != "no_profit":
                    return settled
                settled_ok = bool(settled.get("ok"))
            notices.append(
                {
                    "id": str(current["id"]),
                    "old_bps": old_bps,
                    "new_bps": new_rate,
                    "settled": settled_ok,
                }
            )
    if mode == "default":
        old_raw = _setting_raw(conn, FEE_DEFAULT_KEY)
        conn.execute(
            """
            UPDATE partner_settings
            SET value = ?, updated_ms = ?, updated_by = ?
            WHERE key = ?
            """,
            (str(stored_new), int(now_ms), source, FEE_DEFAULT_KEY),
        )
        _log_setting(
            conn,
            key=FEE_DEFAULT_KEY,
            partner_id=None,
            old_value=old_raw,
            new_value=str(stored_new),
            source=source,
            now_ms=now_ms,
        )
    else:
        assert partner_id is not None
        current = get_partner(conn, partner_id)
        if current is None:
            return {"ok": False, "reason": "not_found"}
        old_override = current["fee_rate_override_bps"]
        conn.execute(
            """
            UPDATE partner
            SET fee_rate_override_bps = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (stored_new, int(now_ms), partner_id),
        )
        _log_setting(
            conn,
            key="fee_rate_override_bps",
            partner_id=partner_id,
            old_value=None if old_override is None else str(int(old_override)),
            new_value=None if stored_new is None else str(stored_new),
            source=source,
            now_ms=now_ms,
        )
    return {"ok": True, "notices": notices}


def commit_limit_change(
    conn: sqlite3.Connection,
    *,
    row_id: int,
    token_hash: str,
    now_ms: int,
    kind: str,
    new_value: str,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    """Claim the pending row and store the limit. One transaction.

    ``expected_epoch_id`` is the epoch captured before the confirm does any
    external read. A different id refuses ``stale_epoch`` and writes nothing.
    """
    canonical = canonical_limit_value(kind, new_value)
    key = _LIMIT_KIND_KEY.get(kind)
    if canonical is None or key is None:
        return {"ok": False, "reason": "bad_limit"}
    try:
        with transaction(conn):
            changed = _changed_epoch_refusal(conn, expected_epoch_id)
            if changed is not None:
                raise _SettingAbort(changed)
            claimed = _claim_setting_row(conn, row_id=row_id, token_hash=token_hash, now_ms=now_ms)
            if claimed is None:
                return {"ok": False, "reason": "closed"}
            from jarvise_assist.partner_epoch import command_before_cutover

            if command_before_cutover(conn, int(claimed["created_ms"])):
                raise _SettingAbort({"ok": False, "reason": "stale_epoch"})
            source = _setting_source(claimed)
            try:
                old_raw = _setting_raw(conn, key)
                missing = False
            except ValueError:
                # No migration: the telegram row is created on the first confirmed change.
                if kind != "telegram":
                    raise
                old_raw = TELEGRAM_PARTNER_DEFAULT
                missing = True
            if missing:
                conn.execute(
                    """
                    INSERT INTO partner_settings (key, value, updated_ms, updated_by)
                    VALUES (?, ?, ?, ?)
                    """,
                    (key, canonical, int(now_ms), source),
                )
            else:
                conn.execute(
                    """
                    UPDATE partner_settings
                    SET value = ?, updated_ms = ?, updated_by = ?
                    WHERE key = ?
                    """,
                    (canonical, int(now_ms), source, key),
                )
            _log_setting(
                conn,
                key=key,
                partner_id=None,
                old_value=old_raw,
                new_value=canonical,
                source=source,
                now_ms=now_ms,
            )
            return {"ok": True, "key": key, "old_value": old_raw, "new_value": canonical}
    except _SettingAbort as exc:
        return exc.result


def _bad_number(value: Decimal) -> dict[str, Any] | None:
    if not Decimal(value).is_finite():
        return {"ok": False, "reason": "bad_number"}
    return None


def _q_usdt(value: Decimal) -> Decimal:
    return Decimal(value).quantize(USDT_QUANT, rounding=ROUND_DOWN)


def _q_usdt_finite(value: Decimal) -> Decimal | None:
    """USDT quantization, or None when the coefficient does not fit the context.

    Mirrors ``owner_amount_refusal``: a finite value such as ``1e25`` raises
    ``InvalidOperation`` inside ``quantize`` instead of returning a number.
    """
    try:
        return _q_usdt(Decimal(value))
    except InvalidOperation:
        return None


# Substring of notes written by ``assist partner-record-owner-tx``. Live ``p owner`` notes do not contain it.
OWNER_HIST_NOTE_MARK = "partner-record-owner-tx (historical)"


def name_key(name: str) -> str:
    """NFKC, trimmed, case-folded identity of a partner name."""
    return unicodedata.normalize("NFKC", str(name)).strip().casefold()


def _changed_epoch_refusal(conn: sqlite3.Connection, expected_epoch_id: int | None) -> dict[str, Any] | None:
    """Refuse when the latest epoch is not the one captured before the read.

    None matches only when there is still no epoch. This only reads.
    """
    from jarvise_assist.partner_epoch import latest_epoch_id

    if latest_epoch_id(conn) != expected_epoch_id:
        return {"ok": False, "reason": "stale_epoch"}
    return None


def _stored_command_refusal(
    conn: sqlite3.Connection,
    *,
    command_id: int | None,
    command_created_ms: int | None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any] | None:
    """Refuse a stored web command inside the caller's immediate transaction.

    Typed owner chat passes no row, and this returns None. A stored command
    must still be ``confirmed``, must have been created at or after the latest
    cutover, and must still see the epoch id captured before dispatch. The
    passed creation time and the row's own time are both checked, so a newer
    stamp cannot carry an older row. This only reads.
    """
    if command_id is None and command_created_ms is None:
        return None
    if command_id is None or command_created_ms is None:
        return {"ok": False, "reason": "command_cancelled"}
    changed = _changed_epoch_refusal(conn, expected_epoch_id)
    if changed is not None:
        return changed
    from jarvise_assist.partner_epoch import command_before_cutover

    if command_before_cutover(conn, int(command_created_ms)):
        return {"ok": False, "reason": "stale_epoch"}
    row = conn.execute(
        "SELECT status, created_ms FROM partner_web_commands WHERE id = ?",
        (int(command_id),),
    ).fetchone()
    if row is None or str(row["status"]) != "confirmed":
        return {"ok": False, "reason": "command_cancelled"}
    if command_before_cutover(conn, int(row["created_ms"])):
        return {"ok": False, "reason": "stale_epoch"}
    if int(row["created_ms"]) != int(command_created_ms):
        return {"ok": False, "reason": "command_cancelled"}
    return None


def create_partner(
    conn: sqlite3.Connection,
    *,
    name: str,
    is_admin: bool = False,
    now_ms: int,
    fee_rate_bps: int | None = None,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    """Insert a partner row. Admin forces fee_rate_bps = 0.

    An omitted rate stores the current default and leaves the override NULL.
    The name check and the insert share one transaction. A name that is in use,
    or still inside the freed-name hold, is ``duplicate_name``. A second admin
    still raises ``IntegrityError`` from the single-admin index.
    """
    stored = str(name).strip()
    key = name_key(stored)
    if not key:
        return {"ok": False, "reason": "bad_name"}
    pid = _new_partner_id()
    ts = int(now_ms)
    with transaction(conn):
        refused = _stored_command_refusal(
            conn,
            command_id=command_id,
            command_created_ms=command_created_ms,
            expected_epoch_id=expected_epoch_id,
        )
        if refused is not None:
            return refused
        if is_admin:
            fee = 0
            override = None
        elif fee_rate_bps is None:
            fee = fee_default_bps(conn)
            override = None
        else:
            fee = int(fee_rate_bps)
            override = None if fee == fee_default_bps(conn) else fee
        taken = conn.execute("SELECT name FROM partner").fetchall()
        if any(name_key(str(row["name"])) == key for row in taken):
            return {"ok": False, "reason": "duplicate_name"}
        # Local import: partner_username imports this module at load time.
        from jarvise_assist.partner_username import name_is_held

        if name_is_held(conn, key, ts):
            return {"ok": False, "reason": "duplicate_name"}
        conn.execute(
            """
            INSERT INTO partner (
                id, name, is_admin, fee_rate_bps, fee_rate_override_bps,
                units_e8, cost_micro, status, created_at_ms, updated_at_ms
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 'active', ?, ?)
            """,
            (pid, stored, 1 if is_admin else 0, fee, override, ts, ts),
        )
    return {"ok": True, "partner_id": pid}


def get_partner(conn: sqlite3.Connection, partner_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM partner WHERE id = ?", (partner_id,)).fetchone()


def list_partners(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM partner ORDER BY created_at_ms, id"))


def admin_partner(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM partner WHERE is_admin = 1").fetchone()


def total_units(conn: sqlite3.Connection) -> Decimal:
    row = conn.execute(
        "SELECT COALESCE(SUM(units_e8), 0) AS s FROM partner WHERE status = 'active'"
    ).fetchone()
    return units_from_e8(int(row["s"]))


def payouts_due_total(conn: sqlite3.Connection) -> Decimal:
    row = conn.execute(
        "SELECT COALESCE(SUM(payout_micro), 0) AS s FROM partner_request WHERE payout_state = 'due'"
    ).fetchone()
    return usdt_from_micro(int(row["s"]))


def create_invite(
    conn: sqlite3.Connection,
    partner_id: str,
    *,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    """Issue a one-time invite code; store only the sha256 hash."""
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    if str(row["status"]) == "closed":
        return {"ok": False, "reason": "closed"}
    if int(row["is_admin"]) == 1:
        return {"ok": False, "reason": "admin_no_invite"}
    if row["telegram_user_id"] is not None:
        return {"ok": False, "reason": "already_bound"}
    code = secrets.token_urlsafe(24)
    digest = hashlib.sha256(code.encode()).hexdigest()
    expires = int(now_ms) + invite_ttl_ms(conn)
    with transaction(conn):
        refused = _stored_command_refusal(
            conn,
            command_id=command_id,
            command_created_ms=command_created_ms,
            expected_epoch_id=expected_epoch_id,
        )
        if refused is not None:
            return refused
        conn.execute(
            """
            UPDATE partner
            SET invite_hash = ?, invite_expires_at_ms = ?, updated_at_ms = ?
            WHERE id = ?
            """,
            (digest, expires, int(now_ms), partner_id),
        )
    return {"ok": True, "code": code, "expires_at_ms": expires}


def bind_invite(
    conn: sqlite3.Connection,
    code: str,
    telegram_user_id: str,
    *,
    admin_chat_id: str,
    now_ms: int,
) -> dict[str, Any]:
    """Bind a Telegram user via invite code, in one transaction.

    A Telegram id still on a closed partner is moved onto the new row only
    when that closed row has no payout due. The old unbind and the new bind
    commit together. A due payout returns ``closed_payout_due`` and writes
    nothing (the new invite hash and the old binding stay as they are).
    There is no reopen: the new row is a separate account.

    When partner Telegram is off, refuse before any write.
    """
    if not get_telegram_partner_enabled(conn):
        return {"ok": False, "reason": "telegram_partner_off"}
    tg = str(telegram_user_id)
    if tg == str(admin_chat_id):
        return {"ok": False, "reason": "admin_id"}
    digest = hashlib.sha256(str(code).encode()).hexdigest()
    try:
        with transaction(conn):
            row = conn.execute(
                "SELECT * FROM partner WHERE invite_hash = ?",
                (digest,),
            ).fetchone()
            if (
                row is None
                or str(row["status"]) == "closed"
                or int(row["is_admin"]) == 1
                or row["invite_expires_at_ms"] is None
                or int(row["invite_expires_at_ms"]) <= int(now_ms)
            ):
                return {"ok": False, "reason": "invite_invalid"}
            existing = conn.execute(
                "SELECT * FROM partner WHERE telegram_user_id = ?",
                (tg,),
            ).fetchone()
            if existing is not None:
                if str(existing["id"]) == str(row["id"]) or str(existing["status"]) != "closed":
                    return {"ok": False, "reason": "tg_in_use"}
                if fx.open_settlements(conn, str(existing["id"])):
                    return {"ok": False, "reason": "closed_payout_due"}
                conn.execute(
                    """
                    UPDATE partner
                    SET telegram_user_id = NULL, invite_hash = NULL,
                        invite_expires_at_ms = NULL, updated_at_ms = ?
                    WHERE id = ?
                    """,
                    (int(now_ms), str(existing["id"])),
                )
            conn.execute(
                """
                UPDATE partner
                SET telegram_user_id = ?, invite_hash = NULL, invite_expires_at_ms = NULL,
                    updated_at_ms = ?
                WHERE id = ?
                """,
                (tg, int(now_ms), str(row["id"])),
            )
            return {"ok": True, "partner_id": str(row["id"]), "name": str(row["name"])}
    except sqlite3.IntegrityError:
        return {"ok": False, "reason": "tg_in_use"}


def unbind_partner(
    conn: sqlite3.Connection,
    partner_id: str,
    *,
    now_ms: int,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    with transaction(conn):
        refused = _stored_command_refusal(
            conn,
            command_id=command_id,
            command_created_ms=command_created_ms,
            expected_epoch_id=expected_epoch_id,
        )
        if refused is not None:
            return refused
        row = get_partner(conn, partner_id)
        if row is None:
            return {"ok": False, "reason": "not_found"}
        conn.execute(
            """
            UPDATE partner
            SET telegram_user_id = NULL, invite_hash = NULL, invite_expires_at_ms = NULL,
                updated_at_ms = ?
            WHERE id = ?
            """,
            (int(now_ms), partner_id),
        )
    return {"ok": True}


def partner_by_telegram_id(conn: sqlite3.Connection, telegram_user_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM partner WHERE telegram_user_id = ?",
        (str(telegram_user_id),),
    ).fetchone()


def get_request(conn: sqlite3.Connection, request_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM partner_request WHERE id = ?", (request_id,)).fetchone()


def list_due_payouts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM partner_request
            WHERE payout_state = 'due'
            ORDER BY decided_at_ms, id
            """
        )
    )


def close_summary(conn: sqlite3.Connection, partner_id: str) -> dict[str, Any]:
    """Join date, close date, close cash, and every due or paid payout.

    ``close_payout_state`` is the payout state of the confirmed close request
    only (due, paid, none, or None when there is no such request). A paid
    profit withdrawal does not change it.

    Read-only. Used by the closed partner card and ``p closed``. Does not
    read the futures wallet, so it still works when account value cannot be read.
    """
    pid = str(partner_id)
    row = get_partner(conn, pid)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    from jarvise_assist.partner_epoch import join_event_floor

    join_floor = join_event_floor(conn)
    if join_floor is None:
        joined = conn.execute(
            """
            SELECT MIN(created_at_ms) AS m
            FROM partner_event -- partner-event: all-history
            WHERE partner_id = ? AND kind = 'deposit'
            """,
            (pid,),
        ).fetchone()
    else:
        joined = conn.execute(
            """
            SELECT MIN(created_at_ms) AS m
            FROM partner_event -- partner-event: floor
            WHERE partner_id = ? AND kind = 'deposit' AND rowid > ?
            """,
            (pid, join_floor),
        ).fetchone()
    joined_at = int(joined["m"]) if joined is not None and joined["m"] is not None else None
    close_ev = conn.execute(
        """
        SELECT created_at_ms, cash_micro
        FROM partner_event -- partner-event: all-history
        WHERE partner_id = ? AND kind = 'close'
        ORDER BY rowid DESC
        LIMIT 1
        """,
        (pid,),
    ).fetchone()
    if close_ev is None:
        closed_at: int | None = None
        close_cash = Decimal("0")
    else:
        closed_at = int(close_ev["created_at_ms"])
        close_cash = usdt_from_micro(abs(int(close_ev["cash_micro"])))
    dues = [
        {
            "request_id": str(due["id"]),
            "kind": str(due["kind"]),
            "cash": usdt_from_micro(int(due["payout_micro"] or 0)),
            "decided_at_ms": int(due["decided_at_ms"] or due["created_at_ms"]),
        }
        for due in list_due_payouts(conn)
        if str(due["partner_id"]) == pid
    ]
    paid_rows = conn.execute(
        """
        SELECT * FROM partner_request
        WHERE partner_id = ? AND payout_state = 'paid'
        ORDER BY paid_at_ms, id
        """,
        (pid,),
    ).fetchall()
    paid = [
        {
            "request_id": str(item["id"]),
            "kind": str(item["kind"]),
            "cash": usdt_from_micro(int(item["payout_micro"] or 0)),
            "paid_at_ms": int(item["paid_at_ms"] or 0),
        }
        for item in paid_rows
    ]
    close_req = conn.execute(
        """
        SELECT payout_state FROM partner_request
        WHERE partner_id = ? AND kind = 'close' AND status = 'confirmed'
        ORDER BY decided_at_ms DESC, id DESC
        LIMIT 1
        """,
        (pid,),
    ).fetchone()
    close_payout_state = (
        str(close_req["payout_state"])
        if close_req is not None and close_req["payout_state"] is not None
        else None
    )
    return {
        "ok": True,
        "partner_id": pid,
        "name": str(row["name"]),
        "status": str(row["status"]),
        "joined_at_ms": joined_at,
        "closed_at_ms": closed_at,
        "close_cash": close_cash,
        "close_payout_state": close_payout_state,
        "dues": dues,
        "paid": paid,
    }


def list_pending_requests(conn: sqlite3.Connection, *, now_ms: int) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            """
            SELECT * FROM partner_request
            WHERE status = 'pending' AND expires_at_ms > ?
            ORDER BY created_at_ms, id
            """,
            (int(now_ms),),
        )
    )


def _pool_value(account_value: Decimal, due: Decimal) -> Decimal:
    """Pool value from a due figure already read. Does not query."""
    return Decimal(account_value) - Decimal(due)


def view_partner(conn: sqlite3.Connection, partner_id: str, account_value: Decimal) -> dict[str, Any]:
    bad = _bad_number(Decimal(account_value))
    if bad:
        return bad
    v_raw = _q_usdt(Decimal(account_value))
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    u_total = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    n = nav(v_pool, u_total)
    if isinstance(n, Refusal):
        return {"ok": False, "reason": n.reason}
    v = value_of(
        units=units_from_e8(int(row["units_e8"])),
        cost=usdt_from_micro(int(row["cost_micro"])),
        fee_rate=_row_fee_rate(conn, row),
        nav=n,
    )
    return {
        "ok": True,
        "gross": v.gross,
        "profit": v.profit,
        "share": v.share,
        "fee": v.fee,
        "net": v.net,
        "state": v.state,
        "nav": n,
        "units": v.units,
        "cost": v.cost,
    }


def _refuse_if_closed(row: sqlite3.Row) -> dict[str, Any] | None:
    if str(row["status"]) == "closed":
        return {"ok": False, "reason": "closed"}
    return None


def _require_admin_for_fee(conn: sqlite3.Connection, fee_rate_bps: int) -> dict[str, Any] | None:
    if int(fee_rate_bps) <= 0:
        return None
    admin = admin_partner(conn)
    if admin is None or str(admin["status"]) != "active":
        return {"ok": False, "reason": "no_admin"}
    return None


def _has_pending_deposit(conn: sqlite3.Connection, now_ms: int) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM partner_request
        WHERE kind = 'deposit' AND status = 'pending' AND expires_at_ms > ?
        LIMIT 1
        """,
        (int(now_ms),),
    ).fetchone()
    return row is not None


def _request_origin(source: object) -> str | None:
    """Map a partner_request source onto partner_event.origin.

    ``admin`` (Telegram owner command) is ``manual``. ``portal`` stays ``portal``.
    NULL or any other source is left NULL.
    """
    if source == "admin":
        return "manual"
    if source == "portal":
        return "portal"
    return None


def _insert_event(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    partner_id: str,
    kind: str,
    account_value: Decimal,
    total_units_before: Decimal,
    nav_value: Decimal,
    units_delta: Decimal,
    cost_delta: Decimal,
    cash: Decimal,
    fee: Decimal,
    units_after: Decimal,
    cost_after: Decimal,
    now_ms: int,
    payouts_due: Decimal,
    request_id: str | None = None,
    related_event_id: str | None = None,
    note: str | None = None,
    actor: str = "admin",
    effective_at_ms: int | None = None,
    origin: str | None = None,
) -> None:
    """Append one partner_event. ``payouts_due`` is required and is not re-read."""
    conn.execute(
        """
        INSERT INTO partner_event (
            id, partner_id, kind, request_id, related_event_id,
            account_value_micro, total_units_before_e8, nav,
            units_delta_e8, cost_delta_micro, cash_micro, fee_micro,
            units_after_e8, cost_after_micro, actor, note, created_at_ms,
            effective_at_ms, origin, payouts_due_micro
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            partner_id,
            kind,
            request_id,
            related_event_id,
            usdt_to_micro(account_value),
            units_to_e8(total_units_before),
            format(nav_value, "f"),
            units_to_e8(units_delta),
            usdt_to_micro(cost_delta),
            usdt_to_micro(cash),
            usdt_to_micro(fee),
            units_to_e8(units_after),
            usdt_to_micro(cost_after),
            actor,
            note,
            int(now_ms),
            None if effective_at_ms is None else int(effective_at_ms),
            origin,
            usdt_to_micro(payouts_due),
        ),
    )


def _update_partner(
    conn: sqlite3.Connection,
    partner_id: str,
    *,
    units: Decimal,
    cost: Decimal,
    now_ms: int,
    status: str | None = None,
) -> None:
    if status is None:
        cur = conn.execute(
            """
            UPDATE partner
            SET units_e8 = ?, cost_micro = ?, updated_at_ms = ?
            WHERE id = ? AND status = 'active'
            """,
            (units_to_e8(units), usdt_to_micro(cost), int(now_ms), partner_id),
        )
    else:
        cur = conn.execute(
            """
            UPDATE partner
            SET units_e8 = ?, cost_micro = ?, status = ?, updated_at_ms = ?
            WHERE id = ? AND status = 'active'
            """,
            (units_to_e8(units), usdt_to_micro(cost), status, int(now_ms), partner_id),
        )
    if cur.rowcount != 1:
        raise RuntimeError("partner_changed")


def _credit_fee_to_admin(
    conn: sqlite3.Connection,
    *,
    fee_units: Decimal,
    fee: Decimal,
    account_value: Decimal,
    total_units_before: Decimal,
    nav_value: Decimal,
    related_event_id: str,
    now_ms: int,
    payouts_due: Decimal,
    origin: str | None,
) -> str | None:
    if fee_units <= 0:
        return None
    admin = admin_partner(conn)
    if admin is None or str(admin["status"]) != "active":
        raise RuntimeError("no_admin")
    admin_id = str(admin["id"])
    admin_units = units_from_e8(int(admin["units_e8"]))
    admin_cost = usdt_from_micro(int(admin["cost_micro"]))
    new_units = admin_units + fee_units
    eid = _new_event_id()
    _update_partner(conn, admin_id, units=new_units, cost=admin_cost, now_ms=now_ms)
    _insert_event(
        conn,
        event_id=eid,
        partner_id=admin_id,
        kind="fee_credit",
        account_value=account_value,
        total_units_before=total_units_before,
        nav_value=nav_value,
        units_delta=fee_units,
        cost_delta=Decimal("0"),
        cash=Decimal("0"),
        fee=fee,
        units_after=new_units,
        cost_after=admin_cost,
        now_ms=now_ms,
        payouts_due=payouts_due,
        related_event_id=related_event_id,
        origin=origin,
    )
    return eid


def _insert_confirmed_payout_request(
    conn: sqlite3.Connection,
    *,
    partner_id: str,
    kind: str,
    cash: Decimal,
    now_ms: int,
    request_id: str | None = None,
) -> str:
    rid = request_id if request_id is not None else _new_request_id()
    ts = int(now_ms)
    payout_kyc_id: str | None = None
    if cash > 0:
        payout_state = "due"
        payout_micro: int | None = usdt_to_micro(cash)
        current = pk.current_kyc(conn, partner_id)
        if current is not None:
            payout_kyc_id = str(current["id"])
    else:
        payout_state = "none"
        payout_micro = None
    conn.execute(
        """
        INSERT INTO partner_request (
            id, partner_id, kind, status, payout_state, payout_micro,
            created_at_ms, expires_at_ms, decided_at_ms, source, payout_kyc_id
        ) VALUES (?, ?, ?, 'confirmed', ?, ?, ?, ?, ?, 'admin', ?)
        """,
        (rid, partner_id, kind, payout_state, payout_micro, ts, ts, ts, payout_kyc_id),
    )
    return rid


def deposit_kyc_required(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """True when a non-admin partner's first deposit still needs a saved KYC row.

    Partners who already have a deposit event are not blocked. The admin partner
    and ``p init`` are exempt. Inline SELECT; does not import partner_rules.
    """
    if int(row["is_admin"] or 0) == 1:
        return False
    hit = conn.execute(
        """
        SELECT 1 FROM partner_event -- partner-event: all-history
        WHERE partner_id = ? AND kind = 'deposit'
        LIMIT 1
        """,
        (str(row["id"]),),
    ).fetchone()
    if hit is not None:
        return False
    return pk.kyc_state(conn, str(row["id"])) == "none"


def _apply_deposit_tx(
    conn: sqlite3.Connection,
    partner_id: str,
    amount: Decimal,
    account_value_incl_deposit: Decimal,
    now_ms: int,
    note: str | None = None,
    request_id: str | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    bad = _bad_number(amount) or _bad_number(account_value_incl_deposit)
    if bad:
        return bad
    amount_q = _q_usdt(amount)
    v_raw = _q_usdt(account_value_incl_deposit)
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    closed = _refuse_if_closed(row)
    if closed:
        return closed
    if deposit_kyc_required(conn, row):
        return {"ok": False, "reason": "kyc_required"}
    u_before = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    partner_units = units_from_e8(int(row["units_e8"]))
    partner_cost = usdt_from_micro(int(row["cost_micro"]))
    plan = plan_deposit(
        amount=amount_q,
        account_value_incl=v_pool,
        total_units=u_before,
        cost=partner_cost,
        units=partner_units,
    )
    if isinstance(plan, Refusal):
        return {"ok": False, "reason": plan.reason}
    assert isinstance(plan, DepositPlan)
    eid = _new_event_id()
    _update_partner(
        conn,
        partner_id,
        units=plan.units_after,
        cost=plan.cost_after,
        now_ms=now_ms,
    )
    _insert_event(
        conn,
        event_id=eid,
        partner_id=partner_id,
        kind="deposit",
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav_pre,
        units_delta=plan.units_issued,
        cost_delta=plan.amount,
        cash=plan.amount,
        fee=Decimal("0"),
        units_after=plan.units_after,
        cost_after=plan.cost_after,
        now_ms=now_ms,
        payouts_due=due,
        request_id=request_id,
        note=note,
        origin=origin,
    )
    return {
        "ok": True,
        "units_issued": plan.units_issued,
        "units_after": plan.units_after,
        "cost_after": plan.cost_after,
        "nav_pre": plan.nav_pre,
        "event_ids": [eid],
        "cash": Decimal("0"),
    }


def _apply_convert_tx(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
    request_id: str | None = None,
    origin: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    bad = _bad_number(account_value)
    if bad:
        return bad
    v_raw = _q_usdt(account_value)
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    closed = _refuse_if_closed(row)
    if closed:
        return closed
    if _has_pending_deposit(conn, now_ms):
        return {"ok": False, "reason": "deposit_pending"}
    no_admin = _require_admin_for_fee(conn, effective_fee_bps(conn, row))
    if no_admin:
        return no_admin
    u_before = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    n = nav(v_pool, u_before)
    if isinstance(n, Refusal):
        return {"ok": False, "reason": n.reason}
    plan = plan_convert(
        units=units_from_e8(int(row["units_e8"])),
        cost=usdt_from_micro(int(row["cost_micro"])),
        fee_rate=_row_fee_rate(conn, row),
        nav=n,
    )
    if isinstance(plan, Refusal):
        return {"ok": False, "reason": plan.reason}
    assert isinstance(plan, ConvertPlan)
    eid = _new_event_id()
    event_ids = [eid]
    cost_before = usdt_from_micro(int(row["cost_micro"]))
    _update_partner(
        conn,
        partner_id,
        units=plan.units_after,
        cost=plan.cost_after,
        now_ms=now_ms,
    )
    _insert_event(
        conn,
        event_id=eid,
        partner_id=partner_id,
        kind="convert",
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        units_delta=-plan.fee_units,
        cost_delta=plan.cost_after - cost_before,
        cash=Decimal("0"),
        fee=plan.fee,
        units_after=plan.units_after,
        cost_after=plan.cost_after,
        now_ms=now_ms,
        payouts_due=due,
        request_id=request_id,
        origin=origin,
        note=note,
    )
    fee_eid = _credit_fee_to_admin(
        conn,
        fee_units=plan.fee_units,
        fee=plan.fee,
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        related_event_id=eid,
        now_ms=now_ms,
        payouts_due=due,
        origin=origin,
    )
    if fee_eid:
        event_ids.append(fee_eid)
    return {
        "ok": True,
        "fee": plan.fee,
        "fee_units": plan.fee_units,
        "units_after": plan.units_after,
        "cost_after": plan.cost_after,
        "event_ids": event_ids,
        "cash": Decimal("0"),
    }


def _apply_withdraw_profit_tx(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
    request_id: str | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    bad = _bad_number(account_value)
    if bad:
        return bad
    v_raw = _q_usdt(account_value)
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    closed = _refuse_if_closed(row)
    if closed:
        return closed
    if _has_pending_deposit(conn, now_ms):
        return {"ok": False, "reason": "deposit_pending"}
    no_admin = _require_admin_for_fee(conn, effective_fee_bps(conn, row))
    if no_admin:
        return no_admin
    u_before = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    n = nav(v_pool, u_before)
    if isinstance(n, Refusal):
        return {"ok": False, "reason": n.reason}
    plan = plan_withdraw_profit(
        units=units_from_e8(int(row["units_e8"])),
        cost=usdt_from_micro(int(row["cost_micro"])),
        fee_rate=_row_fee_rate(conn, row),
        nav=n,
    )
    if isinstance(plan, Refusal):
        return {"ok": False, "reason": plan.reason}
    assert isinstance(plan, WithdrawPlan)
    eid = _new_event_id()
    event_ids = [eid]
    units_delta = -(plan.fee_units + plan.redeemed_units)
    out_request_id = request_id if request_id is not None else _new_request_id()
    _update_partner(
        conn,
        partner_id,
        units=plan.units_after,
        cost=plan.cost_after,
        now_ms=now_ms,
    )
    _insert_event(
        conn,
        event_id=eid,
        partner_id=partner_id,
        kind="withdraw_profit",
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        units_delta=units_delta,
        cost_delta=Decimal("0"),
        cash=-plan.cash,
        fee=plan.fee,
        units_after=plan.units_after,
        cost_after=plan.cost_after,
        now_ms=now_ms,
        payouts_due=due,
        request_id=out_request_id,
        origin=origin,
    )
    fee_eid = _credit_fee_to_admin(
        conn,
        fee_units=plan.fee_units,
        fee=plan.fee,
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        related_event_id=eid,
        now_ms=now_ms,
        payouts_due=due,
        origin=origin,
    )
    if fee_eid:
        event_ids.append(fee_eid)
    if request_id is None:
        _insert_confirmed_payout_request(
            conn,
            partner_id=partner_id,
            kind="withdraw_profit",
            cash=plan.cash,
            now_ms=now_ms,
            request_id=out_request_id,
        )
    return {
        "ok": True,
        "cash": plan.cash,
        "fee": plan.fee,
        "fee_units": plan.fee_units,
        "redeemed_units": plan.redeemed_units,
        "units_after": plan.units_after,
        "cost_after": plan.cost_after,
        "event_ids": event_ids,
        "request_id": out_request_id,
    }


def _apply_close_tx(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
    request_id: str | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    bad = _bad_number(account_value)
    if bad:
        return bad
    v_raw = _q_usdt(account_value)
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    closed = _refuse_if_closed(row)
    if closed:
        return closed
    if _has_pending_deposit(conn, now_ms):
        return {"ok": False, "reason": "deposit_pending"}
    no_admin = _require_admin_for_fee(conn, effective_fee_bps(conn, row))
    if no_admin:
        return no_admin
    if int(row["is_admin"]) == 1:
        other = conn.execute(
            """
            SELECT 1 FROM partner
            WHERE id != ? AND status = 'active' AND units_e8 > 0
            LIMIT 1
            """,
            (partner_id,),
        ).fetchone()
        if other is not None:
            return {"ok": False, "reason": "admin_has_partners"}
    u_before = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    n = nav(v_pool, u_before)
    if isinstance(n, Refusal):
        return {"ok": False, "reason": n.reason}
    partner_units = units_from_e8(int(row["units_e8"]))
    partner_cost = usdt_from_micro(int(row["cost_micro"]))
    plan = plan_close(
        units=partner_units,
        cost=partner_cost,
        fee_rate=_row_fee_rate(conn, row),
        nav=n,
    )
    if isinstance(plan, Refusal):
        return {"ok": False, "reason": plan.reason}
    assert isinstance(plan, ClosePlan)
    eid = _new_event_id()
    event_ids = [eid]
    out_request_id = request_id if request_id is not None else _new_request_id()
    _update_partner(
        conn,
        partner_id,
        units=plan.units_after,
        cost=plan.cost_after,
        now_ms=now_ms,
        status="closed",
    )
    _insert_event(
        conn,
        event_id=eid,
        partner_id=partner_id,
        kind="close",
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        units_delta=-partner_units,
        cost_delta=-partner_cost,
        cash=-plan.cash,
        fee=plan.fee,
        units_after=plan.units_after,
        cost_after=plan.cost_after,
        now_ms=now_ms,
        payouts_due=due,
        request_id=out_request_id,
        origin=origin,
    )
    fee_eid = _credit_fee_to_admin(
        conn,
        fee_units=plan.fee_units,
        fee=plan.fee,
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=plan.nav,
        related_event_id=eid,
        now_ms=now_ms,
        payouts_due=due,
        origin=origin,
    )
    if fee_eid:
        event_ids.append(fee_eid)
    if request_id is None:
        _insert_confirmed_payout_request(
            conn,
            partner_id=partner_id,
            kind="close",
            cash=plan.cash,
            now_ms=now_ms,
            request_id=out_request_id,
        )
    return {
        "ok": True,
        "cash": plan.cash,
        "fee": plan.fee,
        "fee_units": plan.fee_units,
        "units_after": plan.units_after,
        "cost_after": plan.cost_after,
        "event_ids": event_ids,
        "request_id": out_request_id,
    }


def _apply_adjust_cost_tx(
    conn: sqlite3.Connection,
    partner_id: str,
    new_cost: Decimal,
    reason: str,
    account_value: Decimal,
    now_ms: int,
    origin: str | None = None,
) -> dict[str, Any]:
    bad = _bad_number(new_cost) or _bad_number(account_value)
    if bad:
        return bad
    new_cost_q = _q_usdt(new_cost)
    v_raw = _q_usdt(account_value)
    row = get_partner(conn, partner_id)
    if row is None:
        return {"ok": False, "reason": "not_found"}
    closed = _refuse_if_closed(row)
    if closed:
        return closed
    partner_units = units_from_e8(int(row["units_e8"]))
    partner_cost = usdt_from_micro(int(row["cost_micro"]))
    plan = plan_adjust_cost(
        units=partner_units,
        cost=partner_cost,
        new_cost=new_cost_q,
        reason=reason,
    )
    if isinstance(plan, Refusal):
        return {"ok": False, "reason": plan.reason}
    u_before = total_units(conn)
    due = payouts_due_total(conn)
    v_pool = _pool_value(v_raw, due)
    n = nav(v_pool, u_before)
    if isinstance(n, Refusal):
        return {"ok": False, "reason": n.reason}
    eid = _new_event_id()
    _update_partner(
        conn,
        partner_id,
        units=plan.units_after,
        cost=plan.cost_after,
        now_ms=now_ms,
    )
    _insert_event(
        conn,
        event_id=eid,
        partner_id=partner_id,
        kind="adjust_cost",
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=n,
        units_delta=Decimal("0"),
        cost_delta=plan.cost_delta,
        cash=Decimal("0"),
        fee=Decimal("0"),
        units_after=plan.units_after,
        cost_after=plan.cost_after,
        now_ms=now_ms,
        payouts_due=due,
        note=reason,
        origin=origin,
    )
    return {
        "ok": True,
        "cost_after": plan.cost_after,
        "units_after": plan.units_after,
        "event_ids": [eid],
    }


def apply_deposit(
    conn: sqlite3.Connection,
    partner_id: str,
    amount: Decimal,
    account_value_incl_deposit: Decimal,
    now_ms: int,
    note: str | None = None,
) -> dict[str, Any]:
    with transaction(conn):
        return _apply_deposit_tx(
            conn,
            partner_id,
            amount,
            account_value_incl_deposit,
            now_ms,
            note=note,
            origin="manual",
        )


def apply_convert(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
) -> dict[str, Any]:
    with transaction(conn):
        return _apply_convert_tx(conn, partner_id, account_value, now_ms, origin="manual")


def apply_withdraw_profit(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
) -> dict[str, Any]:
    """Withdraw profit share. ``account_value`` is the raw wallet value."""
    with transaction(conn):
        return _apply_withdraw_profit_tx(conn, partner_id, account_value, now_ms, origin="manual")


def apply_close(
    conn: sqlite3.Connection,
    partner_id: str,
    account_value: Decimal,
    now_ms: int,
) -> dict[str, Any]:
    """Close partner. ``account_value`` is the raw wallet value."""
    with transaction(conn):
        return _apply_close_tx(conn, partner_id, account_value, now_ms, origin="manual")


def apply_adjust_cost(
    conn: sqlite3.Connection,
    partner_id: str,
    new_cost: Decimal,
    reason: str,
    account_value: Decimal,
    now_ms: int,
    *,
    command_id: int | None = None,
    command_created_ms: int | None = None,
    expected_epoch_id: int | None = None,
) -> dict[str, Any]:
    with transaction(conn):
        refused = _stored_command_refusal(
            conn,
            command_id=command_id,
            command_created_ms=command_created_ms,
            expected_epoch_id=expected_epoch_id,
        )
        if refused is not None:
            return refused
        return _apply_adjust_cost_tx(
            conn, partner_id, new_cost, reason, account_value, now_ms, origin="manual"
        )


# Portal deposit FX audit fields (migration 44) -> partner_request columns.
DEPOSIT_FX_COLUMNS: dict[str, str] = {
    "rate": "deposit_fx_rate",
    "base_rate": "deposit_fx_base_rate",
    "source": "deposit_fx_source",
    "spread_bps": "deposit_fx_spread_bps",
    "quote_id": "deposit_fx_quote_id",
    "quote_expires_at_ms": "deposit_fx_quote_expires_at_ms",
    "requoted": "deposit_fx_requoted",
}


def deposit_quote_used(conn: sqlite3.Connection, quote_id: str) -> bool:
    """True when a locked FX quote id is already stored on any request (any status)."""
    row = conn.execute(
        "SELECT 1 FROM partner_request WHERE deposit_fx_quote_id = ? LIMIT 1",
        (str(quote_id),),
    ).fetchone()
    return row is not None


def create_request(
    conn: sqlite3.Connection,
    partner_id: str,
    kind: str,
    now_ms: int,
    amount: Decimal | None = None,
    *,
    source: str,
    deposit_thb_satang: int | None = None,
    deposit_fx: dict[str, Any] | None = None,
    slip_relpath: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Create a pending partner_request.

    For kind ``deposit``, ``quote_gross_micro`` holds the amount the partner
    states; all other quote_* columns stay NULL in this phase. ``source`` is
    required: ``portal`` when the partner submitted it, ``admin`` for owner
    commands. Unknown values return ``bad_source``.

    Portal deposits may pass ``deposit_thb_satang`` and ``deposit_fx`` (keys of
    ``DEPOSIT_FX_COLUMNS``) so the THB amount and the FX decision are stored in
    the same INSERT as the request, together with ``slip_relpath`` when the
    slip file is already on disk (callers pre-pick ``request_id`` for its name).
    A ``quote_id`` already stored on any request returns ``quote_used``; each
    locked quote serves one request only.
    """
    if kind not in _REQUEST_KINDS:
        return {"ok": False, "reason": "bad_kind"}
    if source not in _REQUEST_SOURCES:
        return {"ok": False, "reason": "bad_source"}
    with transaction(conn):
        quote_gross: int | None = None
        if kind == "deposit":
            if amount is None:
                return {"ok": False, "reason": "bad_args"}
            bad = _bad_number(amount)
            if bad:
                return bad
            amount_q = _q_usdt(amount)
            if amount_q < min_deposit_usdt(conn):
                return {"ok": False, "reason": "below_min_deposit"}
            quote_gross = usdt_to_micro(amount_q)
        elif amount is not None:
            return {"ok": False, "reason": "bad_args"}

        row = get_partner(conn, partner_id)
        if row is None:
            return {"ok": False, "reason": "not_found"}
        if str(row["status"]) == "closed":
            return {"ok": False, "reason": "closed"}
        if kind == "deposit" and deposit_kyc_required(conn, row):
            return {"ok": False, "reason": "kyc_required"}

        ts = int(now_ms)
        conn.execute(
            """
            UPDATE partner_request
            SET status = 'expired', decided_at_ms = ?
            WHERE partner_id = ? AND status = 'pending' AND expires_at_ms <= ?
            """,
            (ts, partner_id, ts),
        )
        pending = conn.execute(
            """
            SELECT 1 FROM partner_request
            WHERE partner_id = ? AND status = 'pending'
            LIMIT 1
            """,
            (partner_id,),
        ).fetchone()
        if pending is not None:
            return {"ok": False, "reason": "request_pending"}

        extra_cols: list[str] = []
        extra_vals: list[Any] = []
        if kind == "deposit" and deposit_thb_satang is not None:
            extra_cols.append("deposit_thb_satang")
            extra_vals.append(int(deposit_thb_satang))
        if kind == "deposit" and slip_relpath is not None:
            extra_cols.append("slip_relpath")
            extra_vals.append(str(slip_relpath))
        if kind == "deposit" and deposit_fx:
            unknown = set(deposit_fx) - set(DEPOSIT_FX_COLUMNS)
            if unknown:
                return {"ok": False, "reason": "bad_args"}
            quote_id = deposit_fx.get("quote_id")
            if quote_id is not None and deposit_quote_used(conn, str(quote_id)):
                return {"ok": False, "reason": "quote_used"}
            for key, column in DEPOSIT_FX_COLUMNS.items():
                if key in deposit_fx:
                    extra_cols.append(column)
                    extra_vals.append(deposit_fx[key])

        rid = str(request_id) if request_id else _new_request_id()
        expires = ts + request_ttl_ms(conn)
        cols = [
            "id",
            "partner_id",
            "kind",
            "status",
            "payout_state",
            "quote_gross_micro",
            "created_at_ms",
            "expires_at_ms",
            "source",
            *extra_cols,
        ]
        vals: list[Any] = [
            rid,
            partner_id,
            kind,
            "pending",
            "none",
            quote_gross,
            ts,
            expires,
            source,
            *extra_vals,
        ]
        marks = ", ".join("?" for _ in cols)
        try:
            conn.execute(
                f"INSERT INTO partner_request ({', '.join(cols)}) VALUES ({marks})",  # column names are fixed above
                tuple(vals),
            )
        except sqlite3.IntegrityError as exc:
            if deposit_fx and deposit_fx.get("quote_id") is not None and "deposit_fx_quote_id" in str(exc):
                return {"ok": False, "reason": "quote_used"}
            raise
        return {"ok": True, "request_id": rid, "expires_at_ms": expires}


def _cancel_request(conn: sqlite3.Connection, request_id: str, now_ms: int) -> None:
    conn.execute(
        """
        UPDATE partner_request
        SET status = 'cancelled', decided_at_ms = ?
        WHERE id = ? AND status = 'pending'
        """,
        (int(now_ms), request_id),
    )


def _confirm_request_row(
    conn: sqlite3.Connection,
    *,
    request_id: str,
    now_ms: int,
    cash: Decimal,
    kind: str,
    payout_kyc_id: str | None = None,
) -> None:
    if kind in ("withdraw_profit", "close") and cash > 0:
        payout_state = "due"
        payout_micro: int | None = usdt_to_micro(cash)
    else:
        payout_state = "none"
        payout_micro = None
        payout_kyc_id = None
    cur = conn.execute(
        """
        UPDATE partner_request
        SET status = 'confirmed', decided_at_ms = ?, payout_state = ?, payout_micro = ?,
            payout_kyc_id = ?
        WHERE id = ? AND status = 'pending'
        """,
        (int(now_ms), payout_state, payout_micro, payout_kyc_id, request_id),
    )
    if cur.rowcount != 1:
        raise RuntimeError("request_changed")


def confirm_request(
    conn: sqlite3.Connection,
    request_id: str,
    account_value: Decimal,
    now_ms: int,
    amount_received: Decimal | None = None,
) -> dict[str, Any]:
    with transaction(conn):
        req = conn.execute("SELECT * FROM partner_request WHERE id = ?", (request_id,)).fetchone()
        if req is None or str(req["status"]) != "pending" or int(req["expires_at_ms"]) <= int(now_ms):
            return {"ok": False, "reason": "request_not_pending"}

        kind = str(req["kind"])
        partner_id = str(req["partner_id"])
        origin = _request_origin(req["source"])
        if kind == "deposit":
            if amount_received is None:
                return {"ok": False, "reason": "bad_args"}
            bad = _bad_number(amount_received) or _bad_number(account_value)
            if bad:
                return bad
            amount_q = _q_usdt(amount_received)
            if amount_q <= 0:
                return {"ok": False, "reason": "bad_args"}
            result = _apply_deposit_tx(
                conn,
                partner_id,
                amount_q,
                _q_usdt(account_value),
                now_ms,
                request_id=request_id,
                origin=origin,
            )
        else:
            if amount_received is not None:
                return {"ok": False, "reason": "bad_args"}
            bad = _bad_number(account_value)
            if bad:
                return bad
            v_raw = _q_usdt(account_value)
            if kind == "convert":
                result = _apply_convert_tx(
                    conn, partner_id, v_raw, now_ms, request_id=request_id, origin=origin
                )
            elif kind == "withdraw_profit":
                result = _apply_withdraw_profit_tx(
                    conn, partner_id, v_raw, now_ms, request_id=request_id, origin=origin
                )
            elif kind == "close":
                result = _apply_close_tx(
                    conn, partner_id, v_raw, now_ms, request_id=request_id, origin=origin
                )
            else:
                return {"ok": False, "reason": "bad_kind"}

        if not result.get("ok"):
            reason = str(result.get("reason", ""))
            if reason in _CANCEL_ON_CONFIRM and kind in (
                "convert",
                "withdraw_profit",
            ):
                _cancel_request(conn, request_id, now_ms)
            return result

        cash = Decimal(result.get("cash", Decimal("0")))
        payout_kyc_id: str | None = None
        if kind in ("withdraw_profit", "close") and cash > 0:
            current = pk.current_kyc(conn, partner_id)
            if current is not None:
                payout_kyc_id = str(current["id"])
        _confirm_request_row(
            conn,
            request_id=request_id,
            now_ms=now_ms,
            cash=cash,
            kind=kind,
            payout_kyc_id=payout_kyc_id,
        )
        out = dict(result)
        out["request_id"] = request_id
        return out


def reject_request(conn: sqlite3.Connection, request_id: str, now_ms: int) -> dict[str, Any]:
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE partner_request
            SET status = 'rejected', decided_at_ms = ?
            WHERE id = ? AND status = 'pending'
            """,
            (int(now_ms), request_id),
        )
        if cur.rowcount != 1:
            return {"ok": False, "reason": "request_not_pending"}
        return {"ok": True}


def expire_requests(conn: sqlite3.Connection, now_ms: int) -> int:
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE partner_request
            SET status = 'expired', decided_at_ms = ?
            WHERE status = 'pending' AND expires_at_ms <= ?
            """,
            (int(now_ms), int(now_ms)),
        )
        return int(cur.rowcount)


def mark_paid(conn: sqlite3.Connection, request_id: str, now_ms: int) -> dict[str, Any]:
    with transaction(conn):
        cur = conn.execute(
            """
            UPDATE partner_request
            SET payout_state = 'paid', paid_at_ms = ?
            WHERE id = ? AND status = 'confirmed' AND payout_state = 'due'
            """,
            (int(now_ms), request_id),
        )
        if cur.rowcount != 1:
            return {"ok": False, "reason": "not_due"}
        return {"ok": True}


# Owner dep/wd amounts are booked in micro-USDT (6 dp). Binance transfer rows carry
# trailing zeros past that (e.g. '80.00000000'). Adjustable; default 6; must stay
# within micro storage (0..6).
OWNER_AMOUNT_DECIMALS = 6
_OWNER_AMOUNT_DECIMALS_MAX = 6


def _owner_decimals(decimals: int | None) -> int:
    d = OWNER_AMOUNT_DECIMALS if decimals is None else decimals
    if isinstance(d, bool) or not isinstance(d, int) or not 0 <= d <= _OWNER_AMOUNT_DECIMALS_MAX:
        raise ValueError("owner amount decimals must be an int within micro storage (0..6)")
    return d


def normalize_owner_amount(amount: Decimal, *, decimals: int | None = None) -> Decimal:
    """Drop trailing zero digits past ``decimals`` dp; keep real sub-unit digits.

    '80.00000000' -> '80.000000'. '80.0000001' is returned unchanged so the
    refusal check still says bad_amount (never rounds money away).
    """
    d = _owner_decimals(decimals)
    dec = Decimal(amount)
    if not dec.is_finite():
        return dec
    exp = dec.as_tuple().exponent
    if not isinstance(exp, int) or exp >= -d:
        return dec
    try:
        q = dec.quantize(Decimal(1).scaleb(-d), rounding=ROUND_DOWN)
    except InvalidOperation:
        return dec
    return q if q == dec else dec


def owner_amount_refusal(amount: Decimal, *, decimals: int | None = None) -> dict[str, Any] | None:
    """Same check for owner preview and confirm (after normalize_owner_amount)."""
    d = _owner_decimals(decimals)
    dec = normalize_owner_amount(Decimal(amount), decimals=d)
    if not dec.is_finite() or dec <= 0:
        return {"ok": False, "reason": "bad_amount"}
    # Must be exactly representable at d dp within the decimal context; this also
    # refuses huge values (1E+24, 1E+999999) that would crash _q_usdt/usdt_to_micro.
    try:
        q = dec.quantize(Decimal(1).scaleb(-d), rounding=ROUND_DOWN)
    except InvalidOperation:
        return {"ok": False, "reason": "bad_amount"}
    if not q.is_finite() or q != dec:
        return {"ok": False, "reason": "bad_amount"}
    return None


_owner_amount_refusal = owner_amount_refusal


def _owner_admin_row(conn: sqlite3.Connection) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
    admin = admin_partner(conn)
    if admin is None:
        any_partner = conn.execute("SELECT 1 FROM partner LIMIT 1").fetchone()
        if any_partner is None:
            return None, {"ok": False, "reason": "no_admin"}
        return None, {"ok": False, "reason": "not_admin"}
    if int(admin["is_admin"]) != 1:
        return None, {"ok": False, "reason": "not_admin"}
    if str(admin["status"]) == "closed":
        return None, {"ok": False, "reason": "closed"}
    return admin, None


_TRAN_ID_NOTE_RE = re.compile(r"(?<![A-Za-z0-9_.-])tranId ([A-Za-z0-9_.-]{1,32})(?![A-Za-z0-9_.-])")


def _note_tran_id(note: str | None) -> str | None:
    if not note:
        return None
    m = _TRAN_ID_NOTE_RE.search(str(note))
    return m.group(1) if m else None


def _note_has_exact_tran_id(note: str | None, tran_id: str) -> bool:
    """True when note carries ``tranId {tran_id}`` as an exact token (100 ≠ 1001)."""
    found = _note_tran_id(note)
    return found is not None and found == tran_id


def _owner_tx_already_in_ledger(
    conn: sqlite3.Connection,
    *,
    event_id: str | None,
    kind: str,  # noqa: ARG001 — kept for call-site clarity (owner_deposit/redeem)
    note: str | None,
) -> bool:
    if event_id is not None:
        row = conn.execute(
            "SELECT 1 AS n FROM partner_event WHERE id = ? -- partner-event: all-history",
            (event_id,),
        ).fetchone()
        if row is not None:
            return True
    tran_id = _note_tran_id(note)
    if not tran_id:
        return False
    rows = conn.execute(
        """
        SELECT id, note FROM partner_event -- partner-event: all-history
        WHERE kind IN ('owner_deposit', 'owner_redeem') AND note IS NOT NULL
        """
    ).fetchall()
    for row in rows:
        if event_id is not None and str(row["id"]) == event_id:
            return True
        if _note_has_exact_tran_id(str(row["note"]), tran_id):
            return True
    return False


def _owner_tx_prechecks(
    conn: sqlite3.Connection,
    *,
    amount: Decimal,
    account_value: Decimal,
    now_ms: int,
) -> tuple[sqlite3.Row | None, dict[str, Any] | None]:
    """Shared read-only gate for owner tx planning and booking (same order as before)."""
    refused = owner_amount_refusal(amount)
    if refused:
        return None, refused
    bad = _bad_number(Decimal(account_value))
    if bad:
        return None, bad
    q_av = _q_usdt_finite(Decimal(account_value))
    if q_av is None or q_av <= 0:
        return None, {"ok": False, "reason": "bad_account_value"}
    admin, err = _owner_admin_row(conn)
    if err is not None or admin is None:
        return None, err if err is not None else {"ok": False, "reason": "no_admin"}
    if _has_pending_deposit(conn, now_ms):
        return None, {"ok": False, "reason": "deposit_pending"}
    verified = verify_ledger(conn)
    if not verified["ok"]:
        return None, {"ok": False, "reason": "ledger_unverified"}
    return admin, None


def owner_events_after(conn: sqlite3.Connection, t_ms: int, *, historical: bool = False) -> str | None:
    """Reason when any partner event or confirmed request is later than ``t_ms``, else None.

    Same rule as the live ``p owner`` safety check: booking an older transfer after
    later ledger activity would price it at the wrong NAV.

    ``historical=True`` (the historical CLI only) judges a row written by that tool
    by ``effective_at_ms`` when it is an owner deposit or redeem, the effective time
    is set, the id is ``pe_owner_tran…``, and the note contains the tool marker.
    Every other row still uses ``created_at_ms``. The default keeps the live check
    unchanged.
    """
    t = int(t_ms)
    if historical:
        late_ev = conn.execute(
            """
            SELECT COUNT(*) AS n FROM partner_event -- partner-event: all-history
            WHERE CASE
                WHEN kind IN ('owner_deposit', 'owner_redeem')
                 AND effective_at_ms IS NOT NULL
                 AND substr(id, 1, length('pe_owner_tran')) = 'pe_owner_tran'
                 AND instr(COALESCE(note, ''), ?) > 0
                THEN effective_at_ms > ?
                ELSE created_at_ms > ?
                    OR COALESCE(effective_at_ms, created_at_ms) > ?
            END
            """,
            (OWNER_HIST_NOTE_MARK, t, t, t),
        ).fetchone()
    else:
        late_ev = conn.execute(
            """
            SELECT COUNT(*) AS n FROM partner_event -- partner-event: all-history
            WHERE created_at_ms > ?
               OR COALESCE(effective_at_ms, created_at_ms) > ?
            """,
            (t, t),
        ).fetchone()
    if int(late_ev["n"]) != 0:
        return "events_after_effective"
    late_req = conn.execute(
        """
        SELECT COUNT(*) AS n FROM partner_request
        WHERE status = 'confirmed'
          AND (
            created_at_ms > ?
            OR (decided_at_ms IS NOT NULL AND decided_at_ms > ?)
            OR (paid_at_ms IS NOT NULL AND paid_at_ms > ?)
          )
        """,
        (int(t_ms), int(t_ms), int(t_ms)),
    ).fetchone()
    if int(late_req["n"]) != 0:
        return "requests_after_effective"
    return None


def _owner_tx_math(
    conn: sqlite3.Connection,
    *,
    kind: str,
    amount: Decimal,
    account_value: Decimal,
    admin: sqlite3.Row,
) -> dict[str, Any]:
    """Numbers one owner tx books. Read-only; shared by plan_owner_tx and _apply_owner_tx."""
    amount_q = _q_usdt(Decimal(amount))
    v_raw = _q_usdt_finite(Decimal(account_value))
    if v_raw is None:
        return {"ok": False, "reason": "bad_account_value"}
    due = payouts_due_total(conn)
    u_before = total_units(conn)
    admin_units = units_from_e8(int(admin["units_e8"]))
    admin_cost = usdt_from_micro(int(admin["cost_micro"]))
    if kind == "owner_redeem":
        nav_pre = nav(v_raw + amount_q - due, u_before)
    else:
        nav_pre = nav(v_raw - amount_q - due, u_before)
    if isinstance(nav_pre, Refusal):
        return {"ok": False, "reason": nav_pre.reason}
    if kind == "owner_redeem":
        plan_r = plan_owner_redeem(amount_q, nav_pre, admin_units, admin_cost)
        if isinstance(plan_r, Refusal):
            return {"ok": False, "reason": plan_r.reason}
        assert isinstance(plan_r, OwnerRedeemPlan)
        units_after = plan_r.units_after
        cost_after = plan_r.cost_after
        units_delta = -plan_r.burned_units
        cash = plan_r.cash
        burned = plan_r.burned_units
        minted = Decimal("0")
    else:
        plan_d = plan_owner_deposit(amount_q, nav_pre, admin_units, admin_cost)
        if isinstance(plan_d, Refusal):
            return {"ok": False, "reason": plan_d.reason}
        assert isinstance(plan_d, OwnerDepositPlan)
        units_after = plan_d.units_after
        cost_after = plan_d.cost_after
        units_delta = plan_d.units_issued
        cash = plan_d.cash
        burned = Decimal("0")
        minted = plan_d.units_issued
    return {
        "ok": True,
        "kind": kind,
        "amount": amount_q,
        "account_value": v_raw,
        "payouts_due": due,
        "total_units_before": u_before,
        "admin_units_before": admin_units,
        "admin_cost_before": admin_cost,
        "nav_pre": nav_pre,
        "units_delta": units_delta,
        "units_after": units_after,
        "cost_after": cost_after,
        "cash": cash,
        "burned_units": burned,
        "units_issued": minted,
    }


def plan_owner_tx(
    conn: sqlite3.Connection,
    *,
    kind: str,
    amount: Decimal,
    account_value: Decimal,
    now_ms: int,
) -> dict[str, Any]:
    """Read-only preview: the same gate and numbers ``apply_owner_*`` would book. No write."""
    if kind not in ("owner_redeem", "owner_deposit"):
        return {"ok": False, "reason": "bad_args"}
    admin, err = _owner_tx_prechecks(conn, amount=amount, account_value=account_value, now_ms=now_ms)
    if err is not None or admin is None:
        return err if err is not None else {"ok": False, "reason": "no_admin"}
    return _owner_tx_math(conn, kind=kind, amount=amount, account_value=account_value, admin=admin)


def _apply_owner_tx(
    conn: sqlite3.Connection,
    *,
    kind: str,
    amount: Decimal,
    account_value: Decimal,
    now_ms: int,
    effective_at_ms: int | None = None,
    note: str | None = None,
    event_id: str | None = None,
    refuse_events_after_ms: int | None = None,
) -> dict[str, Any]:
    """Book one owner_redeem or owner_deposit on the admin. No transfer guard.

    ``refuse_events_after_ms`` (historical CLI only): inside this transaction, refuse
    when any partner event/confirmed request is later than that time.
    """
    admin, err = _owner_tx_prechecks(conn, amount=amount, account_value=account_value, now_ms=now_ms)
    if err is not None or admin is None:
        return err if err is not None else {"ok": False, "reason": "no_admin"}
    eid = event_id if event_id is not None else _new_event_id()
    if _owner_tx_already_in_ledger(
        conn, event_id=eid if event_id is not None else None, kind=kind, note=note
    ):
        return {"ok": True, "reason": "already_recorded", "event_ids": [eid], "kind": kind}
    if effective_at_ms is not None:
        from jarvise_assist.partner_epoch import transfer_before_epoch

        if transfer_before_epoch(conn, int(effective_at_ms)):
            return {"ok": False, "reason": "transfer_before_epoch"}
    if refuse_events_after_ms is not None:
        late = owner_events_after(conn, int(refuse_events_after_ms), historical=True)
        if late is not None:
            return {"ok": False, "reason": late}
    math = _owner_tx_math(conn, kind=kind, amount=amount, account_value=account_value, admin=admin)
    if not math["ok"]:
        return math
    v_raw = math["account_value"]
    due = math["payouts_due"]
    u_before = math["total_units_before"]
    admin_cost = math["admin_cost_before"]
    nav_pre = math["nav_pre"]
    units_delta = math["units_delta"]
    units_after = math["units_after"]
    cost_after = math["cost_after"]
    cash = math["cash"]
    burned = math["burned_units"]
    minted = math["units_issued"]
    admin_id = str(admin["id"])
    eff_ms = int(now_ms) if effective_at_ms is None else int(effective_at_ms)
    _update_partner(conn, admin_id, units=units_after, cost=cost_after, now_ms=now_ms)
    _insert_event(
        conn,
        event_id=eid,
        partner_id=admin_id,
        kind=kind,
        account_value=v_raw,
        total_units_before=u_before,
        nav_value=nav_pre,
        units_delta=units_delta,
        cost_delta=cost_after - admin_cost,
        cash=cash,
        fee=Decimal("0"),
        units_after=units_after,
        cost_after=cost_after,
        now_ms=now_ms,
        payouts_due=due,
        effective_at_ms=eff_ms,
        origin="manual",
        note=note,
        actor="admin",
    )
    verified_after = verify_ledger(conn)
    if not verified_after["ok"]:
        raise _OwnerWriteRefused(
            {
                "ok": False,
                "reason": "ledger_check_failed",
                "mismatches": verified_after["mismatches"],
            }
        )
    return {
        "ok": True,
        "kind": kind,
        "nav_pre": nav_pre,
        "burned_units": burned,
        "units_issued": minted,
        "units_after": units_after,
        "cost_after": cost_after,
        "cash": cash,
        "fee": Decimal("0"),
        "event_ids": [eid],
        "payouts_due": due,
    }


def _owner_integrity_outcome(
    conn: sqlite3.Connection,
    *,
    kind: str,
    note: str | None,
    event_id: str | None,
) -> dict[str, Any]:
    """After IntegrityError + rollback: already_recorded only when the intended row exists."""
    if _owner_tx_already_in_ledger(conn, event_id=event_id, kind=kind, note=note):
        out: dict[str, Any] = {"ok": True, "reason": "already_recorded", "kind": kind}
        if event_id is not None:
            out["event_ids"] = [event_id]
        return out
    logger.warning("owner tx integrity_error type=%s", "IntegrityError")
    return {"ok": False, "reason": "integrity_error", "kind": kind}


def apply_owner_redeem(
    conn: sqlite3.Connection,
    *,
    amount: Decimal,
    account_value: Decimal,
    now_ms: int,
    effective_at_ms: int | None = None,
    note: str | None = None,
    event_id: str | None = None,
    refuse_events_after_ms: int | None = None,
) -> dict[str, Any]:
    """Owner withdrawal already out of the wallet. ``account_value`` is the reading after."""
    try:
        with transaction(conn):
            return _apply_owner_tx(
                conn,
                kind="owner_redeem",
                amount=amount,
                account_value=account_value,
                now_ms=now_ms,
                effective_at_ms=effective_at_ms,
                note=note,
                event_id=event_id,
                refuse_events_after_ms=refuse_events_after_ms,
            )
    except _OwnerWriteRefused as exc:
        return exc.payload
    except sqlite3.IntegrityError:
        return _owner_integrity_outcome(conn, kind="owner_redeem", note=note, event_id=event_id)


def apply_owner_deposit(
    conn: sqlite3.Connection,
    *,
    amount: Decimal,
    account_value: Decimal,
    now_ms: int,
    effective_at_ms: int | None = None,
    note: str | None = None,
    event_id: str | None = None,
    refuse_events_after_ms: int | None = None,
) -> dict[str, Any]:
    """Owner deposit already in the wallet. ``account_value`` is the reading after."""
    try:
        with transaction(conn):
            return _apply_owner_tx(
                conn,
                kind="owner_deposit",
                amount=amount,
                account_value=account_value,
                now_ms=now_ms,
                effective_at_ms=effective_at_ms,
                note=note,
                event_id=event_id,
                refuse_events_after_ms=refuse_events_after_ms,
            )
    except _OwnerWriteRefused as exc:
        return exc.payload
    except sqlite3.IntegrityError:
        return _owner_integrity_outcome(conn, kind="owner_deposit", note=note, event_id=event_id)


def verify_ledger(conn: sqlite3.Connection) -> dict[str, Any]:
    """Fold partner_event by rowid and compare to cached partner rows.

    After an epoch, the fold starts at zero on rows above the cutover. With no
    epoch the floor is 0, and ``rowid > 0`` is every stored row.
    """
    from jarvise_assist.partner_epoch import event_floor_rowid, retire_event_ids

    mismatches: list[dict[str, Any]] = []
    floor = event_floor_rowid(conn)
    retire_ids = retire_event_ids(conn)
    partners = list_partners(conn)
    for p in partners:
        pid = str(p["id"])
        units = Decimal("0")
        cost = Decimal("0")
        events = conn.execute(
            """
            SELECT id, kind, units_delta_e8, cost_delta_micro,
                   units_after_e8, cost_after_micro
            FROM partner_event -- partner-event: floor
            WHERE partner_id = ? AND rowid > ?
            ORDER BY rowid
            """,
            (pid, floor),
        ).fetchall()
        last_kind: str | None = None
        for ev in events:
            units = units + units_from_e8(int(ev["units_delta_e8"]))
            cost = cost + usdt_from_micro(int(ev["cost_delta_micro"]))
            after_u = units_from_e8(int(ev["units_after_e8"]))
            after_c = usdt_from_micro(int(ev["cost_after_micro"]))
            if units != after_u or cost != after_c:
                mismatches.append(
                    {
                        "partner_id": pid,
                        "event_id": str(ev["id"]),
                        "folded_units": units,
                        "event_units_after": after_u,
                        "folded_cost": cost,
                        "event_cost_after": after_c,
                    }
                )
                break
            last_kind = str(ev["kind"])
        else:
            cached_u = units_from_e8(int(p["units_e8"]))
            cached_c = usdt_from_micro(int(p["cost_micro"]))
            status = str(p["status"])
            if not events and floor > 0 and status == "closed" and cached_u == 0 and cached_c == 0:
                prior = conn.execute(
                    """
                    SELECT 1
                    FROM partner_event -- partner-event: all-history
                    WHERE partner_id = ? AND rowid <= ?
                    LIMIT 1
                    """,
                    (pid, floor),
                ).fetchone()
                if prior is not None:
                    continue
            expect_closed = last_kind == "close"
            if expect_closed:
                if status != "closed" or cached_u != 0 or cached_c != 0:
                    mismatches.append(
                        {
                            "partner_id": pid,
                            "status": status,
                            "expected_status": "closed",
                            "cached_units": cached_u,
                            "cached_cost": cached_c,
                        }
                    )
            else:
                if status == "closed":
                    mismatches.append(
                        {
                            "partner_id": pid,
                            "status": status,
                            "expected_status": "active",
                            "last_kind": last_kind,
                        }
                    )
                elif units != cached_u or cost != cached_c:
                    mismatches.append(
                        {
                            "partner_id": pid,
                            "folded_units": units,
                            "cached_units": cached_u,
                            "folded_cost": cost,
                            "cached_cost": cached_c,
                        }
                    )

    requests = conn.execute("SELECT * FROM partner_request").fetchall()
    for req in requests:
        rid = str(req["id"])
        kind = str(req["kind"])
        status = str(req["status"])
        matching = conn.execute(
            """
            SELECT id, kind FROM partner_event -- partner-event: all-history
            WHERE request_id = ? AND kind != 'fee_credit'
            """,
            (rid,),
        ).fetchall()
        if status == "confirmed":
            if len(matching) != 1 or str(matching[0]["kind"]) != kind:
                mismatches.append(
                    {
                        "request_id": rid,
                        "status": status,
                        "matching_events": len(matching),
                        "expected_kind": kind,
                    }
                )
            event = (
                conn.execute(
                    """
                    SELECT cash_micro FROM partner_event -- partner-event: all-history
                    WHERE request_id = ? AND kind = ?
                    """,
                    (rid, kind),
                ).fetchone()
                if len(matching) == 1
                else None
            )
            payout_state = str(req["payout_state"])
            payout_micro = req["payout_micro"]
            if kind in ("deposit", "convert"):
                if payout_state != "none":
                    mismatches.append({"request_id": rid, "payout_state": payout_state, "expected": "none"})
            elif kind in ("withdraw_profit", "close") and event is not None:
                cash_abs = abs(int(event["cash_micro"]))
                if cash_abs > 0:
                    if payout_state not in ("due", "paid"):
                        mismatches.append(
                            {
                                "request_id": rid,
                                "payout_state": payout_state,
                                "expected": "due|paid",
                            }
                        )
                    if payout_micro is None or int(payout_micro) != cash_abs:
                        mismatches.append(
                            {
                                "request_id": rid,
                                "payout_micro": payout_micro,
                                "cash_micro": cash_abs,
                            }
                        )
                else:
                    if payout_state != "none":
                        mismatches.append(
                            {
                                "request_id": rid,
                                "payout_state": payout_state,
                                "expected": "none",
                            }
                        )
            if payout_state in ("due", "paid") and status != "confirmed":
                mismatches.append({"request_id": rid, "payout_state": payout_state, "status": status})
        else:
            if matching:
                mismatches.append(
                    {
                        "request_id": rid,
                        "status": status,
                        "unexpected_events": len(matching),
                    }
                )
            if str(req["payout_state"]) in ("due", "paid"):
                mismatches.append(
                    {
                        "request_id": rid,
                        "status": status,
                        "payout_state": str(req["payout_state"]),
                    }
                )

    events_all = conn.execute(
        """
        SELECT id, partner_id, kind, request_id, rowid, cash_micro,
               units_delta_e8, note, actor
        FROM partner_event -- partner-event: all-history
        ORDER BY rowid
        """
    ).fetchall()
    for ev in events_all:
        eid = str(ev["id"])
        kind = str(ev["kind"])
        rid = ev["request_id"]
        if kind in ("owner_deposit", "owner_redeem"):
            # Owner flows have no request_id. Do not flag them as withdraw/close.
            continue
        if kind in ("withdraw_profit", "close") and rid is None:
            note = str(ev["note"] or "")
            # A later epoch moves the floor past this close. The stored id still marks it.
            if (
                kind == "close"
                and eid in retire_ids
                and int(ev["cash_micro"]) == 0
                and int(ev["units_delta_e8"]) == 0
                and str(ev["actor"]) == "owner_reset"
                and note.startswith("epoch_retire:")
            ):
                continue
            mismatches.append({"event_id": eid, "kind": kind, "request_id": None})
            continue
        if rid is None:
            continue
        rid_s = str(rid)
        linked = conn.execute(
            """
            SELECT partner_id, kind, status FROM partner_request
            WHERE id = ?
            """,
            (rid_s,),
        ).fetchone()
        if (
            linked is None
            or str(linked["partner_id"]) != str(ev["partner_id"])
            or str(linked["kind"]) != kind
            or str(linked["status"]) != "confirmed"
        ):
            mismatches.append(
                {
                    "event_id": eid,
                    "request_id": rid_s,
                    "partner_id": str(ev["partner_id"]),
                    "kind": kind,
                }
            )

    mismatches.extend(_owner_flow_invariants(conn))
    return {"ok": len(mismatches) == 0, "mismatches": mismatches}


def _owner_flow_invariants(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """I2 total-units chain, I3 owner NAV identity, I5 non-negative, I6 admin-only."""
    from jarvise_assist.partner_epoch import event_floor_rowid

    rows = conn.execute(
        """
        SELECT e.id, e.partner_id, e.kind, e.related_event_id,
               e.total_units_before_e8, e.units_delta_e8, e.units_after_e8,
               e.cost_after_micro, e.nav, e.account_value_micro, e.cash_micro,
               e.payouts_due_micro, p.is_admin
        FROM partner_event e -- partner-event: floor
        JOIN partner p ON p.id = e.partner_id
        WHERE e.rowid > ?
        ORDER BY e.rowid
        """,
        (event_floor_rowid(conn),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    running = 0
    seen_before: dict[str, int] = {}
    for row in rows:
        eid = str(row["id"])
        kind = str(row["kind"])
        before = int(row["total_units_before_e8"])
        delta_u = int(row["units_delta_e8"])
        units_after = int(row["units_after_e8"])
        cost_after = int(row["cost_after_micro"])
        if kind == "fee_credit":
            rel = row["related_event_id"]
            expected = seen_before.get(str(rel)) if rel is not None else None
            if expected is None or before != expected:
                actual_delta = before - expected if expected is not None else None
                out.append(
                    {
                        "invariant": "I2",
                        "event_id": eid,
                        "expected": expected,
                        "actual": before,
                        "delta": actual_delta,
                    }
                )
        elif before != running:
            out.append(
                {
                    "invariant": "I2",
                    "event_id": eid,
                    "expected": running,
                    "actual": before,
                    "delta": before - running,
                }
            )
        seen_before[eid] = before
        running += delta_u
        if units_after < 0 or cost_after < 0 or before < 0 or running < 0:
            out.append(
                {
                    "invariant": "I5",
                    "event_id": eid,
                    "expected": 0,
                    "actual": min(units_after, cost_after, before, running),
                    "delta": min(units_after, cost_after, before, running),
                }
            )
        if kind in ("owner_deposit", "owner_redeem") and int(row["is_admin"]) != 1:
            out.append(
                {
                    "invariant": "I6",
                    "event_id": eid,
                    "expected": 1,
                    "actual": int(row["is_admin"]),
                    "delta": int(row["is_admin"]) - 1,
                }
            )
        if kind not in ("owner_deposit", "owner_redeem"):
            continue
        if row["payouts_due_micro"] is None:
            continue
        av = int(row["account_value_micro"])
        cash = int(row["cash_micro"])
        due_m = int(row["payouts_due_micro"])
        pool_micro = av - cash - due_m
        stored = Decimal(str(row["nav"]))
        if before <= 0:
            out.append(
                {
                    "invariant": "I3",
                    "event_id": eid,
                    "expected": "positive_units",
                    "actual": before,
                    "delta": before,
                }
            )
            continue
        expected_nav = (Decimal(pool_micro) / MICRO_SCALE) / units_from_e8(before)
        nav_gap = stored - expected_nav
        if abs(nav_gap) > Decimal("1e-12"):
            out.append(
                {
                    "invariant": "I3",
                    "event_id": eid,
                    "expected": format(expected_nav, "f"),
                    "actual": format(stored, "f"),
                    "delta": format(nav_gap, "f"),
                }
            )
        after_e8 = before + delta_u
        pool_after_micro = av - due_m
        if after_e8 == 0:
            if pool_after_micro != 0:
                out.append(
                    {
                        "invariant": "I3",
                        "event_id": eid,
                        "expected": 0,
                        "actual": pool_after_micro,
                        "delta": pool_after_micro,
                    }
                )
            continue
        if after_e8 < 0:
            continue
        nav_after = (Decimal(pool_after_micro) / MICRO_SCALE) / units_from_e8(after_e8)
        post_gap = nav_after - stored
        if abs(post_gap) >= Decimal("1e-9"):
            out.append(
                {
                    "invariant": "I3",
                    "event_id": eid,
                    "expected": format(stored, "f"),
                    "actual": format(nav_after, "f"),
                    "delta": format(post_gap, "f"),
                }
            )
    return out
