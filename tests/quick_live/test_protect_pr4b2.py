"""PR-4b2: concurrent symbol reads, the production dry-run checkpoint, the residual fallback.

Fake only. Temp SQLite, a scripted fake venue, no socket, no key, no real order.
The ledger's database step is patched the way the other protect tests patch it
(``patch_ledger``); the reads are production code.
"""

from __future__ import annotations

import dataclasses
import threading
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import (
    INTENT,
    PAPER,
    SYMBOL,
    Book,
    TClock,
    World,
    core_settings,
    patch_ledger,
    seed,
)
from tests.quick_live.support import arm, connect

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live import protect_paper
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.client import PaperAdapter
from jarvise_assist.quick_live.guard import LaneWork
from jarvise_assist.quick_live.ledger import LedgerResult, load_ledger_settings
from jarvise_assist.quick_live.protect_core import ProtectCtx, load_protect_settings
from jarvise_assist.quick_live.protect_gate import ROUTE_PAPER, WriteRoute
from jarvise_assist.quick_live.protect_ingest import SymbolRead, read_symbol
from jarvise_assist.quick_live.protect_paper import (
    PaperReads,
    paper_reads_from_db,
    run_dryrun_checkpoint,
)
from jarvise_assist.quick_live.protect_pool import TASK_PAPER, ProtectHooks, Task
from jarvise_assist.quick_live.protect_reads import ReadFan
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.repo import set_intent_state

PAPER_VENUE = "paper"


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def _db_file(conn: Any) -> str:
    return str(Path(conn.execute("PRAGMA database_list").fetchone()["file"]))


# --- concurrent reads ----------------------------------------------------------


class _Proxy:
    """One reader per call over the shared fake world. ``gated`` readers meet at a barrier."""

    def __init__(
        self,
        world: World,
        log: list[tuple[str, int]],
        barrier: threading.Barrier | None,
        *,
        fail: str | None = None,
        stall: threading.Event | None = None,
    ) -> None:
        self._world = world
        self._log = log
        self._barrier = barrier
        self._fail = fail
        self._stall = stall

    def _gate(self, name: str) -> None:
        self._log.append((name, threading.get_ident()))
        if self._barrier is not None and name != "user_trades":
            self._barrier.wait(timeout=3)
        if self._stall is not None and name == "position_risk":
            self._stall.wait(timeout=10)
        if self._fail == name:
            raise OSError(name)

    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> Any:
        self._gate("position_risk")
        return self._world.position_risk(symbol=symbol, timeout_s=timeout_s)

    def open_orders(self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3) -> Any:
        self._gate("open_orders")
        return self._world.open_orders(symbol=symbol, strict=strict, timeout_s=timeout_s)

    def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3) -> Any:
        self._gate("open_algo_orders")
        return self._world.open_algo_orders(symbol=symbol, strict=strict, timeout_s=timeout_s)

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> Any:
        self._gate("user_trades")
        return self._world.user_trades(symbol=symbol, from_id=from_id, limit=limit, timeout_s=timeout_s)

    def server_time_ms(self) -> int:
        return self._world.server_time_ms()

    def close(self) -> None:
        return None


class ReadRig:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, workers: int = 16, cap: int = 16
    ) -> None:
        self.conn = connect(tmp_path, "reads.db")
        self.fp = str(arm(self.conn, venue="demo").account_fp)
        self.clock = TClock()
        self.book = Book("1")
        self.world = World(self.conn, self.clock, self.book)
        self.log: list[tuple[str, int]] = []
        self.barrier: threading.Barrier | None = threading.Barrier(3)
        self.fail: str | None = None
        self.stall: threading.Event | None = None
        self.builds = 0
        self.work = LaneWork(workers=workers)
        self.cap = cap
        del monkeypatch

    def factory(self, _venue: str, _conn: Any, _fp: str) -> tuple[Any, str | None]:
        self.builds += 1
        return _Proxy(self.world, self.log, self.barrier, fail=self.fail, stall=self.stall), None

    def fan(self) -> ReadFan:
        return ReadFan(
            db_path=_db_file(self.conn),
            venue="demo",
            account_fp=self.fp,
            factory=self.factory,
            work=self.work,
            cap=self.cap,
        )

    def read(self, **overrides: Any) -> Any:
        settings = dataclasses.replace(load_protect_settings(self.conn), **overrides)
        return read_symbol(
            self.conn,
            _Proxy(self.world, self.log, None, fail=self.fail),
            venue="demo",
            account_fp=self.fp,
            symbol=SYMBOL,
            settings=settings,
            ledger_settings=load_ledger_settings(self.conn),
            clock=lambda: int(time.monotonic() * 1000),
            now_ms=self.clock.wall_ms(),
            fan=self.fan(),
        )

    def close(self) -> None:
        self.work.shutdown()
        self.conn.close()


@pytest.fixture
def reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = ReadRig(tmp_path, monkeypatch)
    yield made
    made.close()


def test_position_and_books_overlap_before_the_first_trade_page(reads: ReadRig) -> None:
    got = reads.read()
    assert isinstance(got, SymbolRead), got
    base, trades = reads.log[:-1], reads.log[-1]
    assert {name for name, _tid in base} == {"position_risk", "open_orders", "open_algo_orders"}
    worker_threads = {tid for _name, tid in base}
    assert len(worker_threads) == 3
    assert threading.get_ident() not in worker_threads
    assert trades == ("user_trades", threading.get_ident())
    assert reads.builds == 3


@pytest.mark.parametrize("fail_trade_read", [False, True])
def test_guard_pass_reads_its_first_trade_page_after_the_position_fan(
    reads: ReadRig, fail_trade_read: bool
) -> None:
    from jarvise_assist.quick_live.guard import _load, _read_symbol

    outcome = _read_symbol(
        reads.conn,
        _Proxy(reads.world, reads.log, None, fail="user_trades" if fail_trade_read else None),
        "demo",
        reads.fp,
        SYMBOL,
        _load(reads.conn),
        None,
        reads.clock.wall_ms(),
        reads.clock.wall_ms(),
        reads.fan(),
    )
    assert outcome.failed is fail_trade_read
    assert reads.log[-1] == ("user_trades", threading.get_ident())
    assert {name for name, _tid in reads.log[:-1]} == {"position_risk", "open_orders", "open_algo_orders"}


def test_continuation_trade_pages_stay_serial_on_the_caller_thread(reads: ReadRig) -> None:
    row = {"id": 11, "qty": "0.5", "orderId": "7", "time": 1, "symbol": SYMBOL}
    reads.world.trade_script = [[row], []]
    got = reads.read(trades_page_limit=1)
    assert isinstance(got, SymbolRead), got
    pages = [tid for name, tid in reads.log if name == "user_trades"]
    # Both pages are read after the fan, on the caller thread.
    assert pages == [threading.get_ident()] * 2
    assert [call[0] for call in reads.world.trade_calls][-1] == 12


@pytest.mark.parametrize(
    ("failing", "reason"),
    [
        ("position_risk", "read_failed"),
        ("open_orders", "read_failed"),
        ("open_algo_orders", "read_failed"),
        ("user_trades", "trade_read_failed"),
    ],
)
def test_any_failed_read_fails_the_whole_symbol_closed(reads: ReadRig, failing: str, reason: str) -> None:
    reads.fail = failing
    got = reads.read()
    assert isinstance(got, LedgerResult)
    assert got.ok is False
    assert got.reason == reason


def test_a_read_that_misses_the_budget_is_abandoned_and_fails_closed(reads: ReadRig) -> None:
    reads.barrier = None
    reads.stall = threading.Event()
    started = time.monotonic()
    got = reads.read(symbol_budget_s=1)
    reads.stall.set()
    assert isinstance(got, LedgerResult)
    assert got.reason in {"read_budget", "trade_budget"}
    # The caller did not wait for the stuck read: it came back at the budget.
    assert time.monotonic() - started < 5


def test_a_full_read_pool_refuses_the_read_it_cannot_start_and_does_not_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = ReadRig(tmp_path, monkeypatch, workers=2, cap=2)
    try:
        made.barrier = None
        got = made.read()
        # Two reads fit, the third is refused at submit: not read, so not proven.
        assert isinstance(got, LedgerResult)
        assert got.ok is False
    finally:
        made.close()


# --- production dry-run checkpoint ---------------------------------------------


class PaperRig:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.conn = connect(tmp_path, "paper.db")
        self.fp = str(arm(self.conn, venue=PAPER_VENUE).account_fp)
        self.clock = TClock()
        self.book = Book("1")
        self.world = World(self.conn, self.clock, self.book)
        patch_ledger(monkeypatch, self.book)
        # The stamped paper trade: preview with its stop, the identity stamp, the intent row.
        self.conn.execute(
            """
            INSERT INTO assist_exec_intent (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
            VALUES (?, 'entry', ?, 'long', '{"stop": "95"}', 1, 2, 'confirmed')
            """,
            (INTENT, SYMBOL),
        )
        self.conn.execute(
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
                credential_era, origin, cfg_version, position_gen, audit_degraded, symbol, stamped_at_ms
            ) VALUES (?, ?, ?, 't', 'r', 'tk', 'rk', 0, 'quick', 1, 0, 0, ?, 777)
            """,
            (INTENT, PAPER_VENUE, self.fp, SYMBOL),
        )
        self.conn.commit()
        set_intent_state(
            self.conn,
            intent_id=INTENT,
            venue=PAPER_VENUE,
            account_fp=self.fp,
            symbol=SYMBOL,
            state="OPEN",
            position_flat=False,
            now_ms=1,
        )
        # The ledger projection of that paper trade: one long, bot quantity 1.
        monkeypatch.setattr(
            protect_paper,
            "project",
            lambda *_a, **_k: SimpleNamespace(
                open_qty=lambda _symbol: Decimal("1"),
                intents=[SimpleNamespace(symbol=SYMBOL, phase="OPEN", side="long")],
            ),
        )
        self.texts: list[str] = []
        self.build = paper_reads_from_db(
            mark_source=lambda _symbol: Decimal("100"),
            filters_source=lambda _symbol: SymbolFilters(
                step_size=Decimal("0.001"),
                min_qty=Decimal("0.001"),
                min_notional=Decimal("5"),
                tick_size=Decimal("0.1"),
            ),
            clock_ms=self.clock.wall_ms,
        )
        self.reads: PaperReads = self.build(self.conn, self.fp)

    def ctx(self, *, route: WriteRoute = PAPER, writer: Any = None, venue: str = PAPER_VENUE) -> ProtectCtx:
        def sender(text: str, **_kw: Any) -> int:
            self.texts.append(text)
            return 1

        return ProtectCtx(
            conn=self.conn,
            reader=self.reads,
            writer=writer if writer is not None else PaperAdapter(self.reads),
            route=route,
            venue=venue,
            account_fp=self.fp,
            symbol=SYMBOL,
            intent_id=INTENT,
            settings=load_protect_settings(self.conn),
            core=core_settings(),
            alerts=Alerter(sender),
            wall_ms=self.clock.wall_ms,
            mono_ms=self.clock.mono_ms,
            sleep=self.clock.sleep,
            immediate=True,
        )

    def close(self) -> None:
        self.conn.close()


@pytest.fixture
def paper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = PaperRig(tmp_path, monkeypatch)
    yield made
    made.close()


def _no_signed_adapter(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from jarvise_assist.quick_live import client

    built: list[str] = []

    def refuse(self: Any, *_a: Any, **_k: Any) -> None:
        built.append("BinanceAdapter")
        raise AssertionError("a signed adapter was constructed on the dry-run path")

    monkeypatch.setattr(client.BinanceAdapter, "__init__", refuse)
    return built


def test_dry_run_stores_the_paper_stop_then_finds_it_covering(
    paper: PaperRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _no_signed_adapter(monkeypatch)
    first = run_dryrun_checkpoint(paper.ctx())
    # No stop was stored: the stop is computed, stored as a paper event and read back.
    assert (first.status, first.detail) == ("dry_run", "verified")
    stored = paper.reads.open_algo_orders(symbol=SYMBOL)
    assert len(stored) == 1
    assert stored[0]["orderType"] == "STOP_MARKET" and stored[0]["side"] == "SELL"
    assert stored[0]["reduceOnly"] is True and stored[0]["closePosition"] is False
    assert Decimal(stored[0]["triggerPrice"]) == Decimal("95")
    assert Decimal(stored[0]["quantity"]) == Decimal("1")
    # The next checkpoint reads that stored stop as cover and writes nothing more.
    second = run_dryrun_checkpoint(paper.ctx())
    assert second.status == "covered"
    assert len(paper.reads.open_algo_orders(symbol=SYMBOL)) == 1
    # No order attempt row exists for a simulated stop, and no signed adapter was built.
    rows = paper.conn.execute("SELECT COUNT(*) AS n FROM assist_quick_attempt").fetchone()
    assert rows["n"] == 0
    assert built == []


def test_dry_run_refuses_a_non_paper_venue_route_or_adapter(paper: PaperRig) -> None:
    assert run_dryrun_checkpoint(paper.ctx(venue="demo")).status == "venue"
    assert run_dryrun_checkpoint(paper.ctx(route=WriteRoute("none", "dryrun_no_exchange"))).status == "route"
    assert run_dryrun_checkpoint(paper.ctx(writer=paper.world)).status == "paper_needs_paper_adapter"
    assert paper.reads.open_algo_orders(symbol=SYMBOL) == []


def test_dry_run_without_a_mark_is_an_incomplete_checkpoint_and_stores_nothing(
    paper: PaperRig,
) -> None:
    paper.reads = paper_reads_from_db(clock_ms=paper.clock.wall_ms)(paper.conn, paper.fp)
    result = run_dryrun_checkpoint(paper.ctx())
    assert result.status == "incomplete"
    row = paper.conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_event WHERE kind='paper_stop'"
    ).fetchone()
    assert row["n"] == 0


def test_the_hook_runs_a_paper_task_with_no_signed_writer_or_exchange_reader(
    paper: PaperRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = _no_signed_adapter(monkeypatch)
    signed: list[tuple[Any, ...]] = []
    jobs: list[Any] = []
    hooks = ProtectHooks(
        db_path=_db_file(paper.conn),
        reader_factory=lambda *_a: pytest.fail("the exchange reader factory was used for paper"),
        writer_factory=lambda *a: signed.append(a) or (None, "signed"),
        route=lambda _g, _v: WriteRoute(ROUTE_PAPER, "dryrun"),
        paper_reads=paper.build,
        alerts=Alerter(lambda _text, **_kw: 1),
        runner=jobs.append,
    )
    task = Task(TASK_PAPER, PAPER_VENUE, paper.fp, SYMBOL, INTENT, immediate=True)
    assert hooks.execute(task) == "dry_run"
    assert hooks.execute(task) == "covered"
    assert signed == [] and built == []
    # The read pass hands a paper symbol over through its own entry, paper venue only.
    assert hooks.on_paper_symbol(paper.conn, PAPER_VENUE, paper.fp, SYMBOL, 1) == "started"
    assert hooks.on_paper_symbol(paper.conn, "demo", paper.fp, SYMBOL, 1) == "none"
    assert len(jobs) == 1


def test_the_production_hook_is_built_with_a_dry_run_read_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import monitor as monitor_mod
    from jarvise_assist.quick_live.monitor import start_quick_monitor

    monkeypatch.setattr(monitor_mod, "_CURRENT", None)
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    on = start_quick_monitor(db_path=tmp_path / "on.db", factory=lambda *_a: (None, "x"), start_thread=False)
    assert on is not None and isinstance(on.protect, ProtectHooks)
    assert on.protect._paper_reads is not None
    # An injected factory may share a reader, so only the default factory fans out.
    assert on.protect.concurrent_reads is False


def test_the_dry_run_module_builds_no_signed_adapter() -> None:
    source = Path(protect_paper.__file__).read_text(encoding="utf-8")
    for banned in ("BinanceAdapter", "default_writer_factory", "QuickTransport", "_auth_from_env"):
        assert banned not in source.replace("builds no signed adapter", "")


# --- residual fallback ---------------------------------------------------------


class _StepWorld(World):
    """Filters whose minimum drops after the first ask: the stop sizing sees a min of
    0.01, the close that follows sees 0.001. Everything else is the plain fake venue."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.filter_calls = 0

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        del symbol
        self.filter_calls += 1
        floor = Decimal("0.01") if self.filter_calls == 1 else Decimal("0.001")
        return SymbolFilters(
            step_size=Decimal("0.001"), min_qty=floor, min_notional=Decimal("5"), tick_size=Decimal("0.1")
        )


class ResidualRig:
    def __init__(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, bot: str, step_world: bool = False
    ) -> None:
        from tests.quick_live.protect_world import make_ctx

        self.conn = connect(tmp_path, "residual.db")
        self.fp = str(arm(self.conn, venue="demo").account_fp)
        seed(self.conn, self.fp)
        self.clock = TClock()
        self.book = Book(bot)
        world_cls = _StepWorld if step_world else World
        self.world = world_cls(self.conn, self.clock, self.book)
        self.world.position = Decimal(bot)
        patch_ledger(monkeypatch, self.book)
        self.texts: list[str] = []
        self.ctx = make_ctx(self.conn, self.fp, self.world, self.clock, self.texts)

    def close(self) -> None:
        self.conn.close()


def _residual_texts(texts: list[str]) -> list[str]:
    return [text for text in texts if "ต่ำกว่าขั้นต่ำ" in text]


class _SameFiltersWorld(World):
    """Real, identical filters on every ask (min 0.001, step 0.001); counts the asks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.asked: list[SymbolFilters] = []

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        found = super().symbol_filters(symbol)
        self.asked.append(found)
        return found


def _exact_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, owner: str = "0") -> ResidualRig:
    made = ResidualRig(tmp_path, monkeypatch, bot="0.0004")
    # Same filters on both asks: the stop sizing and the close see min 0.001, so 0.0004 is dust to both.
    world = _SameFiltersWorld(made.conn, made.clock, made.book)
    world.position = Decimal("0.0004") + Decimal(owner)
    from tests.quick_live.protect_world import make_ctx

    made.world = world
    made.ctx = make_ctx(made.conn, made.fp, world, made.clock, made.texts)
    return made


def test_an_exact_tiny_residual_is_sent_reduce_only_and_proven_on_an_accepting_venue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _exact_rig(tmp_path, monkeypatch)
    try:
        result = restore_stop(made.ctx)
        assert result.status == "closed"
        # One cached ask serves the stop sizing and the close, and the residual is below
        # both the minimum and the step.
        assert len(made.world.asked) == 1
        assert all(item == made.world.asked[0] for item in made.world.asked)
        assert Decimal("0.0004") < made.world.asked[0].min_qty
        # The exact bot residual: not rounded up to the step or the minimum.
        assert made.world.wire_names() == ["market_order"]
        info = made.world.wire[0][1]
        assert info["qty"] == Decimal("0.0004")
        assert info["reduce_only"] is True and info["side"] == "SELL"
        assert "close_position" not in info
        # Proof is a fresh checkpoint with a zero residual, not the order answer.
        assert made.world.position == Decimal("0")
        assert _residual_texts(made.texts) == []
        # It went through the ordinary attempt row, with its own lease epoch.
        row = made.conn.execute(
            "SELECT leg, state, epoch FROM assist_quick_attempt WHERE leg='close'"
        ).fetchall()
        assert len(row) == 1 and row[0]["epoch"] is not None
    finally:
        made.close()


def test_an_exact_tiny_residual_never_touches_the_owner_quantity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _exact_rig(tmp_path, monkeypatch, owner="1")
    try:
        restore_stop(made.ctx)
        sent = [info for name, info in made.world.wire if name == "market_order"]
        assert all(info["qty"] <= Decimal("0.0004") for info in sent)
        # Mixed dust is left with the owner; a bot-only residual may still close 0.0004.
        assert made.world.position >= Decimal("1")
    finally:
        made.close()


def test_an_exact_tiny_residual_the_venue_rejects_is_unproven_and_stays_on_the_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _exact_rig(tmp_path, monkeypatch)
    try:
        made.world.script = ["reject"] * 10
        result = restore_stop(made.ctx)
        assert result.status == "residual_unproven"
        assert made.world.position == Decimal("0.0004")
        sent = [info for name, info in made.world.wire if name == "market_order"]
        assert 1 <= len(sent) <= made.ctx.settings.close_attempts
        assert all(info["qty"] == Decimal("0.0004") and info["reduce_only"] is True for info in sent)
        told = _residual_texts(made.texts)
        assert len(told) == 1 and "ยืนยันไม่ได้" in told[0]
        assert SYMBOL in told[0] and "0.0004" in told[0]
    finally:
        made.close()


def test_normal_close_sizing_still_refuses_the_same_dust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live.protect_close import close_bot

    made = _exact_rig(tmp_path, monkeypatch)
    try:
        for reason in ("guard", "crossed", "replace_exhausted"):
            result = close_bot(made.ctx, reason)
            assert result.status == "dust" and result.request_sent is False
        assert made.world.wire == []
        assert made.world.position == Decimal("0.0004")
    finally:
        made.close()


def test_the_exact_residual_is_capped_at_the_same_side_holding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live.protect_close import _send_close
    from jarvise_assist.quick_live.protect_core import take_checkpoint

    made = _exact_rig(tmp_path, monkeypatch)
    try:
        # As ``_close_bot`` does: filters first, so the checkpoint stays final for the write.
        made.ctx.symbol_filters()
        cp = take_checkpoint(made.ctx)
        assert cp.complete and cp.bot_qty == Decimal("0.0004")
        # The exchange shows less than the ledger's residual: the order is capped at the holding.
        smaller = dataclasses.replace(cp, exchange_qty=Decimal("0.0003"))
        _send_close(made.ctx, smaller, exact=True)
        assert [info["qty"] for _name, info in made.world.wire] == [Decimal("0.0003")]
        # A holding on the other side proves no same-side quantity: nothing is sent.
        made.world.wire.clear()
        opposite = dataclasses.replace(cp, exchange_side="short")
        out = _send_close(made.ctx, opposite, exact=True)
        assert out is not None and out.status == "dust"
        assert made.world.wire == []
    finally:
        made.close()


def test_a_residual_close_that_sent_nothing_does_not_claim_it_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live import protect_close

    made = _exact_rig(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(
            protect_close, "close_bot", lambda _ctx, _reason: protect_close.CloseResult("failed", "attempts")
        )
        result = restore_stop(made.ctx)
        assert result.status == "residual_unproven"
        assert made.world.wire == []
        told = _residual_texts(made.texts)
        assert told == [alert_text("residual_close_not_sent", SYMBOL, "0.0004")]
        assert told[0] != alert_text("residual_close_unproven", SYMBOL, "0.0004")
    finally:
        made.close()


def test_only_the_sent_residual_alert_says_a_close_was_sent() -> None:
    sent = alert_text("residual_close_unproven", "BTCUSDT", "0.0004")
    not_sent = alert_text("residual_close_not_sent", "BTCUSDT", "0.0004")
    assert "ส่งปิดส่วนที่เหลือแล้ว" in sent
    assert "ส่งปิดส่วนที่เหลือแล้ว" not in not_sent
    assert "ยังไม่ได้ส่งคำสั่งปิด" in not_sent
    assert "BTCUSDT" in not_sent and "0.0004" in not_sent


def test_a_residual_the_close_cannot_send_is_refused_with_a_thai_symbol_and_quantity_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jarvise_assist.quick_live.protect_core import take_checkpoint
    from jarvise_assist.quick_live.protect_gate import ROUTE_NONE
    from jarvise_assist.quick_live.protect_restore import _residual_fallback

    made = ResidualRig(tmp_path, monkeypatch, bot="0.0004")
    try:
        taken = take_checkpoint(made.ctx)
        assert taken.complete
        # A closed route is refused by the close primitive itself: nothing is sent.
        made.ctx.route = WriteRoute(ROUTE_NONE, "guard_alert")
        result = _residual_fallback(made.ctx, taken, Decimal("0"), Decimal("0.001"), Decimal("0.001"))
        assert result.status == "residual_refused"
        assert made.world.wire == []
        told = _residual_texts(made.texts)
        assert len(told) == 1
        assert SYMBOL in told[0] and "0.0004" in told[0]
        assert "ถูกปฏิเสธ" in told[0]
    finally:
        made.close()


def test_a_residual_the_close_can_send_is_closed_and_proven(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = ResidualRig(tmp_path, monkeypatch, bot="0.005", step_world=True)
    try:
        result = restore_stop(made.ctx)
        # Below the stop minimum (0.01) but closable: the one close primitive sends it.
        assert result.status == "closed"
        assert made.world.wire_names() == ["market_order"]
        info = made.world.wire[0][1]
        assert info["reduce_only"] is True and info["side"] == "SELL"
        assert info["qty"] == Decimal("0.005")
        assert "close_position" not in info
        # Proven from a fresh checkpoint with a zero bot residual, not from the order answer.
        assert made.world.position == Decimal("0")
        assert _residual_texts(made.texts) == []
        assert made.world.wire_names().count("place_algo_stop") == 0
    finally:
        made.close()


def test_a_residual_close_that_is_sent_but_not_proven_gets_the_unproven_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = ResidualRig(tmp_path, monkeypatch, bot="0.005", step_world=True)
    try:
        # The venue accepts the close and nothing fills: the position never moves.
        made.world.fill_fraction = Decimal("0")
        result = restore_stop(made.ctx)
        assert result.status == "residual_unproven"
        assert made.world.position == Decimal("0.005")
        assert len(made.world.wire_names()) <= made.ctx.settings.close_attempts
        told = _residual_texts(made.texts)
        assert len(told) == 1
        assert SYMBOL in told[0] and "0.005" in told[0]
        assert "ยืนยันไม่ได้" in told[0]
    finally:
        made.close()


def test_a_residual_with_no_route_sends_nothing_and_is_not_a_failed_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.quick_live.protect_world import make_ctx

    from jarvise_assist.quick_live.protect_core import replace_failures
    from jarvise_assist.quick_live.protect_gate import ROUTE_NONE

    made = ResidualRig(tmp_path, monkeypatch, bot="0.0004")
    try:
        ctx = make_ctx(
            made.conn,
            made.fp,
            made.world,
            made.clock,
            made.texts,
            route=WriteRoute(ROUTE_NONE, "guard_alert"),
        )
        assert restore_stop(ctx).status == "route"
        assert made.world.wire == []
        assert replace_failures(made.conn, INTENT, 0).fails == 0
    finally:
        made.close()


def test_the_residual_alert_names_the_symbol_and_quantity() -> None:
    refused = alert_text("residual_close_refused", "BTCUSDT", "0.0004")
    unproven = alert_text("residual_close_unproven", "BTCUSDT", "0.0004")
    for text in (refused, unproven):
        assert "BTCUSDT" in text and "0.0004" in text
    assert refused != unproven
    # Other kinds ignore the quantity argument.
    assert alert_text("close_failed", "BTCUSDT", "9") == alert_text("close_failed", "BTCUSDT")


class _LaggedTradesReader:
    """FakeBinance serves positionRisk and userTrades independently."""

    def __init__(self, venue: FakeBinance, world: World) -> None:
        self.venue = venue
        self.world = world

    def position_risk(self, *, symbol: str, timeout_s: int) -> list[FuturesPosition]:
        return self.venue.position_risk(symbol=symbol)

    def user_trades(self, *, symbol: str, from_id: int | None, limit: int, timeout_s: int) -> Any:
        return self.venue.user_trades(symbol=symbol, from_id=from_id, limit=limit)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.world, name)


@pytest.mark.parametrize(
    ("initial_qty", "order_id"),
    [("0", "55"), ("0.5", "55"), ("0.5", "999")],
    ids=["first-bot-fill", "additional-bot-fill", "owner-fill"],
)
def test_concurrent_position_excess_waits_for_its_trade(
    tmp_path: Path, initial_qty: str, order_id: str
) -> None:
    from tests.quick_live.test_protect_ledger import VENUE, WALL, _ctx, _ingest, _setup, _trade

    from jarvise_assist.quick_live.ledger import project
    from jarvise_assist.quick_live.protect_core import take_checkpoint

    conn, fp, exchange = _setup(tmp_path, "lagged-trades.db")
    work = LaneWork()
    try:
        exchange.trades.clear()
        base = Decimal(initial_qty)
        if base:
            _trade(exchange, 9, initial_qty)
            exchange.set_position(initial_qty)
            assert _ingest(conn, fp, exchange).ok
        observed = base + Decimal("0.5")
        before = conn.execute("SELECT * FROM assist_quick_ledger_watermark").fetchall()

        texts: list[str] = []
        ctx, world = _ctx(conn, fp, exchange, texts)
        venue = FakeBinance()
        venue.positions = [
            FuturesPosition(
                SYMBOL,
                "BOTH",
                observed,
                Decimal("100"),
                Decimal("100"),
                update_time_ms=exchange.positions[0].update_time_ms + 1,
            )
        ]
        venue.trades = list(exchange.trades)
        ctx.reader = _LaggedTradesReader(venue, world)
        ctx.read_fan = ReadFan(
            db_path=_db_file(conn),
            venue=VENUE,
            account_fp=fp,
            factory=lambda *_: (_LaggedTradesReader(venue, world), None),
            work=work,
            cap=4,
        )

        # The newer position is visible throughout this pass. Its fill is
        # missing even if the protective task asks for another checkpoint.
        assert restore_stop(ctx).status == "incomplete"
        assert restore_stop(ctx).status == "incomplete"
        assert world.wire == []
        unproven = take_checkpoint(ctx)
        assert not unproven.complete and unproven.owner_qty == Decimal("0")
        assert project(conn, VENUE, fp, now_ms=WALL).open_qty(SYMBOL) == base
        assert conn.execute("SELECT * FROM assist_quick_ledger_watermark").fetchall() == before
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_fill WHERE trade_id=10").fetchone()[0] == 0
        assert len(texts) <= 1

        # Publish the trade on the next pass. The bot's fill has only orderId
        # to identify it. The owner's orderId has no matching bot attempt.
        _trade(exchange, 10, "0.5", order_id=order_id)
        venue.trades = list(exchange.trades)
        owner_fill = order_id == "999"
        expected_bot = base if owner_fill else observed
        if owner_fill:
            from jarvise_assist.quick_live.protect_mixed_exit import mixed_exit_started

            status = restore_stop(ctx).status
            assert mixed_exit_started(conn, ctx.intent_id)
            assert status in {"waiting", "done", "closed"}
            assert "close_position" not in "".join(world.wire_names())
            fill = conn.execute(
                "SELECT intent_id, order_id FROM assist_quick_fill WHERE trade_id=10"
            ).fetchone()
            assert fill["order_id"] == order_id
            assert fill["intent_id"] is None
            return
        assert restore_stop(ctx).status == "placed"
        assert world.wire_names() == ["place_algo_stop"]
        assert world.wire[0][1]["qty"] == expected_bot
        assert "close_position" not in world.wire[0][1]
        cp = take_checkpoint(ctx)
        assert cp.complete, cp.reason
        assert cp.bot_qty == expected_bot
        assert cp.owner_qty == observed - expected_bot
        fill = conn.execute("SELECT intent_id, order_id FROM assist_quick_fill WHERE trade_id=10").fetchone()
        assert fill["order_id"] == order_id
        assert fill["intent_id"] == (None if owner_fill else ctx.intent_id)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM assist_quick_event "
                "WHERE kind='protect_hold' AND json_extract(detail_json, '$.step')='quarantine'"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM assist_quick_intent WHERE state='QUARANTINED'").fetchone()[0]
            == 0
        )
    finally:
        work.shutdown()
        conn.close()


@pytest.mark.parametrize(
    ("leg", "observed_qty", "order_id"),
    [("tp1", "0.5", "56"), ("sl", "0", "56"), ("owner", "0.75", "998"), ("persistent", "0.5", "999")],
    ids=["tp1", "sl-to-flat", "owner-partial-close", "persistent-mismatch"],
)
def test_concurrent_position_reduction_waits_one_pass_for_its_trade(
    tmp_path: Path, leg: str, observed_qty: str, order_id: str
) -> None:
    from tests.quick_live.test_ledger_matrix import _own
    from tests.quick_live.test_protect_ledger import VENUE, WALL, _ctx, _ingest, _setup, _trade

    from jarvise_assist.quick_live.ledger import project
    from jarvise_assist.quick_live.protect_core import take_checkpoint

    conn, fp, exchange = _setup(
        tmp_path, "lagged-reduction.db", owner_trade="0.25" if leg == "owner" else None
    )
    work = LaneWork()
    try:
        if leg in {"tp1", "sl"}:
            _own(conn, fp, order_id, leg=leg, client_id=f"cid-{leg}")
        assert _ingest(conn, fp, exchange).ok
        before = conn.execute("SELECT * FROM assist_quick_ledger_watermark").fetchall()
        texts: list[str] = []
        ctx, world = _ctx(conn, fp, exchange, texts)
        ctx.sleep(0.01)  # The flat observation has no position updateTime.
        venue = FakeBinance()
        observed = Decimal(observed_qty)
        # Binance can omit the position row entirely after a full close.
        if observed:
            venue.positions = [
                FuturesPosition(
                    SYMBOL,
                    "BOTH",
                    observed,
                    Decimal("100"),
                    Decimal("100"),
                    update_time_ms=exchange.positions[0].update_time_ms + 1,
                )
            ]
        venue.trades = list(exchange.trades)
        ctx.reader = _LaggedTradesReader(venue, world)
        ctx.read_fan = ReadFan(
            db_path=_db_file(conn),
            venue=VENUE,
            account_fp=fp,
            factory=lambda *_: (_LaggedTradesReader(venue, world), None),
            work=work,
            cap=4,
        )
        first = restore_stop(ctx)
        assert first.status == "incomplete", first
        assert first.detail != "ledger_position_mismatch"
        assert world.wire == []
        assert len(texts) <= 1
        assert project(conn, VENUE, fp, now_ms=WALL).open_qty(SYMBOL) == Decimal("1")
        assert conn.execute("SELECT * FROM assist_quick_ledger_watermark").fetchall() == before

        assert (
            conn.execute(
                "SELECT COUNT(*) FROM assist_quick_event WHERE kind='quarantine_on' "
                "OR (kind='protect_hold' AND json_extract(detail_json, '$.step')='quarantine')"
            ).fetchone()[0]
            == 0
        )

        # A new task on the next pass must see the same pending evidence.
        next_ctx, _next_world = _ctx(conn, fp, exchange, texts)
        next_ctx.sleep(10)
        next_ctx.reader = ctx.reader
        next_ctx.read_fan = ctx.read_fan
        if leg == "persistent":
            # A new observation of the same quantity must not renew the wait.
            venue.positions = [
                dataclasses.replace(
                    venue.positions[0], update_time_ms=exchange.positions[0].update_time_ms + 2
                )
            ]
        else:
            _trade(
                exchange,
                11,
                str(observed - Decimal("1.25" if leg == "owner" else "1")),
                order_id=order_id,
                time_ms=exchange.positions[0].update_time_ms + 1,
            )
            venue.trades = list(exchange.trades)
        second = take_checkpoint(next_ctx)
        assert world.wire == []
        if leg == "persistent":
            assert not second.complete and second.reason == "ledger_position_mismatch"
        else:
            # Attribution succeeded. An owner reduction that arrives with no
            # owner quantity falls on the bot (owner-first, PR-5a): the
            # checkpoint is complete and the bot holds exactly what is left.
            assert second.complete, second.reason
            assert second.bot_qty == observed
            assert second.owner_qty == 0
            fill = conn.execute(
                "SELECT intent_id, leg FROM assist_quick_fill WHERE trade_id=11 AND order_id=?", (order_id,)
            ).fetchone()
            assert fill is not None
            assert fill["intent_id"] == (None if leg == "owner" else ctx.intent_id)
            if leg != "owner":
                assert fill["leg"] == leg
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM assist_quick_event "
                "WHERE kind='protect_hold' AND json_extract(detail_json, '$.step')='quarantine'"
            ).fetchone()[0]
            == 0
        )
    finally:
        work.shutdown()
        conn.close()
