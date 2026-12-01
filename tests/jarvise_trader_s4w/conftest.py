"""Reader-directory fixture for the S4w library tests."""

from __future__ import annotations

import os

import pytest
from tests.jarvise_trader_s2b.conftest import (  # noqa: F401
    _snapshot_reader_directory_not_writable,
)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Fail closed when a Binance env name is present. Values are not read."""
    names = sorted(name for name in os.environ if name.startswith("BINANCE_"))
    if names:
        raise pytest.UsageError("BINANCE_* is set: " + ", ".join(names))
    del session
