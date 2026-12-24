# Registration: drop broken 4h swings from the opposing edge

Date: 2026-12-24. Status: **registered, not run**. No trade result or level result has been read for this test.

The owner approved the decision rule (§5 and §6) on 2026-12-24. §7 lists details that Claude fixed while writing this note. They fill gaps in the approved rule and do not change it.

Code: `main` `a5e27dd5`. The code this test uses is unchanged since `edf5624a`, the commit pinned by P3 ([plan](2026-12-22-p3-context-plan.md), [result](2026-12-23-p3-evaluator-replay-result.md)).

## 1. Question

`reachable_r` is the room from entry to the nearest opposing 4h swing, minus 0.25 ATR1h, capped at the target. It uses every fractal swing in the last 120 4h bars, including swings that price has already closed through.

Should a swing that a later 4h bar closed through still count as the opposing edge?

This is not a rerun of P3. P3 asked whether ACCEPT trades beat REJECT trades. This test asks whether one input definition may be loosened, and it looks only at the signals whose verdict changes.

## 2. The one change

A swing at 4h bar `i` is **broken** at decision time D if any closed 4h bar `j > i` has:

- opposing swing low (SHORT card): `close < swing_low`
- opposing swing high (LONG card): `close > swing_high`

Broken swings are removed before the nearest opposing edge is picked. A close equal to the level is not a break. A wick through the level is not a break.

- `j > i` and `j > i + k` give the same result. The `k` confirmation bars have strictly higher lows (or lower highs) than the pivot, so they cannot close through it. All 18,275 signals agree.
- Only 4h bars closed by D are used, so there is no lookahead.
- If no swing is left, the edge is `None` and the reach falls back to the target, as today.
- Unchanged: `swing_k=2`, `zone_lookback_4h=120`, `tp_before_edge_atr=0.25`, `opposing_zone_atr=0.5`, minimum 1.5R for Main, the 2R cap, same-side swings (structure, stop, limit anchors) and BTC levels.
- The filter applies to `reachable_r` and `opposing_zone_distance` together, because both use the same edge.

The filter only removes candidates, so it can only loosen the gate. Reach fell on 0 of 18,275 signals, and no ACCEPT was lost.

## 3. Data

- Folder: `~/jarvise-research/p3` (outside the repo). DB: `ledger_R.db`, opened read-only, sha256 `b200a712…be78`. It is a copy of the VPS ledger copy plus the fetched 1h bars and funding (P3 plan §5.4).
- `data/analytics/jarvise-vps-ledger-ro.db` cannot run this test. Its 1h bars start on 2026-09-13.
- Signals: the 4h LONG and SHORT signals from P3 with confidence at or above 0.55.
- Symbols: BTC, ETH, SOL, BNB, XRP, ADA, DOGE (USDT perpetuals), the same 7 as P3.
- **Open item before the run:** record the output of `jarvise universe show` on the VPS here. If it differs from the 7 symbols, stop and ask the owner. Output: ADAUSDT BNBUSDT BTCUSDT DOGEUSDT ETHUSDT SOLUSDT XRPUSDT at 2026-12-24T14:03:51Z.

| Window | Signal bar open (UTC, inclusive) | Use |
| --- | --- | --- |
| A | 2024-01-01 to 2025-06-30 | Decision, runs first |
| B | 2025-07-01 to 2026-10-17 | Decision, runs once and only if A passes |
| C | 2026-10-18 to 2026-11-09 | Report only |

The window end is 00:00 UTC on the day after the last date. Entry, exit, touch and resolution must all happen before it.

## 4. What was seen before registration

Only geometry and verdicts were computed. No exit, PnL or price path after D was read.

| All windows, 18,275 signals | Current | With filter |
| --- | ---: | ---: |
| Median reach | 0.21R | 0.74R |
| Reach below 0 | 17.7% | 2.5% |
| Reach at or above 1.5R | 9% | 20% |
| PASS_A + PASS_B | 197 | 806 |
| WAIT | 303 | 1,768 |

- The current formula picks a broken swing on 61% of the signals that have an edge (56% to 68% by symbol). The proposal quoted 88% ETH, 83% BTC and 28% SOL from 60 recent bars. In 60-signal samples the SHORT rate for these symbols ranges from 0% to 97%, so a sample that short says little.
- For 79% of the broken swings, the last 4h close was back on the original side. Such a level may still work, which is why criterion 3 exists.
- Newly accepted signals: A has 288 in 64 ISO weeks (178 LONG, 110 SHORT; 248 from NO_TRADE, 40 from WAIT). B has 313 in 52 weeks (121 LONG, 192 SHORT). With no edge left: 15 in A, 13 in B.
- The baseline verdicts and reasons match P3's stored file on all 18,275 signals.

Disclosures:

- P3 already reported window A in aggregate. All trades averaged −0.053R, ACCEPT −0.080R and REJECT −0.053R. The newly accepted group has not been read on its own, but it is part of P3's REJECT signals.
- P3 did not run window B. Earlier studies used the 4h bars of A and B, so B is not fresh data.

## 5. Decision rule

One decision cell: window A, all 7 symbols, LONG and SHORT together.

**Flip group** = signals that are not `PASS_A`/`PASS_B` today and become `PASS_A`/`PASS_B` with the filter. The lists are frozen in `flips_A.jsonl` and `flips_B.jsonl` (§9).

All three must hold:

1. **Sample.** At least 100 closed flip trades, in at least 40 ISO weeks of D.
2. **Trades.** Mean net R of the closed flip trades >= 0.
3. **Levels.** After the first touch, price goes through broken levels more often than through unbroken levels: difference >= 5 percentage points **and** > 2 × its standard error, clustered by ISO week.

### Trades (criterion 2)

- Every flip signal is scored on its own. There is no one-position-per-symbol block, because blocking would make the sample depend on earlier trades.
- Everything else is P3 plan §7: entry at the open of the 1h bar starting at D, raw `invalidation_price` stop, 2R target, path from the 1h bar after the entry bar, the same exit order, fees, slippage and funding. The simulator is P3's `sim.py`, unchanged.
- Trades still open at the window end are excluded and counted.

### Levels (criterion 3)

- **Level:** the edge that the *current* formula picks for each signal in the window, whatever its verdict. Its state at D is broken or unbroken (§2).
- **Touch:** the first 1h bar opening at or after D that reaches the level (LONG: high >= level; SHORT: low <= level), within 20 days of D.
- **Resolution:** from the touch bar on, the first 1h close at least 0.5 ATR1h away from the level. On the far side it is `through`; on the entry side it is `held`. ATR1h is Wilder 14 on the last 200 1h bars closed before the touch bar opens.
- **Event:** one per symbol, side, pivot bar and touch bar. Signals that share an event count once. Their state must agree, because price cannot close through a level without touching it first; the script asserts this.
- **Test:** OLS `through = a + b × broken + e` with CR1 errors clustered by the ISO week of the touch bar (P3's `stats.py`). Pass if b >= 0.05 and b > 2 × SE(b).

## 6. Outcomes

Read from top to bottom. The first match decides.

| Result in A | Action |
| --- | --- |
| Criterion 3 cannot be computed (§7) | INCONCLUSIVE. No code change. Do not run B. |
| Criterion 3 fails | FAIL. Broken levels still act as levels. Close the proposal. |
| Criterion 1 fails | INCONCLUSIVE. No code change. Do not run B. |
| Criterion 2 fails | FAIL for the gate. Verdicts stay as they are. Only display text may change. |
| All pass | Run B once with the same three criteria. Open a code PR only if B passes too. |

B uses the same table. If B does not pass, there is no gate change.

A pass in both windows supports changing the Main PASS verdict and the room shown on the card. It does **not** cover:

- **WAIT.** The filter raises WAIT from 303 to 1,768, and those limit entries are not scored here. They need their own test, or they keep the current edge.
- **Quick shadow.** `quick_review_service.py` and `quick_scan.py` use the same function with other targets and a 1R line. They keep `quick_shadow_4h_v1` until a separate decision.

## 7. Details fixed in this note

The approved rule did not spell these out. The owner can veto any of them before the run.

- A touch counts only within 20 days of D. This equals the 120-bar lookback, after which the formula would drop the level anyway.
- Criterion 3 needs at least 100 resolved events in each group and a computable SE. Otherwise it is INCONCLUSIVE.
- Touches that do not resolve before the window end are excluded and counted.
- Outcomes are read in the §6 order, so a criterion 3 failure closes the proposal even if criterion 1 also fails.

## 8. Checks before any result is read

1. The VPS universe is recorded in §3.
2. The run script reproduces the baseline verdicts (done: 0 mismatches in 18,275) and the frozen flip lists.
3. The per-signal trade runner matches all 1,906 P3 window A trades. Print the mismatch count only.
4. The level test gives the right answer on hand-made bars: through, held, unresolved, a touch in the first bar, and both sides.
5. Changing every bar after D changes no variant verdict and no level state.
6. No network call is made.
7. Codex reviews the script. Its sha256 is then recorded here before the run.

One run per window. No threshold, date, symbol or criterion changes after a result is seen. A crash or a proven bug needs a written reason and owner approval before a rerun.

### Report only, never used for the decision

- Flip trades by symbol, side, week, exit reason and former verdict; median R; win rate; the SE of the mean
- Flip trades with one open position per symbol
- Broken levels split by reclaimed or not, and by age of the break
- `through` rates next to 50%, the rate expected if a level had no effect and price had no drift
- The filter with wicks counted as breaks
- Flips with no edge left
- Window C

## 9. Frozen files

In `~/jarvise-research/p3/broken-swing/`:

| File | sha256 |
| --- | --- |
| `geom.py` | `a17b20f1c0a3f389c03f332dd764a4d51a9a6bee0acc3b1ab5c0d86686685cf0` |
| `geom.jsonl` | `1774cd58d4a5dcae74cc0999db0aadab940d00611d75a398993997c97540667b` |
| `flips_A.jsonl` | `e084fd326121af9a6983f444ba59ec3cd72688ea9e6274199c41b0ded1053996` |
| `flips_B.jsonl` | `2ac96bf9de2eea6a2eac515f40e9168214c968fb0cfe902211c726f814f740ad` |

Reused from P3 without change: `sim.py` `74ab7e29…0e95`, `stats.py` `1c23a749…e694`, `evalpipe.py` `02444520…1226`, verdicts `evals_rate005.jsonl` `5f83a7e0…6bc3`.

## 10. Limits

- **Criterion 2 has little power.** P3's errors imply a spread of about 0.75R per trade. With 288 overlapping signals in 64 weeks, the SE of the mean is roughly 0.04R to 0.09R. If the true mean were −0.05R, A would still pass criterion 2 by chance about 13% to 30% of the time. Criterion 3 and window B are the guards.
- **Criterion 2 does not show an edge.** It only shows that the newly accepted trades did not lose on average in the sample.
- **Criterion 3 compares two groups that differ in other ways**, such as age and distance from entry. It shows whether broken levels hold less often, not why.
- **P3's limits apply:** no market safety overlay, an empty book, mark equal to entry at card creation, and a 0.05 maintenance rate.

## 11. Hard rules

- Read-only research. No change to `src/`, `tests/`, `data/`, the VPS ledger or the VPS `.env`.
- `JARVISE_LIVE_TRADING=false`, `paper_only: true`, `JARVISE_QUICK_EXECUTE=off`.
- Unchanged: floors 0.55/0.70, analyzer formula, 1.5× ATR stop, `flat_exit`, `same_side_hold`, universe.
