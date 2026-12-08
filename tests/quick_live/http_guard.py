"""Fail a test if a real socket would open. MockTransport does not use one."""

from __future__ import annotations

import socket

import httpx
import pytest


def install_socket_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("real socket")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    original = httpx.Client.__init__

    def guarded(self: httpx.Client, *args: object, **kwargs: object) -> None:
        if kwargs.get("transport") is None:
            raise AssertionError("httpx.Client opened without a transport")
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", guarded)
