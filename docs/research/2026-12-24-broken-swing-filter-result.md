# Result: drop broken 4h swings from the opposing edge

Date: 2026-12-24. Registration: [2026-12-24-broken-swing-filter-registration.md](2026-12-24-broken-swing-filter-registration.md) (#566, amended in #567, `35398e62`).

## 1. Result

**Window A: FAIL. The proposal is closed.** Window B was not run. `reachable_r`, `opposing_zone_distance` and the verdicts stay as they are.

| Criterion (registration §5) | Window A | Met |
| --- | --- | --- |
| 1. At least 100 closed flip trades in at least 40 weeks | 288 trades, 64 weeks | Yes |
| 2. Mean net R of flip trades >= 0 | −0.033R (SE 0.078) | No |
| 3a. Broken levels are passed through more often, by >= 5 points | +0.56 points | No |
| 3b. The difference is > 2 × SE | SE 1.80 points | No |

- Criterion 3 failed, which closes the proposal by registration §6. Criterion 2 failed as well.
- The difference ± 2 SE runs from −3.0 to +4.2 points. The registered 5 points is outside that range.
- The filter would have turned 288 blocked signals into PASS. Those trades lost 9.6R in total.

## 2. What the level test says

| Level at decision time | Resolved touches | Price went through |
| --- | ---: | ---: |
| Broken | 3,246 | 48.9% (SE 1.1) |
| Unbroken | 1,287 | 48.3% (SE 1.9) |

The two groups behave the same. The registration table words this outcome as "broken levels still act as levels". The data is more modest: both groups are close to 50%, the rate expected if a level had no effect and price had no drift. The test found no reason to treat broken levels differently. It did not show that either kind stops price.

## 3. What was run

- One decision run on 2026-12-24 at 16:25 UTC, with `run.py` sha256 `7ed0e4eccfa5f8c324d3e262e4d981959d46fb83e2b25025a32f23cbcff78808`, the version Codex approved in review 3.
- All 288 flip signals closed inside the window. Exclusions: 0. Missing funding settlements: 0.
- Level test: 4,533 touches of 1,331 distinct levels, in 79 weeks. 572 signals had no opposing level and 841 had no touch within 20 days. None was unresolved.
- Claude recomputed the trade mean, both rates, the difference and its SE from the output files with separate code. They match.

Outputs in `~/jarvise-research/p3/broken-swing/`:

| File | sha256 |
| --- | --- |
| `result_A.json` | `78fb074fef66dd71cc71da72fc94800c9811a8f4f612c2be01e6b5712d02abd7` |
| `trades_A.jsonl` | `4918d8b1cac34fd02651a45d3b5044bab272aacc35f1f74bc881c4e81fa9deb5` |
| `events_A.jsonl` | `ec8fbb7023384c7c0b31b94bcd1af27f5b8e8f5457e3a92826d13b362c35a054` |

## 4. Report only (not used for the decision)

| Flip trades | n | Mean R | SE | Win rate |
| --- | ---: | ---: | ---: | ---: |
| All | 288 | −0.033 | 0.078 | 57.6% |
| LONG | 178 | −0.022 | 0.109 | 58.4% |
| SHORT | 110 | −0.052 | 0.105 | 56.4% |
| Formerly NO_TRADE | 248 | −0.033 | 0.091 | 57.7% |
| Formerly WAIT | 40 | −0.037 | 0.161 | 57.5% |
| One position per symbol | 204 | −0.036 | 0.078 | 58.8% |
| No edge left | 15 | +0.555 | 0.320 | 73.3% |

- **By symbol (mean R):** ETH +0.37, ADA +0.13, XRP −0.10, SOL −0.14, BTC −0.15, BNB −0.17, DOGE −0.27. Each has 34 to 55 trades and a wide error.
- **By exit:** 83 breakeven stop, 67 initial stop, 62 flat, 43 trail stop, 33 at the 2R target.
- **Broken levels:** through rate 48.6% when price had closed back on the original side, 49.6% when it had not. By age of the break: 47.0% (0–5 bars), 50.0% (6–41), 48.5% (42 or more).
- **Wicks counted as breaks:** 48.7% for broken and 48.7% for unbroken.
- **Concentration:** the busiest week holds 23 of the 288 trades.

The positive cells (ETH, ADA, no edge left) were not registered as decision cells and are small. They are not a reason to retest.

## 5. Limits

- Window A only. The 4h bars and P3's aggregate result for A were already known.
- The flip trades overlap in time, so 288 trades carry less information than 288 independent ones. The SE is clustered by week for that reason.
- The level test measures the first 1h close 0.5 ATR1h away from the level. It does not measure larger or slower reactions.
- P3's limits apply: no market safety overlay, an empty book, mark equal to entry, and a 0.05 maintenance rate.

## 6. What follows

- No gate, evaluator or Quick shadow change. Do not retest this filter with other thresholds, windows, symbols or break definitions.
- The complaint that started this was that "ระยะถึงเป้า (R)" on the 🔍 card looks wrong. The separate display-only wording fix answers it and does not depend on this result.
- §2 raises a wider question: whether a single 4h swing should gate a trade at all. This test was not designed to answer it. It would need its own registration, and the evaluator is already display-only after P3.
