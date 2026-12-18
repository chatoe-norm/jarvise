"""Where a protective write may go. Pure routing. No I/O and no order.

PR-4b gates, in order. A refusal here sends nothing and records nothing.

1. The guard mode must be ``on``. The default ``alert`` is read-only.
2. ``JARVISE_ASSIST_EXECUTE=off`` is checked before any adapter is chosen. It
   selects no write at all, including the simulated paper one.
3. The row's stamped venue picks the route, never the process-wide mode alone:
   ``paper`` goes to ``PaperAdapter`` only (dry-run), ``demo`` needs
   ``JARVISE_ASSIST_EXECUTE=testnet``, ``live`` needs ``JARVISE_ASSIST_EXECUTE=live``.
4. ``JARVISE_QUICK_EXECUTE`` narrows that further: ``dryrun`` never reaches an
   exchange venue; ``testnet`` allows only ``demo``; ``live`` only ``live``.
   ``off`` does not stop protection of a trade that is already armed (spec §4.1,
   §3.5.8): the entry flag is not a pause that leaves a position naked.

The venue-window gate and the rate gate are not repeated here. They sit inside
``BinanceAdapter._before_send`` and refuse the signed write there.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from jarvise_assist.quick_live.mode import parse_quick_execute_mode

GUARD_WRITES = "on"
ROUTE_EXCHANGE = "exchange"
ROUTE_PAPER = "paper"
ROUTE_NONE = "none"

_ASSIST_FOR_VENUE = {"demo": "testnet", "live": "live"}
_QUICK_FOR_VENUE = {"demo": "testnet", "live": "live"}


@dataclass(frozen=True)
class WriteRoute:
    """``kind`` is ``exchange``, ``paper`` or ``none``. ``reason`` is a short token."""

    kind: str
    reason: str

    @property
    def allowed(self) -> bool:
        return self.kind != ROUTE_NONE


def assist_mode_from_env() -> str:
    """``off``, ``testnet`` or ``live``. Same rule as the Main execute mode."""
    raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()
    if raw in {"testnet", "live"}:
        return raw
    return "off"


def quick_mode_from_environment() -> str:
    """``off``, ``dryrun``, ``testnet`` or ``live`` (legacy ``on`` follows assist)."""
    return parse_quick_execute_mode(
        os.environ.get("JARVISE_QUICK_EXECUTE") or "",
        os.environ.get("JARVISE_ASSIST_EXECUTE") or "",
    )


def route_for(guard_mode: str, venue: str, assist_mode: str, quick_mode: str) -> WriteRoute:
    """Route one protective write for a row stamped ``venue``."""
    if guard_mode != GUARD_WRITES:
        return WriteRoute(ROUTE_NONE, "guard_alert")
    # The owner's execute switch is first. ``off`` selects no adapter at all,
    # not even the simulated paper one.
    if assist_mode == "off":
        return WriteRoute(ROUTE_NONE, "assist_off")
    if venue == "paper":
        if quick_mode == "dryrun":
            return WriteRoute(ROUTE_PAPER, "dryrun")
        return WriteRoute(ROUTE_NONE, "paper_needs_dryrun")
    if venue not in _ASSIST_FOR_VENUE:
        return WriteRoute(ROUTE_NONE, "venue")
    if assist_mode != _ASSIST_FOR_VENUE[venue]:
        return WriteRoute(ROUTE_NONE, "venue_mode")
    if quick_mode == "dryrun":
        return WriteRoute(ROUTE_NONE, "dryrun_no_exchange")
    if quick_mode in _QUICK_FOR_VENUE.values() and quick_mode != _QUICK_FOR_VENUE[venue]:
        return WriteRoute(ROUTE_NONE, "quick_venue_mode")
    return WriteRoute(ROUTE_EXCHANGE, "ok")


def route_from_env(guard_mode: str, venue: str) -> WriteRoute:
    """``route_for`` with the two modes read from the environment."""
    return route_for(guard_mode, venue, assist_mode_from_env(), quick_mode_from_environment())
