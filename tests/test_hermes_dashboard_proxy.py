"""Behavioral tests for the Hermes dashboard publish proxy."""

from __future__ import annotations

import importlib.util
import io
import json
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
