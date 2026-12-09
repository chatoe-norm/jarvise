"""Symbols the feed may read. No network."""

from __future__ import annotations

import sqlite3

from jarvise_assist.quick_live.ledger import LedgerSettings, load_ledger_settings, tracked_symbols


def ledger_settings_defaults() -> LedgerSettings:
    """Registry ledger settings. Does not read the override table."""
    return load_ledger_settings(None)


def armed_rows(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str,
    settings: LedgerSettings | None = None,
    *,
    now_ms: int,
) -> tuple[str, ...]:
    """Tracked symbols that also have an identity stamp.

    A tracked intent with no stamp is not armed. The feed then makes no
    reader call. ``repair_ledger`` itself still reads every tracked symbol,
    stamped or not, once a pass runs. This function does not touch the network.
    """
    tracked = {name.upper() for name in tracked_symbols(conn, venue, account_fp, settings, now_ms=now_ms)}
    rows = conn.execute(
        """
        SELECT DISTINCT symbol FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol IS NOT NULL
        """,
        (venue, account_fp),
    ).fetchall()
    stamped = {str(row["symbol"]).upper() for row in rows if row["symbol"] is not None}
    return tuple(sorted(tracked & stamped))
