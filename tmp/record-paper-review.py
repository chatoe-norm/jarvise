#!/usr/bin/env python3
from pathlib import Path

path = Path("/opt/jarvise/data/openclaw/workspace/chief/MEMORY.md")
text = path.read_text(encoding="utf-8")
old = (
    "2. Answer the five questions once from this book and state whether `auto_*` EV is positive or negative. "
    "Do not let a model pick today's symbols."
)
new = (
    "2. Answered 2026-10-14 from the live book: `auto_*` EV is **negative** (n=8, all `auto_claude`). "
    "Do not let a model pick today's symbols. Repeat when the next `auto_*` trade closes."
)
if old not in text:
    raise SystemExit("gate step 2 line missing")
if "## Paper review 2026-10-14" in text:
    raise SystemExit("review already recorded")
text = text.replace(old, new, 1)
text = (
    text.rstrip()
    + """

## Paper review 2026-10-14
<!-- project: path:/home/node/.openclaw/workspace/chief -->
Live ledger only. This is not the isolated 4h replay. Date, count, and EV sign:

- Closed round-trips **11**, all losses, about **−$24.83**. Equity about **$9,972.90** from $10,000. Still open: ETH short, SOL short.
- `auto_*` closed **8**, all `auto_claude`, EV **−$2.05** (sum −$16.42). Sign: **negative**. Still short of ~10. Floors **0.55 / 0.70** stay. Do not set `JARVISE_AUTO_DECIDE_MIN_EV`. Do not set `JARVISE_ANALYZE_MTF=true`.
- Loser exits: **6** `stop_hit` (−$18.14), **5** flat closes (−$6.69, four of them `auto:rule:flat_exit`). None of these 11 closes is `timeout_flat`.
- Symbol drag: ETH −$10.59 (3), BTC −$5.27 (5), BNB −$5.11 (2), SOL −$3.87 (1).
- No winning close. Least loss BTC long −$0.36. Worst loss ETH long −$4.62 stop. Entry notionals $97–$112.
- `same_side_hold` blocked **71** same-side attempts. Those blocks are not in the loss sample. The ledger does not mark a chase.
- `auto_rule` has no closed round-trip of its own. `auto_claude` is the only `auto_*` sample and it is negative.
- Separate frozen replay, not this sample: 2024-01-01 to 2025-07-01 EV −$0.25 (349 closes); 2025-07-01 to 2026-10-14 EV −$0.30 (305 closes). Do not keep either window.

Next review when another `auto_*` trade closes. Until n is about 10 and that EV is positive, step 3 of the gate stays closed.
"""
)
path.write_text(text + "\n", encoding="utf-8")
print("wrote", path, "bytes", path.stat().st_size)
