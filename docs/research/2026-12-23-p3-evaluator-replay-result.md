# P3 result: pre-registered replay of the Main evaluator

Date: 2026-12-23. Plan: [2026-12-22-p3-context-plan.md](2026-12-22-p3-context-plan.md) (merged in #551, `7e8506c6`). Code: `main` `edf5624a`. `src/` and `tests/` are unchanged between `edf5624a` and `7e8506c6`.

## 1. Result

**Window A: FAIL.** Per plan §9, window B was not run. The evaluator stays display-only.

| Criterion (plan §7) | Window A | Met |
| --- | --- | --- |
| 1. At least 30 closed ACCEPT and 30 closed REJECT trades | 32 ACCEPT, 1,874 REJECT | Yes |
| 2. Mean ACCEPT net R >= 0 | −0.080R | No |
| 3. b = mean ACCEPT − mean REJECT >= +0.10R | −0.027R | No |
| 4. b > 2 × SE(b), CR1 clustered by UTC ISO week of D | SE 0.132R, 79 weeks | No |
| 5. ACCEPT max drawdown no worse than the baseline's | 4.28R vs 132.27R | Yes |

- OLS over all 1,906 trades: a (mean REJECT) = −0.0528R, b = −0.0268R, SE(b) = 0.1317R. b ± 2 SE spans −0.290R to +0.237R.
- The run gives no sign that the evaluator separates better trades from worse ones. The interval is wide, so it does not prove the evaluator is harmful either.
- Criterion 5 holds, but ACCEPT has 32 trades against the baseline's 1,906, and no size-matched comparison was run. That size gap limits what criterion 5 says about selection skill.

## 2. What was run

- One decision run, exactly as registered: window A (signal bar open 2024-01-01 to 2025-06-30, cut at 2025-07-01 00:00 UTC). The cell is an empty book, the raw analysis stop, a path from the 1h bar after the entry bar, a 2R target, fees, slippage and funding as in `track.py`, and a maintenance rate of 0.05.
- Step 5 passed all nine checks before the run (plan §13). Codex reviewed the step 5 folder and approved it after four fixes.
- Signals come from the analyzer recompute (`analyze_mtf`, latest closed 1d bar, confidence >= 0.55). Verdicts come from the production `build_review_bundle` → `build_main_inputs` → evaluator at D, with no network.
- The scripts and data are in Claude's P3 working folder outside the repo. Each file has a SHA-256 hash:
  - `step6.py` `9267e175eaf525f7776befc75bf4a878b8ea1c28635a29cb7aee801d837b656c`, frozen before the run
  - `sim.py` `74ab7e29…0e95`, `stats.py` `1c23a749…e694`, `evalpipe.py` `02444520…1226`
  - verdicts `evals_rate005.jsonl` `5f83a7e0…6bc3`, ledger copy `455d58e0…f316`
  - trades `step6_A_trades.jsonl` `12401113…9621`, summary `step6_A_summary.json` `5bed23f2…4270`

## 3. Trade flow in window A

| Step | Count |
| --- | ---: |
| Signals with signal bar open in A | 9,037 |
| Blocked, because the symbol still had an open trade at D | 7,121 (NO_TRADE 6,910, WAIT 140, PASS_B 68, PASS_A 2, excluded 1) |
| Excluded: stop on the wrong side of entry | 6 |
| Excluded by the window cut: D after the window end | 3 |
| Excluded by the window cut: still open at the window end | 1 |
| Closed trades | 1,906 (PASS_A 2, PASS_B 30, WAIT 39, NO_TRADE 1,835) |

- Missing funding settlements: 0. `size_failed`, `cannot_assess` and `missing_input`: 0.
- The window cut dropped 4 trades. The continuous-timeline sensitivity can therefore move each group by at most a few trades.
- Excluded trades by symbol: ADA 3, BTC 2, DOGE 2, BNB 1, ETH 1, XRP 1. The counts by month are in `step6_A_summary.json`.
- **Window end boundary.** Plan §7 says the exit must happen before the window end. `step6.py` reads 1h bars whose close is at or before the end, so an exit exactly at 00:00 UTC on 2025-07-01 would have counted. No trade exited there; the last exit is 2025-06-30 21:00 UTC. The frozen script was not changed.

## 4. Descriptive only (not used for the decision)

| Group | n | Mean R | Median R | Win rate | Total R |
| --- | ---: | ---: | ---: | ---: | ---: |
| ACCEPT | 32 | −0.080 | +0.027 | 68.8% | −2.55 |
| REJECT | 1,874 | −0.053 | +0.014 | 56.0% | −99.04 |
| ALL (baseline) | 1,906 | −0.053 | +0.014 | 56.2% | −101.59 |
| PASS_A | 2 | −0.514 | | | |
| PASS_B | 30 | −0.051 | | 70.0% | |
| WAIT | 39 | −0.217 | | 51.3% | |
| NO_TRADE | 1,835 | −0.049 | | 56.1% | |

- **Spread over weeks.** ACCEPT trades fall in 19 weeks, and the busiest week holds 15.6% of them. REJECT trades fall in 79 weeks, and the busiest week holds 60 of 1,874 (3.2%).
- **Rejected winners.** 1,049 REJECT trades closed above 0R, totalling +514.0R.
- **Time in market.** ACCEPT: 340 trade-hours, 270 hours with at least one ACCEPT trade open. REJECT: 33,569 trade-hours, 11,449 hours with at least one REJECT trade open.
- **By side.**
  - LONG: ACCEPT 18 trades at −0.057R, REJECT 1,254 at −0.053R.
  - SHORT: ACCEPT 14 trades at −0.109R, REJECT 620 at −0.052R.
- **By symbol.** The ACCEPT cells are too small to read on their own.

  | Symbol | ACCEPT n | ACCEPT mean R | ACCEPT total R | REJECT n | REJECT mean R |
  | --- | ---: | ---: | ---: | ---: | ---: |
  | ADA | 4 | −0.40 | −1.61 | 270 | −0.059 |
  | BNB | 6 | −0.12 | −0.69 | 285 | −0.073 |
  | BTC | 4 | −0.52 | −2.08 | 258 | −0.029 |
  | DOGE | 7 | +0.42 | +2.93 | 247 | −0.016 |
  | ETH | 6 | −0.20 | −1.18 | 276 | −0.029 |
  | SOL | 3 | −0.25 | −0.75 | 277 | −0.055 |
  | XRP | 2 | +0.42 | +0.84 | 261 | −0.106 |

- **Without the best symbol.** "Best" means the highest total ACCEPT net R, which is DOGE. XRP has a slightly higher mean (+0.4182R vs +0.4181R) on 2 trades. Without DOGE, ACCEPT is 25 trades at −0.219R, with b = −0.161R and SE 0.098R.
- **Exit reasons.**

  | Exit | ACCEPT | REJECT |
  | --- | ---: | ---: |
  | Breakeven stop | 13 | 590 |
  | Initial stop | 9 | 433 |
  | Trail stop | 6 | 253 |
  | 2R target | 2 | 171 |
  | Flat | 2 | 427 |

  ACCEPT wins often but small. Most ACCEPT trades end at the 0.5R breakeven lock or the initial stop.
- **Costs.** Fees, slippage and funding average 0.050R per trade. Mean gross R is −0.004R for all trades and −0.031R for ACCEPT. The baseline is roughly break-even before costs.

## 5. Not run

- **Window B.** Plan §9 stops after a failed A. **Window C** (report only) was not run either.
- **Descriptive sensitivities in plan §7.** On 2026-12-23 the owner approved skipping them because none can change the decision, and the decision rule forbids it anyway. They are:
  - the 4-week block bootstrap
  - the tick-rounded stop
  - including the entry bar in the path
  - the continuous timeline (the cut drops 4 trades, §3)
  - published per-symbol maintenance rates, with the `liq_buffer` count and verdict changes (the rates were recorded in plan §6.4)
  - `majors_mutex` with the simulated book
  - the EMA20 split
  - results per primary reason
  - the max-2-positions portfolio
  - WAIT limit touches
- Everything else in the plan §7 descriptive list is in §3 and §4, apart from exclusions by month, which are in `step6_A_summary.json`.

## 6. Caveats

- **Analyzer-level test.** The market safety overlay was not reproduced (plan §6.2). In the stored data, 6 of 1,326 rows carry a market safety veto. 5 of them needed the veto transform to reproduce; the sixth already matched the recompute (step 5 check 3).
- **Card at creation time.** The stub sets mark = entry (plan §6.5), so `mark_chase` was never tested, and ACCEPT was easier to reach than it is live. The verdicts are as of card creation, not after the price moves.
- **Criteria 3 and 4 together.** Even if both had passed, they would show a difference above zero of at least 0.10R in the sample. They would not prove that the true difference exceeds 0.10R (plan §7).
- **Not fresh data.** Earlier studies already used the 4h bars in A. The 1h bars and funding before September 2026 were newly fetched and checked against the ledger's overlap (plan §5.4).
- **Proxy inputs.** The evaluator saw an empty book and a 0.05 maintenance-rate proxy. Live sees the real book and the real brackets.
- **Thin ACCEPT sample.** ACCEPT has 32 trades, just above the floor of 30. The verdict rests on a small group.
- **Choice of trades.** One position per symbol means most ACCEPT signals that came while a trade was open were never scored (70 of 102 ACCEPT signals in A). That rule was registered, and it applies the same way to both groups.

## 7. What follows

- The evaluator stays display-only and shadow-only. Do not use it to block or size entries.
- A new evaluator test needs a new registration with new rules, written before any run. Do not rerun P3 with changed thresholds, windows or criteria.
