"""Shared pytest fixtures for Jarvise tests."""

from __future__ import annotations

import base64
import os
import secrets
import shutil
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest

from jarvise_assist import ASSIST_SYMBOLS, partner_fx_th
from jarvise_assist import partner_fx as fx
from jarvise_assist import partner_kyc as pk
from jarvise_assist import partner_store as ps
from network_blocked import NetworkBlockedError


def _is_loopback_host(host: object) -> bool:
    if host is None:
        return False
    h = str(host).strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if "%" in h:
        h = h.split("%", 1)[0]
    return h in {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}


@pytest.fixture(autouse=True)
def _block_non_loopback_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed: no real HTTP/DNS to the public internet during the suite.

    Loopback stays allowed (local test servers). External connect / getaddrinfo
    / gethostbyname / sendmsg for non-local hosts raise immediately so a slipped
    Binance/Telegram call cannot leave the machine.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    # sendmsg is POSIX-only; Windows sockets do not expose it.
    real_sendmsg = getattr(socket.socket, "sendmsg", None)
    real_create_connection = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo
    real_gethostbyname = socket.gethostbyname
    real_gethostbyname_ex = socket.gethostbyname_ex

    def _guard_host(host: object) -> None:
        if _is_loopback_host(host):
            return
        raise NetworkBlockedError(f"non-loopback network blocked in tests: {host!r}")

    def _host_from_address(address: object) -> object:
        if isinstance(address, tuple) and address:
            return address[0]
        return address

    def connect(self: socket.socket, address: object) -> None:  # noqa: ANN001
        _guard_host(_host_from_address(address))
        return real_connect(self, address)  # type: ignore[arg-type]

    def connect_ex(self: socket.socket, address: object) -> int:  # noqa: ANN001
        _guard_host(_host_from_address(address))
        return real_connect_ex(self, address)  # type: ignore[arg-type]

    def sendto(self: socket.socket, data: object, *args: object, **kwargs: object) -> int:  # noqa: ANN001
        # sendto(data, address) or sendto(data, flags, address)
        address: object | None = None
        if args:
            address = args[-1]
        elif "address" in kwargs:
            address = kwargs["address"]
        if address is not None:
            _guard_host(_host_from_address(address))
        return real_sendto(self, data, *args, **kwargs)  # type: ignore[arg-type]

    def create_connection(address: object, *args: object, **kwargs: object) -> socket.socket:
        _guard_host(_host_from_address(address))
        return real_create_connection(address, *args, **kwargs)  # type: ignore[arg-type]

    def getaddrinfo(host: object, *args: object, **kwargs: object) -> list[object]:
        if not _is_loopback_host(host):
            raise NetworkBlockedError(f"non-loopback DNS blocked in tests: {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    def gethostbyname(host: object) -> str:
        _guard_host(host)
        return real_gethostbyname(host)  # type: ignore[arg-type]

    def gethostbyname_ex(host: object) -> tuple[str, list[str], list[str]]:
        _guard_host(host)
        return real_gethostbyname_ex(host)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    if real_sendmsg is not None:

        def sendmsg(  # noqa: ANN001
            self: socket.socket,
            buffers: object,
            ancdata: object = (),
            flags: int = 0,
            address: object | None = None,
        ) -> int:
            if address is not None:
                _guard_host(_host_from_address(address))
            return real_sendmsg(self, buffers, ancdata, flags, address)  # type: ignore[misc]

        monkeypatch.setattr(socket.socket, "sendmsg", sendmsg)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "gethostbyname", gethostbyname)
    monkeypatch.setattr(socket, "gethostbyname_ex", gethostbyname_ex)


def _seed_kyc_form(partner_id: str) -> str:
    tail = str(partner_id).replace("pt_", "")
    number = int(tail[:8], 16) if tail else 1
    account = f"{number % 10**10:010d}"
    phone = f"08{number % 10**8:08d}"
    return (
        f"ข้อมูลรับเงิน\nชื่อจริง: ทดสอบ ระบบ\nเบอร์: {phone}\nธนาคาร: KBANK\nเลขบัญชี: {account}\nชื่อบัญชี: ทดสอบ ระบบ\n"
    )


@pytest.fixture(autouse=True)
def _seed_partner_kyc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Give every non-admin partner a saved KYC row so existing deposit tests stay valid.

    Tests that need the first-deposit gate set ``JARVISE_TEST_NO_KYC_SEED=1``.
    The key is random and lives only in the test tmp directory.
    """
    key_path = tmp_path / "partner_kyc.key"
    key_path.write_text(base64.b64encode(secrets.token_bytes(32)).decode("ascii"), encoding="utf-8")
    monkeypatch.setenv("JARVISE_PARTNER_KYC_KEY_PATH", str(key_path))
    original = ps.create_partner

    def _wrapped(conn: object, **kwargs: object) -> dict[str, object]:
        result = original(conn, **kwargs)  # type: ignore[arg-type]
        if os.environ.get("JARVISE_TEST_NO_KYC_SEED") == "1":
            return result
        if not result.get("ok") or kwargs.get("is_admin"):
            return result
        saved = pk.admin_set_kyc(
            conn,  # type: ignore[arg-type]
            str(result["partner_id"]),
            _seed_kyc_form(str(result["partner_id"])),
            "seeded for existing tests",
            int(kwargs["now_ms"]),  # type: ignore[arg-type]
        )
        if not saved.get("ok"):
            raise RuntimeError(str(saved.get("reason")))
        return result

    monkeypatch.setattr(ps, "create_partner", _wrapped)


@pytest.fixture(autouse=True)
def _thb_flow_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """PR-2 tests see every paid payout as in the THB flow unless a test says otherwise."""
    monkeypatch.setattr(fx, "THB_FLOW_SINCE_MS", 0)


@pytest.fixture(autouse=True)
def _default_live_equity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live sizing must not fall back to paper equity; tests that need fail-closed
    can ``delenv("JARVISE_LIVE_EQUITY_USD")``."""
    monkeypatch.setenv("JARVISE_LIVE_EQUITY_USD", "10000")


@pytest.fixture(autouse=True)
def _disable_market_safety_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Existing paper/approval tests seed OHLCV only; gate is covered in
    test_market_safety.py with explicit MarketSafetyConfig."""
    monkeypatch.setenv("JARVISE_MARKET_SAFETY", "0")


@pytest.fixture(autouse=True)
def _no_http_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry/backoff must never slow the suite; test_http_retry asserts the delays explicitly.
    Circuit-breaker state is in-process here (no REDIS_URL) and reset per test."""
    monkeypatch.setattr("jarvise_ingest.http._sleep", lambda seconds: None)
    monkeypatch.setattr("jarvise_ingest.http._LOCAL_FAILURES", {})
    monkeypatch.setattr("jarvise_ingest.http._LOCAL_OPEN_UNTIL", {})


@pytest.fixture(autouse=True)
def _no_entry_bar_15m_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Assist trail advice must not hit Binance 15m klines during the suite."""
    import jarvise_assist.trail_advice as trail_advice

    trail_advice._ENTRY_BAR_CACHE.clear()
    trail_advice._ENTRY_BAR_FAIL_MEMO.clear()
    monkeypatch.setattr(trail_advice, "_ENTRY_BAR_FETCH", lambda *_a, **_k: [])


# Operator overrides for the 10-minute quick registration window, the Hermes
# isolation CONNECT read, and the assist idea caps. Cleared for every test so a
# shell export cannot change a default assertion. A test that needs a value
# calls monkeypatch.setenv in the test body, which runs after this fixture.
# Nothing else is removed.
_OPERATOR_DEFAULT_ENV = (
    "JARVISE_QUICK_REG_TTL_MS",
    "JARVISE_HERMES_ISO_CONNECT_READ_MAX",
    "JARVISE_HERMES_ISO_CONNECT_TIMEOUT_S",
    "JARVISE_ASSIST_MAX_OPEN_IDEAS",
    "JARVISE_QUICK_SAME_SIDE_CAP",
)


_NIGHT_HOLD_ENV = (
    "HERMES_NIGHT_HOLD_ENABLED",
    "HERMES_NIGHT_START",
    "HERMES_NIGHT_END",
    "HERMES_NIGHT_HOLD_MAX_MINUTES",
)


@pytest.fixture(autouse=True)
def _isolate_night_hold_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop night-hold env so a dev shell cannot leak into the default-off suite."""
    for name in _NIGHT_HOLD_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _clear_operator_registration_and_isolation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _OPERATOR_DEFAULT_ENV:
        monkeypatch.delenv(name, raising=False)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "raw_reader: load account snapshots without making the directory read-only",
    )
    config.addinivalue_line(
        "markers",
        "venue_window_redis: do not fake the venue-window Redis mirror as closed",
    )
    config.addinivalue_line(
        "markers",
        "venue_window_db: do not point JARVISE_DB at the migrated closed copy",
    )


@pytest.fixture(autouse=True)
def _venue_window_redis_closed(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Readable Redis mirror = closed so existing Main and spot tests keep their requests.

    Opt out with ``@pytest.mark.venue_window_redis`` and drive the real reader
    with a fake client. This does not patch ``kill_switch_state``.
    """
    if request.node.get_closest_marker("venue_window_redis") is not None:
        return
    from jarvise_assist.venue_window import WindowRead

    monkeypatch.setattr(
        "jarvise_assist.venue_window.read_redis_mirror",
        lambda: WindowRead(kind="ok", state="closed"),
    )


@pytest.fixture(scope="session")
def _venue_window_db_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One migrated database with the window table and no row (closed)."""
    from jarvise_ingest.db import open_db

    path = tmp_path_factory.mktemp("venue-window") / "template.db"
    open_db(path).close()
    return path


@pytest.fixture(autouse=True)
def _venue_window_db_closed(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
    _venue_window_db_template: Path,
) -> Iterator[None]:
    """Point JARVISE_DB at a migrated copy so tests do not read data/analytics/jarvise.db.

    The copy lives outside the test's ``tmp_path`` and is removed at teardown.
    A test that sets JARVISE_DB afterwards uses its own path. Opt out with
    ``@pytest.mark.venue_window_db`` when the test must leave the variable unset.
    """
    if request.node.get_closest_marker("venue_window_db") is not None:
        yield
        return
    dest_dir = tmp_path_factory.mktemp("venue-window-db")
    dest = dest_dir / "closed.db"
    shutil.copy(_venue_window_db_template, dest)
    monkeypatch.setenv("JARVISE_DB", str(dest))
    # A reader test replaces os.unlink for the whole test, and this fixture
    # tears down before that patch is undone. Remove the copy with the originals.
    unlink = os.unlink
    rmdir = os.rmdir
    scandir = os.scandir

    def _drop(path: Path) -> None:
        try:
            with scandir(path) as children:
                names = [Path(entry.path) for entry in children]
        except NotADirectoryError:
            try:
                unlink(path)
            except OSError:
                pass
            return
        except FileNotFoundError:
            return
        for name in names:
            _drop(name)
        try:
            rmdir(path)
        except OSError:
            pass

    try:
        yield
    finally:
        _drop(dest_dir)


@pytest.fixture(autouse=True)
def _legacy_assist_universe_fixture(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Keep unrelated Main tests on the historical seven-coin fixture list.

    Production Main no longer falls back to ``ASSIST_SYMBOLS``. Universe tests
    opt out and assert the fail-closed unavailable path themselves.
    """
    path = Path(str(request.node.path))
    if path.name == "test_assist_main_universe.py":
        yield
        return
    from jarvise_assist import main_universe

    real = main_universe._load_main_universe

    def _load(conn: object, *, now_ms: int | None = None, fresh: bool = False) -> tuple[tuple[str, ...], str]:
        symbols, status = real(conn, now_ms=now_ms, fresh=fresh)
        if status != "ok":
            return tuple(ASSIST_SYMBOLS), "ok"
        return symbols, status

    monkeypatch.setattr(main_universe, "_load_main_universe", _load)
    main_universe.clear_main_assist_symbols_cache()
    yield
    main_universe.clear_main_assist_symbols_cache()


@pytest.fixture(autouse=True)
def _isolate_partner_fx(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The deposit FX cache is process-wide; clear it around every test.

    The owner spread env is also unset so a dev shell value never changes quotes.
    """
    monkeypatch.delenv("JARVISE_PARTNER_FX_SPREAD_BPS", raising=False)
    partner_fx_th.clear_fx_cache()
    yield
    partner_fx_th.clear_fx_cache()
