"""Behavioral tests for the Hermes dashboard publish proxy."""

from __future__ import annotations

import errno
import http.client
import importlib.util
import io
import json
import selectors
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
_REAL_WAIT = PROXY._wait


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
    # Keep admission tests off the host cgroup. A temp file overrides this.
    monkeypatch.setenv(
        "HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH",
        env.pop(
            "HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH",
            "/nonexistent/hermes-dashboard-proxy-pids.max",
        ),
    )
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

    monkeypatch.setattr(PROXY, "_wait", _writes_ready)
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
        (200, b"[" * 65 + b"]" * 65, False, "body is not json"),
        (200, b"[" * 5000, False, "body is not json"),
        (
            200,
            b"[" * 10000 + b'"' + SENTINEL.encode() + b'"' + b"]" * 10000,
            False,
            "body is not json",
        ),
        (
            200,
            json.dumps({**_GOOD, "note": 'say "' + ("[" * 4000) + ("{" * 4000)}).encode(),
            True,
            "",
        ),
        (
            200,
            b'{"auth_required":true,"auth_providers":["basic"],"x":"'
            + SENTINEL.encode()
            + (b"A" * 70000)
            + b'"}',
            False,
            "body too large",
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


def test_json_nesting_guard_skips_strings_and_caps_depth() -> None:
    """Brackets inside JSON strings do not count, including after an escaped quote."""
    assert PROXY._JSON_MAX_NESTING == 64
    limit = PROXY._JSON_MAX_NESTING
    assert PROXY._json_nesting_exceeds(b"[" * limit + b"]" * limit) is False
    assert PROXY._json_nesting_exceeds(b"{" * limit + b"}" * limit) is False
    assert PROXY._json_nesting_exceeds(b"[" * (limit + 1) + b"]" * (limit + 1)) is True
    note = 'say "' + ("[" * 100) + ("{" * 100)
    encoded = json.dumps({**_GOOD, "note": note}).encode()
    assert encoded.count(b"[") > limit
    assert PROXY._json_nesting_exceeds(encoded) is False
    # \" stays inside the string, so the following brackets are not nesting.
    escaped_quote = b'{"note":"say \\"' + (b"[" * (limit + 1)) + b'"}'
    assert PROXY._json_nesting_exceeds(escaped_quote) is False
    # \\ then " ends the string, so the following brackets count.
    escaped_backslash = b'{"note":"say \\\\"' + (b"[" * (limit + 1))
    assert PROXY._json_nesting_exceeds(escaped_backslash) is True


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


def _writes_ready(sock: socket.socket, event: int, timeout: float) -> bool:
    """Write waits are ready immediately. Read waits stay on the real selector."""
    if event == selectors.EVENT_WRITE:
        return True
    return _REAL_WAIT(sock, event, timeout)


def test_send_all_retries_pending_bytes_when_idle_refreshes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A timed-out send keeps unsent bytes when the other direction refreshed idle."""
    monkeypatch.setattr(PROXY, "_wait", _writes_ready)
    activity = PROXY._Activity()
    payload = b"pending-bytes-0123456789"
    left, right = socket.socketpair()
    calls = {"n": 0}

    class _Slow:
        def settimeout(self, _timeout: float | None) -> None:
            return None

        def send(self, view: memoryview) -> int:
            calls["n"] += 1
            if calls["n"] == 1:
                return left.send(view[:4])
            if calls["n"] == 2:
                activity.touch()
                raise TimeoutError
            return left.send(view)

    try:
        PROXY._send_all(_Slow(), payload, 1.0, activity)
        right.settimeout(1)
        assert right.recv(64) == payload
    finally:
        left.close()
        right.close()
    assert calls["n"] == 3


def test_send_all_raises_idle_when_timeout_budget_is_spent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PROXY, "_wait", _writes_ready)
    activity = PROXY._Activity()
    idle = 0.15

    class _Stalled:
        def __init__(self) -> None:
            self.n = 0

        def settimeout(self, _timeout: float | None) -> None:
            return None

        def send(self, _view: memoryview) -> int:
            self.n += 1
            if self.n > 4:
                raise AssertionError("send retried after the idle budget was gone")
            time.sleep(idle)
            raise TimeoutError

    stalled = _Stalled()
    with pytest.raises(PROXY._Idle):
        PROXY._send_all(stalled, b"xyz", idle, activity)
    assert stalled.n >= 1


def test_slow_reader_keeps_bytes_while_reverse_traffic_refreshes_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real backpressure plus reverse bytes must not drop the unread tail.

    One backend thread alternates a short recv with a short send so the
    reverse path keeps moving while the client is not reading.
    """
    payload = b"Q" * (96 * 1024)

    def backend(conn: socket.socket) -> None:
        conn.settimeout(0.2)
        sent = 0
        try:
            while sent < len(payload):
                try:
                    if not conn.recv(65536):
                        return
                except TimeoutError:
                    pass
                try:
                    sent += conn.send(payload[sent : sent + 4096])
                except TimeoutError:
                    continue
        except OSError:
            return

    monkeypatch.setattr(PROXY, "_wait", _writes_ready)
    backend_port, backend_stop, backend_thread = _start_tcp(backend)
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="1",
            HERMES_DASHBOARD_PROXY_BUFFER_BYTES="4096",
        )
        try:
            sock = socket.create_connection(("127.0.0.1", port), 2)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048)
                except OSError:
                    pass
                started = time.monotonic()
                deadline = started + 1.5
                while time.monotonic() < deadline:
                    sock.sendall(b"k")
                    time.sleep(0.1)
                assert time.monotonic() - started >= 1.2
                sock.settimeout(4)
                buf = b""
                while len(buf) < len(payload):
                    data = sock.recv(65536)
                    if not data:
                        break
                    buf += data
                assert buf == payload
            finally:
                sock.close()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def _read_http_request(conn: socket.socket) -> None:
    conn.settimeout(2)
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65536:
        chunk = conn.recv(4096)
        if not chunk:
            break
        data += chunk


def test_healthcheck_rejects_oversize_valid_json_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """The first 64 KiB are valid JSON. One extra byte must still fail closed."""
    prefix = json.dumps(_GOOD).encode()
    prefix += b" " * (PROXY._HEALTH_BODY_MAX - len(prefix))
    assert len(prefix) == PROXY._HEALTH_BODY_MAX
    assert json.loads(prefix)["auth_required"] is True
    body = prefix + b"X"

    backend_port, backend_stop, backend_thread = _start_tcp(_http_backend(200, body))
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
    assert proc.returncode != 0
    assert proc.stderr.splitlines() == ["hermes-dashboard-proxy: healthcheck: body too large"]


def test_healthcheck_rejects_truncated_body(monkeypatch: pytest.MonkeyPatch) -> None:
    good = json.dumps(_GOOD).encode()

    def short_content_length(conn: socket.socket) -> None:
        _read_http_request(conn)
        declared = len(good) + 40
        head = (f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\nConnection: close\r\n\r\n").encode()
        conn.sendall(head + good)

    def short_chunk(conn: socket.socket) -> None:
        _read_http_request(conn)
        size = len(good) + 16
        conn.sendall(
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            + f"{size:x}\r\n".encode()
            + good
        )

    for handler in (short_content_length, short_chunk):
        backend_port, backend_stop, backend_thread = _start_tcp(handler)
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
        assert proc.returncode != 0
        assert proc.stderr.splitlines() == ["hermes-dashboard-proxy: healthcheck: body truncated"]


def test_healthcheck_probe_host(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[str] = []
    real = PROXY.http.client.HTTPConnection

    def spy(
        host: str,
        port: int | None = None,
        timeout: float = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: tuple[str, int] | None = None,
        blocksize: int = 8192,
    ) -> http.client.HTTPConnection:
        recorded.append(host)
        if host != "127.0.0.1":
            raise OSError(errno.ECONNREFUSED, "probe")
        return real(host, port, timeout=timeout, source_address=source_address, blocksize=blocksize)

    monkeypatch.setattr(PROXY.http.client, "HTTPConnection", spy)
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    backend_port, backend_stop, backend_thread = _start_tcp(_http_backend(200, json.dumps(_GOOD).encode()))
    try:
        _port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S="2",
        )
        try:
            for host in ("127.0.0.1", "0.0.0.0", "::", "", "  0.0.0.0  "):
                recorded.clear()
                stderr.truncate(0)
                stderr.seek(0)
                monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", host)
                assert PROXY._healthcheck() == 0
                assert recorded == ["127.0.0.1"]
                assert stderr.getvalue() == ""
            recorded.clear()
            monkeypatch.delenv("HERMES_DASHBOARD_PROXY_HOST", raising=False)
            assert PROXY._healthcheck() == 0
            assert recorded == ["127.0.0.1"]
            recorded.clear()
            stderr.truncate(0)
            stderr.seek(0)
            monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "203.0.113.5")
            assert PROXY._healthcheck() == 1
            assert recorded == ["203.0.113.5"]
            assert stderr.getvalue().splitlines() == [
                "hermes-dashboard-proxy: healthcheck: backend unavailable"
            ]
            assert SENTINEL not in stderr.getvalue()
        finally:
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_cgroup_pids_limit_temp_files(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    first = tmp_path / "pids.max"
    second = tmp_path / "pids" / "pids.max"
    second.parent.mkdir()
    second.write_text("40\n", encoding="utf-8")
    assert PROXY._cgroup_pids_limit((str(tmp_path / "missing"), str(second))) == 40
    first.write_text("max\n", encoding="utf-8")
    assert PROXY._cgroup_pids_limit((str(first), str(second))) is None
    first.write_text("10\n", encoding="utf-8")
    assert PROXY._cgroup_pids_limit((str(first), str(second))) == 10
    first.write_text("nope\n", encoding="utf-8")
    assert PROXY._cgroup_pids_limit((str(first),)) is None
    assert PROXY._cgroup_pids_limit((str(tmp_path / "absent"),)) is None
    monkeypatch.setenv(PROXY._PIDS_MAX_PATH_ENV, str(second))
    assert PROXY._cgroup_pids_limit() == 40
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    assert PROXY._clamp_max_conns(16, None) == 16
    assert PROXY._clamp_max_conns(16, 40) == 16
    assert stderr.getvalue() == ""
    assert PROXY._clamp_max_conns(16, 12) == 2
    assert PROXY._clamp_max_conns(16, 8) == 1
    assert PROXY._clamp_max_conns(16, 5) == 1
    for too_small in (4, 2, 0):
        with pytest.raises(SystemExit) as caught:
            PROXY._clamp_max_conns(16, too_small)
        assert caught.value.code == 2
    assert stderr.getvalue().splitlines() == [
        "hermes-dashboard-proxy: pids limit 12 < 2*16+8; lowering max conns from 16 to 2",
        "hermes-dashboard-proxy: pids limit 8 < 2*16+8; lowering max conns from 16 to 1",
        "hermes-dashboard-proxy: pids limit 5 < 2*16+8; lowering max conns from 16 to 1",
        "hermes-dashboard-proxy: pids limit 4 < 5 (init + accept + handler + pipe + health probe); refusing to start",
        "hermes-dashboard-proxy: pids limit 2 < 5 (init + accept + handler + pipe + health probe); refusing to start",
        "hermes-dashboard-proxy: pids limit 0 < 5 (init + accept + handler + pipe + health probe); refusing to start",
    ]


def test_startup_clamps_conns_to_cgroup_pids(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    limit = tmp_path / "pids.max"
    limit.write_text("12\n", encoding="utf-8")
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    backend = _CountingBackend()
    backend_port, backend_stop, backend_thread = _start_tcp(backend)
    holders: list[socket.socket] = []
    try:
        port, stop, thread, _box = _start_proxy(
            monkeypatch,
            backend_port,
            HERMES_DASHBOARD_PROXY_MAX_CONNS="16",
            HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH=str(limit),
            HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S="30",
        )
        try:
            assert stderr.getvalue().splitlines() == [
                "hermes-dashboard-proxy: pids limit 12 < 2*16+8; lowering max conns from 16 to 2"
            ]
            for _ in range(2):
                holders.append(socket.create_connection(("127.0.0.1", port), 2))
            backend.wait(2)
            assert _rejected(port)
        finally:
            for sock in holders:
                sock.close()
            _stop(stop, thread)
    finally:
        _stop(backend_stop, backend_thread)


def test_startup_refuses_pids_below_pipe_budget(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A cgroup limit of 2 fits the listener and a handler, and not the pipe thread."""
    limit = tmp_path / "pids.max"
    limit.write_text("2\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH", str(limit))
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_HOST", "127.0.0.1")
    monkeypatch.setenv("HERMES_DASHBOARD_PROXY_PORT", "0")
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)
    bound: list[object] = []

    def spy_bind(self: socket.socket, address: object) -> None:
        bound.append(address)
        raise AssertionError("must not bind when the pids budget cannot start a pipe thread")

    monkeypatch.setattr(socket.socket, "bind", spy_bind)
    with pytest.raises(SystemExit) as caught:
        PROXY.serve()
    assert caught.value.code == 2
    assert bound == []
    assert stderr.getvalue().splitlines() == [
        "hermes-dashboard-proxy: pids limit 2 < 5 "
        "(init + accept + handler + pipe + health probe); refusing to start"
    ]


def test_touch_samples_clock_inside_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """A thread blocked on the lock records the time after it enters, not before."""
    clock = {"now": 10.0}
    monkeypatch.setattr(PROXY.time, "monotonic", lambda: clock["now"])
    activity = PROXY._Activity()
    assert activity._at == 10.0

    class _Gate:
        def __init__(self) -> None:
            self._inner = threading.Lock()
            self.blocked = threading.Event()
            self.arm = False

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            if self.arm:
                self.blocked.set()
            return self._inner.acquire(blocking, timeout)

        def release(self) -> None:
            self._inner.release()

        def __enter__(self) -> _Gate:
            self.acquire()
            return self

        def __exit__(self, *_args: object) -> None:
            self.release()

    gate = _Gate()
    assert gate.acquire()
    activity._lock = gate
    gate.arm = True

    def late() -> None:
        activity.touch()

    thread = threading.Thread(target=late)
    thread.start()
    assert gate.blocked.wait(1)
    clock["now"] = 80.0
    gate.release()
    thread.join(1)
    assert not thread.is_alive()
    assert activity._at == 80.0


class _Header:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def getheader(self, name: str) -> str | None:
        assert name == "Content-Length"
        return self.value


@pytest.mark.parametrize("header", ["123²", "²", "abc"])
def test_content_length_rejects_non_ascii_and_non_digits(header: str) -> None:
    length, ok = PROXY._content_length(_Header(header))
    assert length is None
    assert ok is False


def test_content_length_accepts_ascii_digits() -> None:
    assert PROXY._content_length(_Header("123")) == (123, True)
    assert PROXY._content_length(_Header(None)) == (None, True)


@pytest.mark.parametrize("header", ["123²", "²", "abc"])
def test_healthcheck_bad_content_length_is_a_fixed_line(
    monkeypatch: pytest.MonkeyPatch,
    header: str,
) -> None:
    raw = (f"HTTP/1.1 200 OK\r\nContent-Length: {header}\r\nConnection: close\r\n\r\nbody-{SENTINEL}").encode(
        "latin-1"
    )

    def handle(conn: socket.socket) -> None:
        conn.settimeout(2)
        data = b""
        while b"\r\n\r\n" not in data and len(data) < 65536:
            chunk = conn.recv(4096)
            if not chunk:
                break
            data += chunk
        conn.sendall(raw)

    backend_port, backend_stop, backend_thread = _start_tcp(handle)
    try:
        _port, stop, thread, _box = _start_proxy(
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
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "Traceback" not in proc.stderr
    assert header not in proc.stderr
    assert SENTINEL not in proc.stderr
    assert proc.stderr.splitlines() == ["hermes-dashboard-proxy: healthcheck: body truncated"]


def test_pipe_wait_ignores_select_fd_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A patched select() that raises must not be on the pipe path."""
    import select

    source = SCRIPT.read_text(encoding="utf-8")
    assert "import select\n" not in source
    assert "select.select" not in source

    def boom(*_args: object, **_kwargs: object) -> None:
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(select, "select", boom)
    src, src_peer = socket.socketpair()
    dst, dst_peer = socket.socketpair()
    try:
        src_peer.sendall(b"ping")
        src_peer.shutdown(socket.SHUT_WR)
        worker = threading.Thread(
            target=PROXY._pipe,
            args=(src, dst, 64, 2.0, PROXY._Activity()),
            daemon=True,
        )
        worker.start()
        dst_peer.settimeout(2)
        got = b""
        while len(got) < 4:
            chunk = dst_peer.recv(4)
            if not chunk:
                break
            got += chunk
        worker.join(2)
        assert not worker.is_alive()
        assert got == b"ping"
    finally:
        for sock in (src, src_peer, dst, dst_peer):
            sock.close()
    selector = PROXY._open_selector()
    try:
        assert not isinstance(selector, selectors.SelectSelector)
    finally:
        selector.close()
