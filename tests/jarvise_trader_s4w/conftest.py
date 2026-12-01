"""Reader-directory fixture for the S4w library tests."""

from __future__ import annotations

import os

import pytest
from tests.jarvise_trader_s2b.conftest import (  # noqa: F401
    _snapshot_reader_directory_not_writable,
)


def reject_binance_env() -> None:
    """Fail closed when a Binance env name is present. Values are not read."""
    names = sorted(name for name in os.environ if name.startswith("BINANCE_"))
    if names:
        raise pytest.UsageError("BINANCE_* is set: " + ", ".join(names))


@pytest.fixture(autouse=True)
def _reject_binance_env() -> None:
    """Apply the Binance env guard to every s4w test, including a full-suite run."""
    reject_binance_env()
