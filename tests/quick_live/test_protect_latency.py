"""Measure the guard read pass and verified stop restore with injected venue latency."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import VENUE, Book, TClock, World, make_ctx, patch_ledger, seed
from tests.quick_live.support import arm, connect
from tests.quick_live.test_protect_routing import _Spy

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_live import protect_restore
from jarvise_assist.quick_live.guard import LaneWork, _collect_symbols, _load
from jarvise_assist.quick_live.guard_core import REPLACE_STOP
from jarvise_assist.quick_live.protect_core import Checkpoint, ProtectCtx
from jarvise_assist.quick_live.protect_restore import restore_stop

_LATENCY = 0.10
_SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT")


class _ConcurrentHook(_Spy):
    concurrent_reads = True


class _DelayedBinance(FakeBinance):
    def __init__(self) -> None:
        super().__init__()
        self.positions = [
            FuturesPosition(symbol, "BOTH", Decimal("1"), Decimal("100"), Decimal("100"))
            for symbol in _SYMBOLS
        ]

    def _rec(self, name: str, **kwargs: Any) -> None:
        assert kwargs.get("symbol") in _SYMBOLS
        time.sleep(_LATENCY)
        super()._rec(name, **kwargs)

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        return super().position_risk(symbol=symbol)

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        return super().open_orders(symbol=symbol, strict=strict)

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        return super().open_algo_orders(symbol=symbol, strict=strict)

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        return super().user_trades(symbol=symbol, from_id=from_id, limit=limit)


class _DelayedRestore(World):
    def _read(self) -> None:
        time.sleep(_LATENCY)
        super()._read()

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        time.sleep(_LATENCY)
        return super().user_trades(symbol=symbol, from_id=from_id, limit=limit, timeout_s=timeout_s)


class _RestoreReader:
    """One reader per endpoint worker over the same in-memory venue book."""

    def __init__(self, world: World) -> None:
        self._world = world

    def __getattr__(self, name: str) -> Any:
        return getattr(self._world, name)


@pytest.mark.parametrize("count", [2, 5])
def test_fake_binance_detect_and_restore_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    install_socket_guard(monkeypatch)
    book = Book()
    patch_ledger(monkeypatch, book)

    def build(*_args: Any) -> tuple[_DelayedBinance, None]:
        return _DelayedBinance(), None

    restore_work = LaneWork()

    restore_started: dict[ProtectCtx, float] = {}
    checkpoint_elapsed: dict[ProtectCtx, float] = {}
    take_checkpoint = protect_restore.take_checkpoint

    def timed_checkpoint(ctx: ProtectCtx) -> Checkpoint:
        checkpoint = take_checkpoint(ctx)
        checkpoint_elapsed[ctx] = time.monotonic() - restore_started[ctx]
        return checkpoint

    monkeypatch.setattr(protect_restore, "take_checkpoint", timed_checkpoint)

    def restore(index: int) -> float:
        with closing(connect(tmp_path, f"restore-{index}.db")) as conn:
            fp = arm(conn, venue=VENUE).account_fp
            assert fp
            seed(conn, fp, stop="95")
            clock = TClock()
            world = _DelayedRestore(conn, clock, book)
            ctx = make_ctx(conn, fp, world, clock, [], immediate=False)

            def sleep(seconds: float) -> None:
                time.sleep(seconds)
                clock.sleep(seconds)

            ctx.sleep = sleep
            if hasattr(ctx, "read_fan"):  # The same benchmark runs on the sequential parent.
                from jarvise_assist.quick_live.protect_reads import ReadFan

                ctx.read_fan = ReadFan(
                    db_path=str(tmp_path / f"restore-{index}.db"),
                    venue=VENUE,
                    account_fp=fp,
                    factory=lambda *_args: (_RestoreReader(world), None),
                    work=restore_work,
                    cap=12,
                )
            restore_started[ctx] = time.monotonic()
            assert restore_stop(ctx).status == "placed"
            assert world.wire_names() == ["place_algo_stop"]
            return time.monotonic()

    conn = connect(tmp_path, "detect.db")
    work = LaneWork()
    try:
        settings = replace(_load(conn), guard_mode="on", protect=_ConcurrentHook())
        started = time.monotonic()
        outcomes = _collect_symbols(
            str(tmp_path / "detect.db"),
            VENUE,
            "fp",
            _SYMBOLS[:count],
            settings,
            lambda: time.time_ns() // 1_000_000,
            build,
            time.time_ns() // 1_000_000,
            work,
            None,
            conn,
        )
        detected = time.monotonic()
        assert len(outcomes) == count
        assert all(REPLACE_STOP in {action.kind for action in item.actions} for item in outcomes)
        with ThreadPoolExecutor(max_workers=settings.sla.restore_max_parallel) as pool:
            restored = max(pool.map(restore, range(count)))
        # The observation starts when the next read pass starts. Add one default
        # poll interval to represent the stop disappearing just after its prior
        # observation. Restore starts after the whole pass as a conservative
        # approximation of handoff. Detection includes grace and the fresh
        # checkpoint (§3.5.9). Only restoration includes task queue time.
        detect_s = settings.sla.interval_s + detected - started + max(checkpoint_elapsed.values())
        restore_s = settings.sla.interval_s + restored - started
        print(f"{count} symbols: T_detect={detect_s:.3f}s, T_restore={restore_s:.3f}s")
        if count == 2:
            assert detect_s <= settings.sla.sla_detect_s
            assert restore_s <= settings.sla.sla_restore_s
    finally:
        work.shutdown()
        restore_work.shutdown()
        conn.close()
