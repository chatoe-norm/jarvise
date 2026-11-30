#!/usr/bin/env python3
"""Publish the Hermes dashboard without giving the gateway a public route.

The gateway stays on internal networks. Docker does not install a host port
binding for an internal-only container. This process listens on a separate
non-internal network and copies bytes to the gateway dashboard. It does not
parse HTTP, so WebSocket upgrades pass through.
"""

from __future__ import annotations

import os
import socket
import threading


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


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _handle(client: socket.socket, target: str, port: int, timeout: int) -> None:
    remote: socket.socket | None = None
    try:
        remote = socket.create_connection((target, port), timeout=timeout)
        client.settimeout(None)
        remote.settimeout(None)
        threading.Thread(target=_pipe, args=(client, remote), daemon=True).start()
        _pipe(remote, client)
    except OSError:
        pass
    finally:
        for sock in (client, remote):
            if sock is None:
                continue
            try:
                sock.close()
            except OSError:
                pass


def main() -> None:
    host = os.environ.get("HERMES_DASHBOARD_PROXY_HOST", "0.0.0.0").strip() or "0.0.0.0"
    listen_port = _env_int("HERMES_DASHBOARD_PROXY_PORT", 9119)
    target = os.environ.get("HERMES_DASHBOARD_PROXY_TARGET_HOST", "hermes").strip() or "hermes"
    target_port = _env_int("HERMES_DASHBOARD_PROXY_TARGET_PORT", 9119)
    timeout = _env_int("HERMES_DASHBOARD_PROXY_TIMEOUT_S", 10)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, listen_port))
    server.listen(64)
    while True:
        client, _addr = server.accept()
        threading.Thread(
            target=_handle,
            args=(client, target, target_port, timeout),
            daemon=True,
        ).start()


if __name__ == "__main__":
    main()
