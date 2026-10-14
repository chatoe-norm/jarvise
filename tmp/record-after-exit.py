#!/usr/bin/env python3
from pathlib import Path

path = Path("/opt/jarvise/data/openclaw/workspace/chief/MEMORY.md")
text = path.read_text(encoding="utf-8")
marker = "## After-exit path 2026-10-14"
if marker in text:
    raise SystemExit("already recorded")
text = (
    text.rstrip()
    + """

## After-exit path 2026-10-14
<!-- project: path:/home/node/.openclaw/workspace/chief -->
Same 11 losses. Over the next 6 closed 4h bars, MFE is the furthest the price went back in the trade's direction after the exit, MAE the furthest it kept going against. Measured in ATR. Not an order rule.

- Flat exits: 5. Mean MFE 0.80 ATR. Only 1 of 5 ran more than 1 ATR in favor after the exit (BTC long, the −$0.36 close, then +2.85 ATR). One BTC flat was followed by 2.38 ATR against the long. Flattening is not the main leak.
- Stops: 6. Five of the six kept going against the trade by more than 1 ATR (mean MAE 1.76). One BNB long stop (−$2.93) reversed and ran +2.29 ATR in the original direction.
- The book lost because the with-trend idea failed and price continued, not because stops were usually inside the noise or flat exits usually cut a winner.
- Do not loosen the 1.5 ATR stop or `flat_exit` from this note. Floors stay. Sample is still 8 closed `auto_*`.
"""
)
path.write_text(text + "\n", encoding="utf-8")
print("bytes", path.stat().st_size)
