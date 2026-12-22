# CONTEXT PLAN: P3, pre-registered replay of the Main evaluator

Date: 2026-12-22, revision 4 (after Codex's challenge of revision 2, and the Tier 1b and Codex re-checks of revision 3). Repo: `chatoe-norm/jarvise`.
This file replaces every earlier P3 plan, appendix, addendum and resolution, including revisions 1 to 3.1.

**PLAN ONLY.** Do not run the replay, print any R or PnL by verdict, edit `src/` or `tests/`, or open a PR. If something here conflicts with the code, report it with file:line. Do not silently change a rule.

> **Status.**
>
> - Step 1b is done (§5.4). The scratch DB covers windows A, B and C.
> - Codex challenged revision 2 (3 blockers, 5 major, 2 minor).
> - Two re-checks of revision 3 followed: Tier 1b found 2 blockers, 3 major and 3 minor issues; Codex confirmed them and added the call order, the sizing type and 5 major points.
> - All are addressed in §6 to §8, and §11 maps each one.
> - Two owner decisions are open (§12): the maintenance-rate proxy, and the window-end rule.
> - Then: the docs-only PR (step 4), and step 5 after PR #550 merges.

## 1. Question

If Main had entered only on `PASS_A` or `PASS_B`, would net R per trade have been better than taking every system signal?

- This is not a parameter search. Quick is out of scope.
- P3 changes no admission. A PASS only allows a separate, owner-approved proposal.
- Scope of the answer: an analyzer-level test (no market safety overlay, §6.2), with a simulated account and frozen exchange data (§6.3 to §6.5).

## 2. Read first

- `CLAUDE.md`, section "Replay and strategy research"
- `docs/superpowers/specs/2026-12-20-trading-model-evaluator-v1.md`: Tier 1, Tier 2, WAIT, Phasing
- `docs/research/2026-11-09-assist-scale-out.md`: format, simulator and cost model to reuse
- `docs/research/2026-10-17-ledger-cause-and-replay.md`: earlier use of the same data
- `src/jarvise_review/`: `evaluator.py`, `evaluator_inputs.py`, `evaluator_params.py`, `bundle.py`, `job.py:315-362`
- `src/jarvise_assist/track.py`, `src/jarvise_paper/profit_lock.py`, `src/jarvise_assist/signals.py:452-505`, `src/jarvise_assist/sizing.py:265-338`
- `src/jarvise_analyze/engine.py`, `src/jarvise_analyze/replay.py`, `src/jarvise_paper/cli.py:315-335`, `src/jarvise_risk/market_safety.py:211-243`
- `tests/review/test_evaluator_inputs.py`: the offline client shape that `build_main_inputs` accepts

Line numbers were re-pinned against `main` `edf5624a` in step 5 (§13). Function names are the stable reference.

## 3. Current state

- `main` = `33d7d970` (#547 merge).
- PR #550 (`fix/evaluator-cleanup-before-p3`, head `3dab2192`) is open and not yet reviewed by Claude. It changes limit anchors, bad-price and kline guards, and open counts, so it can change verdicts.
- An earlier study of the base 4h signal found about -0.003R per trade before costs. FAIL is a realistic outcome.
- DB copy: `data/analytics/jarvise-vps-ledger-ro.db`, file time 2026-11-09 17:09 UTC, sha256 `455d58e03a3a465881323d428b7203a63184ecee5d69c5c0b4b1df8e14e9f316`. The 2026-11-09 study used a different copy (`4967700e…`), so its tool checks must be redone on this one (§8).
- Production analyzer, read in the VPS `jobs` and `web` containers on 2026-12-22: `JARVISE_ANALYZE_MTF=true` and `JARVISE_ANALYZE_HTF=1d`. The HTF variable name is from `jarvise_analyze/settings.py:102`.

## 4. Work order

| Step | Work | Owner of step | Gate to continue |
| --- | --- | --- | --- |
| 0 | Finish PR #550 | Cursor, Claude review | CI green, owner merges |
| 1 | Data audit, coverage only | Claude | Done. STOP rule hit (§5.2) |
| 1b | Fill the data gap (§5.3 (a)) | Claude, on a scratch copy | Done. Overlap check passed (§5.4) |
| 2 | Point-in-time inputs and substitutes | Claude | Revision 3 written; Codex re-check |
| 3 | Registration note | Claude drafts, Codex challenges | Owner answers §12 |
| 4 | Docs-only PR with this note | Cursor | Owner merges |
| 5 | Check the tool | Claude | All checks in §8 pass |
| 6 | One decision run | Claude | None |
| 7 | Report | Claude, Codex checks | Owner reads |

Planning (steps 1 to 4) may happen before #550 merges. Step 5 onward may not. Pin the `main` SHA after #550 merges. If evaluator, analyzer or replay code or thresholds change before the result is recorded, the registration is void.

## 5. Step 1: data audit (no outcomes)

### 5.1 Coverage in the DB copy

For `market_technicals`, a series has no gaps when its row count equals the number of steps from its first to its last open time. Every `market_technicals` series below passed that check. `analysis_output` did not; see the second table.

| Table, timeframe | Symbols | First open (UTC) | Last open (UTC) | Rows per symbol | Notes |
| --- | --- | --- | --- | --- | --- |
| `market_technicals` 1d | all 7 | 2021-01-01 | 2026-11-08 | 2,138 | `atr_14` warm-up null until 2021-03-17 |
| `market_technicals` 4h | all 7 | 2021-01-01 00:00 | 2026-11-09 12:00 | 12,832 | `atr_14` warm-up null until 2021-01-13 12:00 |
| `market_technicals` 1h | BTC, ETH | 2026-09-13 05:00 | 2026-11-09 16:00 | 1,380 | before step 1b |
| `market_technicals` 1h | SOL, BNB | 2026-09-23 01:00 | 2026-11-09 16:00 | 1,144 | before step 1b |
| `market_technicals` 1h | DOGE, XRP | 2026-10-08 02:00 | 2026-11-09 16:00 | 783 | before step 1b |
| `market_technicals` 1h | ADA | 2026-10-08 08:00 | 2026-11-09 16:00 | 777 | before step 1b |
| `derivatives_analytics` funding | BTC, ETH | 2026-09-24 16:00 | 2026-11-09 16:00 | | before step 1b |
| `derivatives_analytics` funding | SOL, BNB | 2026-09-27 00:00 | 2026-11-09 16:00 | | before step 1b |
| `derivatives_analytics` funding | ADA, DOGE, XRP | 2026-10-08 / 10-09 | 2026-11-09 17:00 | | before step 1b |

Stored `analysis_output` (4h), with missing and duplicate timestamps:

| Symbol | First open (UTC) | Rows | Distinct timestamps | Expected on the 4h grid |
| --- | --- | --- | --- | --- |
| BTC | 2026-09-29 00:00 | 242 | 239 | 250 |
| ETH | 2026-09-29 00:00 | 243 | 239 | 250 |
| SOL, BNB | 2026-10-05 08:00 | 202 | 201 | 212 |
| DOGE, XRP | 2026-10-16 04:00 | 146 | 146 | 147 |
| ADA | 2026-10-16 08:00 | 145 | 145 | 146 |

All end at 2026-11-09 12:00. Six of the 1,327 stored rows carry a "Market safety veto" (one each for ADA, BNB, BTC, DOGE, ETH, SOL).

Candles are spot. `src/jarvise_ingest/providers/binance_klines.py:32` calls `/api/v3/klines`, and the live review card reads the same table (`src/jarvise_review/job.py:358`).

Stored 4h analysis rows with `confidence_score >= 0.55`, not flat. These are bar rows, not entries: 2026-10, LONG 73 and SHORT 225; 2026-11 (to the 9th), SHORT 136.

### 5.2 What this means

- Window A had no 1h bars or funding at all. Window B had 1h bars only from 2026-09-13 (BTC, ETH), 2026-09-23 (SOL, BNB) or 2026-10-08 (ADA, DOGE, XRP), and funding from late September 2026. The evaluator needs 1h bars for `atr_1h`, the local-range span and the BTC context, and the simulator walks 1h bars. Under the revision 1 rule this was a STOP.
- `analysis_output` does not cover A or B, and it has duplicate timestamps. Signals must be recomputed (§6.2).

### 5.3 Option chosen

The owner chose (a): fetch the missing 1h klines and funding from public endpoints into a scratch copy. Never build 1h values from 4h bars.

### 5.4 Step 1b result (2026-12-22)

Method, all with code from `main` `33d7d970`:

- 1h klines from `binance_klines.fetch_klines_range` (spot `/api/v3/klines`, closed bars only). Range: opens from 2023-12-01 00:00 UTC up to, but not including, 2026-11-09 17:00 UTC.
- Funding from `/fapi/v1/fundingRate` (the endpoint `binance_futures_deriv.py:45` uses), through `jarvise_ingest.http.get_json`, paged by `startTime`, same range.
- Written to a scratch copy of the DB with `db.upsert_market_technicals`, then `series.recompute_indicators(conn, symbol, "1h")`.
- Funding was inserted only for settlements before each coin's first stored rate. The rows use symbol = base coin, timestamp = `fundingTime`, and `ingested_at` = `fundingTime`. Stored rows were not touched.

Overlap gate:

| Check | Result |
| --- | --- |
| Stored 1h rows present in the fetch | 7,391 of 7,391 |
| Stored 1h rows with any OHLCV difference | 0 |
| Stored funding settlements, compared through `track._funding_rate_at_or_before` | 825 of 825 equal, max difference 0 |
| Funding times more than 60 s off the 8h grid | 0 |

Scratch DB coverage after the build:

- 1h bars: all 7 symbols have 25,793 rows from 2023-12-01 00:00 to 2026-11-09 16:00 UTC, with no gaps. `atr_14` warm-up is null only for the first 76 bars (to 2023-12-04 03:00), before window A.
- Funding: all 7 coins have 3,225 settlements from 2023-12-01 00:00 UTC.
- 4h bars and `analysis_output` are unchanged.

Reproducibility: closed klines and settled funding do not change, so the fetch can be repeated. Full sha256 of the fetched JSON files (`json.dump` of the fetched lists):

| File | sha256 |
| --- | --- |
| BTCUSDT_1h | `987c2984935373d443f1edbbd3a5e1ccf9e26619911bb51758b15a4b6b07cdfa` |
| ETHUSDT_1h | `d7107879cc1df986c08e88c36a61a4af7969795168f04db57df09d2450257818` |
| SOLUSDT_1h | `903ad3cd345ea60754f324b5f0e9905a537d50df069e0ef89d35865b31a1578b` |
| BNBUSDT_1h | `0cb5a091633f8f7524943f5ea8b00bb92719d482b7dff51237e173dfa4eaaf1f` |
| ADAUSDT_1h | `658f682dfe4360e8a5efdd52ab75d03a9e32445176cb2c990e2aea10aa4a4a3a` |
| DOGEUSDT_1h | `eb56dbd4534ca78e05777b4348e4860f643c2814f0b3ee19ef8882f9016fada1` |
| XRPUSDT_1h | `6909a761be6feaee6d9c1a1bc7d703ac89b7bc98f71f260e54684071251a5699` |
| BTCUSDT_funding | `27907539b89978c83e41aa0e14abdd58bfca59ff7b6bf0991350a2cafa502187` |
| ETHUSDT_funding | `5fe7314fa423a3de8f9ece8a01f35c61ba46af8511b450e025604ec0c78c3f5f` |
| SOLUSDT_funding | `32aebc6a52f287bde71b4d889696ada075b05f2d3345d06869c6985f41382689` |
| BNBUSDT_funding | `b4e51e8a15d8749c1588d52582a34d0418393a0e67cf98f70aad1f3cd9500806` |
| ADAUSDT_funding | `0d7b5079cc474b5a9276cf4eae0484662a04fa145f79c53eddd75d1ca6b9cbf9` |
| DOGEUSDT_funding | `1dacced38b41f8521834e80c7c83a76b8da7c177015dace0308c06ae3e711266` |
| XRPUSDT_funding | `c7cf0431b5fda5ce435cf4c6abb4d25974bb0f3ad36f0cfba32f4b6d7882dfb6` |

The scratch files live in a Claude session scratchpad that does not persist. A later session rebuilds them with the method above and checks these hashes. The resulting DB file hash depends on the SQLite page layout, so compare row contents, not the DB file hash.

## 6. Step 2: point-in-time inputs

### 6.1 Decision time and bar history

- A signal bar's timestamp is its OPEN time. Decision time D = timestamp + 5h (`track.ANALYSIS_LAG_MS`, `track.py:18`).
- At D, give the reviewer exactly what the live job loads (`job.py:354-362`): the last 300 closed 4h bars and the last 200 closed 1h bars (`REVIEWER_HISTORY_BARS_4H`/`_1H`, `catalog.py:2067-2068`). Use the same cut and length for BTC context.
- ADX/DI, ATR, swings (`k = 2` confirming bars on the right), and `range_low`/`range_high` all come from `build_review_bundle()` on that cut. Nothing is computed outside it.
- The entry bar (the 1h bar opening at D) contributes only its open.

### 6.2 Recomputed signals (Codex B1, B2)

- **Two scratch DBs.** DB S is a read-only copy holding the stored `analysis_output`; step 5 uses it only. DB R is built for the recompute: start from the step 1b copy, empty `analysis_output`, then write the recomputed rows.
- **Candles.** The 4h and 1d candles are the stored `market_technicals` rows, with indicators computed over the full stored series. This is what production reads. The 1h rows are the step 1b rows, with indicators from `series.recompute_indicators`.
- **Analyzer call.** For each symbol and 4h bar, call `engine.analyze_mtf(candle, htf_candle, confidence_threshold=0.55)`. This is the production branch (`paper/cli.py:323-330`). `htf_candle` is the latest stored 1d bar whose close is at or before the 4h bar's close. That mirrors production's `load_latest_candle` at run time, rather than `replay.closed_htf_candle`, which requires the 1d bar to close before the 4h bar opens. `replay_range` defaults (`mtf=False`) are not used.
- **Market safety overlay.** Production then applies `evaluate_from_db` and `apply_safety_to_analysis` (`paper/cli.py:332-333`), which forces FLAT when order book, macro or derivatives snapshots look unsafe. Those snapshots do not exist for A and B, so the overlay is not reproduced. It fired on 6 of 1,327 stored rows. The result is therefore an analyzer-level test, and the report must say so.
- **1d warm-up.** `analyze_mtf` needs the 1d EMA200. With 1d bars from 2021-01-01, that is available long before 2024-01-01. Step 5 still counts any bar where it is missing.
- **One row per (symbol, timeframe, timestamp)**, FLAT included. Assert this before the run.
- **Entry and exit read the same recomputed set.** The flat/opposite exit uses only rows with timestamp + 5h at or before the bar close (`track._analysis_exit_reason`, `track.py:55-79`).

### 6.3 Evaluator inputs without any signed call (Codex B3)

- Call order, all real functions, no parallel input builder:
  1. `size_signal()` (`sizing.py:265`) with 200 USDT, 3% risk and the snapshot step size. If it returns `None`, exclude the signal and count it as `size_failed`. It is not a REJECT.
  2. Build the card (below).
  3. `build_review_bundle(card)` (`bundle.py:199`).
  4. `build_main_inputs(card=..., bundle=..., sizing=..., futures=<stub>, now_ms=D, sqlite_facts=...)` (`evaluator_inputs.py:362`). `sizing` is the mapping `{"qty": sized.qty, "leverage": sized.leverage, "notional": sized.notional}`, built the way `trend_eval._sizing` builds it. `size_signal` returns a dataclass, which the builder does not accept.
  5. `evaluate(inputs)`.
- Pass `now_ms = D` and `sqlite_facts = {"analyzer_regime": <recomputed regime>, "quick_symbols": frozenset()}`. No ledger read happens inside it.
- **`now_ms` must be D, never the wall clock.** The stale checks read `inputs.now_ms` (`evaluator._tier1`), not the card's `as_of_ms`. A wall-clock value would mark every A and B card stale.
- The stub makes no network call. Its return shapes must be the ones the parsers in `evaluator_inputs.py` accept. `tests/review/test_evaluator_inputs.py` on the pinned SHA has a working example.

| Stub method | Exact return | Parser |
| --- | --- | --- |
| `assert_key_safe()` | `None` | `_require_key_safe` |
| `mark_price(symbol)` | entry | `_dec` |
| `book_ticker(symbol)` | `{"bidPrice": entry, "askPrice": entry}` | `build_main_inputs` |
| `symbol_filters(symbol)` | an object with `tick_size`, `step_size`, `min_qty` and `min_notional` (Decimal), from the snapshot below | `build_main_inputs` |
| `balance_rows()` | `[{"asset": "USDT", "availableBalance": "200"}]` | `strict_available_balance` |
| `leverage_bracket(symbol)` | `[{"symbol": symbol, "brackets": [{"bracket": 1, "notionalFloor": 0, "notionalCap": 1e12, "maintMarginRatio": <rate>, "cum": 0}]}]`, with `<rate>` from §6.4 | `_bracket_rows`, `maintenance_rate_for_notional` |
| `position_risk()` | `[]` | `_read_position_risk` |

- The card holds:
  - symbol and side, plus entry, stop and `tp` from the `SizedSignal`: entry at D, the raw `invalidation_price`, and the 2R target
  - `as_of_ms` = D, and the klines from §6.1
  - `account_snapshot = {"majors_open_or_pending": []}`. It must be a mapping: `None` or a missing key gives `cannot_assess` (`bundle.py:152-153`).
  - no `quick_snapshot`
- `evaluate()` reads `now_ms` from the inputs, so it gets D as well. Both `card.as_of_ms` and `now_ms` are D.

Exchange filters snapshot, from the public `/fapi/v1/exchangeInfo`, taken 2026-12-22 (serverTime 1797901262131). sha256 of the canonical JSON is `489c380b3a5fc379c82b564b45181aec1a8003812b4d31808be5352c365ffda7`.

| Symbol | tick | step | min_qty | min_notional |
| --- | --- | --- | --- | --- |
| BTCUSDT | 0.10 | 0.001 | 0.001 | 50 |
| ETHUSDT | 0.01 | 0.001 | 0.001 | 20 |
| SOLUSDT | 0.0100 | 0.01 | 0.01 | 5 |
| BNBUSDT | 0.010 | 0.01 | 0.01 | 5 |
| ADAUSDT | 0.00010 | 1 | 1 | 5 |
| DOGEUSDT | 0.000010 | 1 | 1 | 5 |
| XRPUSDT | 0.0001 | 0.1 | 0.1 | 5 |

### 6.4 Maintenance-rate proxy (owner decision)

- `leverageBracket` is a signed endpoint (`futures.py:828-834`), and `maintenance_rate` is a required input (`evaluator._missing_required`). There is no public API for it.
- Binance's public leverage-and-margin web page lists current tiers. The re-check reported these first-tier rates: BTC and ETH 0.40%; SOL, BNB, ADA and XRP 0.50%; DOGE 0.65%. They are today's rates, not point-in-time values for 2024-2026.
- The repo has only a one-bracket BTC test fixture (`tests/jarvise_trader_s4w/fixtures/fapi_v1_leverageBracket.one.json`, rate 0.004).
- **Proposed:** a flat 0.05 for every symbol and notional, in the stub shape of §6.3.
  - It is above every published first-tier rate. A higher maintenance rate shortens the liquidation distance in `_liq_ok`, so it can only add `liq_buffer` failures and can never create a PASS.
  - With 200 USDT and 3% risk, the notional stays in the first tier and leverage is about 1-2x, so the check is expected to bind rarely.
- **Sensitivity:** the published first-tier rate per symbol.
  - Step 5 reads it from the public page and records the date.
  - Recorded 2026-12-22 from Binance's public, unsigned bracket table: BTC and ETH 0.004; SOL, BNB, ADA and XRP 0.005; DOGE 0.0065. The 0.004 fallback is not used.
  - If the page cannot be read, use 0.004 for every symbol and say so. 0.004 is below the reported alt first tiers, so that run may pass `liq_buffer` where live would not.
  - Report the `liq_buffer` count and the number of verdicts that change between the two rates.
- Never use 0, never pass a bare number to `leverage_bracket`, and never call the signed endpoint.

### 6.5 Substitutes and what they can change (Codex M2)

| Substitute | What it can change | How to report |
| --- | --- | --- |
| `mark` = entry | `mark_chase` never fires. The chase score is always full. WAIT anchor selection uses entry. ACCEPT is easier to reach than live. | Chase NOT TESTED. Results are "at card time". |
| bid = ask = entry | Can turn a WAIT into a NO_TRADE through limit crossing. Never changes ACCEPT. | Count per reason |
| Today's tick/step | `order_infeasible`, `liq_buffer`, WAIT limit rounding, sizing qty | Count per reason |
| Maintenance proxy | `liq_buffer` | 0.05 and the published per-symbol rates (§6.4) |
| 200 USDT / 3% | qty, leverage, min notional, bracket tier, `main_sizing_failed` | Count per reason, plus `size_failed` exclusions |
| Available 200 | WAIT limit `margin`. Differs from live Main's shared margin. | Count |
| Empty book | `majors_mutex` never fires (§6.6) | Descriptive run |
| Open counts | Display only (`evaluator.py:1025`) | None |

### 6.6 `majors_mutex`

`REVIEWER_MAJORS_GROUP` holds all 7 symbols (`catalog.py:2053`) and `REVIEWER_MAJORS_PER_SIDE` is 1 (`catalog.py:2091`). Every signal therefore needs an `account_snapshot` (`bundle.py:152`).

- Decision cell (owner-approved): an empty book, so the test measures the chart rules only.
- Descriptive: the simulated baseline book at D. Report how many ACCEPT trades `majors_mutex` would turn into `NO_TRADE`.

### 6.7 Exclusions versus tool errors (Codex N2)

- A historical data gap is excluded from both groups and counted by month, symbol and reason. It is never scored as `NO_TRADE`.
- A `cannot_assess` bundle or a `missing_input` verdict caused by the adapter, the stub or the card is a tool error. Step 5 must show zero of them, for every cause, before step 6.

## 7. Step 3: registration (written before any result)

### Trades

- Main, 4h, LONG and SHORT. The trades are every recomputed signal (§6.2) with confidence at or above 0.55. Live Main uses the same gate (`sizing.py:253-258`).
- Each window is its own timeline and starts with no open position. One open position per symbol, with no cross-symbol cap.
- A new entry at D is allowed only if that symbol's previous trade exited on a bar that closed at or before D. At the same timestamp, exits are processed before entries.
- Window rule (primary, owner decision in §12):
  - A trade counts in a window only if its signal bar opens inside the window, and both its entry (D) and its exit happen before the window end.
  - The window end is 00:00 UTC on the day after the window's last date.
  - Other trades are excluded and counted. Example: a signal bar opening 2025-06-30 20:00 has D at 2025-07-01 01:00, so it is excluded from A.
- ACCEPT and REJECT are subsets of these same trades.
- ACCEPT = `PASS_A` + `PASS_B`. REJECT = `WAIT` + `NO_TRADE`. Every trade, WAIT included, is scored with the same market entry. Limit fills are not simulated in the decision cell.
- Entry price: open of the 1h bar starting at D.
- Stop: the raw analysis `invalidation_price`, as in the 2026-11-09 study. Live Main rounds it to tick (`signals.py:473`); that version is a sensitivity run. R = abs(entry - stop). A stop on the wrong side of the entry is excluded and counted.
- Path: starts on the 1h bar after the entry bar, as `track.py` does (owner-approved). The entry-bar-included version is a sensitivity run.
- Exits per 1h bar, in this order, the same for both groups:
  1. The stop in force at the bar start, gap-aware (`track.gap_aware_stop_fill`). The stop comes first when stop and target fall in the same bar.
  2. Stop updates from `profit_lock.trail_stop_with_source` (`profit_lock.py:22-86`). At 1R or more, the trail branch is checked first (`if/elif`): LONG moves to the best high minus 1R, and SHORT to the best low plus 1R. Otherwise, at 0.5R or more, the stop moves to entry ± 20 bps. The stop only tightens, and a new level applies from the next bar.
  3. The 2R target.
  4. Flat or opposite analysis at the bar close (§6.2).
- Trades still open at the end of data are excluded and counted.
- Cost, as in `track.py`:
  - Fee: 5 bps per side on actual entry and exit notional (`track.py:20`).
  - Slippage: 1 bps per side (`track.py:22`).
  - Funding (`track._funding_cost`): settlements at 00/08/16 UTC with entry < settlement <= exit, on entry notional. A positive rate costs LONG and pays SHORT. A missing rate costs 0 and is counted.
  - Net R = (gross PnL - fees - slippage - funding) / `loss_at_stop` (`track._r_and_pnl`).

### Windows (owner-approved)

| Window | Signal bar open (UTC, inclusive) | Use |
| --- | --- | --- |
| A | 2024-01-01 to 2025-06-30 | Decision, runs first |
| B | 2025-07-01 to 2026-10-17 | Decision, runs only if A passes |
| C | 2026-10-18 to 2026-11-09 (end of the DB copy) | Report only |

Window end (owner decision, §12): the cut in "Trades" above is primary.

- Both reviewers asked for the cut. A gate decided by A should not use B's prices, and B should start without positions carried over from A.
- The cost is small: at most one open trade per symbol is dropped at each window end, so at most 7.
- The sensitivity run is one continuous timeline where exits run past the window end. Report how many trades the cut drops.

Disclosures:

- The 4h bars in A and B were already used by earlier studies, so B is not fresh data.
- The 1h bars and funding before September 2026 were newly fetched (§5.4).
- No market safety overlay (§6.2).
- In window C, 2026-10-18 to 2026-11-06 overlaps the exit study.
- The 2026-12-20 BTC SHORT golden fixture is a test fixture (`tests/review/fixtures/evaluator_btcusdt_20261220.json`), not in this DB copy.

### Pass criteria (owner-approved)

All must hold in BOTH A and B:

1. At least 30 closed ACCEPT trades and 30 closed REJECT trades.
2. Mean ACCEPT net R >= 0.
3. Mean ACCEPT minus mean REJECT >= +0.10R.
4. That difference > 2x its standard error, clustered by calendar week.
5. ACCEPT max drawdown in R no worse than the baseline's.

Too few trades in either group = INCONCLUSIVE. Any other miss = FAIL.

How they are measured (Codex M5), fixed now:

- The difference and its SE come from one OLS regression over all trades in the window: net R = a + b × ACCEPT + e. ACCEPT is 1 for `PASS_A`/`PASS_B`, else 0. b is mean ACCEPT minus mean REJECT; a is mean REJECT.
- The SE of b is cluster-robust CR1. Clusters are the UTC ISO week of D, and all coins share a week's cluster, which keeps the covariance between ACCEPT and REJECT.
  - V = c × (X'X)^-1 (Σ_g X_g' e_g e_g' X_g) (X'X)^-1, with c = G/(G-1) × (N-1)/(N-K), where G is the number of weeks, N the number of trades and K = 2.
  - The scratch script computes this directly with numpy, and step 5 checks it against a hand-worked example.
- Criterion 4 is b > 2 × SE(b), a fixed multiplier, not a t critical value. The paired formula from the November study is not used.
- If SE(b) cannot be computed (fewer than 2 weeks, or one group empty), the window is INCONCLUSIVE.
- Criterion 4 shows the difference is above zero. Criterion 3 sets the size. Together they do not prove the true difference exceeds 0.10R, and the report must say so.
- Drawdown: the peak-to-trough fall of cumulative net R, in exit-time order. Ties are broken by entry time, then symbol. The baseline is all trades in the window.

### Descriptive only, never used for the decision

- ACCEPT versus ALL, the direct form of the question
- Weeks with data per group, and the largest share of trades in one week
- A 4-week block bootstrap of the difference
- Sensitivities: tick-rounded stop, entry bar included, one continuous timeline with run-through exits, published per-symbol maintenance rates
- `majors_mutex` with the simulated book (§6.6)
- SHORT with close below versus above 4h EMA20; mirrored for LONG
- `PASS_A` vs `PASS_B`; `WAIT` vs `NO_TRADE`; each primary reason; each symbol; each side
- Results without the best symbol
- One max-2-positions portfolio run
- WAIT suggested limits: whether price touched the limit in the 1h bar opening at D, which covers [D, D+1h), the 60-minute TTL. The entry-bar skip applies only to the main simulator, not to this check. Ambiguous bars are reported, and a touch is not counted as a fill.
- Win rate, median R, and total R of rejected winners
- Exclusions by month, symbol and reason; trade count and time in market per group

## 8. Step 5: check the tool before reading results

Every check must pass before step 6. A failure stops the work and is reported.

1. The golden fixture still returns `NO_TRADE` with `flat`, then `structure_counter`, on the pinned SHA after #550.
2. Fetched 1h bars and funding equal the stored rows on the overlap. Done in §5.4; repeat if the files are rebuilt.
3. Recompute versus stored, on 2026-09-29 to 2026-11-09:
   - Compare every stored timestamp, FLAT included, on action, confidence, regime and `invalidation_price`. DB R is the recompute and DB S the stored rows.
   - Stored duplicate timestamps (BTC 3, ETH 4, SOL 1, BNB 1) are outside the pass/fail gate, because no stored row is canonical: `load_analysis_available_at` has no tie-break. List every stored variant next to the recomputed row.
   - Mismatches may be explained only by the 6 market-safety rows, or by the 1d bar chosen for a 4h bar that spans 00:00 UTC. Each needs evidence:
     - a safety row's stored thesis contains "Market safety veto";
     - for a 1d-choice row, recomputing with the other 1d bar reproduces the stored row.
   - Any other mismatch stops the work. Report the count per symbol.
   - Amendment (owner-approved 2026-12-22, after the step 5 run and before any outcome): three more classes count as explained, each only when a named computation reproduces the stored row exactly. W: analyze_mtf with the 4h ema_200 missing (all indicators present today). W_htf: analyze_mtf with the 1d bar's ema_200 missing. S: analyze_snapshot, for rows written before production turned on the 1d filter. See §13.
4. The simulator matches the stored `assist_track` exits on this DB copy: bar, price and gross R. Cohort `core7_4h_v2` must also match on net R with funding. The older cost model of cohort v1 is reported separately.
5. Look-ahead perturbation:
   - Change every bar after D (symbol, BTC and 1d) and the entry bar's high, low and close.
   - Inputs, verdict, grade, reasons and suggested limit must not change.
   - Changing bars after time t must not change any exit decision made at or before t.
6. Zero `cannot_assess` or `missing_input` from the adapter, the stub or the card (§6.7). Every input built for a card has `now_ms` = D.
7. The stub makes no network call. Run with network access blocked.
8. The CR1 code reproduces a hand-worked example (§7).
9. Every file:line cite in this note is re-pinned against the SHA pinned after #550.

## 9. Steps 6 and 7: run and report

- One decision run: A, then B only if A passes. No threshold, date, symbol or criterion changes after seeing a result.
- A crash or proven bug needs a written reason and owner approval before a rerun.
- If A fails, report that and stop. Do not run B.
- Report PASS, FAIL or INCONCLUSIVE, with n, mean R for ACCEPT and REJECT, standard error, drawdown, exclusions and caveats. The report goes in `docs/research/`.
- FAIL or INCONCLUSIVE: the evaluator stays display-only.

## 10. Hard rules

- `JARVISE_LIVE_TRADING=false`. VPS `.env` untouched. No change to entry buttons.
- Unchanged: floors 0.55/0.70, analyzer formula, 1.5x ATR stop, `flat_exit`, `same_side_hold`, universe, evaluator thresholds.
- The scratch scripts and scratch DBs stay outside `src/`, `tests/` and `data/`. Never write the original DB or the VPS ledger.
- Public endpoints only. No API key, no signed request.

## 11. Conflicts and corrections

From Claude's audit of revision 1:

| # | Revision 1 said | Code | Fixed in |
| --- | --- | --- | --- |
| 1 | Stop is "1.5x ATR" | The analysis `invalidation_price` (`signals.py:473`), set from the 4h close | §7 Stop |
| 2 | Silent on the entry bar | `track.py` starts the path after the entry bar | §7 Path |
| 3 | "Breakeven at +0.5R" | Entry ± 20 bps (`profit_lock.py:15-16`) | §7 Exits |
| 4 | `majors_mutex` "depends on the open book" | All 7 symbols are majors, 1 per side; `account_snapshot` is required (`bundle.py:152`) | §6.6 |
| 5 | Implied the analyzer regime matters | FLAT reads the bundle `adx_4h` (`evaluator.py:556-558`) | §6.3 |
| 6 | Signal counts by month from the DB | Stored analysis starts 2026-09-29 | §5.2 |
| 7 | Golden fixture in window C | It is a test fixture | §7 Disclosures |

From Codex's challenge of revision 2:

| ID | Finding | Fixed in |
| --- | --- | --- |
| B1 | `replay_range` defaults differ from production: MTF off, no safety overlay, different 1d timing | §3, §6.2, §8.3 |
| B2 | Stored and recomputed analysis could mix; stored rows have duplicate timestamps | §6.2, §8.3 |
| B3 | Maintenance rate needs the signed `leverageBracket`; `build_main_inputs` reads live balance and positions | §6.3, §6.4 |
| M1 | Bar history length and cut not pinned to the reviewer job | §6.1, §8.5 |
| M2 | Substitute effects stated too narrowly; `size_signal` returning None undefined | §6.3, §6.5 |
| M3 | Trades near a window end | §7 Windows, §12 |
| M4 | Stop rounding, trail order, funding and net R not fully specified; the November tool checks used another DB copy | §7 Exits, §8.4 |
| M5 | SE method and drawdown not defined | §7 Pass criteria |
| N1 | Revision 2 said every series had no gaps; `analysis_output` has gaps and duplicates; window B has partial 1h; short hashes | §5.1, §5.2, §5.4 |
| N2 | `missing_input` has more causes than `account_snapshot` | §6.7, §8.6 |

From the Tier 1b re-check of revision 3:

| ID | Finding | Fixed in |
| --- | --- | --- |
| R-B1 | Stub returns did not match the parsers (balance, brackets, book ticker, `position_risk`, filters) | §6.3 table |
| R-B2 | `now_ms` not pinned to D, so every historical card would be stale | §6.3, §8.6 |
| R-M1 | "No public source" was too strong; a public web page lists current tiers | §6.4 |
| R-M2 | CR1 lacked the intercept, the finite-sample factor and the week definition | §7 Pass criteria |
| R-M3 | An empty `account_snapshot` must be a mapping | §6.3 card |
| R-N1 | Cite errors. Codex checked and found the cites correct on both `main` and #550 (`evaluator.py` and `evaluator_inputs.py` exist on `main`; `catalog.py:2067-2068` is right). Cites are re-pinned in step 5 anyway. | §2 note, §8.9 |
| R-N2 | Which stored duplicate row is compared | §8.3 |
| R-N3 | Which candles feed the analyzer | §6.2 Candles |
| R-W | The window-end rule; both reviewers prefer the cut | §7 Trades and Windows; Claude's recommendation changed to the cut |

From Codex's re-check of revision 3 (items already fixed in 3.1 are not repeated):

| ID | Finding | Fixed in |
| --- | --- | --- |
| C-B1 | Call order: `build_main_inputs` needs the finished bundle; `size_signal` returns a dataclass, not the sizing mapping | §6.3 call order |
| C-B2 | `card.as_of_ms` and `now_ms` both D | §6.3 |
| C-M1 | The HTF env name is `JARVISE_ANALYZE_HTF`, not `_HTF_TF`; the VPS value is `1d` | §3 |
| C-M2 | Trail levels for both sides | §7 Exits |
| C-M3 | What happens when SE cannot be computed | §7 Pass criteria |
| C-M4 | The WAIT touch check uses the bar opening at D | §7 Descriptive |
| C-M5 | Every explained mismatch needs evidence | §8.3 |

## 12. Owner decisions

Answered 2026-12-22:

- [x] Data: option (a), fetch 1h spot klines and funding into a scratch copy.
- [x] `majors_mutex`: empty book in the decision cell, simulated book as descriptive.
- [x] Entry-bar skip kept for `track.py` parity.
- [x] Windows A, B and C.
- [x] Pass criteria 1 to 5.

Answered 2026-12-22 (second set):

- [x] Maintenance-rate proxy: a flat 0.05, with the published per-symbol first-tier rates as a sensitivity (§6.4). Recommended.
- [x] Window end: each window has its own timeline, and trades not closed by the window end are excluded. One continuous timeline is a sensitivity (§7). Recommended.

## 13. Step 5 result (2026-12-22, pinned `main` `edf5624a`)

All nine checks in §8 passed. The scripts and data are in Claude's working folder outside the repo (owner-approved), with a SHA256SUMS file.

| Check | Result |
| --- | --- |
| 1 Golden fixture | NO_TRADE, flat then structure_counter |
| 2 Fetched data | Rebuilt by §5.4: 14/14 file hashes equal; 7,391/7,391 1h bars and 825/825 funding settlements equal; filters hash 489c380b… equal |
| 3 Recompute vs stored | 1,326/1,326 stored rows reproduced exactly: match 1,235, safety veto 5 (veto transform reproduced), W 38, W_htf 4 (duplicate-timestamp variants only), S 44, unexplained 0. After the last S bar (2026-10-15 04:00), 0 of 1,038 single rows differ. Evidence file sha256 0fc66790614c2f3efc29e10651e78f07bf1e867fe305af9eecaa4e55dadc1fec |
| 4 Simulator parity | core7_4h_v2 8/8 on exit bar, price, gross R and net R with funding; v1 7/7 on bar, price and gross R (older cost model, net R differs as expected). Cross-check against production resolve_open_tracks on 2,199 synthetic trades from both sides: 2,198/2,198 closed trades equal, 1 open in both |
| 5 Look-ahead | Evaluator: 0 of 240 samples changed when every bar after D and the entry bar's high, low and close were perturbed; positive control (past bars perturbed) changed 30/30. Analyzer (check 5b, added after Codex review): the real recompute was rerun on copies where every 4h and 1d bar closing after a cutoff T was changed (1d ema_200 set to NULL, which changed the regime of every cutoff 1d bar); at 4 mid-day cutoffs, 0 rows closed by T changed (6,783 / 18,074 / 27,587 / 44,716 rows). Control: changing only the last 1d bar closed by T changed 126/126 rows that read it and 0 earlier rows. Simulator: 0 violations in 1,466 cases |
| 6 Tool errors | 18,275 signals evaluated, 0 cannot_assess, 0 missing_input, now_ms = D for all. Excluded: stop on wrong side 18, no entry bar 4, size_failed 0 |
| 7 Network | 0 attempts with sockets blocked |
| 8 CR1 | Hand example (7 trades, 3 weeks): a = −3/8, b = 29/24, SE(b) = 0.628842; the code matches to 1e-12. Inputs are now copied to lists once, a length mismatch raises, and N <= K returns no SE (Codex review). |
| 9 Cites | 28 unchanged; 3 re-pinned (task step 2) |

Codex reviewed the step 5 folder read-only on 2026-12-22 (REQUEST CHANGES on 4 points). The points were fixed before step 6 and Codex then approved. No outcome was read.
