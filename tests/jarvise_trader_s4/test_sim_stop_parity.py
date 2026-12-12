"""R8. The simulator's gap fill matches track.gap_aware_stop_fill.

Zero and negative prices are not rejected here. Both functions return them.
The simulator rejects non-positive OHLC in ``_px`` before it calls this.
"""

from __future__ import annotations

from decimal import Decimal

from jarvise_assist.track import gap_aware_stop_fill as track_fill
from jarvise_trader.eval.sim import gap_aware_stop_fill as sim_fill

# side, stop, open, low, high
_CASES = (
    ("long", 90.0, 100.0, 95.0, 110.0),
    ("long", 90.0, 100.0, 90.0, 110.0),
    ("long", 90.0, 90.0, 80.0, 95.0),
    ("long", 90.0, 80.0, 70.0, 85.0),
    ("short", 110.0, 100.0, 90.0, 105.0),
    ("short", 110.0, 100.0, 90.0, 110.0),
    ("short", 110.0, 110.0, 100.0, 120.0),
    ("short", 110.0, 120.0, 115.0, 130.0),
    ("long", 90.0, 0.0, -1.0, 1.0),
    ("short", 0.0, -1.0, -2.0, -0.5),
    ("flat", 110.0, 120.0, 100.0, 125.0),
)


def test_gap_fill_matches_track_on_the_edge_table() -> None:
    for side, stop, open_px, low, high in _CASES:
        tracked = track_fill(side=side, stop_f=stop, open_px=open_px, low=low, high=high)
        simulated = sim_fill(side=side, stop_f=stop, open_px=open_px, low=low, high=high)
        assert simulated == tracked
        if tracked is None:
            assert (
                sim_fill(
                    side=side,
                    stop_f=Decimal(str(stop)),
                    open_px=Decimal(str(open_px)),
                    low=Decimal(str(low)),
                    high=Decimal(str(high)),
                )
                is None
            )
            continue
        decimaled = sim_fill(
            side=side,
            stop_f=Decimal(str(stop)),
            open_px=Decimal(str(open_px)),
            low=Decimal(str(low)),
            high=Decimal(str(high)),
        )
        assert decimaled == Decimal(str(tracked))
