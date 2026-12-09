#!/usr/bin/env python3
"""Publish the Hermes dashboard without giving the gateway a public route.

The gateway stays on internal networks. Docker does not install a host port
for an internal-only container. This process listens on a separate
non-internal network and copies bytes to the gateway dashboard. The pipe
does not parse HTTP, so WebSocket upgrades pass through.

``--healthcheck`` GETs ``/api/status`` through this process and checks the
status shape. It reads at most 64 KiB plus one byte, rejects an oversized or
truncated body, and does not print the response body. ``[``/``{`` nesting
deeper than 64 outside JSON strings is rejected before ``json.loads``, so a
deep array is ``body is not json`` on both Python 3.12 and 3.14. The probe dials
``HERMES_DASHBOARD_PROXY_HOST``, or ``127.0.0.1`` when that host is empty,
``0.0.0.0``, or ``::``.

Each accepted connection uses two threads: the handler, which copies one
direction, and one pipe thread for the other. ``HERMES_DASHBOARD_PROXY_MAX_CONNS``
(default 16) is sized so those threads fit under the compose ``pids_limit``
(default 64): 32 worker threads, plus the accept thread, plus a short
healthcheck process. Raise ``pids_limit`` with ``MAX_CONNS``
(at least ``2 * MAX_CONNS + 8``). If the cgroup pids limit is a lower number
but at least 5, startup lowers the effective max conns and writes one stderr
line. Below 5 it refuses to start: that budget is init, the accept thread,
one handler, one pipe thread, and the health probe. Pipe waits use a
selector (epoll, kqueue, or poll), not ``select()``. The listen and target
ports must not be the gateway API port 8642. A send that times out is
retried while the shared idle budget remains.
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import selectors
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
# /api/status is a shallow object. Deeper nesting is not JSON we will accept,
# and counting it ourselves avoids the 3.12 RecursionError / 3.14 list split.
_JSON_MAX_NESTING = 64
_JSON_QUOTE = 0x22
_JSON_ESCAPE = 0x5C
_JSON_OPEN = frozenset({0x5B, 0x7B})  # [ {
_JSON_CLOSE = frozenset({0x5D, 0x7D})  # ] }
_GATEWAY_API_PORT = 8642
_ACCEPT_BACKOFF_S = 0.05
_ACCEPT_BACKOFF_MAX_S = 1.0
_PIDS_HEADROOM = 8
# init (tini, PID 1) + accept thread + handler + pipe thread + health probe.
# A lower limit cannot create the pipe thread once a connection is admitted.
_MIN_STARTUP_PIDS = 5
_PROBE_FALLBACK_HOST = "127.0.0.1"
# Wildcard binds are not a dial target. "::" is included because the listener
# socket is IPv4; an empty host is the same as the 0.0.0.0 default.
_PROBE_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})
_CGROUP_PIDS_PATHS = (
    "/sys/fs/cgroup/pids.max",
    "/sys/fs/cgroup/pids/pids.max",
)
# Tests point this at a temp file. Unset means the two cgroup paths above.
_PIDS_MAX_PATH_ENV = "HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH"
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
        # Sample inside the lock. A thread that waited on the lock must not
        # publish a timestamp it read before a newer touch landed.
        with self._lock:
            self._at = time.monotonic()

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


def _open_selector() -> selectors.BaseSelector:
    """epoll, kqueue, or poll. ``select()`` rejects file descriptors at 1024."""
    selector = selectors.DefaultSelector()
    if isinstance(selector, selectors.SelectSelector):
        selector.close()
        return selectors.PollSelector()
    return selector


def _wait(sock: socket.socket, event: int, timeout: float) -> bool:
    """True when ``event`` is ready before ``timeout`` seconds."""
    selector = _open_selector()
    try:
        selector.register(sock, event)
        return bool(selector.select(timeout))
    finally:
        selector.close()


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
        if not _wait(dst, selectors.EVENT_WRITE, remaining):
            if activity.remaining(idle_timeout) <= 0:
                raise _Idle
            continue
        # The wait can report writable when only part of the buffer fits.
        # A blocking send would then stall past the idle deadline.
        remaining = activity.remaining(idle_timeout)
        if remaining <= 0:
            raise _Idle
        sent = 0
        timed_out = False
        try:
            dst.settimeout(remaining)
            try:
                sent = dst.send(view)
            except TimeoutError:
                # The socket timeout is the budget from when this attempt
                # started. Reverse traffic may have refreshed the shared clock
                # while the send was blocked. Keep the unsent bytes and retry
                # with the new remaining budget. Raise only when that shared
                # budget is actually exhausted.
                timed_out = True
        finally:
            try:
                dst.settimeout(None)
            except OSError:
                pass
        if timed_out:
            if activity.remaining(idle_timeout) <= 0:
                raise _Idle
            continue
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
            if not _wait(src, selectors.EVENT_READ, remaining):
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


def _probe_host() -> str:
    """Dial the configured listen host. Wildcards are not connectable."""
    host = os.environ.get("HERMES_DASHBOARD_PROXY_HOST", "").strip()
    if host in _PROBE_WILDCARD_HOSTS:
        return _PROBE_FALLBACK_HOST
    return host


def _content_length(resp: http.client.HTTPResponse) -> tuple[int | None, bool]:
    """Return ``(length, usable)``. Absent is ``(None, True)``.

    A present header that is not a single non-negative integer is unusable.
    The header text stays out of the log.
    """
    raw = resp.getheader("Content-Length")
    if raw is None:
        return None, True
    text = raw.strip()
    # Unicode digits such as "²" pass str.isdigit() and then int() raises,
    # and that exception text includes the header. ASCII digits only.
    if not text.isascii() or not text.isdigit():
        return None, False
    try:
        return int(text), True
    except ValueError:
        return None, False


def _cgroup_pids_limit(paths: tuple[str, ...] | None = None) -> int | None:
    """Numeric cgroup pids limit, or None when it is ``max`` or unreadable.

    ``paths`` overrides the file list (tests). Otherwise
    ``HERMES_DASHBOARD_PROXY_PIDS_MAX_PATH`` is the only file, and an unset
    override tries ``pids.max`` then the cgroup-v1 ``pids/pids.max``. The
    first readable file wins, including when it says ``max``.
    """
    if paths is None:
        override = os.environ.get(_PIDS_MAX_PATH_ENV, "").strip()
        paths = (override,) if override else _CGROUP_PIDS_PATHS
    for path in paths:
        try:
            with open(path, encoding="utf-8") as handle:
                raw = handle.read().strip()
        except OSError:
            continue
        if raw == "max" or raw == "":
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        if value < 0:
            return None
        return value
    return None


def _clamp_max_conns(max_conns: int, pids_limit: int | None) -> int:
    """Fit two threads per conn under ``pids_limit`` when that limit is known.

    A numeric limit below ``_MIN_STARTUP_PIDS`` cannot host init, the accept
    thread, one handler, one pipe thread, and the health probe together.
    Admitting a connection in that case leaves no task for the pipe thread,
    so startup refuses instead of lowering the cap to 1.
    """
    if pids_limit is None:
        return max_conns
    if pids_limit < _MIN_STARTUP_PIDS:
        _log(
            f"pids limit {pids_limit} < {_MIN_STARTUP_PIDS} "
            "(init + accept + handler + pipe + health probe); refusing to start"
        )
        raise SystemExit(2)
    if pids_limit >= 2 * max_conns + _PIDS_HEADROOM:
        return max_conns
    lowered = (pids_limit - _PIDS_HEADROOM) // 2
    if lowered < 1:
        lowered = 1
    _log(f"pids limit {pids_limit} < 2*{max_conns}+8; lowering max conns from {max_conns} to {lowered}")
    return lowered


def _json_nesting_exceeds(body: bytes, limit: int = _JSON_MAX_NESTING) -> bool:
    """True when ``[``/``{`` nesting outside JSON strings is deeper than ``limit``.

    Bytes inside a JSON string are ignored. A backslash inside a string skips
    the next byte, so an escaped quote does not end the string and brackets
    after it are not counted.
    """
    depth = 0
    in_string = False
    escape = False
    for byte in body:
        if in_string:
            if escape:
                escape = False
                continue
            if byte == _JSON_ESCAPE:
                escape = True
                continue
            if byte == _JSON_QUOTE:
                in_string = False
            continue
        if byte == _JSON_QUOTE:
            in_string = True
            continue
        if byte in _JSON_OPEN:
            depth += 1
            if depth > limit:
                return True
            continue
        if byte in _JSON_CLOSE and depth > 0:
            depth -= 1
    return False


def _healthcheck() -> int:
    """GET /api/status through the local listener. Never print the body."""
    port = _env_int("HERMES_DASHBOARD_PROXY_PORT", _DEFAULT_PORT)
    timeout = _env_int("HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S", _DEFAULT_HEALTH_TIMEOUT_S)
    host = _probe_host()
    status = 0
    body = b""
    declared: int | None = None
    length_ok = True
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", "/api/status")
            resp = conn.getresponse()
            status = resp.status
            declared, length_ok = _content_length(resp)
            try:
                # cap+1 so a valid JSON prefix of a longer body cannot pass.
                body = resp.read(_HEALTH_BODY_MAX + 1)
            except http.client.IncompleteRead:
                return _health_fail("body truncated")
        finally:
            try:
                conn.close()
            except OSError:
                pass
    except (OSError, http.client.HTTPException):
        return _health_fail("backend unavailable")
    if not length_ok:
        return _health_fail("body truncated")
    if (declared is not None and declared > _HEALTH_BODY_MAX) or len(body) > _HEALTH_BODY_MAX:
        return _health_fail("body too large")
    if declared is not None and len(body) != declared:
        return _health_fail("body truncated")
    if status != 200:
        return _health_fail(f"http status {status}")
    # Before json.loads: 3.14 parses a 10000-deep array, 3.12 raises RecursionError.
    if _json_nesting_exceeds(body):
        return _health_fail("body is not json")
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
    max_conns = _clamp_max_conns(
        _env_int("HERMES_DASHBOARD_PROXY_MAX_CONNS", _DEFAULT_MAX_CONNS),
        _cgroup_pids_limit(),
    )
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
