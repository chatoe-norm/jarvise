"""Read-only majors book from a fresh account snapshot, even when risk is unknown."""

from __future__ import annotations

from typing import Any

from jarvise_review.settings_view import review_symbols
from jarvise_trader.account_snapshot import (
    AccountSnapshotError,
    AccountUse,
    default_snapshot_dir,
    load_and_assess,
)
from jarvise_trader.settings import TraderSettings


def read_majors_snapshot(settings: TraderSettings, now_ms: int) -> dict[str, Any] | None:
    """Map a fresh assessed snapshot onto the reviewer's majors list.

    ``None`` means the file is missing, unreadable, incomplete, or stale.
    A fresh, complete book with unknown risk still has the sides needed by the mutex.
    A fresh empty book is a dict with an empty list, which is not ``None``.
    """
    snapshot, _problem = read_majors_book(settings, now_ms)
    return snapshot


def read_majors_book(settings: TraderSettings, now_ms: int) -> tuple[dict[str, Any] | None, str | None]:
    """Same accept/reject as ``read_majors_snapshot``, plus a short refusal code."""
    use, load_error = _load_majors_use(settings, now_ms)
    if use is None:
        return None, load_error
    snapshot = _majors_from_use(use, settings)
    if snapshot is not None:
        return snapshot, None
    return None, _majors_problem(use, load_error)


def _load_majors_use(settings: TraderSettings, now_ms: int) -> tuple[AccountUse | None, str | None]:
    try:
        directory = default_snapshot_dir(settings)
        return load_and_assess(directory, settings, now_ms), None
    except AccountSnapshotError as exc:
        return None, exc.reason
    except (OSError, ValueError, TypeError):
        return None, "unreadable"


def _majors_from_use(use: AccountUse, settings: TraderSettings) -> dict[str, Any] | None:
    context = use.load.context
    if context is None or use.assessment.snapshot_stale:
        return None
    reason = use.assessment.reason
    if reason == "unknown_risk":
        if not context.complete or not context.orders_complete:
            return None
    elif reason != "ok":
        return None
    majors = set(review_symbols(settings, "REVIEWER_MAJORS_GROUP"))
    rows: list[dict[str, str]] = []
    for position in context.positions:
        if position.symbol in majors:
            rows.append({"symbol": position.symbol, "side": position.side, "kind": "open"})
    for order in context.pending_orders:
        if order.reduce_only or order.symbol not in majors:
            continue
        rows.append({"symbol": order.symbol, "side": order.side, "kind": "pending"})
    return {"source": "account_snapshot", "majors_open_or_pending": rows}


def _majors_problem(use: AccountUse, load_error: str | None) -> str:
    """Short diagnostic for a refused snapshot. Never includes file bytes."""
    if load_error:
        return load_error
    load = use.load
    assessment = use.assessment
    if load.reason == "incomplete" or assessment.reason == "incomplete":
        codes = tuple(sorted(code for code in load.codes if isinstance(code, str) and code))
        if codes:
            return " ".join(codes)
        return "incomplete"
    if assessment.snapshot_stale or assessment.reason == "snapshot_stale":
        return "snapshot_stale"
    if load.context is None:
        return load.reason
    return assessment.reason
