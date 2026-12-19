"""Restart-safe ladder through the real protection dispatcher and a fake venue book."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import TClock, make_ctx
from tests.quick_live.test_protect_ledger import (
    LEDGER_INTENT,
    MONO,
    SYMBOL,
    VENUE,
    WALL,
    LedgerWorld,
    _ingest,
    _setup,
)

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live.guard_core import RESUME, GuardAction
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_pool import choose_task, run_task
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.repo import set_intent_state

PREVIEW = '{"stop": "95", "entry": "100", "cfg": {"quick_tp1_r": "1", "quick_tp1_close_pct": "50"}}'


class _BookWithTargets(LedgerWorld):
    def __init__(self, conn: Any, clock: TClock, exchange: Any, fake: FakeBinance) -> None:
        super().__init__(conn, clock, exchange)
        self.fake = fake

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        assert symbol == SYMBOL
        return self.fake.position_risk(symbol=symbol)

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        assert symbol == SYMBOL
        return self.fake.user_trades(symbol=symbol, from_id=from_id, limit=limit)

    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
        dispatch: Any = None,
    ) -> dict[str, Any]:
        try:
            result = super().place_algo_stop(
                symbol=symbol,
                side=side,
                qty=qty,
                trigger=trigger,
                order_type=order_type,
                client_id=client_id,
                dispatch=dispatch,
            )
        finally:
            # The book shows the type that was sent, even when the answer is lost.
            for item in self.algos:
                if item["clientAlgoId"] == client_id:
                    item["orderType"] = order_type
        row = next(item for item in self.algos if item["clientAlgoId"] == client_id)
        return {**result, "algoId": row["algoId"], "algoStatus": "NEW"}


def test_restored_ladder_resumes_after_restart_without_duplicate_take_profits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_socket_guard(monkeypatch)
    conn, fp, exchange = _setup(tmp_path, "ladder-restart.db", generation=0, entry_qty="0.1")
    try:
        assert _ingest(conn, fp, exchange).ok
        # The confirmed plan: entry 100, stop 95 (1R = 5), frozen TP1 1R for 50%.
        conn.execute(
            "UPDATE assist_exec_intent SET preview_json=? WHERE id=?",
            (PREVIEW, LEDGER_INTENT),
        )
        conn.commit()
        set_intent_state(
            conn,
            intent_id=LEDGER_INTENT,
            venue=VENUE,
            account_fp=fp,
            symbol=SYMBOL,
            state="OPEN",
            position_flat=False,
            now_ms=WALL,
        )
        fake = FakeBinance()
        fake.trades = exchange.trades
        fake.positions = [
            FuturesPosition(SYMBOL, "BOTH", Decimal("0.1"), Decimal("100"), Decimal("100"), WALL)
        ]
        clock = TClock(wall=WALL, mono=MONO)
        world = _BookWithTargets(conn, clock, exchange, fake)
        texts: list[str] = []
        ctx = make_ctx(conn, fp, world, clock, texts, intent_id=LEDGER_INTENT)
        assert restore_stop(ctx).status == "placed"
        actions = (GuardAction(RESUME, SYMBOL, "covered", LEDGER_INTENT),)

        def protection_pass() -> None:
            # Every task gets a new context and reloads the stored state.
            fresh = make_ctx(conn, fp, world, clock, texts, intent_id=LEDGER_INTENT)
            task = choose_task(conn, VENUE, fp, SYMBOL, actions)
            assert task is not None
            run_task(fresh, task.kind)

        protection_pass()
        targets = {
            (Decimal(str(row["triggerPrice"])), Decimal(str(row["quantity"])))
            for row in world.algos
            if row["orderType"] == "TAKE_PROFIT_MARKET"
        }
        assert targets == {(Decimal("105"), Decimal("0.05")), (Decimal("110"), Decimal("0.05"))}
        assert all(row["reduceOnly"] and not row.get("closePosition") for row in world.algos)
        sent = list(world.wire)
        clock.sleep(10)
        # Nothing moved: the read pass starts no ladder task (database check only).
        assert choose_task(conn, VENUE, fp, SYMBOL, actions) is None
        # A restart that runs the ladder anyway re-derives everything from the
        # attempt rows and the book and sends nothing.
        assert run_ladder(make_ctx(conn, fp, world, clock, texts, intent_id=LEDGER_INTENT)).status == "done"
        assert world.wire == sent
    finally:
        conn.close()
