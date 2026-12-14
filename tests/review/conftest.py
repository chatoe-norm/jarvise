"""Reviewer tests share a ticket key so prepare can sign without a real secret.

They also never reach OpenRouter: the key-usage read is a stub whose usage
rises by a tenth of a cent each read, so a default run has a trusted delta
that is below every other cost source.
"""

from __future__ import annotations

import pytest

TICKET_KEY = "review-ticket-key-test"


@pytest.fixture(autouse=True)
def _review_ticket_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_REVIEW_TICKET_KEY", TICKET_KEY)


@pytest.fixture(autouse=True)
def _reviewer_key_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_REVIEWER_OPENROUTER_KEY", "reviewer-usage-key-test")
    usage = {"now": 10.0}

    def tick(_key: str, _timeout: float, open_url: object = None) -> float:
        usage["now"] += 0.001
        return usage["now"]

    monkeypatch.setattr("jarvise_review.key_usage.read_key_usage", tick)
