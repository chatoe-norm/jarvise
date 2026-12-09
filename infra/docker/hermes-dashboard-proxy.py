#!/usr/bin/env python3
"""Publish the Hermes dashboard without giving the gateway a public route.

The gateway stays on internal networks. Docker does not install a host port
for an internal-only container. This process listens on a separate
non-internal network and copies bytes to the gateway dashboard. The pipe
does not parse HTTP, so WebSocket upgrades pass through.

``--healthcheck`` GETs ``/api/status`` through this process and checks the
status shape. It does not print the response body.

Each accepted connection uses two threads: the handler, which copies one
direction, and one pipe thread for the other. ``HERMES_DASHBOARD_PROXY_MAX_CONNS``
(default 16) is sized so those threads fit under the compose ``pids_limit``
(default 64): 32 worker threads, plus the accept thread, plus a short
healthcheck process. Raise ``pids_limit`` with ``MAX_CONNS``
(at least ``2 * MAX_CONNS + 8``). The listen and target ports must not be
the gateway API port 8642. A send is bounded by the remaining idle budget.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import select
import socket
import sys
import threading
import time

# Blank, non-integer, and non-positive values fall back to these defaults.
_DEFAULT_PORT = 9119
_DEFAULT_TIMEOUT_S = 10
_DEFAULT_BUFFER_BYTES = 65536
_DEFAULT_BACKLOG = 64
_DEFAULT_MAX_CONNS = 16
_DEFAULT_IDLE_TIMEOUT_S = 300
_DEFAULT_HEALTH_TIMEOUT_S = 3
_HEALTH_BODY_MAX = 65536
_GATEWAY_API_PORT = 8642
_ACCEPT_BACKOFF_S = 0.05
_ACCEPT_BACKOFF_MAX_S = 1.0
# A closed or non-socket listener cannot recover by retrying.
_FATAL_ACCEPT_ERRNO = frozenset({errno.EBADF, errno.EINVAL, errno.ENOTSOCK})


class _Idle(Exception):
    """Established pipe saw no bytes in either direction for the idle budget."""


class _Activity:
    """Last time either direction moved a byte. Shared by both pipe threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._at = time.monotonic()

    def touch(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._at = now

    def remaining(self, idle_timeout: float) -> float:
        with self._lock:
            elapsed = time.monotonic() - self._at
        if elapsed >= idle_timeout:
            return 0.0
        return idle_timeout - elapsed


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value <= 0:
        return default
    return value


def _log(message: str) -> None:
    sys.stderr.write(f"hermes-dashboard-proxy: {message}\n")
    sys.stderr.flush()


def _close(sock: socket.socket | None) -> None:
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def _send_all(
    dst: socket.socket,
    data: bytes,
    idle_timeout: float,
    activity: _Activity,
) -> None:
    view = memoryview(data)
    while view:
        remaining = activity.remaining(idle_timeout)
        if remaining <= 0:
            raise _Idle
        _readable, writable, _errors = select.select([], [dst], [], remaining)
        if not writable:
            if activity.remaining(idle_timeout) <= 0:
                raise _Idle
            continue
        # select can report writable when only part of the buffer fits.
        # A blocking send would then stall past the idle deadline.
        remaining = activity.remaining(idle_timeout)
        if remaining <= 0:
            raise _Idle
        try:
            dst.settimeout(remaining)
            try:
                sent = dst.send(view)
            except TimeoutError:
                raise _Idle from None
        finally:
            try:
                dst.settimeout(None)
            except OSError:
                pass
        if sent <= 0:
            raise OSError("send failed")
        view = view[sent:]
        activity.touch()


def _pipe(
    src: socket.socket,
    dst: socket.socket,
    buffer_bytes: int,
    idle_timeout: float,
    activity: _Activity,
) -> None:
    """Copy ``src`` to ``dst`` until EOF, idle, or error.

    EOF half-closes ``dst`` (SHUT_WR only). The other direction keeps reading
    so a client that finished its request still receives the backend reply.
    Idle is measured across both directions: traffic either way keeps a
    WebSocket up. The caller closes the sockets after both directions finish.
    """
    try:
        while True:
            remaining = activity.remaining(idle_timeout)
            if remaining <= 0:
                break
            readable, _writable, _errors = select.select([src], [], [], remaining)
            if not readable:
                if activity.remaining(idle_timeout) <= 0:
                    break
                continue
            data = src.recv(buffer_bytes)
            if not data:
                break
            activity.touch()
            _send_all(dst, data, idle_timeout, activity)
    except (_Idle, OSError):
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle(
    client: socket.socket,
    target: str,
    port: int,
    timeout: int,
    slots: threading.BoundedSemaphore,
    buffer_bytes: int,
    idle_timeout: float,
) -> None:
    remote: socket.socket | None = None
    worker: threading.Thread | None = None
    started = False
    try:
        remote = socket.create_connection((target, port), timeout=timeout)
        client.settimeout(None)
        remote.settimeout(None)
        activity = _Activity()
        # Handler thread copies remote -> client. One pipe thread copies the
        # other way. Join that thread before either socket is closed.
        worker = threading.Thread(
            target=_pipe,
            args=(client, remote, buffer_bytes, idle_timeout, activity),
            daemon=True,
        )
        try:
            worker.start()
            started = True
        except (RuntimeError, OSError) as exc:
            _log(f"thread start failed: {type(exc).__name__}")
            return
        _pipe(remote, client, buffer_bytes, idle_timeout, activity)
        worker.join()
    except OSError:
        pass
    finally:
        if started and worker is not None and worker.is_alive():
            _close(client)
            _close(remote)
            worker.join()
        _close(client)
        _close(remote)
        slots.release()


def _admit(
    client: socket.socket,
    target: str,
    port: int,
    timeout: int,
    slots: threading.BoundedSemaphore,
    buffer_bytes: int,
    idle_timeout: float,
) -> None:
    # Non-blocking: a full table closes this client and returns to accept.
    if not slots.acquire(blocking=False):
        _close(client)
        return
    try:
        threading.Thread(
            target=_handle,
            args=(client, target, port, timeout, slots, buffer_bytes, idle_timeout),
            daemon=True,
        ).start()
    except (RuntimeError, OSError) as exc:
        slots.release()
        _close(client)
        _log(f"thread start failed: {type(exc).__name__}")


def _health_fail(reason: str) -> int:
    _log(f"healthcheck: {reason}")
    return 1


def _healthcheck() -> int:
    """GET /api/status through the local listener. Never print the body."""
    port = _env_int("HERMES_DASHBOARD_PROXY_PORT", _DEFAULT_PORT)
    timeout = _env_int("HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S", _DEFAULT_HEALTH_TIMEOUT_S)
    status = 0
    body = b""
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            status = resp.status
            body = resp.read(_HEALTH_BODY_MAX)
        finally:
            try:
                conn.close()
            except OSError:
                pass
    except (OSError, http.client.HTTPException):
        return _health_fail("backend unavailable")
    if status != 200:
        return _health_fail(f"http status {status}")
    try:
        # ValueError covers JSONDecodeError and UnicodeDecodeError, so a
        # decode failure stays a fixed line and never includes body bytes.
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return _health_fail("body is not json")
    if not isinstance(payload, dict) or payload.get("auth_required") is not True:
        return _health_fail("auth_required is not true")
    providers = payload.get("auth_providers")
    if not isinstance(providers, list) or "basic" not in providers:
        return _health_fail("auth_providers missing basic")
    return 0


def _refuse_gateway_port(listen_port: int, target_port: int) -> None:
    """The proxy publishes the dashboard only. 8642 is the gateway API."""
    if listen_port == _GATEWAY_API_PORT or target_port == _GATEWAY_API_PORT:
        _log("refusing gateway api port 8642")
        raise SystemExit(2)


def serve(stop: threading.Event | None = None, ready: threading.Event | None = None) -> None:
    host = os.environ.get("HERMES_DASHBOARD_PROXY_HOST", "0.0.0.0").strip() or "0.0.0.0"
    listen_port = _env_int("HERMES_DASHBOARD_PROXY_PORT", _DEFAULT_PORT)
    target = os.environ.get("HERMES_DASHBOARD_PROXY_TARGET_HOST", "hermes").strip() or "hermes"
    target_port = _env_int("HERMES_DASHBOARD_PROXY_TARGET_PORT", _DEFAULT_PORT)
    _refuse_gateway_port(listen_port, target_port)
    timeout = _env_int("HERMES_DASHBOARD_PROXY_TIMEOUT_S", _DEFAULT_TIMEOUT_S)
    buffer_bytes = _env_int("HERMES_DASHBOARD_PROXY_BUFFER_BYTES", _DEFAULT_BUFFER_BYTES)
    backlog = _env_int("HERMES_DASHBOARD_PROXY_BACKLOG", _DEFAULT_BACKLOG)
    max_conns = _env_int("HERMES_DASHBOARD_PROXY_MAX_CONNS", _DEFAULT_MAX_CONNS)
    idle_timeout = float(_env_int("HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S", _DEFAULT_IDLE_TIMEOUT_S))
    slots = threading.BoundedSemaphore(max_conns)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((host, listen_port))
        server.listen(backlog)
        if stop is not None:
            server.settimeout(0.2)
        if ready is not None:
            ready.set()
        backoff = _ACCEPT_BACKOFF_S
        while True:
            if stop is not None and stop.is_set():
                break
            try:
                client, _addr = server.accept()
            except TimeoutError:
                continue
            except OSError as exc:
                if stop is not None and stop.is_set():
                    break
                if exc.errno in _FATAL_ACCEPT_ERRNO:
                    _log(f"accept failed: errno {exc.errno}")
                    raise SystemExit(1) from None
                time.sleep(backoff)
                backoff = min(backoff * 2, _ACCEPT_BACKOFF_MAX_S)
                continue
            backoff = _ACCEPT_BACKOFF_S
            _admit(client, target, target_port, timeout, slots, buffer_bytes, idle_timeout)
    finally:
        _close(server)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv if argv is None else argv
    if "--healthcheck" in args[1:]:
        raise SystemExit(_healthcheck())
    serve()


if __name__ == "__main__":
    main()
