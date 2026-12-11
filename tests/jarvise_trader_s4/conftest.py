"""S4 tests start with a clean process env. Values are not read."""

from __future__ import annotations

import pytest
from tests.jarvise_trader_s1.locked_defaults import clear_live_env
from tests.jarvise_trader_s2.envguard import strip_forbidden_process_env


@pytest.fixture(autouse=True)
def _strip_eval_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_live_env(monkeypatch)
    strip_forbidden_process_env(monkeypatch)
