"""Pure Quick consecutive-loss helpers. No database and no ``quick_live`` import."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Context, Decimal, localcontext
from typing import Literal

POLICY_DECIMAL_PREC = 28
_POLICY_MONEY = Context(prec=POLICY_DECIMAL_PREC)
QUICK_MAX_CONSEC_LOSSES_DEFAULT = 2

TradeClass = Literal["loss", "win", "flat"]
TradeRow = tuple[int, Decimal] | Sequence[object]


def _decimal(value: object, name: str) -> Decimal:
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(name)
    return value


def classify_trade(net_r: Decimal, min_r: Decimal) -> TradeClass:
    """``loss`` when ``net_r <= -min_r``, ``win`` when ``net_r >= +min_r``, else ``flat``."""
    with localcontext(_POLICY_MONEY):
        return _classify_trade(net_r, min_r)


def _classify_trade(net_r: Decimal, min_r: Decimal) -> TradeClass:
    net = _decimal(net_r, "net_r")
    band = _decimal(min_r, "min_r")
    if band < 0:
        raise ValueError("min_r")
    is_loss = net <= -band
    is_win = net >= band
    if is_loss and is_win:
        return "flat"
    if is_loss:
        return "loss"
    if is_win:
        return "win"
    return "flat"


def _trade_row(item: object) -> tuple[int, Decimal]:
    if isinstance(item, (str, bytes)) or not isinstance(item, Sequence):
        raise ValueError("trade_row")
    if len(item) != 2:
        raise ValueError("trade_row")
    closed_ms, net_r = item[0], item[1]
    if type(closed_ms) is not int:
        raise TypeError("closed_ms")
    if type(net_r) is not Decimal or not net_r.is_finite():
        raise ValueError("net_r")
    return closed_ms, net_r


def consecutive_losses(
    trades: Sequence[TradeRow],
    *,
    day_start_ms: int,
    reenable_baseline_ms: int,
    min_r: Decimal,
) -> int:
    """Count the trailing losses at or after ``max(day_start_ms, reenable_baseline_ms)``.

    Trades are ordered by ``closed_ms``, then by descending ``net_r``, so a
    loss at the same ``closed_ms`` counts after a win or a flat. Both input
    orders give the same count. A win resets the count to 0. A flat trade
    neither extends nor resets it. Trades closed before the cutoff are
    ignored. A trade closed exactly at the cutoff still counts, including
    exactly at ``reenable_baseline_ms``.
    """
    if type(day_start_ms) is not int or type(reenable_baseline_ms) is not int:
        raise TypeError("day_start_ms")
    checked = tuple(_trade_row(item) for item in trades)
    with localcontext(_POLICY_MONEY):
        cutoff = day_start_ms if day_start_ms >= reenable_baseline_ms else reenable_baseline_ms
        ordered = sorted(checked, key=lambda item: (item[0], -item[1]))
        count = 0
        for closed_ms, net_r in ordered:
            if closed_ms < cutoff:
                continue
            kind = _classify_trade(net_r, min_r)
            if kind == "loss":
                count += 1
            elif kind == "win":
                count = 0
        return count


def max_consecutive_losses(
    trades: Sequence[TradeRow],
    *,
    day_start_ms: int,
    reenable_baseline_ms: int,
    min_r: Decimal,
) -> int:
    """Peak running loss count at or after ``max(day_start_ms, reenable_baseline_ms)``."""
    if type(day_start_ms) is not int or type(reenable_baseline_ms) is not int:
        raise TypeError("day_start_ms")
    checked = tuple(_trade_row(item) for item in trades)
    with localcontext(_POLICY_MONEY):
        cutoff = day_start_ms if day_start_ms >= reenable_baseline_ms else reenable_baseline_ms
        ordered = sorted(checked, key=lambda item: (item[0], -item[1]))
        running = 0
        peak = 0
        for closed_ms, net_r in ordered:
            if closed_ms < cutoff:
                continue
            kind = _classify_trade(net_r, min_r)
            if kind == "loss":
                running += 1
                if running > peak:
                    peak = running
            elif kind == "win":
                running = 0
        return peak


def streak_locked(count: int, max_losses: int) -> bool:
    """True when ``count >= max_losses``. ``max_losses`` of 0 is off and never locks."""
    if type(count) is not int or type(max_losses) is not int:
        raise TypeError("streak")
    if count < 0 or max_losses < 0:
        raise ValueError("streak")
    if max_losses == 0:
        return False
    return count >= max_losses
