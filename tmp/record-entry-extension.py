#!/usr/bin/env python3
from pathlib import Path

path = Path("/opt/jarvise/data/openclaw/workspace/chief/MEMORY.md")
text = path.read_text(encoding="utf-8")
marker = "## Entry extension 2026-10-14"
if marker in text:
    raise SystemExit("already recorded")
text = (
    text.rstrip()
    + """

## Entry extension 2026-10-14
<!-- project: path:/home/node/.openclaw/workspace/chief -->
Read-only check of the same 11 closed losses. Extension is how many 4h ATRs the fill sits past EMA20 in the trade direction, using the candle at or before the fill. Above 1 ATR is extended. This measure is not an order rule.

- 3 of 11 were extended: ETH long +1.23 ATR (−$3.44), ETH short +1.43 (−$2.53), BTC long +1.34 (−$2.02). About −$8 of the −$25.
- The worst loss, ETH long −$4.62, was only +0.15 ATR past EMA20. Eight of the eleven were within 1 ATR.
- Stops on those fills were about 1.5 ATR (range 1.42–1.64). The losses are mostly with-trend entries near EMA20 that then stopped or were flattened.
- Open shorts still have analysis stops: ETH short 2507.49 stop 2562.46, SOL short 106.13 stop 109.46. Do not move them from this note.
"""
)
path.write_text(text + "\n", encoding="utf-8")
print("bytes", path.stat().st_size)
