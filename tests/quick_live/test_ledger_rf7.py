"""RF7 regressions. Each test fails when its repro is reverted."""

from __future__ import annotations

import json
from pathlib import Path

from tests.quick_live.test_ledger import MONO, VENUE, WALL, _account
from tests.quick_live.test_ledger_matrix import _admit, _deal, _plans
from tests.quick_live.test_ledger_rf6 import _clash_entry, _closed_flat

from jarvise_assist.quick_live.ledger import project, repair_ledger

_ACK = WALL + 1_000
_SETTLE_MS = 300_000


def _flat_ops(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT detail_json FROM assist_quick_event
        WHERE kind='generation_flat'
        ORDER BY id
        """
    ).fetchall()
    found: list[str] = []
    for row in rows:
        detail = json.loads(str(row["detail_json"]))
        op = detail.get("op")
        found.append("flat_seen" if op is None else str(op))
    return found


def test_ref_conflict_blocks_the_account_after_the_settle_window(tmp_path: Path) -> None:
    """Codex r11 MEDIUM. Settlement does not retire an active ref conflict.

    Admit BTC, enter, flatten, and clear. A later ref conflict still refuses
    ETH after ``ledflat``, and the retry stays refused.
    """
    conn, fp = _account(tmp_path)
    try:
        book, _epoch = _closed_flat(conn, fp)
        _clash_entry(conn, fp)
        repaired = repair_ledger(
            conn,
            venue=VENUE,
            account_fp=fp,
            symbols=("BTCUSDT",),
            reader=book,
            now_ms=_ACK,
        )
        assert repaired.reason == "position_mismatch"
        assert "losses_complete" not in _flat_ops(conn)
        seen = conn.execute(
            """
            SELECT created_at_ms FROM assist_quick_event
            WHERE kind='generation_flat'
            ORDER BY id DESC
            LIMIT 1
            """
        ).fetchone()
        assert seen is not None
        later = int(seen["created_at_ms"]) + _SETTLE_MS
        eth = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth",
            proposal=_deal("intent-eth", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert eth.reason == "position_mismatch"
        assert eth.ok is False
        assert _plans(conn, "ETHUSDT") == 0
        assert "losses_complete" not in _flat_ops(conn)
        retry = _admit(
            conn,
            book,
            fp,
            symbol="ETHUSDT",
            holder="entry-eth-2",
            proposal=_deal("intent-eth-2", cap="100"),
            wall=later,
            mono=MONO + _SETTLE_MS,
        )
        assert retry.reason == "position_mismatch"
        assert retry.ok is False
        assert _plans(conn, "ETHUSDT") == 0
        owned = next(
            item
            for item in project(conn, VENUE, fp, None, now_ms=later).intents
            if item.intent_id == "intent-1"
        )
        assert owned.ref_conflict
        assert owned.contradicted
    finally:
        conn.close()
