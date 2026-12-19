"""Read-only Quick portfolio and order projection from committed SQLite rows.

This module never imports ``quick_live``, never opens a signed exchange
client, and never runs reconcile. Missing tables are ``unavailable``, which
is distinct from a committed flat book with no working orders.

``assist_exchange_stop`` has no venue, account, or generation, and Quick
attempts store no observed stop price. An observed stop therefore cannot be
tied to one Quick intent. ``recorded_stop`` stays empty and ``stop_status``
is ``unknown``. ``planned_stop`` is reported separately and is never copied
into the observed stop.

Ownership is proven from trades by ``orderId`` for one generation. Position
size, and a watch row keyed only by symbol, are not that proof. This
read-only projection has no committed generation checkpoint, so ``mixed``
stays ``None``.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from typing import Any

OPEN_INTENT_STATES = frozenset(
    {
        "WORKING_LIMIT",
        "EXITING",
        "SETTLING",
        "SETTLE_PENDING",
        "RELEASED_OPEN",
        "DETACHED",
        "QUARANTINED",
        "OPEN",
        "CLAIMED",
        "PROTECTED",
        "ENTRY_ATTEMPTED",
    }
)
# Same open-dispatch predicate as quick_live.repo._OPEN_DISPATCH_SQL. Copied, not imported.
OPEN_DISPATCH_SQL = (
    "state IN ('UNKNOWN_HELD', 'ACCEPTED_NOT_TERMINAL', 'RECORDED', 'SENT') "
    "OR (state = 'PLANNED' AND planned_used = 1)"
)
JOURNAL_LIMIT = 8
ROW_LIMIT = 25
STOP_UNPROVEN = "stop_ownership_unproven"


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(sql, params)]


def _preview_stop(conn: sqlite3.Connection, intent_id: str) -> float | None:
    """Confirmed preview stop for this intent. Missing or invalid values fail closed."""
    if not _table_exists(conn, "assist_exec_intent"):
        return None
    try:
        row = conn.execute("SELECT preview_json FROM assist_exec_intent WHERE id=?", (intent_id,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None or row[0] is None:
        return None
    try:
        preview = json.loads(str(row[0]))
    except json.JSONDecodeError:
        return None
    if not isinstance(preview, dict):
        return None
    value = preview.get("stop")
    if value is None or type(value) is bool:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not number.is_finite() or number <= 0:
        return None
    return float(number)


def project_quick_book(conn: sqlite3.Connection, *, as_of_ms: int) -> dict[str, Any]:
    """Project committed Quick intents, working orders, and recorded stop coverage."""
    needed = ("assist_quick_intent", "assist_quick_intent_plan", "assist_quick_attempt")
    if not all(_table_exists(conn, name) for name in needed):
        return {
            "status": "unavailable",
            "as_of_ms": as_of_ms,
            "positions": [],
            "orders": [],
            "truncated": False,
            "reason": "quick_tables_missing",
        }

    intents = _rows(
        conn,
        """
        SELECT i.intent_id, i.venue, i.symbol, i.state, i.position_flat, i.updated_at_ms,
               p.side, p.planned_qty, p.planned_risk_u
        FROM assist_quick_intent i
        LEFT JOIN assist_quick_intent_plan p ON p.intent_id = i.intent_id
        WHERE i.state IN ({states})
        ORDER BY i.updated_at_ms DESC
        LIMIT ?
        """.format(states=",".join("?" for _ in OPEN_INTENT_STATES)),
        (*sorted(OPEN_INTENT_STATES), ROW_LIMIT + 1),
    )
    truncated = len(intents) > ROW_LIMIT
    intents = intents[:ROW_LIMIT]

    positions: list[dict[str, Any]] = []
    for intent in intents:
        symbol = str(intent["symbol"])
        side = str(intent["side"] or "").lower()
        positions.append(
            {
                "intent_id": intent["intent_id"],
                "venue": intent["venue"],
                "symbol": symbol,
                "side": side or None,
                "state": intent["state"],
                "planned_qty": intent["planned_qty"],
                "updated_at_ms": intent["updated_at_ms"],
                "mixed": None,
                "planned_stop": _preview_stop(conn, str(intent["intent_id"])),
                "recorded_stop": None,
                "recorded_covered_qty": None,
                "recorded_position_qty": None,
                "stop_status": "unknown",
                "stop_reason": STOP_UNPROVEN,
                "be_recorded": None,
                "coverage_claim": "recorded_only",
            }
        )

    orders = _rows(
        conn,
        f"""
        SELECT attempt_id, intent_id, venue, symbol, leg, state, planned_slot, updated_at_ms
        FROM assist_quick_attempt
        WHERE {OPEN_DISPATCH_SQL}
        ORDER BY updated_at_ms DESC
        LIMIT ?
        """,
        (ROW_LIMIT + 1,),
    )
    truncated = truncated or len(orders) > ROW_LIMIT
    orders = orders[:ROW_LIMIT]

    if not positions and not orders:
        status = "flat"
    else:
        status = "open"
    newest = max((int(row["updated_at_ms"]) for row in positions + orders), default=None)
    return {
        "status": status,
        "as_of_ms": newest if newest is not None else as_of_ms,
        "positions": positions,
        "orders": orders,
        "truncated": truncated,
        "reason": None,
    }


def project_journal(conn: sqlite3.Connection, *, as_of_ms: int) -> dict[str, Any]:
    """Summarize recent journal rows. Notes stay truncated."""
    if not _table_exists(conn, "assist_journal") or not _table_exists(conn, "assist_real_trade"):
        return {
            "status": "unavailable",
            "as_of_ms": as_of_ms,
            "rows": [],
            "reason": "journal_tables_missing",
        }
    rows = _rows(
        conn,
        """
        SELECT j.entry_order_id, j.grade, j.mistake_tags, j.created_at_ms, j.graded_at_ms,
               r.symbol, r.side, r.net_r_real, r.exit_time_ms, r.status
        FROM assist_journal j
        JOIN assist_real_trade r ON r.entry_order_id = j.entry_order_id
        ORDER BY COALESCE(j.graded_at_ms, j.created_at_ms, r.exit_time_ms, 0) DESC
        LIMIT ?
        """,
        (JOURNAL_LIMIT,),
    )
    newest = None
    summarized = []
    for row in rows:
        stamp = row["graded_at_ms"] or row["created_at_ms"] or row["exit_time_ms"]
        if isinstance(stamp, int) and (newest is None or stamp > newest):
            newest = stamp
        summarized.append(
            {
                "symbol": row["symbol"],
                "side": row["side"],
                "grade": row["grade"],
                "mistake_tags": row["mistake_tags"],
                "net_r_real": row["net_r_real"],
                "status": row["status"],
                "as_of_ms": stamp,
            }
        )
    return {
        "status": "ok",
        "as_of_ms": newest if newest is not None else as_of_ms,
        "rows": summarized,
        "reason": None,
    }
