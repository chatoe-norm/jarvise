"""Read-only Quick portfolio and order projection from committed SQLite rows.

This module never imports ``quick_live``, never opens a signed exchange
client, and never runs reconcile. Missing tables are ``unavailable``, which
is distinct from a committed flat book with no working orders.
"""

from __future__ import annotations

import sqlite3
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
WORKING_ATTEMPT_STATES = frozenset({"PLANNED", "RECORDED", "SENT", "ACCEPTED_NOT_TERMINAL", "UNKNOWN_HELD"})
JOURNAL_LIMIT = 8
ROW_LIMIT = 25


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn.row_factory = sqlite3.Row
    return [dict(row) for row in conn.execute(sql, params)]


def project_quick_book(conn: sqlite3.Connection, *, as_of_ms: int) -> dict[str, Any]:
    """Project committed Quick intents, working orders, and recorded stop coverage."""
    needed = ("assist_quick_intent", "assist_quick_intent_plan")
    if not all(_table_exists(conn, name) for name in needed):
        return {
            "status": "unavailable",
            "as_of_ms": as_of_ms,
            "positions": [],
            "orders": [],
            "reason": "quick_tables_missing",
        }

    intents = _rows(
        conn,
        """
        SELECT i.intent_id, i.symbol, i.state, i.position_flat, i.updated_at_ms, i.venue,
               p.side, p.planned_qty, p.planned_risk_u
        FROM assist_quick_intent i
        LEFT JOIN assist_quick_intent_plan p ON p.intent_id = i.intent_id
        WHERE i.state IN ({states})
        ORDER BY i.updated_at_ms DESC
        LIMIT ?
        """.format(states=",".join("?" for _ in OPEN_INTENT_STATES)),
        (*sorted(OPEN_INTENT_STATES), ROW_LIMIT),
    )

    watch_qty: dict[str, float] = {}
    if _table_exists(conn, "assist_watch_position"):
        for row in _rows(
            conn,
            "SELECT symbol, qty FROM assist_watch_position WHERE closed_at_ms IS NULL",
        ):
            watch_qty[str(row["symbol"])] = float(row["qty"] or 0)

    stops: dict[tuple[str, str], dict[str, Any]] = {}
    if _table_exists(conn, "assist_exchange_stop"):
        for row in _rows(
            conn,
            """
            SELECT symbol, position_side, observed_at_ms, stop_price, covered_qty, position_qty
            FROM assist_exchange_stop
            ORDER BY observed_at_ms DESC
            """,
        ):
            key = (str(row["symbol"]).upper(), str(row["position_side"] or "").upper())
            stops.setdefault(key, row)

    positions: list[dict[str, Any]] = []
    for intent in intents:
        symbol = str(intent["symbol"])
        side = str(intent["side"] or "").lower()
        recorded = stops.get((symbol.upper(), side.upper())) or stops.get((symbol.upper(), "BOTH"))
        mixed = abs(watch_qty.get(symbol, 0.0)) > 0
        stop_price = None if recorded is None else recorded.get("stop_price")
        entry = None
        be_recorded = False
        if _table_exists(conn, "assist_quick_trade"):
            trade = conn.execute(
                """
                SELECT entry_avg, planned_stop FROM assist_quick_trade
                WHERE symbol=? AND status='open' ORDER BY updated_at_ms DESC LIMIT 1
                """,
                (symbol,),
            ).fetchone()
            if trade is not None:
                entry = trade[0]
                if stop_price is None:
                    stop_price = trade[1]
        if entry is not None and stop_price is not None and side in {"long", "short"}:
            be_recorded = (side == "long" and float(stop_price) >= float(entry)) or (
                side == "short" and float(stop_price) <= float(entry)
            )
        positions.append(
            {
                "intent_id": intent["intent_id"],
                "symbol": symbol,
                "side": side or None,
                "state": intent["state"],
                "planned_qty": intent["planned_qty"],
                "updated_at_ms": intent["updated_at_ms"],
                "mixed": mixed,
                "recorded_stop": stop_price,
                "recorded_covered_qty": None if recorded is None else recorded.get("covered_qty"),
                "recorded_position_qty": None if recorded is None else recorded.get("position_qty"),
                "be_recorded": be_recorded,
                "coverage_claim": "recorded_only",
            }
        )

    orders: list[dict[str, Any]] = []
    if _table_exists(conn, "assist_quick_attempt"):
        orders = _rows(
            conn,
            """
            SELECT attempt_id, intent_id, symbol, leg, state, planned_slot, updated_at_ms
            FROM assist_quick_attempt
            WHERE state IN ({states})
            ORDER BY updated_at_ms DESC
            LIMIT ?
            """.format(states=",".join("?" for _ in WORKING_ATTEMPT_STATES)),
            (*sorted(WORKING_ATTEMPT_STATES), ROW_LIMIT),
        )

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
