"""Read-only client ids that unscoped Main ``jv-`` sweeps must leave in place.

Main (`execute.py`, `watch.py`) imports this module only. It does not import
``quick_live.repo`` or ``quick_live.ledger``. The read is SELECT on the
caller's connection: no lease, no write, no ``BEGIN IMMEDIATE``, no network.

An attempt is terminal exactly when ``assist_quick_attempt`` says so: the
schema CHECK pairs ``state = 'TERMINAL'`` with a non-null ``terminal_outcome``.
Every other stored state (including ``PLANNED``, ``ABORTED``, and
``WRITTEN_OFF``) is non-terminal and stays exempt. That is the column's own
rule, not a second list of busy states.

``assist_quick_order_ref`` has no client id. A ref on the sweep symbol
contributes the client ids of its attempt when that attempt is non-terminal.
A ref whose attempt row is missing is bad data.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from jarvise_assist.quick_live.settings_inert import inert_text, parse_stored_inert

# Column domain of assist_quick_attempt.state (db.py CHECK). Unknown text is
# bad data. Exemption itself is "not TERMINAL", matching the outcome CHECK.
_ATTEMPT_STATES = frozenset(
    {
        "PLANNED",
        "RECORDED",
        "SENT",
        "ACCEPTED_NOT_TERMINAL",
        "TERMINAL",
        "UNKNOWN_HELD",
        "ABORTED",
        "WRITTEN_OFF",
    }
)
_OUTCOMES = frozenset({"FILLED", "CANCELED", "EXPIRED", "REJECTED"})
_TERMINAL_STATE = "TERMINAL"
_SETTING_KEY = "quick_main_sweep_exempt"
_OFF = "off"

_ATTEMPT_SQL = """
SELECT client_order_id, target_client_order_id, state, terminal_outcome
FROM assist_quick_attempt
WHERE UPPER(symbol) = ?
"""
_REF_SQL = """
SELECT a.client_order_id, a.target_client_order_id, a.state, a.terminal_outcome
FROM assist_quick_order_ref AS r
LEFT JOIN assist_quick_attempt AS a ON a.attempt_id = r.attempt_id
WHERE UPPER(r.symbol) = ?
"""


class QuickSweepReadError(Exception):
    """The exempt-id read failed. The message is the cause class name only."""

    def __init__(self, cause_type: str) -> None:
        if type(cause_type) is not str or not cause_type.isidentifier():
            cause_type = "Exception"
        super().__init__(cause_type)
        self.cause_type = cause_type


def quick_sweep_exempt_ids(conn: sqlite3.Connection, *, symbol: str) -> frozenset[str]:
    """Client ids of non-terminal Quick attempts that this symbol's sweep skips.

    Empty when the setting is off (attempt and order-ref tables are not read)
    or when no non-terminal row owns an id on ``symbol``. Raises
    ``QuickSweepReadError`` on a sqlite error, a missing table, or bad data.
    """
    try:
        return _exempt_ids(conn, symbol=symbol)
    except QuickSweepReadError:
        raise
    except Exception as exc:
        raise QuickSweepReadError(type(exc).__name__) from None


def without_exempt_ids(client_ids: Iterable[str], exempt: frozenset[str]) -> tuple[str, ...]:
    """Drop exempt client ids. Order is kept.

    An empty exempt set returns the same sequence, so cancelling the result
    issues the same calls as cancelling ``client_ids`` with no filter.
    """
    ids = tuple(client_ids)
    if not exempt:
        return ids
    return tuple(cid for cid in ids if cid not in exempt)


def _exempt_ids(conn: sqlite3.Connection, *, symbol: str) -> frozenset[str]:
    symbol_s = _symbol(symbol)
    if _setting_off(conn):
        return frozenset()
    found: set[str] = set()
    for row in conn.execute(_ATTEMPT_SQL, (symbol_s,)):
        _collect(found, row)
    for row in conn.execute(_REF_SQL, (symbol_s,)):
        if row[2] is None:
            raise ValueError("order_ref")
        _collect(found, row)
    return frozenset(found)


def _setting_off(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT value FROM assist_quick_inert_setting WHERE key = ?",
        (_SETTING_KEY,),
    ).fetchone()
    if row is None:
        mode = inert_text(_SETTING_KEY)
    else:
        parsed = parse_stored_inert(_SETTING_KEY, row[0])
        if type(parsed) is not str:
            raise ValueError("setting")
        mode = parsed
    if mode == _OFF:
        return True
    if mode != "on":
        raise ValueError("setting")
    return False


def _symbol(symbol: object) -> str:
    if type(symbol) is not str:
        raise TypeError("symbol")
    text = symbol.strip().upper()
    if text == "":
        raise ValueError("symbol")
    return text


def _collect(found: set[str], row: sqlite3.Row) -> None:
    keep = _non_terminal(row[2], row[3])
    client = _client_id(row[0])
    target = None if row[1] is None else _client_id(row[1])
    if not keep:
        return
    found.add(client)
    if target is not None:
        found.add(target)


def _non_terminal(state: object, outcome: object) -> bool:
    if type(state) is not str or state not in _ATTEMPT_STATES:
        raise ValueError("state")
    if outcome is not None and (type(outcome) is not str or outcome not in _OUTCOMES):
        raise ValueError("outcome")
    terminal = state == _TERMINAL_STATE
    if terminal != (outcome is not None):
        raise ValueError("terminal")
    return not terminal


def _client_id(value: object) -> str:
    if type(value) is not str or value == "" or value != value.strip():
        raise ValueError("client_order_id")
    return value
