"""Shared fixtures for the reviewer tests. Not production code."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from jarvise_ingest.db import open_db
from jarvise_review.settings_view import load_reviewer_settings
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import TraderSettings

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "reviewer"
NOW_MS = int(datetime(2026, 12, 14, tzinfo=UTC).timestamp() * 1000)

_ENV = {spec.key: spec.env for spec in settings_catalog()}


def load_json(name: str) -> dict[str, Any]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise AssertionError(name)
    return payload


def cards_by_id(name: str) -> dict[str, dict[str, Any]]:
    document = load_json(name)
    rows = document["cards"]
    return {str(row["id"]): row for row in rows}


def reviewer_settings(**values: str) -> TraderSettings:
    """Catalog defaults plus the named overrides. Does not read the process env."""
    return load_reviewer_settings({_ENV[key]: raw for key, raw in values.items()})


def enabled_settings(**values: str) -> TraderSettings:
    merged = {"REVIEWER_ENABLED": "1"}
    merged.update(values)
    return reviewer_settings(**merged)


class Sink:
    """Records owner text. Stands in for Telegram."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    def __call__(self, text: str) -> int:
        self.texts.append(text)
        return len(self.texts)

    @property
    def reviews(self) -> list[str]:
        return [text for text in self.texts if text.startswith("Reviewer")]


def open_review_db(path: Path) -> Any:
    return open_db(path)


def insert_signal(
    conn: Any,
    signal_id: str,
    *,
    sent_at_ms: int,
    symbol: str = "LINKUSDT",
    side: str = "long",
    status: str = "sent",
    entry: float = 1.0,
    stop: float = 0.9,
    target: float = 1.2,
) -> None:
    conn.execute(
        """
        INSERT INTO assist_signal (
            id, symbol, side, entry, stop, target, qty, notional, leverage,
            loss_at_stop, created_at_ms, expires_at_ms, status, sent_at_ms
        ) VALUES (?, ?, ?, ?, ?, ?, 1.0, 1.0, 1, 0.1, ?, ?, ?, ?)
        """,
        (signal_id, symbol, side, entry, stop, target, sent_at_ms, sent_at_ms + 60_000, status, sent_at_ms),
    )
    conn.commit()


def signal_bytes(conn: Any) -> list[tuple[object, ...]]:
    return [tuple(row) for row in conn.execute("SELECT * FROM assist_signal ORDER BY id")]


def model_raw(bundle: Mapping[str, Any], verdict: str | None = None) -> str:
    numbers = bundle["numbers"]
    assert isinstance(numbers, Mapping)
    numeric = {key: 0 if value is None else value for key, value in numbers.items()}
    payload = {
        "verdict": bundle["verdict"] if verdict is None else verdict,
        "reasons": ["checked"],
        "numbers": numeric,
    }
    return json.dumps(payload)


def finish_body(
    prepared: Mapping[str, Any],
    bundle: Mapping[str, Any],
    *,
    verdict: str | None = None,
    model: str = "gpt-6.2-sol",
    fallback: bool = False,
    error: str | None = None,
    cost_usd: float | None = 0.2,
    raw: str | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "signal_id": prepared["signal_id"],
        "claim_id": prepared["claim_id"],
        "raw": model_raw(bundle, verdict) if raw is None else raw,
        "run_id": "run-1",
        "model": model,
        "fallback": fallback,
    }
    if cost_usd is not None:
        body["cost_usd"] = cost_usd
    if error is not None:
        body["error"] = error
    if extra:
        body.update(extra)
    return body
