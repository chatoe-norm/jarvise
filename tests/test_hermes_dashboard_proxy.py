"""Behavioral tests for the Hermes dashboard publish proxy."""

from __future__ import annotations

import errno
import importlib.util
import io
import json
import select
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra" / "docker" / "hermes-dashboard-proxy.py"
SENTINEL = "SENTINEL_BODY_DO_NOT_PRINT"


def _load():
    spec = importlib.util.spec_from_file_location("hermes_dashboard_proxy", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PROXY = _load()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop(stop: threading.Event, thread: threading.Thread) -> None:
    stop.set()
    thread.join(timeout=2)


def _start_tcp(
    handler: Callable[[socket.socket], None],
) -> tuple[int, threading.Event, threading.Thread]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(64)
    listener.settimeout(0.2)
    port = int(listener.getsockname()[1])
    stop = threading.Event()

    def loop() -> None:
        try:
            while not stop.is_set():
                try:
                    conn, _addr = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    if stop.is_set():
                        break
                    continue
                threading.Thread(target=_run_conn, args=(conn, handler), daemon=True).start()
        finally:
            listener.close()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return port, stop, thread


def _run_conn(conn: socket.socket, handler: Callable[[socket.socket], None]) -> None:
    try:
        handler(conn)
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def _start_proxy(
    monkeypatch: pytest.MonkeyPatch,
    backend_port: int,
    **env: str,
) -> tuple[int, threading.Event, threading.Thread, list[BaseException]]:
    port = _free_port()
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", str(port))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_PORT", str(backend_port))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TIMEOUT_S", env.pop("HERMES_DASHBOARD_PROXY_TIMEOUT_S", "2"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    stop = threading.Event()
    ready = threading.Event()
    box: list[BaseException] = []

    def run() -> None:
        try:
            PROXY.serve(stop, ready)
        except BaseException as exc:  # noqa: BLE001 — surface a dead listener
            box.append(exc)
            ready.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(2)
    if box:
        raise box[0]
    return port, stop, thread, box


def _echo_backend(conn: socket.socket) -> None:
    chunks: list[bytes] = []
    while True:
        data = conn.recv(65536)
        if not data:
            break
        chunks.append(data)
    if chunks:
        conn.sendall(b"REPLY:" + b"".join(chunks))
    try:
        conn.shutdown(socket.SHUT_WR)
    except OSError:
        pass


class _CountingBackend:
    def __init__(self) -> None:
        self.accepted = 0
        self.cv = threading.Condition()

    def wait(self, count: int, timeout: float = 2) -> None:
        deadline = time.monotonic() + timeout
        with self.cv:
            while self.accepted < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cv.wait(remaining)
            assert self.accepted >= count

    def __call__(self, conn: socket.socket) -> None:
        with self.cv:
            self.accepted += 1
            self.cv.notify_all()
        _echo_backend(conn)


def _exchange(port: int, payload: bytes, timeout: float = 2) -> bytes | None:
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout)
    except OSError:
        return None
    try:
        sock.settimeout(timeout)
        sock.sendall(payload)
        sock.shutdown(socket.SHUT_WR)
        buf = b""
        while True:
            data = sock.recv(65536)
            if not data:
                break
            buf += data
        return buf
    except OSError:
        return None
    finally:
        sock.close()


def _exchange_until(port: int, payload: bytes, timeout: float = 2) -> bytes:
    deadline = time.monotonic() + timeout
    last: bytes | None = None
    while time.monotonic() < deadline:
        last = _exchange(port, payload, timeout=timeout)
        if last:
            return last
        time.sleep(0.05)
    assert last is not None
    return last


def _rejected(port: int) -> bool:
    try:
        sock = socket.create_connection(("127.0.0.1", port), 1)
    except OSError:
        return True
    try:
        sock.settimeout(1)
        try:
            data = sock.recv(16)
        except TimeoutError:
            return False
        except OSError:
            return True
        return data == b""
    finally:
        sock.close()


def _http_response(status: int, body: bytes) -> bytes:
    reason = "OK" if status == 200 else "ERR"
    head = f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    return head.encode() + body


def _http_backend(status: int, body: bytes) -> Callable[[socket.socket], None]:
    raw = _http_response(status, body)

    def handle(conn: socket.socket) -> None:
        conn.settimeout(2)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        conn.sendall(raw)

    return handle


def _run_healthcheck() -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--healthcheck"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )


def test_env_int_rejects_blank_invalid_and_non_positive(monkeypatch: pytest.MonkeyPatch) -> None:
    name = "HERMES_DASHBOARD_PROXY_MAX_CONNS"
    monkeypatch.delenv(name, raising=False)
    assert PROXY._env_int(name, 16) == 16
    for raw in ("", "0", "-3", "nope", "1.5", "  "):
        monkeypatch.setenv(name, raw)
        assert PROXY._env_int(name, 16) == 16
    monkeypatch.setenv(name, " 32 ")
    assert PROXY._env_int(name, 16) == 32


def test_half_close_delivers_backend_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client SHUT_WR must not drop the bytes the backend sends after reading EOF."""
    backend_port, backend_stop, backend_thread = _start_tcp(_echo_backend)
    payload = b"ping-body" + (b"Y" * 200)
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_BUFFER_BYTES="8",
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="30",
        )
        try:
            assert _exchange(port, payload) == b"REPLY:" + payload
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_admission_closes_overflow_and_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = _CountingBackend()
    backend_port, backend_stop, backend_thread = _start_tcp(backend)
    holders: list[socket.socket] = []
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_MAX_CONNS="2",
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="30",
        )
        try:
            for _ in range(2):
                sock = socket.create_connection(("127.0.0.1", port), 2)
                holders.append(sock)
            backend.wait(2)
            assert _rejected(port)
            with backend.cv:
                assert backend.accepted == 2
            holders[0].close()
            holders.pop(0)
            assert _exchange_until(port, b"recovered") == b"REPLY:recovered"
            holders[0].settimeout(0.2)
            with pytest.raises(TimeoutError):
                holders[0].recv(1)
        finally:
            for sock in holders:
                sock.close()
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_handler_thread_start_failure_keeps_listening(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_start_failure_recovers(monkeypatch, PROXY._handle, RuntimeError)


def test_pipe_thread_start_failure_releases_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_start_failure_recovers(monkeypatch, PROXY._pipe, OSError)


def _assert_start_failure_recovers(
    monkeypatch: pytest.MonkeyPatch,
    target: object,
    exc_type: type[BaseException],
) -> None:
    backend = _CountingBackend()
    backend_port, backend_stop, backend_thread = _start_tcp(backend)
    stderr = io.StringIO()
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_MAX_CONNS="1",
        )
        try:
            monkeypatch.setattr(sys, "stderr", stderr)
            real_start = threading.Thread.start
            state = {"used": False}

            def wrapped(self: threading.Thread) -> None:
                if getattr(self, "_target", None) is target and not state["used"]:
                    state["used"] = True
                    raise exc_type("cannot start thread")
                real_start(self)

            monkeypatch.setattr(threading.Thread, "start", wrapped)
            assert _rejected(port)
            assert state["used"] is True
            assert _exchange_until(port, b"after-start-failure") == b"REPLY:after-start-failure"
            lines = [line for line in stderr.getvalue().splitlines() if line]
            assert lines == ["hermes-dashboard-proxy: thread start failed: " + exc_type.__name__]
            assert "Traceback" not in stderr.getvalue()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_accept_oserror_then_listener_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    backend_port, backend_stop, backend_thread = _start_tcp(_echo_backend)
    chosen = _free_port()
    real_accept = socket.socket.accept
    state = {"raised": 0}

    def wrapped(self: socket.socket):
        if self.getsockname()[1] == chosen and state["raised"] == 0:
            state["raised"] = 1
            raise OSError(4, "accept failed")
        return real_accept(self)

    monkeypatch.setattr(socket.socket, "accept", wrapped)
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", str(chosen))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_PORT", str(backend_port))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TIMEOUT_S", "2")
    stop = threading.Event()
    ready = threading.Event()
    thread = threading.Thread(target=PROXY.serve, args=(stop, ready), daemon=True)
    thread.start()
    try:
        assert ready.wait(2)
        deadline = time.monotonic() + 2
        while state["raised"] != 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert state["raised"] == 1
        assert _exchange(chosen, b"after-accept-error") == b"REPLY:after-accept-error"
    finally:
        _stop(stop, thread)
        _stop(backend_stop, backend_thread)


def test_accept_emfile_backs_off_then_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    """Repeated EMFILE sleeps with backoff instead of spinning, then the listener serves."""
    injected = 6
    backend_port, backend_stop, backend_thread = _start_tcp(_echo_backend)
    chosen = _free_port()
    real_accept = socket.socket.accept
    real_sleep = time.sleep
    sleeps: list[float] = []
    calls = {"n": 0}
    phase = {"errors_left": injected, "success": False, "after": False}

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    def wrapped(self: socket.socket):
        try:
            port = int(self.getsockname()[1])
        except OSError:
            return real_accept(self)
        if port != chosen:
            return real_accept(self)
        calls["n"] += 1
        if calls["n"] > injected + 40:
            raise AssertionError("accept loop spun")
        if phase["errors_left"] > 0:
            phase["errors_left"] -= 1
            raise OSError(errno.EMFILE, "too many open files")
        if not phase["success"]:
            client, addr = real_accept(self)
            phase["success"] = True
            return client, addr
        if not phase["after"]:
            phase["after"] = True
            raise OSError(errno.EMFILE, "too many open files")
        return real_accept(self)

    monkeypatch.setattr(time, "sleep", fake_sleep)
    monkeypatch.setattr(socket.socket, "accept", wrapped)
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", str(chosen))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_PORT", str(backend_port))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TIMEOUT_S", "2")
    stop = threading.Event()
    ready = threading.Event()
    thread = threading.Thread(target=PROXY.serve, args=(stop, ready), daemon=True)
    thread.start()
    try:
        assert ready.wait(2)
        deadline = time.monotonic() + 2
        while (phase["errors_left"] > 0 or len(sleeps) < injected) and time.monotonic() < deadline:
            real_sleep(0.01)
        assert phase["errors_left"] == 0
        assert calls["n"] <= injected + 1
        assert sleeps == [0.05, 0.1, 0.2, 0.4, 0.8, 1.0]
        assert _exchange(chosen, b"after-emfile") == b"REPLY:after-emfile"
        deadline = time.monotonic() + 2
        while not phase["after"] and time.monotonic() < deadline:
            real_sleep(0.01)
        assert phase["after"] is True
        assert sleeps[injected] == 0.05
        assert calls["n"] <= injected + 40
    finally:
        _stop(stop, thread)
        _stop(backend_stop, backend_thread)


@pytest.mark.parametrize("err", [errno.EBADF, errno.EINVAL, errno.ENOTSOCK])
def test_accept_fatal_errno_exits(monkeypatch: pytest.MonkeyPatch, err: int) -> None:
    chosen = _free_port()
    real_accept = socket.socket.accept

    def wrapped(self: socket.socket):
        try:
            port = int(self.getsockname()[1])
        except OSError:
            return real_accept(self)
        if port == chosen:
            raise OSError(err, "fatal")
        return real_accept(self)

    monkeypatch.setattr(socket.socket, "accept", wrapped)
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", str(chosen))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_PORT", "9119")
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    stop = threading.Event()
    ready = threading.Event()
    with pytest.raises(SystemExit) as caught:
        PROXY.serve(stop, ready)
    assert caught.value.code not in (0, None)
    assert stderr.getvalue().splitlines() == [f"hermes-dashboard-proxy: accept failed: errno {err}"]
    assert "Traceback" not in stderr.getvalue()


@pytest.mark.parametrize(
    ("listen_port", "target_port"),
    [(8642, 9119), (9119, 8642), (8642, 8642)],
)
def test_refuses_gateway_api_port(
    monkeypatch: pytest.MonkeyPatch,
    listen_port: int,
    target_port: int,
) -> None:
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", str(listen_port))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_TARGET_PORT", str(target_port))
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)

    def refuse_bind(self: socket.socket, address: object) -> None:
        raise AssertionError(f"must not bind {address}")

    monkeypatch.setattr(socket.socket, "bind", refuse_bind)
    with pytest.raises(SystemExit) as caught:
        PROXY.serve()
    assert caught.value.code == 2
    assert stderr.getvalue().splitlines() == ["hermes-dashboard-proxy: refusing gateway api port 8642"]


def test_stalled_send_ends_within_idle_and_frees_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer that stops reading must not hold the admission slot past the idle budget.

    Write-select is forced ready so a full window blocks inside send. The idle
    select cannot see that stall; the send timeout has to.
    """

    class _FloodThenEcho:
        def __init__(self) -> None:
            self.n = 0
            self.lock = threading.Lock()
            self.closed = threading.Event()

        def __call__(self, conn: socket.socket) -> None:
            with self.lock:
                self.n += 1
                first = self.n == 1
            if not first:
                _echo_backend(conn)
                return
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                blob = b"X" * 65536
                while True:
                    conn.sendall(blob)
            except OSError:
                self.closed.set()

    real_select = select.select

    def write_ready(
        rlist: list[socket.socket],
        wlist: list[socket.socket],
        xlist: list[socket.socket],
        timeout: float | None = None,
    ):
        if wlist and not rlist:
            return [], list(wlist), []
        return real_select(rlist, wlist, xlist, timeout)

    monkeypatch.setattr(PROXY.select, "select", write_ready)
    backend = _FloodThenEcho()
    backend_port, backend_stop, backend_thread = _start_tcp(backend)
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="1",
            HERMES_DASHBOARD_PROXY_MAX_CONNS="1",
            HERMES_DASHBOARD_PROXY_BUFFER_BYTES="65536",
        )
        try:
            sock = socket.create_connection(("127.0.0.1", port), 2)
            try:
                started = time.monotonic()
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                except OSError:
                    pass
                assert backend.closed.wait(6)
                assert time.monotonic() - started < 5
            finally:
                sock.close()
            assert _exchange_until(port, b"after-stall", timeout=3) == b"REPLY:after-stall"
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_idle_timeout_reaps_silent_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    backend_port, backend_stop, backend_thread = _start_tcp(_echo_backend)
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="1",
        )
        try:
            sock = socket.create_connection(("127.0.0.1", port), 2)
            try:
                sock.settimeout(0.2)
                with pytest.raises(TimeoutError):
                    sock.recv(1)
                sock.settimeout(2)
                data = sock.recv(1)
                assert data == b""
            finally:
                sock.close()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_one_way_traffic_survives_past_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Server pushes with a silent client stay up past the idle budget."""

    def push(conn: socket.socket) -> None:
        for _ in range(8):
            conn.sendall(b"P")
            time.sleep(0.2)
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    backend_port, backend_stop, backend_thread = _start_tcp(push)
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="1",
        )
        try:
            sock = socket.create_connection(("127.0.0.1", port), 2)
            try:
                sock.settimeout(4)
                buf = b""
                while len(buf) < 8:
                    data = sock.recv(8)
                    if not data:
                        break
                    buf += data
                assert buf == b"P" * 8
            finally:
                sock.close()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


_GOOD = {
    "auth_required": True,
    "auth_providers": ["basic"],
    "version": "0.23.4",
    "sentinel": SENTINEL,
    "extra": {"nested": True},
}


@pytest.mark.parametrize(
    ("status", "body", "ok", "reason"),
    [
        (200, json.dumps(_GOOD).encode(), True, ""),
        (
            200,
            json.dumps({**_GOOD, "auth_required": False}).encode(),
            False,
            "auth_required is not true",
        ),
        (
            200,
            json.dumps({key: value for key, value in _GOOD.items() if key != "auth_required"}).encode(),
            False,
            "auth_required is not true",
        ),
        (
            200,
            json.dumps({**_GOOD, "auth_providers": ["oauth"]}).encode(),
            False,
            "auth_providers missing basic",
        ),
        (
            200,
            json.dumps({key: value for key, value in _GOOD.items() if key != "auth_providers"}).encode(),
            False,
            "auth_providers missing basic",
        ),
        (
            200,
            json.dumps({**_GOOD, "auth_providers": "basic"}).encode(),
            False,
            "auth_providers missing basic",
        ),
        (200, f"not-json {SENTINEL}".encode(), False, "body is not json"),
        (200, b"\xff" + SENTINEL.encode(), False, "body is not json"),
        (200, b"[" * 5000, False, "body is not json"),
        (
            200,
            b"[" * 10000 + b'"' + SENTINEL.encode() + b'"' + b"]" * 10000,
            False,
            "body is not json",
        ),
        (
            200,
            b'{"auth_required":true,"auth_providers":["basic"],"x":"'
            + SENTINEL.encode()
            + (b"A" * 70000)
            + b'"}',
            False,
            "body is not json",
        ),
        (500, json.dumps(_GOOD).encode(), False, "http status 500"),
    ],
)
def test_healthcheck_status_shape(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    body: bytes,
    ok: bool,
    reason: str,
) -> None:
    backend_port, backend_stop, backend_thread = _start_tcp(_http_backend(status, body))
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S="2",
        )
        try:
            proc = _run_healthcheck()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)
    assert SENTINEL not in proc.stdout
    assert SENTINEL not in proc.stderr
    assert proc.stdout == ""
    if ok:
        assert proc.returncode == 0
        assert proc.stderr == ""
    else:
        assert proc.returncode != 0
        lines = [line for line in proc.stderr.splitlines() if line]
        assert lines == [f"hermes-dashboard-proxy: healthcheck: {reason}"]


def test_healthcheck_backend_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    closed = _free_port()
    port, stop, thread, _box = _start_proxy(
        monkeypatch,
        closed,
        HERMES_DASHBOARD_PROXY_TIMEOUT_S="1",
        HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S="1",
    )
    try:
        proc = _run_healthcheck()
    finally:
        _stop(stop, thread)
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert proc.stderr.splitlines() == ["hermes-dashboard-proxy: healthcheck: backend unavailable"]
