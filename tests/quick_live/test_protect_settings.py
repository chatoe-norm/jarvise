"""PR-4b settings, budgets and gates: the backoff list, the §3.5.9 bounds, the environment gate.

Fake venue only, temporary SQLite, no socket. Time is the test clock: a read or
write "takes" seconds by advancing it, so a budget breach is deterministic.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import SYMBOL, event_steps, make_ctx
from tests.quick_live.test_protect import Rig

from jarvise_assist.quick_live.alerts import alert_text
from jarvise_assist.quick_live.protect_close import close_bot
from jarvise_assist.quick_live.protect_core import load_protect_settings, take_checkpoint
from jarvise_assist.quick_live.protect_gate import (
    ROUTE_EXCHANGE,
    ROUTE_NONE,
    ROUTE_PAPER,
    route_from_env,
)
from jarvise_assist.quick_live.protect_pool import (
    TASK_OWNER,
    TASK_RESTORE,
    TASK_SETTLE,
    ProtectHooks,
    Task,
)
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.quick_live.settings_inert import (
    canonical_inert_text,
    default_inert_text,
    parse_inert_seconds_list,
    parse_seconds_list,
    parse_stored_inert,
    seconds_list_text,
)

KEY = "quick_close_backoff_s"
LOW, HIGH = Decimal("0.2"), Decimal("30")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Rig(tmp_path, monkeypatch, name="settings.db")
    yield made
    made.close()


def _override(rig: Rig, key: str, value: str) -> None:
    rig.conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES (?, ?, 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        (key, value),
    )
    rig.conn.commit()


# --- quick_close_backoff_s ---------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1,2", ("1", "2")),
        ("0.2", ("0.2",)),
        ("30", ("30",)),
        ("0.5,3,30", ("0.5", "3", "30")),
        (",".join(["1"] * 9), ("1",) * 9),
    ],
)
def test_a_valid_backoff_list_parses_to_decimals(text: str, expected: tuple[str, ...]) -> None:
    assert parse_seconds_list(text, LOW, HIGH) == tuple(Decimal(item) for item in expected)
    assert parse_inert_seconds_list(KEY, text) == tuple(Decimal(item) for item in expected)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0",
        "0.1",
        "0.19",
        "30.1",
        "31",
        "1, 2",
        " 1,2",
        "1,2 ",
        "1\t,2",
        "1,,2",
        ",1",
        "1,",
        "-1",
        "+1",
        "1e1",
        "1_0",
        "١,٢",
        "abc",
        "NaN",
        "Infinity",
        ",".join(["1"] * 10),
    ],
)
def test_a_bad_backoff_list_is_refused_not_defaulted(text: str) -> None:
    with pytest.raises(ValueError):
        parse_seconds_list(text, LOW, HIGH)
    with pytest.raises(ValueError, match=KEY):
        parse_inert_seconds_list(KEY, text)
    with pytest.raises(ValueError):
        canonical_inert_text(KEY, text)
    with pytest.raises(ValueError):
        parse_stored_inert(KEY, text)


@pytest.mark.parametrize("value", [None, 1, 1.5, ["1"], ("1",), b"1,2"])
def test_only_text_is_a_backoff_list(value: object) -> None:
    with pytest.raises(ValueError):
        parse_seconds_list(value, LOW, HIGH)


def test_the_backoff_default_and_canonical_text_are_the_spec_values() -> None:
    assert default_inert_text(KEY) == "1,2"
    assert canonical_inert_text(KEY, "1,2") == "1,2"
    assert canonical_inert_text(KEY, "1.0,2.50") == "1,2.5"
    assert seconds_list_text((Decimal("0.50"), Decimal("30"))) == "0.5,30"
    assert parse_stored_inert(KEY, "1,2") == (Decimal("1"), Decimal("2"))


def test_per_attempt_delays_follow_the_list_and_the_last_entry_repeats(rig: Rig) -> None:
    settings = load_protect_settings(rig.conn)
    assert [settings.backoff_before(n) for n in (1, 2, 3, 4)] == [
        Decimal("0"),
        Decimal("1"),
        Decimal("2"),
        Decimal("2"),
    ]
    _override(rig, KEY, "0.5,3")
    custom = load_protect_settings(rig.conn)
    assert [custom.backoff_before(n) for n in (1, 2, 3, 4, 5)] == [
        Decimal("0"),
        Decimal("0.5"),
        Decimal("3"),
        Decimal("3"),
        Decimal("3"),
    ]
    _override(rig, KEY, "7")
    assert load_protect_settings(rig.conn).backoff_before(3) == Decimal("7")


def test_a_bad_stored_backoff_raises_and_is_never_replaced_by_the_default(rig: Rig) -> None:
    _override(rig, KEY, "0.1")
    with pytest.raises(ValueError):
        load_protect_settings(rig.conn)


def test_close_waits_the_listed_seconds_before_each_later_attempt(rig: Rig) -> None:
    _override(rig, KEY, "0.5,3")
    rig.world.fill_fraction = Decimal("0.5")
    sleeps: list[float] = []
    ctx = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts)

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        rig.clock.sleep(seconds)

    ctx.sleep = sleep
    close_bot(ctx, "test")
    assert rig.world.wire_names() == ["market_order"] * 3
    assert 0.5 in sleeps and 3.0 in sleeps
    assert sleeps.index(0.5) < sleeps.index(3.0)


# --- checkpoint inputs and budgets -------------------------------------------


def test_an_owner_contract_price_stop_is_judged_against_a_fresh_last_price(rig: Rig) -> None:
    rig.world.owner_stop(qty="1", trigger="90", working_type="CONTRACT_PRICE")
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.snap is not None
    assert cp.snap.last == Decimal("100")
    assert cp.snap.last_age_ms is not None and cp.snap.last_age_ms <= 5000
    assert restore_stop(rig.ctx).status == "covered"
    assert rig.world.wire == []


def test_a_missing_last_price_leaves_an_owner_contract_stop_unproven_and_says_so(rig: Rig) -> None:
    # The owner's CONTRACT_PRICE stop cannot be judged without a last price, so
    # it is not counted as cover (no false proof). The rest of the checkpoint is
    # complete, so our own MARK_PRICE stop goes on top; the owner's stays.
    rig.world.owner_stop(qty="1", trigger="90", working_type="CONTRACT_PRICE")
    rig.world.last_fails = True
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.snap is not None and cp.snap.last is None
    assert rig.ctx.last_problem == "OSError"
    result = restore_stop(rig.ctx)
    assert result.status == "placed"
    assert rig.world.wire_names() == ["place_algo_stop"]
    assert [row["clientAlgoId"] for row in rig.world.algos][0] == "owner-stop-1"
    assert len(rig.world.algos) == 2
    assert "last_unavailable" in event_steps(rig.conn, "protect_restore")
    assert alert_text("stale_last", SYMBOL) in rig.texts


def test_an_unusable_last_price_is_asked_again_at_every_checkpoint(rig: Rig) -> None:
    rig.world.owner_stop(qty="1", trigger="90", working_type="CONTRACT_PRICE")
    rig.world.last = None  # the venue answers, but with no quote
    assert take_checkpoint(rig.ctx).complete
    first = event_steps(rig.conn, "protect_restore").count("last_unavailable")
    rig.world.last = Decimal("0")  # a non-positive quote is no quote
    assert take_checkpoint(rig.ctx).complete
    assert event_steps(rig.conn, "protect_restore").count("last_unavailable") == first + 1
    # A later good quote is used: the problem is not remembered as permanent.
    rig.world.last = Decimal("100")
    cp = take_checkpoint(rig.ctx)
    assert cp.complete and cp.snap is not None and cp.snap.last == Decimal("100")
    assert rig.ctx.last_problem is None


def test_a_mark_price_stop_never_asks_for_the_last_price(rig: Rig) -> None:
    rig.world.owner_stop(qty="1", trigger="90")
    rig.world.last_fails = True
    assert restore_stop(rig.ctx).status == "covered"


def test_a_checkpoint_past_the_reread_budget_authorises_nothing_and_says_so(rig: Rig) -> None:
    rig.world.read_delay_s = 4.0
    cp = take_checkpoint(rig.ctx)
    assert not cp.complete and cp.reason == "reread_budget"
    # The symbol budget (4 s) is spent by the position read: no book was asked.
    assert [name for name, _ in rig.world.read_log if name != "server_time_ms"] == ["position_risk"]
    result = restore_stop(rig.ctx)
    assert result.status == "incomplete"
    assert rig.world.wire == []
    assert "budget_breach" in event_steps(rig.conn, "protect_restore")
    assert alert_text("sla_no_proof", SYMBOL) in rig.texts


def test_the_base_reads_share_one_symbol_budget(rig: Rig) -> None:
    # Position and the order book each take 2 s; the 4 s symbol budget is then
    # spent, so the algo book is never asked and the checkpoint is a breach.
    rig.world.read_delay_s = 2.0
    cp = take_checkpoint(rig.ctx)
    assert not cp.complete and cp.reason == "reread_budget"
    asked = [name for name, _symbol in rig.world.read_log if name != "server_time_ms"]
    assert asked == ["position_risk", "open_orders"]
    assert "budget_breach" in event_steps(rig.conn, "protect_restore")


def test_a_checkpoint_asks_each_base_read_once_and_pages_trades_at_most_to_the_cap(rig: Rig) -> None:
    cp = take_checkpoint(rig.ctx)
    assert cp.complete
    asked = [name for name, _symbol in rig.world.read_log]
    assert asked == ["server_time_ms", "position_risk", "open_orders", "open_algo_orders", "user_trades"]
    settings = load_protect_settings(rig.conn)
    assert settings.trades_max_pages == 2 and settings.trades_page_limit == 500
    assert settings.symbol_budget_s == 4
    # A first page that is full, then a short one: two pages, no more.
    rig.world.read_log.clear()
    rig.world.trade_script = [
        [{"id": index, "qty": "0.001"} for index in range(settings.trades_page_limit)],
        [],
    ]
    again = take_checkpoint(rig.ctx)
    assert not again.complete  # the fake book does not hold those trades
    assert [name for name, _symbol in rig.world.read_log].count("user_trades") == 2


def test_a_write_past_its_budget_is_not_counted_as_a_restore(rig: Rig) -> None:
    rig.world.write_delay_s = 4.0
    result = restore_stop(rig.ctx)
    assert result.status == "placed_over_budget"
    steps = event_steps(rig.conn, "protect_restore")
    assert "ok" not in steps and steps[-1] == "budget_breach"
    assert alert_text("sla_no_proof", SYMBOL) in rig.texts
    # The stop is on the book, and nothing was cancelled or doubled.
    assert len(rig.world.algos) == 1 and rig.world.wire_names() == ["place_algo_stop"]


def test_a_stop_that_landed_after_slow_re_reads_is_placed_but_not_claimed_in_time(rig: Rig) -> None:
    # Three 4 s reads fit the 15 s symbol budget, so every checkpoint is complete;
    # it is the extra checkpoint after the -2022 that makes the stop late.
    _override(rig, "quick_reread_budget_s", "30")
    _override(rig, "quick_guard_symbol_budget_s", "15")
    rig.world.read_delay_s = 4.0
    rig.world.script = ["reduce_only"]
    ctx = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts)
    result = restore_stop(ctx)
    assert result.status == "placed_over_budget"
    assert rig.world.wire_names() == ["place_algo_stop", "place_algo_stop"]
    assert event_steps(rig.conn, "protect_restore") == ["fail", "ok", "budget_breach"]
    assert alert_text("sla_no_proof", SYMBOL) in rig.texts


def test_a_quick_restore_inside_every_budget_raises_no_breach(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    assert "budget_breach" not in event_steps(rig.conn, "protect_restore")
    assert alert_text("sla_no_proof", SYMBOL) not in rig.texts


def test_the_write_budget_and_the_transport_timeout_are_separate_settings(rig: Rig) -> None:
    settings = load_protect_settings(rig.conn)
    assert settings.write_budget_s == 3
    assert settings.read_timeout_s == 3
    _override(rig, "quick_protect_write_budget_s", "5")
    assert load_protect_settings(rig.conn).write_budget_s == 5
    assert load_protect_settings(rig.conn).read_timeout_s == 3


# --- pool priority -----------------------------------------------------------


def test_a_queued_restore_is_started_before_a_queued_owner_request_or_settle() -> None:
    jobs: list = []
    hooks = ProtectHooks(
        db_path="x",
        reader_factory=lambda *_a: (None, "x"),
        writer_factory=lambda *_a: (None, "x"),
        runner=jobs.append,
    )
    ran: list[str] = []
    hooks.execute = lambda task: ran.append(task.symbol) or "ok"  # type: ignore[method-assign]
    running = Task(TASK_SETTLE, "demo", "fp", "AAAUSDT", "i-a")
    owner = Task(TASK_OWNER, "demo", "fp", "BBBUSDT", "i-b")
    settle = Task(TASK_SETTLE, "demo", "fp", "CCCUSDT", "i-c")
    restore = Task(TASK_RESTORE, "demo", "fp", "DDDUSDT", "i-d")
    with hooks._lock:
        hooks._limit = 1
        hooks._running.add(running.key)
        for item in (owner, settle, restore):
            hooks._queued.append(item)
            hooks._queued_keys.add(item.key)
    hooks._finished(running)
    jobs[0]()
    assert ran == ["DDDUSDT"]
    jobs[1]()
    assert ran == ["DDDUSDT", "CCCUSDT"]
    jobs[2]()
    assert ran == ["DDDUSDT", "CCCUSDT", "BBBUSDT"]
    assert hooks.slots_in_use() == 0


# --- the environment gate ----------------------------------------------------


@pytest.mark.parametrize(
    ("assist", "quick", "venue", "kind", "reason"),
    [
        ("off", "dryrun", "paper", ROUTE_NONE, "assist_off"),
        ("", "dryrun", "paper", ROUTE_NONE, "assist_off"),
        ("off", "testnet", "demo", ROUTE_NONE, "assist_off"),
        ("testnet", "dryrun", "paper", ROUTE_PAPER, "dryrun"),
        ("live", "dryrun", "paper", ROUTE_PAPER, "dryrun"),
        ("testnet", "off", "demo", ROUTE_EXCHANGE, "ok"),
        ("live", "off", "live", ROUTE_EXCHANGE, "ok"),
        ("testnet", "dryrun", "demo", ROUTE_NONE, "dryrun_no_exchange"),
    ],
)
def test_the_route_reads_the_environment_with_assist_off_first(
    monkeypatch: pytest.MonkeyPatch, assist: str, quick: str, venue: str, kind: str, reason: str
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", assist)
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", quick)
    route = route_from_env("on", venue)
    assert (route.kind, route.reason) == (kind, reason)


# --- source pins -------------------------------------------------------------

_SRC = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"


def test_the_owner_module_names_no_venue_call_and_the_read_pass_hands_off_empty_outcomes() -> None:
    owner = (_SRC / "owner_actions.py").read_text(encoding="utf-8")
    for banned in (
        "place_algo_stop",
        "market_order",
        "cancel_order",
        "cancel_algo",
        "deliver_signed",
        "send_write",
        "os.environ",
        "reader",
        "writer",
    ):
        assert banned not in owner, banned
    assert "close owner" not in owner.lower()
    guard = (_SRC / "guard.py").read_text(encoding="utf-8")
    hand = guard[guard.index("def _hand_to_protect") : guard.index("def _waved")]
    assert "not outcome.actions" not in hand


def test_no_new_module_calls_a_signed_write_outside_send_write() -> None:
    for name in ("protect_settle.py", "protect_restore.py", "protect_close.py", "protect_pool.py"):
        text = (_SRC / name).read_text(encoding="utf-8")
        assert re.search(r"deliver_signed|_sign_params|BinanceTradeClient", text) is None, name
