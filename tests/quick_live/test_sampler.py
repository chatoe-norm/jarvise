"""Spread sampler lane and the confirm hook (PR-4a-3). No socket, no sleep."""

from __future__ import annotations

import ast
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import connect

from jarvise_assist.quick_live import sampler as sampler_mod
from jarvise_assist.quick_live.monitor import current_monitor, start_quick_monitor
from jarvise_assist.quick_live.quote import QUICK_UNIVERSE
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_live.sampler import (
    confirm_sample_worker,
    prune_samples,
    run_sample_lane,
    sampling_on,
    schedule_confirm_sample,
)
from jarvise_assist.quick_live.transport import LIVE_FAPI_BASE

NOW = 1_700_000_000_000
DAY = 86_400_000


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    monkeypatch.setattr(sampler_mod, "_CONFIRM_SLOT", threading.BoundedSemaphore(1))
    yield
    running = current_monitor()
    if running is not None:
        running.stop()


def _rows(symbols: tuple[str, ...], kind: str, time_ms: int) -> list[dict[str, Any]]:
    if kind == "book":
        return [
            {
                "symbol": s,
                "bidPrice": "100",
                "bidQty": "1",
                "askPrice": "100.02",
                "askQty": "1",
                "time": time_ms,
            }
            for s in symbols
        ]
    if kind == "premium":
        return [{"symbol": s, "markPrice": "100.01", "indexPrice": "100", "time": time_ms} for s in symbols]
    return [{"symbol": s, "price": "100", "time": time_ms} for s in symbols]


class Exchange:
    """Records every request. Answers all-symbols or one-symbol public replies."""

    def __init__(self, *, status: int = 200, extra: tuple[str, ...] = ("LTCUSDT",)) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status
        self.extra = extra
        self.time_ms = NOW - 50
        self.fail_path: str | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"code": -1003, "msg": "too many"})
        if self.fail_path is not None and request.url.path == self.fail_path:
            return httpx.Response(500, json={"code": -1000, "msg": "boom"})
        query = dict(parse_qsl(request.url.query.decode("ascii")))
        kind = {
            "/fapi/v1/ticker/bookTicker": "book",
            "/fapi/v1/premiumIndex": "premium",
            "/fapi/v1/ticker/price": "price",
        }[request.url.path]
        if "symbol" in query:
            return httpx.Response(200, json=_rows((query["symbol"],), kind, self.time_ms)[0])
        return httpx.Response(200, json=_rows((*QUICK_UNIVERSE, *self.extra), kind, self.time_ms))

    def factory(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), trust_env=False)


def _turn_on(conn: sqlite3.Connection) -> None:
    assert set_inert_override(conn, "quick_spread_sampling_on", "on", NOW).ok


def _samples(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM assist_quick_spread_sample ORDER BY id").fetchall()


def _no_client() -> httpx.Client:
    raise AssertionError("client built while sampling is off")


def test_default_is_off_and_off_builds_no_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _no_client)
    conn = connect(tmp_path)
    try:
        assert sampling_on(conn) is False
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW)
        assert out.status == "off"
        assert _samples(conn) == []
    finally:
        conn.close()


def test_on_cycle_reads_three_live_public_paths_and_writes_universe_rows(tmp_path: Path) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        ticks = iter([10.0, 10.075])
        out = run_sample_lane(
            conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory, mono=lambda: next(ticks)
        )
        assert out.status == "ok" and out.rows == 8 and out.errors == 0
        assert [r.url.path for r in exchange.requests] == [
            "/fapi/v1/ticker/bookTicker",
            "/fapi/v1/premiumIndex",
            "/fapi/v1/ticker/price",
        ]
        for request in exchange.requests:
            assert request.method == "GET"
            assert str(request.url).startswith(LIVE_FAPI_BASE + "/")
            assert request.url.query == b""
            assert "x-mbx-apikey" not in {k.lower() for k in request.headers}
        rows = _samples(conn)
        assert [r["symbol"] for r in rows] == list(QUICK_UNIVERSE)
        assert {r["venue"] for r in rows} == {"live"}
        assert {r["source"] for r in rows} == {"interval"}
        first = rows[0]
        assert (first["bid"], first["ask"], first["spread_bps"]) == ("100", "100.02", "1.9998")
        assert (first["mark"], first["last"], first["mark_last_dev_pct"]) == ("100.01", "100", "0.01")
        # Fetch age from the bookTicker send, not the book's own last-change time.
        assert first["quote_age_ms"] == 75
        assert first["ts_ms"] == NOW
    finally:
        conn.close()


def test_prune_deletes_only_old_rows_of_its_own_table(tmp_path: Path) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        conn.execute(
            "INSERT INTO assist_quick_spread_sample (ts_ms, venue, symbol, source) VALUES (?,?,?,?)",
            (NOW - 31 * DAY, "live", "BTCUSDT", "interval"),
        )
        conn.execute(
            "INSERT INTO assist_quick_spread_sample (ts_ms, venue, symbol, source) VALUES (?,?,?,?)",
            (NOW - 29 * DAY, "live", "BTCUSDT", "interval"),
        )
        conn.execute(
            "INSERT INTO assist_quick_equity_sample "
            "(ts_ms, venue, account_fp, wallet_usdt, upnl_usdt, equity_usdt, source) VALUES (?,?,?,?,?,?,?)",
            (NOW - 400 * DAY, "live", "fp", "1", "0", "1", "feed"),
        )
        conn.commit()
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.pruned == 1
        kept = conn.execute("SELECT ts_ms FROM assist_quick_spread_sample ORDER BY ts_ms").fetchall()
        assert kept[0]["ts_ms"] == NOW - 29 * DAY
        assert len(kept) == 9
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_equity_sample").fetchone()[0] == 1
        assert prune_samples(conn, now_ms=NOW + 30 * DAY, retention_days=1) == 9
    finally:
        conn.close()


def test_read_failure_writes_nothing_and_does_not_raise(tmp_path: Path) -> None:
    exchange = Exchange()
    exchange.fail_path = "/fapi/v1/premiumIndex"
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "read_failed"
        assert _samples(conn) == []
        assert len(exchange.requests) == 2
    finally:
        conn.close()


def test_rate_limit_stops_the_cycle_and_holds_the_next_one(tmp_path: Path) -> None:
    exchange = Exchange(status=429)
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "read_failed"
        assert len(exchange.requests) == 1
        exchange.status = 200
        again = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert again.status == "read_failed"
        assert len(exchange.requests) == 1
        assert _samples(conn) == []
    finally:
        conn.close()


def test_db_failure_is_reported_not_raised(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def boom(*_a: object, **_k: object) -> int:
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(sampler_mod, "insert_samples", boom)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "db_failed"
    finally:
        conn.close()


def test_unreadable_setting_counts_as_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _no_client)
    conn = connect(tmp_path)
    try:
        conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) VALUES (?,?,?,?)",
            ("quick_spread_sampling_on", "maybe", "cli", NOW),
        )
        conn.commit()
        assert sampling_on(conn) is False
        assert run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW).status == "off"
    finally:
        conn.close()


def test_new_modules_have_no_write_or_signed_path() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"
    banned = {
        "deliver_signed",
        "signed_read",
        "market_order",
        "place_algo_stop",
        "BinanceAuth",
        "POST",
        "DELETE",
        "PUT",
    }
    for name in ("quote.py", "sampler.py", "candles.py"):
        tree = ast.parse((root / name).read_text(encoding="utf-8"))
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
        names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        strings = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert not (names & banned), name
        assert not ({s.strip() for s in strings} & banned), name
        assert not any(n.startswith("cancel") for n in names), name


# --- monitor lane ---------------------------------------------------------


def test_sample_lane_cadence_and_off_makes_no_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _no_client)
    recorded: list[float] = []

    def wait(seconds: float) -> bool:
        recorded.append(seconds)
        return True

    monitor = start_quick_monitor(
        db_path=tmp_path / "lane.db", wait=wait, start_thread=False, clock=lambda: NOW
    )
    assert monitor is not None
    try:
        monitor.start_lane("sample")
        monitor.join_lane("sample", 2)
        assert recorded == [300.0]
        assert monitor.crashes("sample") == 0
    finally:
        monitor.stop()


def test_sample_lane_runs_the_pass_and_picks_up_a_runtime_flip(tmp_path: Path) -> None:
    exchange = Exchange()
    db = tmp_path / "flip.db"
    seen: list[str] = []

    def sample_pass(conn: sqlite3.Connection, **kwargs: Any) -> object:
        out = run_sample_lane(conn, client_factory=exchange.factory, **kwargs)
        seen.append(out.status)
        return out

    calls = {"n": 0}

    def wait(_seconds: float) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            setup = connect(tmp_path, "flip.db")
            try:
                _turn_on(setup)
            finally:
                setup.close()
            return False
        return True

    monitor = start_quick_monitor(
        db_path=db, wait=wait, start_thread=False, clock=lambda: NOW, sample_pass=sample_pass
    )
    assert monitor is not None
    try:
        monitor.start_lane("sample")
        monitor.join_lane("sample", 5)
        assert seen == ["off", "ok"]
        assert len(exchange.requests) == 3
    finally:
        monitor.stop()


def test_sample_lane_crash_is_restarted_like_other_lanes(tmp_path: Path) -> None:
    def crash(_conn: sqlite3.Connection, **_kwargs: Any) -> object:
        raise RuntimeError("boom")

    monitor = start_quick_monitor(
        db_path=tmp_path / "crash.db",
        wait=lambda _s: True,
        start_thread=False,
        clock=lambda: NOW,
        sample_pass=crash,
    )
    assert monitor is not None
    try:
        monitor.start_lane("sample")
        monitor.join_lane("sample", 2)
        monitor.reap()
        assert monitor.crashes("sample") == 1
        assert monitor.crashes("guard") == 0
    finally:
        monitor.stop()


def test_off_guard_starts_no_sample_lane(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "off")
    assert start_quick_monitor(db_path=tmp_path / "off.db") is None
    assert "quick-sample" not in {thread.name for thread in threading.enumerate()}


def test_supervisor_starts_three_lanes_and_sampling_off_builds_no_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("JARVISE_QUICK_GUARD", raising=False)
    built: list[int] = []

    def no_client(*_a: object, **_k: object) -> None:
        built.append(1)
        raise AssertionError("client")

    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", no_client)
    passes: list[str] = []
    done = threading.Event()

    def sample_pass(conn: sqlite3.Connection, **kwargs: Any) -> object:
        out = run_sample_lane(conn, **kwargs)
        passes.append(out.status)
        done.set()
        return out

    monitor = start_quick_monitor(db_path=tmp_path / "sup.db", sample_pass=sample_pass)
    assert monitor is not None
    try:
        assert done.wait(5)
        assert passes[0] == "off"
        assert built == []
        names = {thread.name for thread in threading.enumerate()}
        assert {"quick-monitor", "quick-sample"} <= names
    finally:
        monitor.stop()


# --- confirm hook ---------------------------------------------------------


class Spawn:
    def __init__(self) -> None:
        self.works: list[Callable[[], None]] = []

    def __call__(self, work: Callable[[], None]) -> None:
        self.works.append(work)


def test_hook_off_starts_nothing(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    spawn = Spawn()
    try:
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is False
        assert spawn.works == []
    finally:
        conn.close()


def test_hook_on_samples_one_symbol_in_the_background(tmp_path: Path) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    spawn = Spawn()
    try:
        _turn_on(conn)
        assert (
            schedule_confirm_sample(conn, {"symbol": "ethusdt"}, spawn=spawn, client_factory=exchange.factory)
            is True
        )
        assert exchange.requests == []
        assert _samples(conn) == []
        spawn.works[0]()
        assert [r.url.path for r in exchange.requests] == [
            "/fapi/v1/ticker/bookTicker",
            "/fapi/v1/premiumIndex",
            "/fapi/v1/ticker/price",
        ]
        for request in exchange.requests:
            assert dict(parse_qsl(request.url.query.decode("ascii"))) == {"symbol": "ETHUSDT"}
            assert request.method == "GET"
            assert "x-mbx-apikey" not in {k.lower() for k in request.headers}
        rows = _samples(conn)
        assert [(r["symbol"], r["source"], r["venue"]) for r in rows] == [("ETHUSDT", "confirm", "live")]
        assert schedule_confirm_sample(conn, {"symbol": "ETHUSDT"}, spawn=spawn) is True
    finally:
        conn.close()


def test_hook_ignores_symbols_outside_the_universe(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    spawn = Spawn()
    try:
        _turn_on(conn)
        assert schedule_confirm_sample(conn, {"symbol": "LTCUSDT"}, spawn=spawn) is False
        assert schedule_confirm_sample(conn, {}, spawn=spawn) is False
        assert spawn.works == []
    finally:
        conn.close()


def test_hook_allows_one_worker_and_releases_the_slot(tmp_path: Path) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    spawn = Spawn()
    try:
        _turn_on(conn)
        assert schedule_confirm_sample(
            conn, {"symbol": "BTCUSDT"}, spawn=spawn, client_factory=exchange.factory
        )
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is False
        assert len(spawn.works) == 1
        spawn.works[0]()
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is True
        spawn.works[1]()
    finally:
        conn.close()


def test_hook_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def bad_spawn(_work: Callable[[], None]) -> None:
            raise RuntimeError("no thread")

        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=bad_spawn) is False
        spawn = Spawn()
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is True
        spawn.works[0] = lambda: None
        monkeypatch.setattr(sampler_mod, "_CONFIRM_SLOT", threading.BoundedSemaphore(1))

        def boom(_conn: sqlite3.Connection) -> bool:
            raise RuntimeError("setting")

        monkeypatch.setattr(sampler_mod, "sampling_on", boom)
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is False
        assert schedule_confirm_sample(conn, None, spawn=spawn) is False  # type: ignore[arg-type]
    finally:
        conn.close()


def test_worker_failure_and_budget_write_nothing(tmp_path: Path) -> None:
    exchange = Exchange()
    exchange.fail_path = "/fapi/v1/ticker/price"
    db = tmp_path / "w.db"
    conn = connect(tmp_path, "w.db")
    conn.close()
    out = confirm_sample_worker(
        db, "BTCUSDT", budget_ms=1000, max_age_ms=3000, client_factory=exchange.factory
    )
    assert out.status == "read_failed"
    ticks = iter([0.0, 0.0, 0.5, 2.0, 2.0, 2.0])
    slow = Exchange()
    out = confirm_sample_worker(
        db,
        "BTCUSDT",
        budget_ms=1000,
        max_age_ms=3000,
        client_factory=slow.factory,
        mono=lambda: next(ticks),
    )
    assert out.status == "read_failed"
    assert len(slow.requests) == 1
    check = connect(tmp_path, "w.db")
    try:
        assert _samples(check) == []
    finally:
        check.close()


def test_parse_raise_is_parse_failed_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def boom(*_a: object, **_k: object) -> object:
            raise ArithmeticError("absurd")

        monkeypatch.setattr(sampler_mod, "parse_quotes", boom)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "parse_failed"
        assert _samples(conn) == []
    finally:
        conn.close()


def test_absurd_book_values_do_not_crash_the_lane(tmp_path: Path) -> None:
    exchange = Exchange()
    original = exchange.handler

    def absurd(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.url.path == "/fapi/v1/premiumIndex":
            rows = response.json()
            for row in rows:
                row["markPrice"] = "9E+999999"
            return httpx.Response(200, json=rows)
        if request.url.path == "/fapi/v1/ticker/price":
            rows = response.json()
            for row in rows:
                row["price"] = "1E-999999"
            return httpx.Response(200, json=rows)
        return response

    exchange.handler = absurd  # type: ignore[method-assign]
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status in {"ok", "parse_failed"}
    finally:
        conn.close()


def test_zero_valid_rows_is_parse_failed(tmp_path: Path) -> None:
    exchange = Exchange()
    exchange.extra = ()
    original = exchange.handler

    def crossed(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.url.path == "/fapi/v1/ticker/bookTicker":
            rows = response.json()
            for row in rows:
                row["askPrice"] = "1"
            return httpx.Response(200, json=rows)
        return response

    exchange.handler = crossed  # type: ignore[method-assign]
    conn = connect(tmp_path)
    try:
        _turn_on(conn)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "parse_failed" and out.errors >= 8
        assert _samples(conn) == []
    finally:
        conn.close()


def test_prune_runs_per_symbol(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        for symbol in ("BTCUSDT", "ETHUSDT", "PAXGUSDT"):
            for ts in (NOW - 40 * DAY, NOW - DAY):
                conn.execute(
                    "INSERT INTO assist_quick_spread_sample (ts_ms, venue, symbol, source) VALUES (?,?,?,?)",
                    (ts, "live", symbol, "interval"),
                )
        conn.commit()
        assert prune_samples(conn, now_ms=NOW, retention_days=30) == 3
        left = conn.execute("SELECT symbol, ts_ms FROM assist_quick_spread_sample ORDER BY symbol").fetchall()
        assert [(r["symbol"], r["ts_ms"]) for r in left] == [
            ("BTCUSDT", NOW - DAY),
            ("ETHUSDT", NOW - DAY),
            ("PAXGUSDT", NOW - DAY),
        ]
        plan = " ".join(
            str(row[-1])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM assist_quick_spread_sample WHERE symbol = ? AND ts_ms < ?",
                ("BTCUSDT", NOW),
            )
        )
        assert "USING" in plan and "INDEX" in plan
    finally:
        conn.close()


def test_worker_does_not_migrate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import jarvise_ingest.db as ingest_db

    db = tmp_path / "w.db"
    connect(tmp_path, "w.db").close()

    def no_migrate(*_a: object, **_k: object) -> None:
        raise AssertionError("confirm worker ran migrate")

    monkeypatch.setattr(ingest_db, "migrate", no_migrate)
    monkeypatch.setattr(ingest_db, "open_db", no_migrate)
    exchange = Exchange()
    out = confirm_sample_worker(
        db, "BTCUSDT", budget_ms=1000, max_age_ms=3000, client_factory=exchange.factory
    )
    assert out.status == "ok"
    monkeypatch.undo()
    check = connect(tmp_path, "w.db")
    try:
        assert [r["source"] for r in _samples(check)] == ["confirm"]
    finally:
        check.close()


def test_spawn_that_ran_work_then_raised_releases_once(tmp_path: Path) -> None:
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def run_then_raise(work: Callable[[], None]) -> None:
            work()
            raise RuntimeError("after start")

        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=run_then_raise) is False
        # Released exactly once: one acquire works, a second is refused, no over-release error.
        assert sampler_mod._CONFIRM_SLOT.acquire(blocking=False) is True
        assert sampler_mod._CONFIRM_SLOT.acquire(blocking=False) is False
        sampler_mod._CONFIRM_SLOT.release()
    finally:
        conn.close()


def test_serializer_fault_is_db_failed_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def boom(_value: object) -> str:
            raise MemoryError("huge")

        monkeypatch.setattr(sampler_mod, "decimal_text", boom)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "db_failed"
        assert _samples(conn) == []
    finally:
        conn.close()


def test_prune_failure_keeps_written_rows_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exchange = Exchange()
    conn = connect(tmp_path)
    try:
        _turn_on(conn)

        def boom(*_a: object, **_k: object) -> int:
            raise sqlite3.OperationalError("locked")

        monkeypatch.setattr(sampler_mod, "prune_samples", boom)
        out = run_sample_lane(conn, now_ms=NOW, clock=lambda: NOW, client_factory=exchange.factory)
        assert out.status == "ok" and out.rows == 8 and out.pruned == 0
        assert len(_samples(conn)) == 8
    finally:
        conn.close()


def test_worker_zero_valid_rows_is_parse_failed(tmp_path: Path) -> None:
    exchange = Exchange()
    original = exchange.handler

    def crossed(request: httpx.Request) -> httpx.Response:
        response = original(request)
        if request.url.path == "/fapi/v1/ticker/bookTicker":
            row = response.json()
            row["askPrice"] = "1"
            return httpx.Response(200, json=row)
        return response

    exchange.handler = crossed  # type: ignore[method-assign]
    db = tmp_path / "w.db"
    connect(tmp_path, "w.db").close()
    out = confirm_sample_worker(
        db, "BTCUSDT", budget_ms=1000, max_age_ms=3000, client_factory=exchange.factory
    )
    assert out.status == "parse_failed"
    check = connect(tmp_path, "w.db")
    try:
        assert _samples(check) == []
    finally:
        check.close()


def test_sample_lane_crash_alert_says_observation_only(tmp_path: Path) -> None:
    from jarvise_assist.quick_live.alerts import Alerter, alert_text

    sent: list[str] = []
    monitor = start_quick_monitor(
        db_path=tmp_path / "alert.db",
        wait=lambda _s: True,
        start_thread=False,
        clock=lambda: NOW,
        alerter=Alerter(lambda text: sent.append(text) or 1),
    )
    assert monitor is not None
    try:
        monitor._crashes["sample"] = 9
        monitor._maybe_alert("sample")
        monitor._crashes["guard"] = 9
        monitor._maybe_alert("guard")
    finally:
        monitor.stop()
    assert len(sent) == 2
    assert sent[0] != alert_text("lane_crash", "sample") and "สเปรด" in sent[0]
    assert sent[1] == alert_text("lane_crash", "guard")


def test_guard_env_off_disables_the_confirm_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = connect(tmp_path)
    spawn = Spawn()
    try:
        _turn_on(conn)
        monkeypatch.setenv("JARVISE_QUICK_GUARD", " OFF ")
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is False
        assert spawn.works == []
        monkeypatch.setenv("JARVISE_QUICK_GUARD", "alert")
        assert schedule_confirm_sample(conn, {"symbol": "BTCUSDT"}, spawn=spawn) is True
        assert len(spawn.works) == 1
    finally:
        conn.close()
