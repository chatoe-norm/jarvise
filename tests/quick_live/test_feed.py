"""Feed pass. Injected readers only. No socket and no exchange write."""

from __future__ import annotations

import httpx
import pytest
from tests.quick_live.fake_binance import FakeBinance
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.support import READ_FP, TRADE_FP, Clock, connect
from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account, _admit
from tests.quick_live.test_ledger_matrix import _plant

from jarvise_assist.quick_live.errors import READ_FAIL_CLOSED, reason_th
from jarvise_assist.quick_live.feed import feed_status, run_feed_pass
from jarvise_assist.quick_live.identity import ExecIdentity
from jarvise_assist.quick_live.reader import QuickLedgerReader
from jarvise_assist.quick_live.repo import set_inert_override, stamp_intent
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE, QuickReadError, QuickTransport
from jarvise_exchange.binance_spot import BinanceAuth

pytestmark = pytest.mark.usefixtures("_no_socket")

_SEEN: list[str] = []


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


class _ReadOnlyBook(FakeBinance):
    def market_order(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("write")

    def place_algo_stop(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("write")

    def cancel_order(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("write")

    def cancel_algo(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("write")

    def cancel_algo_by_client_id(self, **kwargs: object) -> dict[str, object]:
        raise AssertionError("write")


class _Flaky(_ReadOnlyBook):
    def __init__(self) -> None:
        super().__init__()
        self.fail = True

    def server_time_ms(self) -> int:
        self._rec("server_time_ms")
        if self.fail:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))
        return self.server_ms


def _note(request: httpx.Request) -> None:
    assert request.method == "GET"
    _SEEN.append(request.url.path)


def _stamp(conn, fp: str) -> None:
    stamped = stamp_intent(
        conn,
        ExecIdentity(
            venue=VENUE,
            account_fp=fp,
            trade_key_fp=TRADE_FP,
            read_key_fp=READ_FP,
            trade_key_id="trade-a",
            read_key_id="read-a",
            credential_era=0,
            origin="quick",
            cfg_version=3,
            position_gen=0,
            audit_degraded=0,
            symbol="BTCUSDT",
            intent_id="intent-1",
        ),
        WALL,
    )
    assert stamped.ok, stamped.reason


def _planned(tmp_path, name: str, *, stamp: bool):
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp).ok
    if stamp:
        _stamp(conn, fp)
    return conn, fp


def _income_rows(conn) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM assist_quick_ledger_entry WHERE source='income'").fetchone()
    return int(row["n"])


def _failures(conn, fp: str) -> int | None:
    row = conn.execute(
        """
        SELECT consecutive_failures FROM assist_quick_feed_state
        WHERE venue=? AND account_fp=?
        """,
        (VENUE, fp),
    ).fetchone()
    if row is None:
        return None
    return int(row["consecutive_failures"])


def test_skip_makes_zero_reader_calls(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "skip.db", stamp=False)
    try:
        book = _ReadOnlyBook()
        book.server_ms = WALL
        result = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL)
        assert result.ok and result.reason == "skipped"
        assert result.unarmed_tracked == 1
        assert book.calls == []
        assert feed_status(conn, VENUE, fp, now_ms=WALL).reason == "idle"
        assert feed_status(conn, VENUE, fp, now_ms=WALL).active is False
        assert _failures(conn, fp) is None
    finally:
        conn.close()


def test_armed_pass_repairs_once_and_income_is_idempotent(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "armed.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        book = _ReadOnlyBook()
        book.server_ms = WALL
        book.incomes.append(
            {
                "symbol": "BTCUSDT",
                "incomeType": "FUNDING_FEE",
                "income": "-0.01",
                "time": WALL,
                "tranId": "fee-1",
            }
        )
        first = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL)
        assert first.ok and first.reason == "repaired"
        assert first.unarmed_tracked == 0
        assert any(name == "server_time_ms" for name, _payload in book.calls)
        assert _income_rows(conn) == 1
        calls = len(book.calls)
        second = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL + 1)
        assert second.ok and second.reason == "repaired"
        assert len(book.calls) > calls
        assert _income_rows(conn) == 1
        status = feed_status(conn, VENUE, fp, now_ms=WALL + 1)
        assert status.reason == "ok" and status.active is True and status.age_ms == 0
    finally:
        conn.close()


def test_failures_alert_once_until_a_success(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "fail.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        assert set_inert_override(conn, "quick_alert_fail_passes", 3, WALL).ok
        book = _Flaky()
        book.server_ms = WALL
        alerts: list[str] = []
        for _step in range(2):
            result = run_feed_pass(
                conn,
                book,
                venue=VENUE,
                account_fp=fp,
                now_ms=WALL,
                alert=lambda kind, _payload: alerts.append(kind),
            )
            assert result.ok is False and result.reason == "reader_io"
        assert alerts == []
        assert feed_status(conn, VENUE, fp, now_ms=WALL).reason == "failing"
        third = run_feed_pass(
            conn,
            book,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert third.reason == "reader_io"
        assert alerts == ["feed_failing"]
        run_feed_pass(
            conn,
            book,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert alerts == ["feed_failing"]
        book.fail = False
        ok = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL + 5)
        assert ok.ok
        assert _failures(conn, fp) == 0
        book.fail = True
        for _step in range(3):
            run_feed_pass(
                conn,
                book,
                venue=VENUE,
                account_fp=fp,
                now_ms=WALL + 6,
                alert=lambda kind, _payload: alerts.append(kind),
            )
        assert alerts == ["feed_failing", "feed_failing"]
    finally:
        conn.close()


def test_status_stale_and_failing_and_skip_keeps_the_counter(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "status.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        book = _ReadOnlyBook()
        book.server_ms = WALL
        assert run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL).ok
        fresh = feed_status(conn, VENUE, fp, now_ms=WALL + 90_000)
        assert fresh.reason == "ok" and fresh.active is True
        stale = feed_status(conn, VENUE, fp, now_ms=WALL + 90_001)
        assert stale.reason == "stale" and stale.active is False and stale.age_ms == 90_001
        book_fail = _Flaky()
        book_fail.server_ms = WALL
        assert (
            run_feed_pass(conn, book_fail, venue=VENUE, account_fp=fp, now_ms=WALL + 90_002).reason
            == "reader_io"
        )
        preferred = feed_status(conn, VENUE, fp, now_ms=WALL + 200_000)
        assert preferred.reason == "failing"
        assert preferred.last_ok_ms == WALL
        held = _failures(conn, fp)
        before = len(book.calls)
        conn.execute("DELETE FROM assist_quick_identity")
        conn.commit()
        skipped = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL + 1)
        assert skipped.reason == "skipped"
        assert len(book.calls) == before
        assert _failures(conn, fp) == held
        idle = feed_status(conn, VENUE, fp, now_ms=WALL + 200_000)
        assert idle.reason == "idle" and idle.active is False
        assert _failures(conn, fp) == held
    finally:
        conn.close()


def _http_reader(tmp_path, name: str, handler):
    seen: list[str] = []
    clock = Clock(WALL, 0)

    def wrapped(request: httpx.Request) -> httpx.Response:
        _note(request)
        seen.append(request.url.path)
        return handler(request)

    transport = QuickTransport(
        base_url=DEMO_FAPI_BASE,
        client=httpx.Client(transport=httpx.MockTransport(wrapped), trust_env=False),
        venue="demo",
        conn=connect(tmp_path, f"{name}-rate.db"),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
    )
    auth = BinanceAuth(api_key="read-key", hmac_secret="read-secret")
    return QuickLedgerReader(transport, auth), seen


def test_equity_sample_interval_and_zero_means_off(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "equity.db", stamp=True)
    try:
        balance = {"status": 200, "body": [{"asset": "USDT", "balance": "10", "availableBalance": "8"}]}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/fapi/v1/time":
                return httpx.Response(200, json={"serverTime": WALL})
            if request.url.path == "/fapi/v3/balance":
                return httpx.Response(balance["status"], json=balance["body"])
            return httpx.Response(200, json=[])

        reader, seen = _http_reader(tmp_path, "equity", handler)
        alerts: list[str] = []
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        assert run_feed_pass(conn, reader, venue=VENUE, account_fp=fp, now_ms=WALL).ok
        assert "/fapi/v3/balance" not in seen
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_equity_sample").fetchone()[0] == 0

        assert set_inert_override(conn, "quick_equity_sample_interval_s", 300, WALL).ok
        assert run_feed_pass(
            conn,
            reader,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL + 1,
            alert=lambda kind, _payload: alerts.append(kind),
        ).ok
        row = conn.execute(
            "SELECT wallet_usdt, upnl_usdt, equity_usdt, source FROM assist_quick_equity_sample"
        ).fetchone()
        assert row["wallet_usdt"] == "10"
        assert row["upnl_usdt"] == "0"
        assert row["equity_usdt"] == "10"
        assert row["source"] == "feed"
        assert alerts == []
        assert run_feed_pass(conn, reader, venue=VENUE, account_fp=fp, now_ms=WALL + 1_000).ok
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_equity_sample").fetchone()[0] == 1
        assert run_feed_pass(conn, reader, venue=VENUE, account_fp=fp, now_ms=WALL + 1 + 300_001).ok
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_equity_sample").fetchone()[0] == 2

        balance["status"] = 500
        balance["body"] = {"code": -1000, "msg": "down"}
        failed = run_feed_pass(
            conn,
            reader,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL + 1 + 300_001 + 300_001,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert failed.ok and failed.reason == "repaired"
        assert alerts == ["equity_sample_failed"]
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_equity_sample").fetchone()[0] == 2
    finally:
        conn.close()


class _WalletFail(_ReadOnlyBook):
    def __init__(self) -> None:
        super().__init__()
        self.balance_reads = 0

    def usdt_wallet(self) -> tuple[object, object]:
        self.balance_reads += 1
        raise QuickReadError("down")

    def cached_unrealized_usdt(self) -> str:
        return "0"


class _Boom(_ReadOnlyBook):
    def server_time_ms(self) -> int:
        raise RuntimeError("boom")


def test_stamped_and_unrun_is_never_run(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "never.db", stamp=True)
    try:
        status = feed_status(conn, VENUE, fp, now_ms=WALL)
        assert status.reason == "never_run" and status.active is False
    finally:
        conn.close()


def test_equity_failure_alerts_once_and_reads_balance_once(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "equity-streak.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 300, WALL).ok
        book = _WalletFail()
        book.server_ms = WALL
        alerts: list[str] = []
        first = run_feed_pass(
            conn,
            book,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert first.ok
        second = run_feed_pass(
            conn,
            book,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL + 1_000,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert second.ok
        assert alerts == ["equity_sample_failed"]
        assert book.balance_reads == 1
    finally:
        conn.close()


def test_repair_exception_is_internal_and_counted(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "internal.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        result = run_feed_pass(conn, _Boom(), venue=VENUE, account_fp=fp, now_ms=WALL)
        assert result.ok is False and result.reason == "internal"
        assert _failures(conn, fp) == 1
    finally:
        conn.close()


def test_bad_setting_alerts_and_does_not_raise(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "settings.db", stamp=True)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('quick_equity_sample_interval_s', 'nope', 'test', ?)
            """,
            (WALL,),
        )
        conn.commit()
        book = _ReadOnlyBook()
        book.server_ms = WALL
        alerts: list[str] = []
        result = run_feed_pass(
            conn,
            book,
            venue=VENUE,
            account_fp=fp,
            now_ms=WALL,
            alert=lambda kind, _payload: alerts.append(kind),
        )
        assert result.ok is False and result.reason == "internal"
        assert alerts == ["feed_settings"]
        assert book.calls == []
    finally:
        conn.close()


def test_pending_repair_and_a_rate_ban_are_visible(tmp_path) -> None:
    conn, fp = _planned(tmp_path, "pending.db", stamp=True)
    try:
        assert set_inert_override(conn, "quick_equity_sample_interval_s", 0, WALL).ok
        _plant(conn, fp, attempt_id="sent-1", client_id="cid-sent", state="SENT", dispatch=True)
        book = _ReadOnlyBook()
        book.server_ms = WALL
        result = run_feed_pass(conn, book, venue=VENUE, account_fp=fp, now_ms=WALL)
        assert result.ok and result.reason == "pending"
        status = feed_status(conn, VENUE, fp, now_ms=WALL)
        assert status.reason == "pending" and status.active is True
        conn.execute(
            """
            INSERT INTO assist_quick_rate_state (
                venue, scope, scope_id, kind, interval_s, used,
                cooldown_until_ms, ban_until_ms, updated_at_ms
            ) VALUES (?, 'ip', 'egress', 'ip_weight', 60, 0, NULL, ?, ?)
            """,
            (VENUE, WALL + 60_000, WALL),
        )
        conn.commit()
        banned = feed_status(conn, VENUE, fp, now_ms=WALL)
        assert banned.reason == "banned" and banned.active is False
        conn.execute("DELETE FROM assist_quick_identity")
        conn.commit()
        idle = feed_status(conn, VENUE, fp, now_ms=WALL)
        assert idle.reason == "idle" and idle.active is False
        assert _failures(conn, fp) == 0
    finally:
        conn.close()


def test_every_recorded_feed_request_was_get() -> None:
    assert _SEEN
    assert all(path.startswith("/fapi/") for path in _SEEN)
