"""Month LLM budget. Reserve, settle, and release inside one SQLite transaction."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime

from jarvise_review.message import send_owner_message
from jarvise_review.settings_view import review_float
from jarvise_trader.settings import TraderSettings


def month_key(now_ms: int) -> str:
    moment = datetime.fromtimestamp(now_ms / 1000, UTC)
    return f"{moment.year:04d}-{moment.month:02d}"


def month_bounds(now_ms: int) -> tuple[int, int]:
    moment = datetime.fromtimestamp(now_ms / 1000, UTC)
    start = datetime(moment.year, moment.month, 1, tzinfo=UTC)
    if moment.month == 12:
        end = datetime(moment.year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(moment.year, moment.month + 1, 1, tzinfo=UTC)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def exposure_usd(conn: sqlite3.Connection, now_ms: int) -> float:
    """Settled cost this UTC month plus every open reservation."""
    start, end = month_bounds(now_ms)
    settled = conn.execute(
        """
        SELECT COALESCE(SUM(cost_usd), 0)
        FROM hermes_review
        WHERE status = 'finished' AND finished_at_ms >= ? AND finished_at_ms < ?
        """,
        (start, end),
    ).fetchone()
    reserved = conn.execute(
        """
        SELECT COALESCE(SUM(reserved_usd), 0)
        FROM hermes_review
        WHERE status = 'claimed'
        """
    ).fetchone()
    spent = float(settled[0] if settled is not None else 0.0)
    held = float(reserved[0] if reserved is not None else 0.0)
    return round(spent + held, 6)


def _micro(value: float) -> int:
    return int(round(value * 1_000_000))


def reservation_allowed(exposure: float, reserve: float, cap: float) -> bool:
    """Allow a reservation that lands on the cap and refuse anything past it."""
    if reserve < 0:
        return False
    held = _micro(exposure)
    return held < _micro(cap) and held + _micro(reserve) <= _micro(cap)


def claim_budget_alert(
    conn: sqlite3.Connection,
    now_ms: int,
    total_usd: float,
    alert_at: float,
) -> str | None:
    """Insert one alert row per UTC month. None when already sent or under the line."""
    if total_usd < alert_at:
        return None
    key = month_key(now_ms)
    existing = conn.execute(
        "SELECT 1 FROM hermes_review_budget_alert WHERE month_key = ?",
        (key,),
    ).fetchone()
    if existing is not None:
        return None
    conn.execute(
        """
        INSERT INTO hermes_review_budget_alert (month_key, sent_at_ms, total_usd)
        VALUES (?, ?, ?)
        """,
        (key, now_ms, total_usd),
    )
    return f"LLM budget alert: month {key} exposure {total_usd:.2f} USD is at or above {alert_at:.2f}."


def budget_limits(settings: TraderSettings) -> tuple[float, float, float]:
    return (
        review_float(settings, "REVIEWER_MAX_COST_PER_RUN_USD"),
        review_float(settings, "LLM_BUDGET_CAP_USD_MO"),
        review_float(settings, "LLM_BUDGET_ALERT_USD_MO"),
    )


def clamp_cost(reported: float, reserved: float) -> float:
    """Settle the reported cost, never above the reservation that was checked."""
    if reported < 0:
        return 0.0
    return round(min(reported, reserved), 6)


def deliver_alert(text: str | None, send: Callable[[str], object] = send_owner_message) -> None:
    if text is None:
        return
    send(text)
