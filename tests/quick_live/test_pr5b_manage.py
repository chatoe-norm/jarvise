"""PR-5b: break-even after TP1, the persisted-MFE time stop, and the post-fill risk check.

The flow tests run the PR-5a rig (production ledger, fenced dispatch, attempt rows; only the venue
is scripted): entry 1 at 100, stop 95 (1R = 5). The planned all-in risk of the plan row is set
per test (5.12 equals the actual risk of one unit at the 6 bps default fee, so the post-fill ratio
is 100%). Nothing here opens a socket.
"""

from __future__ import annotations

import json
import sqlite3
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live import test_protect_ledger
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import EXCHANGE, PAPER, make_ctx
from tests.quick_live.test_ledger_matrix import _trade
from tests.quick_live.test_pr5_ladder_contract import _BookWithTargets
from tests.quick_live.test_pr5_ladder_flow import COVERED, _Rig
from tests.quick_live.test_protect_ledger import LEDGER_INTENT, MONO, SYMBOL, VENUE, WALL

from jarvise_assist.futures import FuturesPosition
from jarvise_assist.quick_config import (
    get_quick_config,
    migrate_be_offset_pct,
    reset_quick_config,
    set_quick_config,
)
from jarvise_assist.quick_live import manage_rules as rules
from jarvise_assist.quick_live import protect_manage as pm
from jarvise_assist.quick_live.candles import INTERVAL_MS
from jarvise_assist.quick_live.protect_core import restored_stop_level, take_checkpoint
from jarvise_assist.quick_live.protect_ladder import run_ladder
from jarvise_assist.quick_live.protect_pool import TASK_LADDER, TASK_MANAGE, ProtectHooks, choose_task
from jarvise_assist.quick_live.repo import clear_inert_override, set_inert_override
from jarvise_assist.quick_live.settings_inert import inert_by_name
from jarvise_assist.quick_live.transport import QuickReadError

D = Decimal
FILL = 1_000_000  # exchange time of the entry fill (the ledger test clock)
STEP = INTERVAL_MS["5m"]
DEADLINE = FILL + 30 * 60_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


# --- a venue that also answers the two public reads the manage task makes ---------------------


class _MWorld(_BookWithTargets):
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.bars: dict[str, list[list[Any]]] = {}
        self.premium: dict[str, Any] | None = None
        self.public_log: list[str] = []

    def public_read(self, path: str, pairs: Any = (), *, timeout_s: int | None = None) -> Any:
        del timeout_s
        self.public_log.append(path)
        params = dict(pairs)
        if path == "/fapi/v1/klines" and params.get("interval") in self.bars:
            return [list(row) for row in self.bars[params["interval"]]]
        if path == "/fapi/v1/premiumIndex" and self.premium is not None:
            return dict(self.premium)
        raise QuickReadError("public")


def _bar(open_ms: int, step: int, *, high: str = "101", low: str = "99", close: str = "100") -> list[Any]:
    return [open_ms, "100", high, low, close, "10", open_ms + step - 1, "1000", 5, "1", "100", "0"]


def _bars(interval: str, until_ms: int, **kw: str) -> list[list[Any]]:
    """Contiguous closed bars from time zero up to ``until_ms`` (a multiple of the step)."""
    step = INTERVAL_MS[interval]
    return [_bar(open_ms, step, **kw) for open_ms in range(0, until_ms, step)]


class _MRig(_Rig):
    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        *,
        planned_risk: str = "5.12",
        owner_add: str | None = None,
    ) -> None:
        real = test_protect_ledger._deal

        def deal(**kw: Any) -> Any:
            kw.pop("cap", None)
            return real(cap="100", risk=planned_risk, **kw)

        monkeypatch.setattr(test_protect_ledger, "_deal", deal)
        super().__init__(tmp_path, name, owner_add=owner_add)
        self.mark = D("100")
        self.world = _MWorld(self.conn, self.clock, self.exchange, self.fake)

    def set_position(self, qty: str) -> None:
        amount = D(qty)
        self.pos_qty = amount
        mark = getattr(self, "mark", D("100"))
        self.fake.positions = (
            [] if amount == 0 else [FuturesPosition(SYMBOL, "BOTH", amount, D("100"), mark, WALL)]
        )

    def set_mark(self, mark: str) -> None:
        self.mark = D(mark)
        self.set_position(str(self.pos_qty))

    def manage(self) -> Any:
        return pm.run_manage(self.ctx())

    def events(self, kind: str = "protect_manage") -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id", (kind,)
        ).fetchall()
        return [json.loads(str(row[0])) for row in rows]

    def steps(self) -> list[str]:
        return [str(item.get("step")) for item in self.events()]

    def done(self, step: str) -> dict[str, Any] | None:
        found = [item for item in self.events() if item.get("step") == step and item.get("done")]
        return found[-1] if found else None

    def market_orders(self) -> list[dict[str, Any]]:
        return [info for name, info in self.world.wire if name == "market_order"]

    def sample(self, ts_ms: int, mark: str) -> None:
        pm._append(
            self.conn,
            venue=VENUE,
            symbol=SYMBOL,
            intent_id=LEDGER_INTENT,
            kind=pm.MFE_EVENT,
            now_ms=ts_ms,
            ts_ms=ts_ms,
            mark=mark,
        )

    def samples_between(self, start: int, end: int, mark: str = "100", every: int = 30_000) -> None:
        for ts_ms in range(start, end + 1, every):
            self.sample(ts_ms, mark)

    def full_evidence(self, *, head_mark: str = "100.5", high: str = "101") -> None:
        """Every sample and bar the deadline look needs for a 5m grid and a 30 minute stop."""
        self.samples_between(FILL, FILL + STEP, head_mark)
        self.samples_between(DEADLINE - 100_000, DEADLINE, "100")
        self.world.bars["5m"] = _bars("5m", DEADLINE - 100_000, high=high)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    made = _MRig(tmp_path, monkeypatch, "manage.db")
    try:
        made.start()
        yield made
    finally:
        made.close()


def _risk_rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planned: str, name: str) -> _MRig:
    return _MRig(tmp_path, monkeypatch, name, planned_risk=planned)


def _refused(conn: Any, key: str, value: str, now_ms: int) -> bool:
    """A refused write raises ``ValueError`` and stores nothing (the ``set_inert_override`` contract)."""
    try:
        set_inert_override(conn, key, value, now_ms)
    except ValueError:
        return True
    return False


# --- settings and the §5.1 invariants --------------------------------------------------------


def test_defaults_and_bounds() -> None:
    expected = {
        "quick_be_after_tp1": "on",
        "quick_be_after_partial": "off",
        "quick_be_offset_mode": "fees",
        "quick_time_stop_on": "on",
        "quick_time_stop_minutes": 30,
        "quick_time_stop_tf": "5m",
        "quick_mark_sample_s": 5,
        "quick_postfill_trim_pct": 125,
        "quick_postfill_close_pct": 200,
        "quick_postfill_atr_tf": "1h",
        "quick_postfill_atr_period": 14,
        "quick_postfill_atr_missing_action": "skip_alert",
    }
    for key, default in expected.items():
        entry = inert_by_name(key)
        assert entry is not None and entry.default == default, key
    max_r = inert_by_name("quick_be_offset_max_r")
    assert max_r is not None and (max_r.default, max_r.decimal_min, max_r.decimal_max) == (
        "0.25",
        "0.05",
        "0.25",
    )


def test_visible_settings_defaults_and_bounds(tmp_path: Path) -> None:
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "cfg.db")
    try:
        values = get_quick_config(conn).values
        assert D(str(values["quick_be_offset_pct"])) == D("0.10")
        assert int(values["quick_time_stop_candles"]) == 6
        assert D(str(values["quick_time_stop_min_r"])) == D("0.5")
        for bad in ("0.01", "0.51", "1"):
            with pytest.raises(ValueError):
                set_quick_config(conn, "quick_be_offset_pct", bad, source="t", now_ms=1)
        set_quick_config(conn, "quick_be_offset_pct", "0.02", source="t", now_ms=1)
        set_quick_config(conn, "quick_be_offset_pct", "0.5", source="t", now_ms=2)
        for bad in ("0.04", "0.26", "x"):
            assert _refused(conn, "quick_be_offset_max_r", bad, 3)
        assert set_inert_override(conn, "quick_be_offset_max_r", "0.05", 3).ok
        assert set_inert_override(conn, "quick_be_offset_max_r", "0.25", 4).ok
    finally:
        conn.close()


def test_time_stop_grid_changes_in_both_directions(tmp_path: Path) -> None:
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "grid.db")

    def candles() -> int:
        return int(get_quick_config(conn).values["quick_time_stop_candles"])

    def stored(key: str) -> str | None:
        row = conn.execute("SELECT value FROM assist_quick_inert_setting WHERE key=?", (key,)).fetchone()
        return None if row is None else str(row[0])

    try:
        # Minutes first: candles follow (60 / 5 = 12), no other key has to move first.
        assert set_inert_override(conn, "quick_time_stop_minutes", "60", 10).ok
        assert candles() == 12
        # Then the bar size: 60 / 15 = 4.
        assert set_inert_override(conn, "quick_time_stop_tf", "15m", 11).ok
        assert candles() == 4
        # A write that cannot tile is refused whole: nothing moves.
        assert _refused(conn, "quick_time_stop_minutes", "20", 12)
        assert stored("quick_time_stop_minutes") == "60" and candles() == 4
        # And the visible key re-derives the minutes: 8 x 15 = 120.
        set_quick_config(conn, "quick_time_stop_candles", 8, source="t", now_ms=13)
        assert stored("quick_time_stop_minutes") == "120"
        # An out-of-range product is refused and leaves the grid intact (48 x 15 = 720 is the top).
        set_quick_config(conn, "quick_time_stop_candles", 48, source="t", now_ms=14)
        assert stored("quick_time_stop_minutes") == "720"
        assert _refused(conn, "quick_time_stop_tf", "1m", 15)  # 720 / 1 = 720 candles, over the 48 cap
        assert stored("quick_time_stop_minutes") == "720" and candles() == 48
        # Clearing the minutes override puts back the registry default and its candles.
        assert clear_inert_override(conn, "quick_time_stop_minutes", 16).ok
        assert candles() == 2  # the 30 minute default on a 15m bar
        # Reset-all restores the visible keys (6 candles); the inert bar size stays 15m, so the
        # derived minutes row follows (6 x 15) and the rule still holds.
        reset_quick_config(conn, "all", source="t", now_ms=17)
        assert candles() == 6 and stored("quick_time_stop_tf") == "15m"
        assert int(stored("quick_time_stop_minutes") or "0") == candles() * rules.TF_MINUTES["15m"]
    finally:
        conn.close()


def test_postfill_pair_keeps_close_above_trim(tmp_path: Path) -> None:
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "pair.db")
    try:
        assert _refused(conn, "quick_postfill_close_pct", "125", 1)
        assert _refused(conn, "quick_postfill_trim_pct", "200", 2)
        assert set_inert_override(conn, "quick_postfill_trim_pct", "150", 3).ok
        assert _refused(conn, "quick_postfill_close_pct", "150", 4)
        assert set_inert_override(conn, "quick_postfill_close_pct", "300", 5).ok
        assert set_inert_override(conn, "quick_postfill_trim_pct", "250", 6).ok
        assert rules.postfill_problem(250, 250) is not None and rules.postfill_problem(100, 101) is None
    finally:
        conn.close()


def test_old_be_offset_row_is_clamped_and_logged_once(tmp_path: Path) -> None:
    from jarvise_ingest.db import open_db

    conn = open_db(tmp_path / "mig.db")
    try:
        for stored, expect in (("0.9", "0.5"), ("0.0", "0.02")):
            conn.execute(
                "INSERT INTO assist_quick_config (key, value, updated_at_ms) VALUES ('quick_be_offset_pct', ?, 1) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (stored,),
            )
            conn.commit()
            assert migrate_be_offset_pct(conn, now_ms=5) is True
            row = conn.execute(
                "SELECT value FROM assist_quick_config WHERE key='quick_be_offset_pct'"
            ).fetchone()
            assert D(str(row[0])) == D(expect)
            assert migrate_be_offset_pct(conn, now_ms=6) is False
        logged = conn.execute(
            "SELECT COUNT(*) FROM assist_quick_config_log WHERE key='quick_be_offset_pct' AND source='pr5-migration'"
        ).fetchone()
        assert int(logged[0]) == 2
    finally:
        conn.close()


# --- pure rules, long and short ---------------------------------------------------------------


def test_break_even_level_mirrors_and_never_passes_the_cap() -> None:
    kw = {
        "mode": "fees",
        "r_dist": D("5"),
        "fee_bps_per_side": D("6"),
        "offset_pct": D("0.1"),
        "max_r": D("0.25"),
    }
    offset = rules.be_offset(base=D("100"), **kw)  # type: ignore[arg-type]
    assert offset == D("0.12")
    assert rules.be_level("long", D("100"), offset, D("0.1")) == D("100.1")
    assert rules.be_level("short", D("100"), offset, D("0.1")) == D("99.9")
    capped = rules.be_offset(base=D("100"), **{**kw, "fee_bps_per_side": D("2000")})  # type: ignore[arg-type]
    assert capped == D("1.25")
    pct = rules.be_offset(base=D("100"), **{**kw, "mode": "pct"})  # type: ignore[arg-type]
    assert pct == D("0.1")
    # The level is on the profit side or at entry, and tighter-only compares by side.
    assert rules.tighter("long", D("100.1"), D("95")) and not rules.tighter("long", D("95"), D("100.1"))
    assert rules.tighter("short", D("99.9"), D("105")) and not rules.tighter("short", D("105"), D("99.9"))
    assert rules.behind_mark("long", D("100.1"), D("101"), D("0.2"))
    assert not rules.behind_mark("long", D("100.1"), D("100.2"), D("0.2"))
    assert rules.behind_mark("short", D("99.9"), D("99"), D("0.2"))
    assert rules.stop_buffer(D("100"), D("0.1"), D("0.1"), 5) == D("0.5")


def test_favourable_r_and_plan_qty_mirror() -> None:
    assert rules.favourable_r("long", D("102.5"), D("100"), D("5")) == D("0.5")
    assert rules.favourable_r("short", D("97.5"), D("100"), D("5")) == D("0.5")
    assert rules.favourable_r("long", D("98"), D("100"), D("5")) == D("-0.4")
    assert rules.risk_at_stop(D("1"), D("100"), D("95"), D("6")) == D("5.12")
    assert rules.risk_at_stop(D("1"), D("100"), D("105"), D("6")) == D("5.12")
    assert rules.plan_qty(D("4"), D("100"), D("95"), D("6")) == D("4") / D("5.12")
    assert rules.wrong_side("long", D("95"), D("94")) and not rules.wrong_side("long", D("95"), D("96"))
    assert rules.wrong_side("short", D("105"), D("106")) and not rules.wrong_side("short", D("105"), D("104"))
    bars = [(D("11"), D("9"), D("10"))] * 6
    assert rules.wilder_atr(bars, 5) == D("2")
    assert rules.wilder_atr(bars[:5], 5) is None


def _plan(side: str = "long") -> pm.PlanData:
    return pm.PlanData(
        side=side,
        base=D("100"),
        stop=D("95") if side == "long" else D("105"),
        first_fill_ms=FILL,
        planned_qty=D("1"),
        planned_risk_usdt=D("5.12"),
        fee_bps=D("6"),
        ts_on=True,
        ts_minutes=30,
        ts_tf="5m",
        ts_min_r=D("0.5"),
        ts_problem=None,
    )


def _closed(high: str = "101", low: str = "99") -> tuple[Any, ...]:
    from jarvise_assist.quick_live.candles import Bar

    return tuple(
        Bar(o, o + STEP - 1, D("100"), D(high), D(low), D("100"), D("1"))
        for o in range(FILL // STEP * STEP + STEP, DEADLINE - 100_000, STEP)
    )


def _stamps(start: int, end: int, price: str, every: int = 30_000) -> list[tuple[int, Decimal]]:
    return [(ts_ms, D(price)) for ts_ms in range(start, end + 1, every)]


def _evidence(plan: pm.PlanData, **over: Any) -> pm.Excursion:
    samples = _stamps(FILL, FILL + STEP, "100.5") + _stamps(DEADLINE - 100_000, DEADLINE, "100")
    args: dict[str, Any] = {
        "samples": samples,
        "bars": _closed(),
        "candle_status": "ok",
        "candle_reason": "ok",
        "mark": D("100"),
        "gap_ms": 60_000,
    }
    args.update(over)
    return pm.evaluate_excursion(plan, **args)


def test_excursion_complete_evidence_long_and_short_mirror() -> None:
    long_view = _evidence(_plan("long"))
    assert long_view.complete and long_view.best == D("101") and long_view.mfe_r == D("0.2")
    # The mirror: the same market seen by a short has its best (lowest) price at the low of the bars.
    short_view = _evidence(_plan("short"), bars=_closed(low="99"))
    assert short_view.complete and short_view.best == D("99") and short_view.mfe_r == D("0.2")


def test_excursion_incomplete_never_complete_by_default() -> None:
    plan = _plan()
    assert not _evidence(plan, samples=[]).complete
    gapped = _stamps(FILL, FILL + 60_000, "100") + _stamps(FILL + 150_000, FILL + STEP, "100")
    assert (
        _evidence(plan, samples=gapped + _stamps(DEADLINE - 100_000, DEADLINE, "100")).reason
        == "fill_bar_gap"
    )
    assert _evidence(plan, bars=()).reason == "candles_missing"
    assert _evidence(plan, candle_status="stale", candle_reason="gap").reason == "candles_gap"
    assert _evidence(plan, bars=_closed()[1:]).reason == "candles_start"
    only_head = _stamps(FILL, FILL + STEP, "100")
    assert _evidence(plan, samples=only_head).reason == "tail_gap"
    assert _evidence(plan, mark=None).reason == "mark_stale"


def test_excursion_best_only_improves_and_ignores_pre_fill_samples() -> None:
    plan = _plan()
    low = _evidence(plan)
    spiked = _evidence(plan, samples=_stamps(FILL, FILL + STEP, "100.5") + [(FILL + 40_000, D("103"))])
    assert spiked.best is not None and low.best is not None and spiked.best >= low.best
    before_fill = _evidence(plan, samples=[(FILL - 1, D("150"))] + _stamps(FILL, FILL + STEP, "100"))
    assert before_fill.best is not None and before_fill.best < D("150")


def test_deadline_inside_the_fill_bar_needs_only_the_head_samples() -> None:
    plan = pm.PlanData(**{**_plan().__dict__, "ts_minutes": 5, "ts_tf": "15m"})
    deadline = plan.deadline_ms
    view = pm.evaluate_excursion(
        plan,
        samples=_stamps(FILL, deadline, "100"),
        bars=(),
        candle_status="stale",
        candle_reason="no_closed_bar",
        mark=D("100"),
        gap_ms=60_000,
    )
    assert deadline == FILL + 300_000 and view.complete is True


# --- post-fill risk check (§4.4) ----------------------------------------------------------------


def test_postfill_within_plan_is_recorded_once_and_writes_nothing(rig: _MRig) -> None:
    before = len(rig.world.wire)
    assert rig.manage().status == "done"
    done = rig.done("postfill")
    assert done is not None and done["outcome"] == "ok" and D(done["ratio_pct"]) == D("100.00")
    assert len(rig.world.wire) == before
    assert pm.load_journal(rig.conn, LEDGER_INTENT).postfill_done
    # A later ordinary trade is never judged as a new post-fill trim.
    rig.set_position("0.5")
    assert not pm.manage_due(
        rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, FILL + 10_000
    )


def test_postfill_closes_when_actual_risk_is_above_the_close_percent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _risk_rig(tmp_path, monkeypatch, "2.0", "close.db")
    try:
        made.start()
        made.manage()
        orders = made.market_orders()
        assert len(orders) == 1 and orders[0]["reduce_only"] is True and orders[0]["qty"] == D("1")
        assert orders[0]["side"] == "SELL"
        assert any(item.get("step") == "postfill_close_try" for item in made.events())
        assert "reasons" in made.events()[-1] or any(
            "risk" in item.get("reasons", []) for item in made.events()
        )
    finally:
        made.close()


def test_a_stop_on_the_wrong_side_of_the_mark_is_left_to_the_guard_never_trimmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ratio 128% would trim, but the mark sits on the stop. The guard does not call that covered
    # (restore and close own it), so manage writes nothing and never trims through it.
    made = _risk_rig(tmp_path, monkeypatch, "4.0", "wrong.db")
    try:
        made.start()
        before = len(made.world.wire)
        made.set_mark("95")
        assert made.manage().status == "uncovered"
        assert len(made.world.wire) == before
        assert not any(item.get("step") == "trim_attempt" for item in made.events())
        assert pm.load_journal(made.conn, LEDGER_INTENT).postfill_done is False
    finally:
        made.close()


def test_postfill_trims_to_the_planned_risk_with_a_floored_reduce_only_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _risk_rig(tmp_path, monkeypatch, "4.0", "trim.db")
    try:
        made.start()
        made.manage()
        orders = made.market_orders()
        # keep = 4 / 5.12 = 0.78125, trim = floor_step(1 - 0.78125) = 0.218
        assert len(orders) == 1
        assert (
            orders[0]["qty"] == D("0.218")
            and orders[0]["reduce_only"] is True
            and orders[0]["side"] == "SELL"
        )
        assert made.done("postfill") is not None and made.done("postfill")["outcome"] == "trimmed"  # type: ignore[index]
        assert "attempt_id" in made.events()[-1] or any(
            item.get("step") == "trim_attempt" for item in made.events()
        )
    finally:
        made.close()


def test_unknown_trim_is_queried_never_resent_and_never_a_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _risk_rig(tmp_path, monkeypatch, "4.0", "unknown.db")
    try:
        made.start()
        made.world.script.append("accept_lost")
        made.manage()
        assert len(made.market_orders()) == 1
        row = made.conn.execute("SELECT state FROM assist_quick_attempt WHERE leg='trim'").fetchone()
        assert str(row[0]) == "UNKNOWN_HELD"
        told = len(made.texts)
        assert told >= 1
        for _ in range(3):
            made.clock.sleep(120)
            made.manage()
        # Still one order on the wire: no re-send, and no close without a fresh close condition.
        assert len(made.market_orders()) == 1
        assert made.done("postfill") is None
        assert [item for item in made.events() if item.get("step") == "postfill_close_try"] == []
        # The owner hears about it once, not on every look.
        assert len(made.texts) == told
    finally:
        made.close()


def test_trim_below_the_minimum_is_dust_not_an_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = _risk_rig(tmp_path, monkeypatch, "5.0", "dust.db")
    try:
        made.start()
        assert set_inert_override(made.conn, "quick_postfill_trim_pct", "100", FILL).ok
        made.manage()
        # 5.12 / 5.0 = 102%: over the trim line, but the 0.023 trim is below the 5 USDT minimum.
        assert made.market_orders() == []
        done = made.done("postfill")
        assert done is not None and done["outcome"] == "trim_dust"
        assert made.texts
    finally:
        made.close()


def test_missing_atr_skips_only_that_condition_and_alerts_once(rig: _MRig) -> None:
    assert rig.manage().status == "done"
    assert rig.world.public_log.count("/fapi/v1/klines") >= 1
    assert any(item.get("step") == "atr_missing" for item in rig.events())
    assert rig.done("postfill")["outcome"] == "ok"  # type: ignore[index]
    assert rig.market_orders() == []


def test_atr_condition_closes_when_the_stop_is_within_the_atr_multiple_of_the_mark(rig: _MRig) -> None:
    # 1h bars with a true range of 20: ATR 20 x 0.25 = 5, and the stop is 5 below the mark.
    rig.clock.wall = WALL + 100 * 3_600_000
    rig.clock.mono = MONO + 100 * 3_600_000
    step = INTERVAL_MS["1h"]
    end = (rig.clock.wall // step) * step
    rig.world.bars["1h"] = [_bar(o, step, high="110", low="90") for o in range(end - 20 * step, end, step)]
    rig.manage()
    tries = [item for item in rig.events() if item.get("step") == "postfill_close_try"]
    assert tries and "atr" in tries[0]["reasons"]
    assert len(rig.market_orders()) == 1


# --- time stop (§3.5.11) ------------------------------------------------------------------------


def _frozen(rig: _MRig) -> pm.PlanData:
    assert rig.manage().status == "done"
    plan = pm.load_journal(rig.conn, LEDGER_INTENT).plan
    assert plan is not None
    return plan


def test_plan_freezes_the_actual_entry_the_stop_and_the_deadline(rig: _MRig) -> None:
    plan = _frozen(rig)
    assert (plan.base, plan.stop, plan.side) == (D("100"), D("95"), "long")
    assert plan.first_fill_ms == FILL and plan.deadline_ms == DEADLINE
    assert plan.planned_risk_usdt == D("5.12") and plan.ts_problem is None
    # Settings changed later do not move a frozen plan.
    assert set_inert_override(rig.conn, "quick_time_stop_minutes", "60", FILL).ok
    assert pm.load_journal(rig.conn, LEDGER_INTENT).plan == plan


def test_time_stop_is_not_due_one_millisecond_early_and_due_at_the_deadline(rig: _MRig) -> None:
    _frozen(rig)

    def due(now: int) -> bool:
        return pm.manage_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, now)

    assert not due(DEADLINE - 1)
    assert due(DEADLINE)


def test_time_stop_closes_below_the_threshold_with_complete_evidence(rig: _MRig) -> None:
    _frozen(rig)
    rig.full_evidence()
    rig.clock.wall = DEADLINE
    rig.manage()
    orders = rig.market_orders()
    assert len(orders) == 1 and orders[0]["reduce_only"] is True and orders[0]["qty"] == D("1")
    assert any(item.get("step") == "timestop_close_try" for item in rig.events())


def test_time_stop_waits_and_alerts_on_missing_evidence_and_never_closes(rig: _MRig) -> None:
    _frozen(rig)
    rig.clock.wall = DEADLINE
    rig.manage()
    assert rig.market_orders() == []
    waits = [item for item in rig.events() if item.get("what") == "timestop"]
    assert waits and waits[-1]["reason"] == "fill_bar_gap"
    assert len(rig.texts) >= 1
    # A gap in the fill-bar samples is a wait even when the candles are whole.
    rig.world.bars["5m"] = _bars("5m", DEADLINE - 100_000)
    rig.samples_between(DEADLINE - 100_000, DEADLINE, "100")
    rig.clock.wall = DEADLINE + 5 * 60_000
    rig.manage()
    assert rig.market_orders() == []


def test_time_stop_does_not_close_when_the_candle_series_is_stale_or_missing(rig: _MRig) -> None:
    _frozen(rig)
    rig.samples_between(FILL, FILL + STEP, "100")
    rig.samples_between(DEADLINE - 100_000, DEADLINE, "100")
    rig.clock.wall = DEADLINE
    rig.manage()  # no klines at all: the read fails
    assert rig.market_orders() == []
    rig.world.bars["5m"] = _bars("5m", DEADLINE - 100_000)[:-2]  # newest bars missing
    rig.clock.sleep(400)
    rig.manage()
    assert rig.market_orders() == []


def test_threshold_reached_is_sticky_and_survives_a_restart(rig: _MRig) -> None:
    _frozen(rig)
    # A sample 3 above entry is 0.6R: the threshold 0.5R is reached, persisted, and never un-happens.
    at = FILL + 120_000
    rig.world.premium = {"markPrice": "103", "time": at}
    out = pm.take_sample(
        rig.conn, rig.world, venue=VENUE, account_fp=rig.fp, symbol=SYMBOL, intent_id=LEDGER_INTENT, now_ms=at
    )
    assert out == "recorded"
    assert pm.load_journal(rig.conn, LEDGER_INTENT).reached
    path = str(rig.conn.execute("PRAGMA database_list").fetchone()[2])
    rig.conn.close()
    reopened = sqlite3.connect(path)
    reopened.row_factory = sqlite3.Row
    try:
        assert pm.load_journal(reopened, LEDGER_INTENT).reached
        assert pm.load_samples(reopened, LEDGER_INTENT)[0][1] == D("103")
        assert not pm.manage_due(
            reopened, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, DEADLINE + 1
        )
    finally:
        reopened.close()
    rig.conn = sqlite3.connect(":memory:")  # the fixture closes this one


# --- break-even (§3.6) ---------------------------------------------------------------------------


def _fire_tp1(rig: _MRig) -> None:
    rig.set_mark("105")
    rig.fire("jv-intent-1-t11", "0.5", "77", "0.5")


def test_break_even_moves_the_stop_after_an_attributed_tp1_fill(rig: _MRig) -> None:
    assert rig.manage().status == "done"
    _fire_tp1(rig)
    assert pm.tp1_consumed(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT)
    for _ in range(4):
        rig.manage()
        if rig.done("be") is not None:
            break
    assert rig.done("be")["outcome"] == "moved"  # type: ignore[index]
    # The stop is the break-even level (100 + 0.12 fee offset, floored to the 0.1 tick) at the residual,
    # and the old stop is gone: no naked moment, nothing but ours rests as a stop.
    assert rig.resting("STOP_MARKET") == {(D("100.1"), D("0.5"))}
    assert rig.resting("TAKE_PROFIT_MARKET") == {(D("110"), D("0.5"))}
    assert restored_stop_level(rig.conn, LEDGER_INTENT) == D("100.1")
    # Done once: a later look places nothing.
    wire = len(rig.world.wire)
    rig.manage()
    assert len(rig.world.wire) == wire


def test_break_even_waits_behind_the_mark_buffer_and_keeps_the_old_stop(rig: _MRig) -> None:
    assert rig.manage().status == "done"
    rig.fire("jv-intent-1-t11", "0.5", "77", "0.5")  # the mark stays at 100: level 100.1 is too close
    for _ in range(3):
        rig.manage()
    assert rig.done("be") is None
    assert all(level < D("100") for level, _qty in rig.resting("STOP_MARKET"))
    assert rig.resting("STOP_MARKET")  # never naked


def test_break_even_never_touches_an_owner_order(rig: _MRig) -> None:
    rig.world.owner_stop(qty="0.5", trigger="90", client="owner-stop-9")
    assert rig.manage().status in {"done", "held", "incomplete", "uncovered", "blocked", "waiting"}
    _fire_tp1(rig)
    for _ in range(4):
        rig.manage()
    assert any(row["clientAlgoId"] == "owner-stop-9" for row in rig.world.algos)
    assert not any(name == "cancel_algo" and "owner" in str(info) for name, info in rig.world.wire)


def test_break_even_is_off_without_the_setting_and_a_partial_is_not_a_tp1(rig: _MRig) -> None:
    assert rig.manage().status == "done"
    # A smaller position with no attributed TP1 leg fill (an owner or manual partial) is not a trigger.
    assert not pm.tp1_consumed(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT)
    _trade(rig.exchange, rig.next_trade, "-0.3", order_id="999")  # the owner sells part of it
    rig.next_trade += 1
    rig.set_position("0.7")
    take_checkpoint(rig.ctx())
    assert not pm.tp1_consumed(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT)
    assert not pm.manage_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, FILL + 5)


def test_break_even_setting_off_ignores_an_attributed_tp1_fill(rig: _MRig) -> None:
    assert rig.manage().status == "done"
    assert set_inert_override(rig.conn, "quick_be_after_tp1", "off", FILL).ok
    _fire_tp1(rig)
    assert pm.tp1_consumed(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT)
    assert not pm.manage_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, FILL + 5)
    for _ in range(3):
        rig.manage()
    assert rig.done("be") is None


def test_a_lost_break_even_stop_is_restored_at_the_break_even_level(rig: _MRig) -> None:
    from jarvise_assist.quick_live.protect_restore import restore_stop

    assert rig.manage().status == "done"
    _fire_tp1(rig)
    for _ in range(4):
        rig.manage()
        if rig.done("be") is not None:
            break
    own = next(row for row in rig.world.algos if row["orderType"] == "STOP_MARKET")
    rig.world.owner_cancel(own["clientAlgoId"])
    rig.world.query_status[own["clientAlgoId"]] = "CANCELED"
    restore_stop(rig.ctx())
    stops = rig.resting("STOP_MARKET")
    assert stops and all(level >= D("100.1") for level, _qty in stops)


# --- the paper route, the sampler and the task choice -------------------------------------------------


def test_paper_route_runs_nothing(rig: _MRig) -> None:
    ctx = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=PAPER, intent_id=LEDGER_INTENT)
    wire, reads, public = len(rig.world.wire), rig.world.reads, len(rig.world.public_log)
    assert pm.run_manage(ctx).status == "paper"
    assert (len(rig.world.wire), rig.world.reads, len(rig.world.public_log)) == (wire, reads, public)


def test_sampler_records_fresh_post_fill_marks_only(rig: _MRig) -> None:
    now = int(time.time() * 1000)

    def take(**premium: Any) -> str:
        rig.world.premium = premium or None
        return pm.take_sample(
            rig.conn,
            rig.world,
            venue=VENUE,
            account_fp=rig.fp,
            symbol=SYMBOL,
            intent_id=LEDGER_INTENT,
            now_ms=now,
        )

    assert take(markPrice="101", time=now) == "recorded"
    assert take(markPrice="101", time=now) == "old"  # not newer than the last sample
    assert take(markPrice="101", time=now - 60_000) == "stale"
    assert take(markPrice="101", time=FILL - 1) in {"stale", "before_fill"}
    assert take(markPrice="x", time=now) == "bad_body"
    assert take() == "error"  # a failed read stores nothing: a gap stays a gap
    assert [price for _ts, price in pm.load_samples(rig.conn, LEDGER_INTENT)] == [D("101")]


def test_sample_is_due_only_for_an_open_trade_after_the_interval(rig: _MRig) -> None:
    def due(now: int, state: str = "OPEN") -> bool:
        return pm.sample_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, state, now)

    assert due(FILL + 1_000)
    assert not due(FILL + 1_000, "SETTLING")
    rig.sample(FILL + 1_000, "100")
    assert not due(FILL + 3_000)  # quick_mark_sample_s = 5
    assert due(FILL + 7_000)
    assert not due(DEADLINE + 120_000)  # nothing left to sample
    assert set_inert_override(rig.conn, "quick_time_stop_on", "off", FILL).ok
    assert not due(FILL + 7_000)


def _hooks(rig: _MRig, route: Any) -> ProtectHooks:
    path = rig.conn.execute("PRAGMA database_list").fetchone()[2]
    return ProtectHooks(
        db_path=str(path),
        reader_factory=lambda venue, conn, fp: (rig.world, None),
        writer_factory=lambda venue, conn, fp: (rig.world, None),
        route=lambda mode, venue: route,
        runner=lambda work: work(),
        manage=True,
    )


def test_the_sampler_lane_never_samples_a_paper_route_and_samples_an_exchange_route(rig: _MRig) -> None:
    rig.world.premium = {"markPrice": "101", "time": int(time.time() * 1000)}
    assert _hooks(rig, PAPER)._maybe_sample(rig.conn, VENUE, rig.fp, SYMBOL, FILL + 1_000) == "none"
    assert rig.world.public_log == []
    assert _hooks(rig, EXCHANGE)._maybe_sample(rig.conn, VENUE, rig.fp, SYMBOL, FILL + 1_000) == "started"
    assert rig.world.public_log == ["/fapi/v1/premiumIndex"]
    assert len(pm.load_samples(rig.conn, LEDGER_INTENT)) == 1


def test_the_sampler_lane_runs_one_job_per_symbol_and_never_before_the_protective_choice(rig: _MRig) -> None:
    queued: list[Any] = []
    hooks = _hooks(rig, EXCHANGE)
    hooks._runner = queued.append  # type: ignore[assignment]
    assert hooks._maybe_sample(rig.conn, VENUE, rig.fp, SYMBOL, FILL + 1_000) == "started"
    assert hooks._maybe_sample(rig.conn, VENUE, rig.fp, SYMBOL, FILL + 1_000) == "dedup"
    assert rig.world.public_log == []  # nothing ran yet: the read is off the pass thread
    # A symbol with a due protective task is handed to it first; the sample comes after.
    hooks._sampling.clear()
    order: list[str] = []
    real = hooks._maybe_sample
    hooks._maybe_sample = lambda *a, **k: (order.append("sample"), real(*a, **k))[1]  # type: ignore[method-assign]
    import jarvise_assist.quick_live.protect_pool as pool

    chosen = pool.choose_task
    pool.choose_task = lambda *a, **k: (order.append("choose"), chosen(*a, **k))[1]  # type: ignore[assignment]
    try:
        hooks.on_outcome(rig.conn, VENUE, rig.fp, SYMBOL, COVERED, FILL + 1_000)
    finally:
        pool.choose_task = chosen  # type: ignore[assignment]
    assert order[:2] == ["choose", "sample"]


def test_choose_task_manage_is_opt_in_and_precedes_the_ladder(rig: _MRig) -> None:
    # PR-5a behaviour is untouched when manage is off: the ladder already settled, nothing is due.
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED) is None
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED, now_ms=FILL + 1_000, manage=True)
    assert task is not None and task.kind == TASK_MANAGE
    assert rig.manage().status == "done"
    after = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, COVERED, now_ms=FILL + 2_000, manage=True)
    assert after is None or after.kind == TASK_LADDER
    assert run_ladder(rig.ctx()).status in {"done", "nothing"}


def test_a_stuck_manage_look_leaves_the_ladder_a_turn(rig: _MRig) -> None:
    rig.world.algos_mode = "error"  # the strict algo read fails: the checkpoint cannot complete
    first = rig.manage()
    assert first.status not in {"done", "progress", "closed"}
    # The wait is recorded, so the symbol is not picked again until the retry spacing passes.
    now = rig.clock.wall
    assert not pm.manage_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, now + 1_000)
    assert pm.manage_due(rig.conn, VENUE, rig.fp, SYMBOL, LEDGER_INTENT, "OPEN", {"RESUME"}, now + 60_000)
