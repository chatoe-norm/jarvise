"""Reviewer tests share a ticket key so prepare can sign without a real secret."""

from __future__ import annotations

import pytest

TICKET_KEY = "review-ticket-key-test"


@pytest.fixture(autouse=True)
def _review_ticket_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_HERMES_REVIEW_TICKET_KEY", TICKET_KEY)
