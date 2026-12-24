"""Symbols the feed may read. No network."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from jarvise_assist.quick_live.ledger import (
    LedgerSettings,
    build_ledger_settings,
    load_ledger_settings,
    tracked_symbols,
)


def ledger_settings_defaults() -> LedgerSettings:
    """Registry ledger settings. Does not read the override table."""
    return load_ledger_settings(None)


def ledger_settings_from_valid_overrides(overrides: Mapping[str, str]) -> LedgerSettings:
    """Registry defaults merged with override text that already parsed.

    The caller drops rows ``parse_stored_inert`` rejects. A ledger invariant
    still raises ``ValueError``. ``armed_rows`` with no settings is unchanged.
    """
    return build_ledger_settings(overrides)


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
    cleaned = conn.execute(
        """
        SELECT DISTINCT symbol FROM assist_quick_intent
        WHERE venue=? AND account_fp=? AND origin='quick' AND state='CLEANED'
        """,
        (venue, account_fp),
    ).fetchall()
    tracked.update(str(row["symbol"]).upper() for row in cleaned if row["symbol"] is not None)
    rows = conn.execute(
        """
        SELECT DISTINCT symbol FROM assist_quick_identity
        WHERE venue=? AND account_fp=? AND symbol IS NOT NULL
        """,
        (venue, account_fp),
    ).fetchall()
    stamped = {str(row["symbol"]).upper() for row in rows if row["symbol"] is not None}
    return tuple(sorted(tracked & stamped))
