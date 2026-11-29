"""Strip Binance and bot-token names for S2 tests. Values are not printed."""

from __future__ import annotations

import os

import pytest

_LIVE = {
    "JARVISE_ANALYZE_HTF",
    "JARVISE_ANALYZE_MTF",
    "JARVISE_ASSIST_CANCEL_OWNER",
    "JARVISE_ASSIST_EXECUTE",
    "JARVISE_ASSIST_REDUCE",
    "JARVISE_LIVE_TRADING",
    "JARVISE_QUICK_EXECUTE",
}
_BOT = {
    "BOT_TOKEN",
    "HERMES_BOT_TOKEN",
    "JARVISE_BOT_TOKEN",
    "JARVISE_TELEGRAM_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_TOKEN",
    "TG_BOT_TOKEN",
}


def strip_forbidden_process_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove forbidden names from the process for this test. Do not read values."""
    for name in list(os.environ):
        folded = name.upper()
        if folded.startswith("BINANCE_") or folded in _BOT or name in _LIVE:
            monkeypatch.delenv(name, raising=False)
