"""Main backup take-profit: always entry ± 4R.

Set once at a new Main entry. Quick keeps its own TP ladder. R is the
distance from the entry (actual fill when known) to the initial stop.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from typing import Any

from jarvise_assist.sizing import SizedSignal, round_level_to_tick

BACKUP_TP_R = Decimal("4")


def closed_bars(
    rows: list[dict[str, Any]],
    *,
    now_ms: int,
    bar_ms: int,
) -> list[dict[str, Any]]:
    """Keep bars whose close time is at or before ``now_ms``."""
    closed: list[dict[str, Any]] = []
    for row in rows:
        try:
            ts = int(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if ts + int(bar_ms) <= int(now_ms):
            closed.append(row)
    return closed


def fallback_four_r(*, side: str, entry: Decimal, stop: Decimal) -> Decimal | None:
    """Entry ± 4R using the initial stop distance. None when R is unknown."""
    risk = abs(entry - stop)
    if risk <= 0:
        return None
    if side.lower() == "long":
        return entry + BACKUP_TP_R * risk
    if side.lower() == "short":
        return entry - BACKUP_TP_R * risk
    return None


def backup_tp_price(
    *,
    side: str,
    entry: Decimal,
    stop: Decimal,
    tick: Decimal,
) -> Decimal | None:
    """Tick-rounded backup TP at entry ± 4R."""
    raw = fallback_four_r(side=side, entry=entry, stop=stop)
    if raw is None:
        return None
    rounded = round_level_to_tick(raw, tick, side=side, kind="target")
    if side.lower() == "long" and rounded <= entry:
        return None
    if side.lower() == "short" and rounded >= entry:
        return None
    return rounded


def with_main_backup_tp(
    conn: Any,
    sized: SizedSignal,
    *,
    now_ms: int,
    tick: Decimal,
) -> SizedSignal:
    """Replace the 2R reference target with the Main 4R backup TP."""
    del conn, now_ms
    tp = backup_tp_price(
        side=sized.side,
        entry=sized.entry,
        stop=sized.stop,
        tick=tick,
    )
    if tp is None:
        return sized
    return replace(sized, target=tp)
