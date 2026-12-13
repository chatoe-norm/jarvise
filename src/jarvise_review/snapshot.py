"""Read-only majors book from the account snapshot. Missing or stale stays missing."""

from __future__ import annotations

from typing import Any

from jarvise_review.settings_view import review_symbols
from jarvise_trader.account_snapshot import default_snapshot_dir, load_and_assess
from jarvise_trader.settings import TraderSettings


def read_majors_snapshot(settings: TraderSettings, now_ms: int) -> dict[str, Any] | None:
    """Map a fresh assessed snapshot onto the reviewer's majors list.

    ``None`` means the file is missing, unreadable, incomplete, or stale.
    A fresh empty book is a dict with an empty list, which is not ``None``.
    """
    try:
        directory = default_snapshot_dir(settings)
        use = load_and_assess(directory, settings, now_ms)
    except (OSError, ValueError, TypeError):
        return None
    context = use.load.context
    if context is None or use.assessment.reason != "ok" or use.assessment.snapshot_stale:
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
