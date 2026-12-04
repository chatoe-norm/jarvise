"""PR-1 mode parser. Not wired into quick_execute_enabled."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from jarvise_assist.quick_live import mode as mode_mod
from jarvise_assist.quick_live.mode import parse_quick_execute_mode


@pytest.fixture(autouse=True)
def _reset_mode_log() -> None:
    mode_mod._LOGGED.clear()


@pytest.mark.parametrize(
    ("raw", "assist_mode", "expected"),
    [
        ("off", "live", "off"),
        ("OFF", "live", "off"),
        ("  off  ", "testnet", "off"),
        ("dryrun", "off", "dryrun"),
        (" DryRun ", "off", "dryrun"),
        ("testnet", "off", "testnet"),
        ("TESTNET", "live", "testnet"),
        ("live", "off", "live"),
        ("Live", "off", "live"),
        ("", "live", "off"),
        ("   ", "live", "off"),
        ("on", "live", "live"),
        ("ON", "testnet", "testnet"),
        (" on ", "off", "off"),
        ("on", "dryrun", "dryrun"),
        ("on", " LIVE ", "live"),
        ("on", "junk", "off"),
        ("on", "", "off"),
        ("nope", "live", "off"),
        ("dry-run", "live", "off"),
    ],
)
def test_parse_quick_execute_mode_table(raw: str, assist_mode: str, expected: str) -> None:
    assert parse_quick_execute_mode(raw, assist_mode) == expected


def test_unknown_logs_once(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert parse_quick_execute_mode("nope", "live") == "off"
    assert parse_quick_execute_mode("other", "testnet") == "off"
    unknown = [record for record in caplog.records if "unknown" in record.getMessage()]
    assert len(unknown) == 1


def test_legacy_on_logs_once_and_still_follows(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert parse_quick_execute_mode("on", "live") == "live"
    assert parse_quick_execute_mode("ON", "testnet") == "testnet"
    legacy = [record for record in caplog.records if "deprecated" in record.getMessage()]
    assert len(legacy) == 1


def test_known_and_empty_do_not_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    parse_quick_execute_mode("live", "off")
    parse_quick_execute_mode("", "live")
    parse_quick_execute_mode("   ", "testnet")
    assert caplog.records == []


def test_parser_does_not_read_environment() -> None:
    text = Path(mode_mod.__file__).read_text(encoding="utf-8")
    assert "os.environ" not in text
    assert "getenv" not in text
