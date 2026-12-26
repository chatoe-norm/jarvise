"""Scripted GET-only tests for the account-snapshot writer."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import _settings

from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    MARKER_NAME,
    load_and_assess,
)
from jarvise_trader.read_settings import catalog_int
from jarvise_trader.settings import TraderSettings
from jarvise_trader_writer.account_snapshot import build_service, main, quiet_auth
from jarvise_trader_writer.read_client import (
    HttpReply,
    HttpxGetTransport,
    ReadFailure,
    SnapshotReader,
    TimedBody,
    _error_code,
    _shape_ok,
    assist_watch_poll_weight,
    header_weight,
    steady_cycle_weight,
)
from jarvise_trader_writer.service import (
    WriterService,
    _prepare_dir,
    _rows,
    _success_log_line,
    _write_status,
)

FIXTURES = Path(__file__).parent / "fixtures"
ROOT = Path(__file__).resolve().parents[2]
AUTH = BinanceAuth(api_key="placeholder-key", hmac_secret="placeholder-hmac")
START = 1_700_000_000_000

_PATHS = {
    "/sapi/v1/account/apiRestrictions": "sapi_v1_apiRestrictions.read_only.json",
    "/fapi/v1/multiAssetsMargin": "fapi_v1_multiAssetsMargin.off.json",
    "/fapi/v1/positionSide/dual": "fapi_v1_positionSide.dual_off.json",
    "/fapi/v1/leverageBracket": "fapi_v1_leverageBracket.one.json",
    "/fapi/v1/openOrders": "fapi_v1_openOrders.empty.json",
    "/fapi/v1/openAlgoOrders": "fapi_v1_openAlgoOrders.empty.json",
    "/fapi/v3/account": "fapi_v3_account.flat.json",
    "/fapi/v3/positionRisk": "fapi_v3_positionRisk.empty.json",
    "/fapi/v1/symbolConfig": "fapi_v1_symbolConfig.one.json",
}
_COLD = (
    "/sapi/v1/account/apiRestrictions",
    "/fapi/v1/time",
    "/fapi/v1/multiAssetsMargin",
    "/fapi/v1/positionSide/dual",
    "/fapi/v1/openOrders",
    "/fapi/v1/openAlgoOrders",
    "/fapi/v3/account",
    "/fapi/v3/positionRisk",
    "/fapi/v1/symbolConfig",
    "/fapi/v1/leverageBracket",
    "/fapi/v1/openOrders",
    "/fapi/v1/openAlgoOrders",
)


@dataclass
class Scripted:
    status: int = 200
    body: bytes = b"{}"
    header: str | None = "10"
    error: BaseException | None = None
    retry_after: str | None = None


class Clock:
    def __init__(self, start: int = START) -> None:
        self.now = start

    def __call__(self) -> int:
        self.now += 1
        return self.now


class Frozen:
    def __init__(self, value: int = START) -> None:
        self.now = value

    def __call__(self) -> int:
        return self.now


class Router:
    """Scripted transport. A method other than GET fails the call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.methods: list[str] = []
        self.urls: list[str] = []
        self.timeouts: list[float] = []
        self.queue: dict[str, list[Scripted]] = {}
        self.bodies = {path: (FIXTURES / name).read_bytes() for path, name in _PATHS.items()}
        self.server_delta = 0
        self.server_time: int | None = None
        self.header: str | None = "10"

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        timeout_s: float,
    ) -> HttpReply:
        self.methods.append(method)
        path = _path_of(url)
        self.calls.append(path)
        self.urls.append(url)
        self.timeouts.append(timeout_s)
        if method != "GET":
            raise RuntimeError("get_only")
        script = self._script(path)
        if script is not None and script.error is not None:
            raise script.error
        if path == "/fapi/v1/time" and script is None:
            return self._time(url)
        chosen = script if script is not None else Scripted(body=self.bodies[path], header=self.header)
        reply_headers: dict[str, str] = {}
        if chosen.header is not None:
            reply_headers["X-MBX-USED-WEIGHT-1M"] = chosen.header
        if chosen.retry_after is not None:
            reply_headers["Retry-After"] = chosen.retry_after
        return HttpReply(chosen.status, reply_headers, chosen.body)

    def _script(self, path: str) -> Scripted | None:
        queued = self.queue.get(path)
        if not queued:
            return None
        if len(queued) > 1:
            return queued.pop(0)
        return queued[0]

    def _time(self, url: str) -> HttpReply:
        sent = int(parse_qs(urlsplit(url).query)["timestamp"][0])
        server = sent + self.server_delta if self.server_time is None else self.server_time
        header = {} if self.header is None else {"X-MBX-USED-WEIGHT-1M": self.header}
        return HttpReply(200, header, json.dumps({"serverTime": server}).encode("ascii"))


def _path_of(url: str) -> str:
    path = urlsplit(url).path
    return path


def _writer_settings(folder: Path, **overrides: object) -> TraderSettings:
    base = _settings(
        ACCOUNT_SNAPSHOT_DIR=str(folder),
        ACCOUNT_SNAPSHOT_WRITER_ON=True,
        ACCOUNT_SNAPSHOT_JITTER_MS=0,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=2400,
    )
    if not overrides:
        return base
    values = dict(base._values)
    values.update(overrides)
    return TraderSettings(_values=MappingProxyType(values))


def _service(
    folder: Path,
    router: Router,
    clock: Clock | Frozen | None = None,
    *,
    monotonic: Clock | Frozen | None = None,
    euid: int | None = None,
    **overrides: object,
) -> tuple[WriterService, list[str], list[float], Clock | Frozen]:
    used = Clock() if clock is None else clock
    logs: list[str] = []
    sleeps: list[float] = []
    service = WriterService(
        settings=_writer_settings(folder, **overrides),
        auth=AUTH,
        transport=router,
        clock=used,
        monotonic=used if monotonic is None else monotonic,
        sleep=sleeps.append,
        rng=_Fixed(0),
        log=logs.append,
        environ={},
        euid=os.geteuid() if euid is None else euid,
    )
    return service, logs, sleeps, used


class _Fixed:
    def __init__(self, value: object) -> None:
        self.value = value

    def randrange(self, start: int, stop: int) -> object:
        del start, stop
        return self.value


def _status(folder: Path) -> dict[str, object]:
    return json.loads((folder / "writer_status.json").read_text(encoding="ascii"))


def _document(folder: Path) -> dict[str, object]:
    return json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))


def test_flags_off_makes_no_request(tmp_path: Path) -> None:
    router = Router()
    clock = Clock()
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        clock,
        ACCOUNT_SNAPSHOT_WRITER_ON=False,
    )
    service.cycle()
    service.cycle()
    assert logs == ["disabled"]
    assert router.calls == []
    assert clock.now == START
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_cold_cycle_is_get_only_and_ordered(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert router.methods == ["GET"] * len(router.methods)
    assert tuple(router.calls) == _COLD
    assert "placeholder-key" not in " ".join(logs)
    assert "placeholder-hmac" not in " ".join(logs)
    assert all("signature=" not in line for line in logs)
    status = _status(tmp_path)
    assert set(status) == {
        "consecutive_failures",
        "last_attempt_ms",
        "last_ok_ms",
        "last_reason",
        "used_weight_1m",
    }
    assert status["consecutive_failures"] == 0
    assert status["last_reason"] == "ok"
    blob = (tmp_path / "writer_status.json").read_text(encoding="ascii")
    assert "placeholder-key" not in blob
    assert "BTCUSDT" not in blob
    for url in router.urls:
        query = parse_qs(urlsplit(url).query)
        assert query["recvWindow"] == ["5000"]
        assert "symbol" not in query
        assert "signature" in query
    algo = [url for url in router.urls if "/openAlgoOrders" in url]
    assert algo
    assert all(parse_qs(urlsplit(url).query)["algoType"] == ["CONDITIONAL"] for url in algo)
    assert router.timeouts == [4.0] * len(router.timeouts)
    assert not (tmp_path / MARKER_NAME).exists()
    stamps = [int(parse_qs(urlsplit(url).query)["timestamp"][0]) for url in router.urls]
    orders = stamps[router.calls.index("/fapi/v1/openOrders")]
    algos = stamps[router.calls.index("/fapi/v1/openAlgoOrders")]
    positions = stamps[router.calls.index("/fapi/v3/positionRisk")]
    second_orders = stamps[len(stamps) - 2]
    second_algos = stamps[len(stamps) - 1]
    assert positions > orders
    assert positions > algos
    assert second_orders > positions
    assert second_algos > positions


def test_trade_env_name_blocks_before_any_read(tmp_path: Path) -> None:
    router = Router()
    logs: list[str] = []
    clock = Clock()
    service = WriterService(
        settings=_writer_settings(tmp_path),
        auth=AUTH,
        transport=router,
        clock=clock,
        monotonic=clock,
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=logs.append,
        environ={"BINANCE_TRADE_API_KEY": "placeholder-trade"},
    )
    service.cycle()
    service.cycle()
    assert router.calls == []
    assert "placeholder-trade" not in " ".join(logs)
    assert _status(tmp_path)["last_reason"] == "key_unsafe"
    assert (tmp_path / MARKER_NAME).is_file()


def test_missing_auth_is_key_unsafe_before_transport(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service._reader.auth = None
    service.cycle()
    assert router.calls == []
    assert logs == ["key_unsafe"]


def test_audit_is_an_explicit_gate_before_futures_reads(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.reader.mark_key_audited = lambda: None  # type: ignore[method-assign]
    service.cycle()
    service.cycle()
    assert router.calls == ["/sapi/v1/account/apiRestrictions"]
    assert logs[0] == "key_unsafe"


def test_futures_permission_stops_fetching(tmp_path: Path) -> None:
    router = Router()
    body = json.loads(router.bodies["/sapi/v1/account/apiRestrictions"])
    body["enableFutures"] = True
    router.queue["/sapi/v1/account/apiRestrictions"] = [Scripted(body=json.dumps(body).encode("ascii"))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    service.cycle()
    assert router.calls == ["/sapi/v1/account/apiRestrictions"]
    assert logs[0] == "key_unsafe"
    assert service._stopped is True


@pytest.mark.parametrize(
    ("delta", "absolute", "ok"),
    [
        (0, None, True),
        (1000, None, True),
        (-1000, None, True),
        (1001, None, False),
        (-1001, None, False),
        (None, True, False),
    ],
)
def test_clock_skew_edges(
    tmp_path: Path,
    delta: int | None,
    absolute: int | bool | None,
    ok: bool,
) -> None:
    router = Router()
    if delta is not None:
        router.server_delta = delta
    if absolute is True:
        router.queue["/fapi/v1/time"] = [Scripted(body=b'{"serverTime": true}')]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    if ok:
        assert logs == ["ok"]
        assert "/fapi/v1/openOrders" in router.calls
    else:
        assert logs == ["clock_skew"]
        assert "/fapi/v1/openOrders" not in router.calls
        assert (tmp_path / MARKER_NAME).is_file()
        assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_clock_timeout_is_skew_not_success(tmp_path: Path) -> None:
    router = Router()
    router.queue["/fapi/v1/time"] = [Scripted(error=TimeoutError())]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["clock_skew"]
    assert "/fapi/v1/openOrders" not in router.calls


def test_future_server_time_is_skew(tmp_path: Path) -> None:
    router = Router()
    router.server_time = START + 5_000
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["clock_skew"]


def test_orders_changed_publishes_incomplete(tmp_path: Path) -> None:
    router = Router()
    router.queue["/fapi/v1/openOrders"] = [
        Scripted(body=(FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()),
        Scripted(body=b"[]"),
    ]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    document = _document(tmp_path)
    assert "orders_changed" in document["incomplete_reasons"]
    assert logs == ["incomplete orders_changed"]
    assert _status(tmp_path)["last_reason"] == "incomplete"
    assert not (tmp_path / MARKER_NAME).exists()


def test_equal_stamps_are_order_window(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router, Frozen())
    service.cycle()
    document = _document(tmp_path)
    assert "order_window" in document["incomplete_reasons"]
    assert logs == ["incomplete order_window"]
    assert _status(tmp_path)["last_reason"] == "incomplete"


def test_success_log_line_keeps_ok_and_sorts_incomplete_codes() -> None:
    assert _success_log_line("ok", {"incomplete_reasons": ["unverified_stop_type"]}) == "ok"
    assert (
        _success_log_line("incomplete", {"incomplete_reasons": ["unverified_stop_type"]})
        == "incomplete unverified_stop_type"
    )
    assert (
        _success_log_line(
            "incomplete",
            {"incomplete_reasons": ["unverified_stop_type", "order_window"]},
        )
        == "incomplete order_window unverified_stop_type"
    )
    assert _success_log_line("incomplete", {"incomplete_reasons": []}) == "incomplete"


@pytest.mark.parametrize(
    ("path", "script", "reason"),
    [
        ("/fapi/v3/positionRisk", Scripted(status=500, body=b"{}"), "writer_failed"),
        ("/fapi/v3/positionRisk", Scripted(error=TimeoutError()), "writer_failed"),
        ("/fapi/v3/account", Scripted(body=b"{"), "writer_failed"),
        ("/fapi/v1/symbolConfig", Scripted(body=b'{"code": -1021}'), "writer_failed"),
        ("/fapi/v1/openOrders", Scripted(status=429, body=b"{}"), "rate_limited"),
        ("/fapi/v1/openOrders", Scripted(status=418, body=b"{}"), "rate_limited"),
        ("/fapi/v1/openAlgoOrders", Scripted(body=b'{"code": -1003}'), "rate_limited"),
    ],
)
def test_failed_sections_do_not_publish_success(
    tmp_path: Path,
    path: str,
    script: Scripted,
    reason: str,
) -> None:
    router = Router()
    router.queue[path] = [script]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs[-1] == reason
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()
    assert (tmp_path / MARKER_NAME).is_file()
    assert _status(tmp_path)["last_reason"] == reason


def test_over_cap_list_is_a_failed_section(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/openOrders"] = b'[{"orderId": 1}, {"orderId": 2}]'
    service, logs, _sleeps, _clock = _service(tmp_path, router, ACCOUNT_SNAPSHOT_MAX_ROWS=1)
    service.cycle()
    assert logs == ["writer_failed"]
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_missing_weight_header_is_not_a_ceiling_breach(tmp_path: Path) -> None:
    router = Router()
    router.header = None
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert _status(tmp_path)["used_weight_1m"] is None


def test_used_weight_at_the_ceiling_still_publishes(tmp_path: Path) -> None:
    router = Router()
    router.header = "1200"
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert _status(tmp_path)["used_weight_1m"] == 1200


def test_used_weight_above_the_ceiling_backs_off(tmp_path: Path) -> None:
    router = Router()
    router.header = "1201"
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs[-1] == "rate_limited"
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()
    assert service._backoff_until > service._cycle_now


def test_backoff_grows_then_caps(tmp_path: Path) -> None:
    router = Router()
    router.queue["/fapi/v1/openOrders"] = [Scripted(status=429, body=b"{}")]
    service, _logs, _sleeps, clock = _service(tmp_path, router, ACCOUNT_SNAPSHOT_BACKOFF_MAX_S=90)
    delays: list[int] = []
    for _step in range(3):
        service.cycle()
        delays.append(service._backoff_until - service._cycle_now)
        clock.now = service._backoff_until - 1
    assert delays == [30_000, 60_000, 90_000]
    clock.now = service._backoff_until - 2
    router.calls.clear()
    service.cycle()
    assert router.calls == []
    assert _status(tmp_path)["last_reason"] == "rate_limited"


def test_audit_rate_limit_is_not_a_permanent_block(tmp_path: Path) -> None:
    router = Router()
    router.queue["/sapi/v1/account/apiRestrictions"] = [Scripted(status=429, body=b"{}")]
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["rate_limited"]
    assert service._stopped is False
    router.queue.clear()
    clock.now = service._backoff_until - 1
    service.cycle()
    assert logs[-1] == "ok"


def test_budget_waits_out_the_window_then_fits_two_steady(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, clock = _service(
        tmp_path,
        router,
        ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M=400,
    )
    service.cycle()
    assert logs == ["ok"]
    router.calls.clear()
    service.cycle()
    assert router.calls == []
    assert "rate_limited" not in logs
    assert not (tmp_path / MARKER_NAME).exists()
    assert service.next_wait_ms() >= 30_000
    last = max(stamp for stamp, _weight in service._events)
    clock.now = last + 60_000 - 1
    service.cycle()
    service.cycle()
    assert logs[-2:] == ["ok", "ok"]
    router.calls.clear()
    service.cycle()
    assert router.calls == []
    assert "rate_limited" not in logs


def test_fast_writer_plus_watch_stays_under_the_ceiling() -> None:
    settings = _settings()
    steady = steady_cycle_weight(settings)
    watch = assist_watch_poll_weight(settings)
    fast_per_minute = 2 * steady
    ceiling = catalog_int(settings, "ACCOUNT_SNAPSHOT_USED_WEIGHT_CEILING_1M")
    budget = catalog_int(settings, "ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M")
    assert steady == 176
    assert watch == 91
    assert fast_per_minute + watch <= ceiling
    assert budget + watch <= ceiling
    assert fast_per_minute <= budget


def test_interval_plus_max_jitter_is_inside_max_age(tmp_path: Path) -> None:
    settings = _settings()
    max_age = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_AGE_S") * 1000
    jitter = catalog_int(settings, "ACCOUNT_SNAPSHOT_JITTER_MS")
    slow = catalog_int(settings, "ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S") * 1000
    fast = catalog_int(settings, "ACCOUNT_SNAPSHOT_FAST_INTERVAL_S") * 1000
    assert slow + jitter < max_age
    assert fast + jitter < max_age
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    written = _status(tmp_path)["last_ok_ms"]
    assert isinstance(written, int)
    stamps = [value for value in _document(tmp_path)["fetched_at_ms"].values() if isinstance(value, int)]
    oldest = min(stamps)
    loaded = _writer_settings(tmp_path)
    fresh = load_and_assess(tmp_path, loaded, oldest + max_age)
    stale = load_and_assess(tmp_path, loaded, oldest + max_age + 1)
    assert fresh.assessment.reason == "ok"
    assert fresh.assessment.snapshot_stale is False
    assert stale.assessment.reason == "snapshot_stale"
    assert stale.assessment.snapshot_stale is True


def test_resting_entry_is_fast_and_a_stop_is_not(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()
    service, _logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert service.next_wait_ms() == 30_000
    router.bodies["/fapi/v1/openOrders"] = b"[]"
    service.cycle()
    assert service.next_wait_ms() == 60_000
    router.bodies["/fapi/v3/positionRisk"] = (FIXTURES / "fapi_v3_positionRisk.one.json").read_bytes()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.stop.json").read_bytes()
    service.cycle()
    assert service._cadence == "fast"
    clock.now = service._fast_until
    service.cycle()
    assert service._cadence == "slow"
    assert service.next_wait_ms() == 60_000


def test_fill_window_edges(tmp_path: Path) -> None:
    router = Router()
    service, _logs, sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert service.next_wait_ms() == 60_000
    router.bodies["/fapi/v3/positionRisk"] = (FIXTURES / "fapi_v3_positionRisk.one.json").read_bytes()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.stop.json").read_bytes()
    service.cycle()
    assert service._cadence == "fast"
    flat_positions = (FIXTURES / "fapi_v3_positionRisk.empty.json").read_bytes()
    flat_orders = (FIXTURES / "fapi_v1_openOrders.empty.json").read_bytes()
    router.bodies["/fapi/v3/positionRisk"] = flat_positions
    router.bodies["/fapi/v1/openOrders"] = flat_orders
    service.cycle()
    assert service._cadence == "fast"
    clock.now = service._fast_until - 1
    service.cycle()
    assert service._cadence == "fast"
    clock.now = service._fast_until
    service.cycle()
    assert service._cadence == "slow"
    assert sleeps == []
    service.run(max_cycles=2)
    assert sleeps == [60.0]


def test_failure_keeps_fast_and_keeps_slow(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()
    service, _logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert service._cadence == "fast"
    router.queue["/fapi/v3/account"] = [Scripted(body=b"{")]
    service.cycle()
    assert service._cadence == "fast"
    router.queue.clear()
    router.bodies["/fapi/v1/openOrders"] = b"[]"
    service.cycle()
    assert service._cadence == "slow"
    router.queue["/fapi/v3/account"] = [Scripted(status=500, body=b"{}")]
    service.cycle()
    assert service._cadence == "slow"


def test_first_cycle_failure_waits_fast(tmp_path: Path) -> None:
    router = Router()
    router.queue["/fapi/v3/account"] = [Scripted(body=b"{")]
    service, _logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert service.next_wait_ms() == 30_000


def test_jitter_is_drawn_once_per_wait(tmp_path: Path) -> None:
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router, ACCOUNT_SNAPSHOT_JITTER_MS=2000)
    service._rng = _Fixed(2000)
    service.cycle()
    assert service.next_wait_ms() == 62_000
    service._rng = _Fixed(True)
    assert service._jitter_ms() == 0
    service._rng = _Fixed(2001)
    assert service._jitter_ms() == 0
    service._rng = _Fixed(-1)
    assert service._jitter_ms() == 0


def test_stale_mode_and_bracket_caches_are_not_reused(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()
    service, logs, _sleeps, clock = _service(tmp_path, router)
    service.cycle()
    assert _document(tmp_path)["maintenance_margin_rate"] == "0.004"
    clock.now += 6_000
    before = router.calls.count("/fapi/v1/leverageBracket")
    service.cycle()
    assert router.calls.count("/fapi/v1/leverageBracket") == before + 1
    assert _document(tmp_path)["maintenance_margin_rate"] == "0.004"
    assert service._dual is not None
    snapshot = (tmp_path / ACCOUNT_SNAPSHOT_NAME).read_bytes()
    clock.now = service._dual.at_ms + 600_000
    router.queue["/fapi/v1/positionSide/dual"] = [Scripted(body=b"{}")]
    service.cycle()
    assert (tmp_path / ACCOUNT_SNAPSHOT_NAME).read_bytes() == snapshot
    assert (tmp_path / MARKER_NAME).is_file()
    assert logs[-1] == "writer_failed"


def test_non_bool_mode_does_not_cache(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/multiAssetsMargin"] = b'{"multiAssetsMargin": "false"}'
    router.bodies["/fapi/v1/positionSide/dual"] = b'{"dualSidePosition": false}'
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert "multi_assets_unknown" in _document(tmp_path)["incomplete_reasons"]
    assert service._multi is None
    assert service._dual is not None


@pytest.mark.parametrize("policy", ["keep", "delete", "marker"])
def test_on_fail_policy(tmp_path: Path, policy: str) -> None:
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router, ACCOUNT_SNAPSHOT_ON_FAIL=policy)
    service.cycle()
    router.queue["/fapi/v3/account"] = [Scripted(body=b"{")]
    service.cycle()
    snapshot = tmp_path / ACCOUNT_SNAPSHOT_NAME
    marker = tmp_path / MARKER_NAME
    if policy == "keep":
        assert snapshot.is_file()
        assert not marker.exists()
    elif policy == "delete":
        assert not snapshot.exists()
        assert marker.is_file()
    else:
        assert snapshot.is_file()
        assert marker.is_file()


def test_safety_marker_is_written_when_policy_is_keep(tmp_path: Path) -> None:
    router = Router()
    router.server_delta = 1001
    service, logs, _sleeps, _clock = _service(tmp_path, router, ACCOUNT_SNAPSHOT_ON_FAIL="keep")
    service.cycle()
    assert logs == ["clock_skew"]
    assert (tmp_path / MARKER_NAME).is_file()


def test_status_symlink_is_not_followed(tmp_path: Path) -> None:
    router = Router()
    outside = tmp_path / "outside.json"
    outside.write_text("stay", encoding="ascii")
    folder = tmp_path / "book"
    service, _logs, _sleeps, _clock = _service(folder, router)
    folder.mkdir()
    (folder / "writer_status.json").symlink_to(outside)
    service.cycle()
    assert outside.read_text(encoding="ascii") == "stay"


def test_bad_directory_does_not_fetch(tmp_path: Path) -> None:
    router = Router()
    blocked = tmp_path / "blocked"
    blocked.write_text("x", encoding="ascii")
    service, logs, _sleeps, _clock = _service(blocked, router)
    service.cycle()
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    service, logs, _sleeps, _clock = _service(link, router)
    service.cycle()
    relative = _writer_settings(tmp_path)
    values = dict(relative._values)
    values["ACCOUNT_SNAPSHOT_DIR"] = "relative/book"
    clock = Clock()
    service = WriterService(
        settings=TraderSettings(_values=MappingProxyType(values)),
        auth=AUTH,
        transport=router,
        clock=clock,
        monotonic=clock,
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=logs.append,
        environ={},
    )
    service.cycle()
    assert router.calls == []
    assert logs[-1] == "writer_failed"


def test_status_write_errors_are_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "consecutive_failures": 0,
        "last_attempt_ms": 1,
        "last_ok_ms": None,
        "last_reason": "ok",
        "used_weight_1m": None,
    }
    _write_status(tmp_path, {"extra": 1})
    assert not (tmp_path / "writer_status.json").exists()
    _write_status(tmp_path / "missing-parent" / "book", payload)
    assert not (tmp_path / "missing-parent").exists()
    monkeypatch.setattr(os, "replace", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("replace")))
    _write_status(tmp_path, payload)
    monkeypatch.setattr(os, "unlink", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("unlink")))
    _write_status(tmp_path, payload)


def test_prepare_dir_chmod_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "fchmod", lambda *_args: (_ for _ in ()).throw(OSError("chmod")))
    assert _prepare_dir(tmp_path / "fresh") is False


def test_marker_write_failure_is_contained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    router = Router()
    router.queue["/fapi/v3/account"] = [Scripted(body=b"{")]
    service, logs, _sleeps, _clock = _service(tmp_path, router)

    def _boom(*_args: object, **_kwargs: object) -> None:
        from jarvise_trader.account_snapshot import AccountSnapshotError

        raise AccountSnapshotError("bad_type")

    monkeypatch.setattr("jarvise_trader_writer.service.write_account_marker", _boom)
    service.cycle()
    assert "writer_failed" in logs


def test_reader_refuses_non_get_and_unaudited_futures(tmp_path: Path) -> None:
    router = Router()
    with pytest.raises(RuntimeError, match="get_only"):
        router.request("POST", "https://fapi.binance.com/fapi/v1/time", {}, 1.0)
    router.calls.clear()
    reader = SnapshotReader(
        auth=AUTH,
        settings=_writer_settings(tmp_path),
        clock=Clock(),
        transport=router,
        on_send=lambda _send, _weight: None,
    )
    with pytest.raises(ReadFailure, match="unaudited"):
        reader.get("/fapi/v1/time", expect="dict")
    assert "/fapi/v1/time" not in router.calls
    reader.auth = None
    with pytest.raises(ReadFailure, match="failed"):
        reader.get("/sapi/v1/account/apiRestrictions", expect="dict")
    reader.auth = AUTH
    reader.mark_key_audited()
    router.queue["/fapi/v1/time"] = [Scripted(error=ConnectionError("down"))]
    with pytest.raises(ReadFailure, match="failed"):
        reader.get("/fapi/v1/time", expect="dict")
    assert header_weight({}) is None
    assert header_weight({"X-MBX-USED-WEIGHT-1M": "+5"}) is None
    assert header_weight({"x-mbx-used-weight-1m": " 12 "}) == 12
    assert _error_code(b"\xff") is None
    assert _error_code(b'{"code": true}') is None
    assert _shape_ok([], "dict") is False
    assert _shape_ok({}, "other") is False
    assert _rows(TimedBody([{"a": 1}, "nope"], 1, 2, None)) == [{"a": 1}]
    assert _rows(TimedBody({"a": 1}, 1, 2, None)) is None


def test_httpx_transport_uses_the_injected_client() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.url.path == "/timeout":
            raise httpx.TimeoutException("slow")
        if request.url.path == "/down":
            raise httpx.ConnectError("down")
        return httpx.Response(200, content=b"{}")

    transport = HttpxGetTransport(httpx.Client(transport=httpx.MockTransport(handler)))
    reply = transport.request("GET", "https://example.test/ok", {}, 1.0)
    assert reply.status == 200
    assert seen == ["GET"]
    with pytest.raises(RuntimeError, match="get_only"):
        transport.request("PUT", "https://example.test/ok", {}, 1.0)
    with pytest.raises(TimeoutError):
        transport.request("GET", "https://example.test/timeout", {}, 1.0)
    with pytest.raises(ConnectionError):
        transport.request("GET", "https://example.test/down", {}, 1.0)


def test_writer_source_has_no_order_or_quickfeed_imports() -> None:
    banned_modules = {
        "jarvise_assist.execute",
        "jarvise_assist.quickfeed",
        "redis",
        "sqlite3",
        "telegram",
    }
    banned_names = {
        "JARVISE_LIVE_TRADING",
        "JARVISE_QUICK_EXECUTE",
        "JARVISE_ASSIST_REDUCE",
        "JARVISE_ASSIST_CANCEL_OWNER",
        "JARVISE_ASSIST_EXECUTE",
        "callback_data",
        "build_trade_client",
    }
    for path in (ROOT / "src" / "jarvise_trader_writer").glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        text = path.read_text(encoding="utf-8")
        for name in banned_names:
            assert name not in text
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in banned_modules:
                raise AssertionError(path.name)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in banned_modules:
                        raise AssertionError(path.name)
            if isinstance(node, ast.Attribute) and node.attr.lower() in {"post", "put", "delete"}:
                raise AssertionError(path.name)


def test_import_graph_does_not_load_execute_or_quickfeed() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    for name in list(env):
        if name.startswith("BINANCE_"):
            del env[name]
    script = (
        "import sys\n"
        "import jarvise_trader_writer.account_snapshot\n"
        "banned = [name for name in sys.modules if 'quickfeed' in name or name.startswith('jarvise_assist.execute')]\n"
        "raise SystemExit(0 if banned == [] else 1)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr


def test_build_service_disabled_process(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_WRITER_ON", "false")

    def _explode() -> BinanceAuth:
        raise FileNotFoundError("hidden-path")

    assert quiet_auth(_explode) is None

    def _forbidden(_settings: object, _environ: Mapping[str, str]) -> BinanceAuth:
        raise AssertionError("resolve_writer_read_auth")

    monkeypatch.setattr(
        "jarvise_trader_writer.account_snapshot.resolve_writer_read_auth",
        _forbidden,
    )
    service = build_service(auth=None)
    service._sleep(0)
    assert service._clock() > 0
    service.run(max_cycles=1)
    assert "disabled" in capsys.readouterr().err

    def _stop() -> None:
        return None

    monkeypatch.setattr(WriterService, "run", lambda self, **_kwargs: _stop())
    main()


def test_module_main_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_WRITER_ON", "false")
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_API_KEY", "")
    monkeypatch.setenv("HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH", "/no/such/read-key.pem")
    monkeypatch.setattr(WriterService, "run", lambda self, **_kwargs: None)
    sys.modules.pop("jarvise_trader_writer.account_snapshot", None)
    import runpy

    runpy.run_module("jarvise_trader_writer.account_snapshot", run_name="__main__")


def test_build_service_accepts_injected_dependencies(tmp_path: Path) -> None:
    router = Router()
    logs: list[str] = []
    service = build_service(
        settings=_writer_settings(tmp_path),
        auth=AUTH,
        transport=router,
        clock=Clock(),
        sleep=logs.append,
        rng=_Fixed(0),
        log=logs.append,
        environ={},
    )
    service.run(max_cycles=0)
    service.cycle()
    assert logs[-1] == "ok"


def test_failed_audit_body_and_unusable_account(tmp_path: Path) -> None:
    router = Router()
    router.queue["/sapi/v1/account/apiRestrictions"] = [Scripted(body=b"[]")]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    router.queue.clear()
    service._stopped = False
    service._key_retry_until = 0
    service._reader._audited = True
    service._audit_at = service._clock()
    router.bodies["/fapi/v3/account"] = b'{"assets": []}'
    service.cycle()
    assert logs[-1] == "writer_failed"
    assert not (tmp_path / ACCOUNT_SNAPSHOT_NAME).exists()


def test_optional_bracket_miss_and_backoff_wait(tmp_path: Path) -> None:
    router = Router()
    router.bodies["/fapi/v1/openOrders"] = (FIXTURES / "fapi_v1_openOrders.entry.json").read_bytes()
    router.queue["/fapi/v1/leverageBracket"] = [Scripted(error=TimeoutError())]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert _document(tmp_path)["maintenance_margin_rate"] is None
    router.queue["/fapi/v1/openOrders"] = [Scripted(status=429, body=b"{}")]
    service.cycle()
    assert service.next_wait_ms() == service._backoff_until - service._cycle_now


def test_snapshot_write_error_stays_in_the_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router)

    def _boom(*_args: object, **_kwargs: object) -> None:
        from jarvise_trader.account_snapshot import AccountSnapshotError

        raise AccountSnapshotError("write_failed")

    monkeypatch.setattr("jarvise_trader_writer.service.write_account_snapshot", _boom)
    service.cycle()
    assert logs[-1] == "writer_failed"
    service._folder = None
    service._publish_failure(1, "writer_failed")
    service._write_status(1, "writer_failed")


def test_defensive_parsers_and_prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from jarvise_trader_writer.service import (
        _filter_played,
        _played_symbols,
        _put,
        _put_recv,
        _quantities,
        _recv,
        _section_resting,
        _send,
        _summary,
    )

    assert header_weight({"Other": "1", "X-MBX-USED-WEIGHT-1M": "4"}) == 4
    assert _send(None) is None
    assert _recv(None) is None
    assert _summary(None) is None
    assert _put({}, "positions", None) is None
    assert _put({}, "positions", TimedBody({"no": "list"}, 1, 2, None)) is None
    assert _put_recv({}, "positions", None) is None
    empty = _put_recv({}, "positions", TimedBody({"no": "list"}, 1, 2, None))
    assert empty is None
    assert _quantities({"positions": {}}) is None
    assert _quantities({"positions": ["row"]}) is None
    assert _quantities({"positions": [{"symbol": 1, "qty": "1"}]}) is None
    assert _quantities({"positions": [{"symbol": "BTCUSDT", "qty": "nope"}]}) is None
    assert _quantities({"positions": [{"symbol": "BTCUSDT", "qty": "1", "position_side": 2}]}) == {
        ("BTCUSDT", ""): Decimal("1")
    }
    target = tmp_path / "odd"
    target.write_text("x", encoding="ascii")
    assert _prepare_dir(target) is False

    def _anchor(*_args: object, **_kwargs: object) -> tuple[int, list[str]]:
        from jarvise_trader.account_snapshot import AccountSnapshotError

        raise AccountSnapshotError("not_a_directory")

    monkeypatch.setattr("jarvise_trader_writer.service.open_anchor", _anchor)
    assert _prepare_dir(tmp_path / "fresh") is False
    router = Router()
    service, _logs, _sleeps, _clock = _service(tmp_path, router)
    service._note_success({"positions": None}, "ok", 1, None, None, None, None)
    assert service._cadence == "fast"
    assert _played_symbols([{"symbol": 1}, {"symbol": "  "}, {"symbol": "btcusdt"}]) == {"BTCUSDT"}
    assert _filter_played(None, set()) is None
    entry = json.loads((FIXTURES / "fapi_v1_openOrders.entry.json").read_text(encoding="utf-8"))
    assert _section_resting(
        [
            {"orderType": "LIMIT", "reduceOnly": False, "closePosition": True, "status": "NEW"},
            {"orderType": "LIMIT", "reduceOnly": False, "closePosition": False, "status": "CANCELED"},
            entry[0],
        ],
        "open_orders",
        service._settings,
    )
    assert _section_resting(None, "open_orders", service._settings) is False
    service._events.clear()
    assert service._budget_wait_ms(1) == 60_000


def test_root_euid_logs_config_invalid_and_writes_nothing(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router, euid=0)
    before = sorted(path.name for path in tmp_path.iterdir())
    service.run(max_cycles=2)
    assert logs == ["config_invalid"]
    assert router.calls == []
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_root_euid_stays_dormant_while_the_flag_is_off(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(
        tmp_path,
        router,
        euid=0,
        ACCOUNT_SNAPSHOT_WRITER_ON=False,
    )
    before = sorted(path.name for path in tmp_path.iterdir())
    service.cycle()
    service.cycle()
    assert logs == ["disabled"]
    assert router.calls == []
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_nonzero_euid_still_publishes(tmp_path: Path) -> None:
    router = Router()
    service, logs, _sleeps, _clock = _service(tmp_path, router, euid=1000)
    service.cycle()
    assert tuple(router.calls) == _COLD
    assert _status(tmp_path)["last_reason"] == "ok"
    assert "config_invalid" not in logs


def test_root_euid_leaves_a_preexisting_status_file_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _resolve(_settings: object, _environ: Mapping[str, str]) -> None:
        raise AssertionError("resolve")

    monkeypatch.setattr("jarvise_trader_writer.account_snapshot.resolve_writer_read_auth", _resolve)
    status = tmp_path / "writer_status.json"
    payload = b'{"last_reason":"ok"}\n'
    status.write_bytes(payload)
    before_mtime = status.stat().st_mtime_ns
    before_names = sorted(path.name for path in tmp_path.iterdir())
    logs: list[str] = []
    router = Router()
    service = build_service(
        settings=_writer_settings(tmp_path),
        transport=router,
        clock=Frozen(),
        monotonic=Frozen(),
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=logs.append,
        euid=0,
    )
    service.run(max_cycles=2)
    assert logs == ["config_invalid"]
    assert router.calls == []
    assert status.read_bytes() == payload
    assert status.stat().st_mtime_ns == before_mtime
    assert sorted(path.name for path in tmp_path.iterdir()) == before_names


def test_root_build_does_not_resolve_the_read_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _resolve(_settings: object, _environ: Mapping[str, str]) -> None:
        raise AssertionError("resolve")

    monkeypatch.setattr("jarvise_trader_writer.account_snapshot.resolve_writer_read_auth", _resolve)
    logs: list[str] = []
    router = Router()
    service = build_service(
        settings=_writer_settings(tmp_path),
        transport=router,
        clock=Frozen(),
        monotonic=Frozen(),
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=logs.append,
        euid=0,
    )
    before = sorted(path.name for path in tmp_path.iterdir())
    service.cycle()
    assert logs == ["config_invalid"]
    assert router.calls == []
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_nonzero_build_still_resolves_the_read_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def _resolve(_settings: object, _environ: Mapping[str, str]) -> None:
        seen.append(True)
        return None

    monkeypatch.setattr("jarvise_trader_writer.account_snapshot.resolve_writer_read_auth", _resolve)
    build_service(
        settings=_writer_settings(tmp_path),
        transport=Router(),
        clock=Frozen(),
        monotonic=Frozen(),
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=lambda _code: None,
        euid=1000,
    )
    assert seen == [True]
