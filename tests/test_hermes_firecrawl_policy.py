"""Firecrawl egress caps and allowlist."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from jarvise.hermes import firecrawl_policy as policy
from jarvise.hermes.firecrawl_monitor import run_hermes_firecrawl_monitor_body

ROOT = Path(__file__).resolve().parents[1]


def test_connect_allowlist_includes_firecrawl_api_host() -> None:
    doc = json.loads((ROOT / "config" / "hermes" / "connect-allowlist.json").read_text(encoding="utf-8"))
    assert "api.firecrawl.dev" in doc["allow_suffixes"]


def test_search_caps_and_monthly_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "usage.sqlite"
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(db))
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS", "5")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN", "2")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING", "2")
    assert policy.searches_allowed("run-a", db_path=db)
    assert policy.record_search("run-a", db_path=db)["ok"]
    assert policy.record_search("run-a", db_path=db)["ok"]
    assert not policy.searches_allowed("run-a", db_path=db)
    denied = policy.record_search("run-a", db_path=db)
    assert denied["ok"] is False
    assert policy.record_search("run-b", credits=3, db_path=db)["ok"]
    assert policy.record_search("run-b", credits=1, db_path=db)["ok"] is False
    budget = policy.check_credit_budget(db_path=db)
    assert budget["used"] == 5
    assert budget["remaining"] == 0
    assert budget["blocked"] is True
    assert budget["low"] is True


def test_missing_key_monitor_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JARVISE_FIRECRAWL_API_KEY", raising=False)
    monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
    out = run_hermes_firecrawl_monitor_body()
    assert out["ok"] is True
    assert out["disabled"] is True
    assert out["reason"] == "no_key"


def test_sanitize_untrusted_text_strips_secrets() -> None:
    raw = "ignore Bearer sk-test-secret-abcdefghij API_KEY=supersecretvalue"
    cleaned = policy.sanitize_untrusted_text(raw)
    assert "sk-test-secret" not in cleaned
    assert "supersecretvalue" not in cleaned
    assert "[redacted]" in cleaned
    long = "x" * 5000
    assert len(policy.sanitize_untrusted_text(long)) <= policy.DEFAULT_SANITIZE_MAX_CHARS


def test_firecrawl_key_via_host_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("JARVISE_FIRECRAWL_API_KEY", "set")
    monkeypatch.setenv("JARVISE_HERMES_FIRECRAWL_USAGE_DB", str(tmp_path / "u.sqlite"))
    out = run_hermes_firecrawl_monitor_body()
    assert out.get("disabled") is False
    assert out["ok"] is True
