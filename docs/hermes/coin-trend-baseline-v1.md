# Coin-trend baseline v1

baseline_version: coin-trend-baseline-v1
pinned_file: src/jarvise_trader/coin_trend_gates.py
pinned_commit: 86eb8670e28f34782d0efe28d222a00acf08f14c
pinned_commit_short: 86eb867
sha256: cb78f62a04178b0af464b0f33dc20c0cb28207c850902ce877c44b512dfce261
pinned_date: 2026-12-08

This note pins the G0–G5 baseline used by the S4 offline evaluation. The pin is the shadow gates in `src/jarvise_trader/coin_trend_gates.py` at the commit above, plus the golden cases under `tests/fixtures/coin_trend_baseline_v1/`. The sha256 is the hash of that file's bytes.

## Purpose

Baseline v1 is only what that file decides. It is not the full G0–G5 rule set from the historical planning notes. G5 (a BTC 5m filter, a funding and settlement window, and an event calendar) is outside v1. A later version has to add the code and a new golden set before those checks exist.

`hermes-coin-trend-plan-draft.md` is historical only. Do not cite it as the baseline.

The golden calls `evaluate_cards`. It does not place orders, write the ledger, or read a market feed. Live trading stays off.

## Gate map

Lines are the pinned file. `In v1` means the check is part of this baseline. A log-only row is computed for the shadow log and leaves `passed` unchanged. An absent row has no code in this file.

| Gate | Symbol | Line | Kind | In v1 |
| --- | --- | --- | --- | --- |
| G0 card shape | `insufficient_bars` | 136 | pass/fail | yes |
| G0 card shape | `bad_side` | 137 | pass/fail | yes |
| G0 card shape | `bad_card` | 138 | pass/fail | yes |
| G0 block set | `_GATE_BLOCK` | 140 | pass/fail codes | yes |
| G0 pass set | `_PASS_BLOCK` | 156 | pass/fail, adds `mutex_majors` | yes |
| G0 invalid bar marker | `bad_bar` | 45 | log null-reason, not a verdict code | no |
| G0 closed 4h bars | `closed_before` | 729 | loader | yes |
| G0 closed 4h bars | `load_4h_ohlc` | 742 | loader | yes |
| G0 card expiry and time window | `—` | — | absent | no |
| G1 ADX band and DI | `regime_codes` | 435 | pass/fail | yes |
| G1 swing structure | `structure_label` | 461 | pass/fail | yes |
| G1 swing structure | `structure_codes` | 478 | pass/fail | yes |
| G1 EMA and slope | `_ema_read` | 1478 | log-only | no |
| G2 4h support and resistance | `sr_verdict` | 533 | pass/fail | yes |
| G2 15m retest and 5m trigger | `—` | — | absent | no |
| G3 structure stop | `_structure_fields` | 1775 | log-only | no |
| G3 target room | `_target_block` | 1834 | log-only | no |
| G3 reprice | `decide_reprice` | 611 | adjust, and pass/fail when the stop is invalid | yes |
| G4 majors mutex | `apply_mutex` | 657 | pass/fail | yes |
| G4 symbol already open | `_symbol_open` | 1992 | log-only | no |
| G4 portfolio risk | `_risk_view` | 1998 | log-only | no |
| G5 BTC 5m, funding window, event calendar | `—` | — | absent | no |
| Entry | `gate_config` | 315 | reads the settings table | yes |
| Entry | `bar_limit` | 347 | closed 4h bars the five gates see | yes |
| Entry | `evaluate_cards` | 687 | verdicts in card order | yes |

`evaluate_cards` does not call `closed_before`. The loader does. The golden passes bars that are already closed. `bad_bar` is a null reason on the shadow log. It is not in `_GATE_BLOCK`, so it is not a pass/fail code. `symbol_open` and `risk_cap` are log fields. They need `loss_at_stop` and a wallet, which this baseline does not feed, so `evaluate_cards` has no risk number. Its occupancy argument is `opens`: pairs of symbol and side. That is separate from `OpenBook`.

`_PASS_BLOCK` is the gate block plus `mutex_majors`. A card can carry `reprice_keep_original`, `reprice_allowed`, or `reprice_leverage_capped` and still pass. `reprice_stop_invalid` is in the gate block, so that card fails and is not eligible for a mutex slot.

## Verdict fields

`codes` is the ordered tag list. Regime comes first, then structure, then one S/R code, then a reprice code when a prior card exists or the stop is on the wrong side of entry, then a mutex code when the symbol is a major and the card is still eligible.

`passed` is true when no code is in `_PASS_BLOCK`.

`score` is the weighted sum. The weights are `COIN_TREND_SCORE_W_ADX`, `COIN_TREND_SCORE_W_DI`, `COIN_TREND_SCORE_W_STRUCTURE`, and `COIN_TREND_SCORE_W_SR` in the settings table. ADX contributes only in the trend band. DI contributes only when it agrees with the side. Structure contributes only for `HH+HL` on a long or `LH+LL` on a short. S/R contributes only for `sr_ok` and `sr_break_retest_ok`.

`gated_stop` and `gated_leverage` are the stop and leverage an enforce mode would send. Leverage never increases. A stop never widens. With no prior card, the card's own stop and leverage are kept when the stop is on the protecting side of entry.

`adx`, `plus_di`, `minus_di`, and `atr` are the last bar only. A missing sample stays null. An older bar is not reused.

`structure` is `HH+HL`, `LH+LL`, `mixed`, or `missing`.

`sr_level` is the locked or unlocked level. It is null when `sr_ok` has nothing in the buffer, and when the code is `sr_unavailable`.

`ema50` and `ema_slope` are recorded on the verdict. They sit outside `passed` and `codes`. `ema_slope` is `up`, `down`, `flat`, or null.

## Verdict codes

The golden covers each of these once at minimum.

| Code | Meaning |
| --- | --- |
| `insufficient_bars` | ADX is missing on the last bar |
| `bad_side` | Side is not long or short |
| `bad_card` | Scoring the card raised |
| `adx_skip` | ADX is below `COIN_TREND_ADX_SKIP_BELOW` |
| `adx_gray` | ADX is at or above the skip floor and below `COIN_TREND_ADX_TREND_MIN` |
| `di_against` | DI alignment is on and +DI/−DI disagree with the side, or a DI sample is missing |
| `structure_against` | Structure is on and the swing pair is not the side's pair |
| `structure_missing` | Structure is on and a swing pair is missing |
| `short_at_support` | Short entry sits in a locked support buffer |
| `long_at_resistance` | Long entry sits in a locked resistance buffer |
| `sr_ok` | No level in the buffer |
| `sr_break_retest_ok` | A level is in the buffer and the latest break has a failed retest |
| `sr_unavailable` | ATR on the last bar is missing |
| `mutex_majors` | The majors slot for that side is full |
| `mutex_ok` | The card takes a free majors slot |
| `reprice_keep_original` | The score gain is below `COIN_TREND_REPRICE_MIN_SCORE_GAIN`, or the prior score is missing |
| `reprice_allowed` | The gain clears the minimum; the stop tightens or stays, and leverage falls or stays |
| `reprice_leverage_capped` | The gain clears the minimum, and a higher leverage stays at the prior leverage |
| `reprice_stop_invalid` | The stop that would be sent is on the wrong side of entry |

Exactly the skip floor is gray. Exactly the trend minimum is a trend.

## Settings

Every key `gate_config` reads is in this table. Defaults, bounds, and units are the catalog values. The test parses this table and fails when a cell drifts.

Shadow logging reads `COIN_TREND_GATES_MODE` before it calls `evaluate_cards`. The golden calls `evaluate_cards` directly, so that key is not in the table.

| Key | Default | Minimum | Maximum | Unit | Gate |
| --- | --- | --- | --- | --- | --- |
| `COIN_TREND_ADX_PERIOD` | 14 | 1 | 500 | bars | G1 ADX warm-up and `bar_limit` |
| `COIN_TREND_ADX_TREND_MIN` | 25.0 | 0.0 | 100.0 | ADX | G1 trend band |
| `COIN_TREND_ADX_SKIP_BELOW` | 20.0 | 0.0 | 100.0 | ADX | G1 skip band |
| `COIN_TREND_REQUIRE_DI_ALIGN` | true | — | — | bool | G1 `di_against` |
| `COIN_TREND_PIVOT_N` | 2 | 1 | 50 | bars | G1 swings, G2 pivots, and `bar_limit` |
| `COIN_TREND_REQUIRE_STRUCTURE` | true | — | — | bool | G1 structure codes |
| `COIN_TREND_ATR_PERIOD` | 14 | 1 | 500 | bars | G2 ATR sample and `bar_limit` |
| `COIN_TREND_EMA_PERIOD` | 50 | 1 | 500 | bars | logged EMA and `bar_limit` |
| `COIN_TREND_EMA_SLOPE_LAG` | 3 | 1 | 500 | bars | logged slope and `bar_limit` |
| `COIN_TREND_SR_BUFFER_ATR` | 0.5 | 0.0 | 20.0 | ATR | G2 buffer |
| `COIN_TREND_SR_LOOKBACK_BARS` | 60 | 1 | 5000 | bars | G2 lookback and `bar_limit` |
| `COIN_TREND_SR_MIN_TOUCHES` | 2 | 1 | 50 | count | G2 cluster size |
| `COIN_TREND_MAJORS` | `BTCUSDT, ETHUSDT, BNBUSDT, SOLUSDT, ADAUSDT, DOGEUSDT, XRPUSDT` | 1 | 50 | comma-separated list | G4 mutex membership |
| `COIN_TREND_MAJORS_MAX_PER_SIDE` | 1 | 1 | 20 | count | G4 slots per side |
| `COIN_TREND_SCORE_W_ADX` | 40.0 | 0.0 | 100.0 | points | score |
| `COIN_TREND_SCORE_W_DI` | 20.0 | 0.0 | 100.0 | points | score |
| `COIN_TREND_SCORE_W_STRUCTURE` | 25.0 | 0.0 | 100.0 | points | score |
| `COIN_TREND_SCORE_W_SR` | 15.0 | 0.0 | 100.0 | points | score |
| `COIN_TREND_REPRICE_MIN_SCORE_GAIN` | 10.0 | 0.0 | 100.0 | points | G3 reprice |
| `COIN_TREND_ATR_AVG_WINDOW` | 50 | 1 | 5000 | bars | log-only ATR ratio |
| `COIN_TREND_RISK_CAP_PCT` | 6.0 | 0.0 | 100.0 | percent | log-only risk cap |
| `COIN_TREND_STRUCT_STOP_ATR_MULT` | 0.75 | 0.0 | 20.0 | ATR | log-only structure stop |
| `COIN_TREND_STRUCT_PIVOT_N_1H` | 3 | 1 | 50 | bars | log-only 1h pivot width |
| `COIN_TREND_TARGET_ROOM_MIN_TOUCHES` | 2 | 1 | 50 | count | log-only target room |
| `COIN_TREND_TARGET_ROOM_R` | 2.0 | 0.0 | 20.0 | R | log-only target room |
| `COIN_TREND_EMA_FAST_PERIOD` | 20 | 1 | 500 | bars | log-only fast EMA |

`COIN_TREND_ATR_AVG_WINDOW` and `COIN_TREND_EMA_FAST_PERIOD` do not change `bar_limit`. The EMA period and the slope lag do, because the logged EMA is read from the same 4h window.

## Golden fixtures

Directory: `tests/fixtures/coin_trend_baseline_v1/`.

`series.json` holds one shared library. `open_ms_start` is 00:00 UTC on 2024-01-01. `step_ms` is one 4h bar, the same width `closed_before` uses. Each series is a list of `[high, low, close]` rows, oldest first. The test rebuilds `open_ms` as start plus index times `step_ms` and passes those bars to `TrendCard`. `evaluate_cards` does not read `open_ms`.

The rows are literal data. They were quantized to four decimal places from the recipe in `build_series` in `tests/jarvise_trader_s4/test_baseline_v1_golden.py`. There is no RNG and no market print. Prices and bar offsets in this section are that recipe. Gate thresholds stay in the settings table.

Every full series has `bar_limit` bars under the default `GateConfig`. `short_series` is ten flat bars, shorter than the ADX warm-up, so the last bar has no ADX.

| Series | Recipe |
| --- | --- |
| `strong_up` | Low starts at 100 and rises by 1. High is 2 above the low. Close is 1 above the low. |
| `strong_down` | High starts at 500 and falls by 1. Low is 2 below the high. Close is 1 below the high. |
| `flat_low_adx` | Every bar is high 101, low 99, close 100. |
| `gray_adx` | Close starts at 100 and repeats +1, +1, +1, −0.9, −0.9. High and low sit 0.2 off the close. |
| `up_structure` | `strong_up`, then a high spike of 30 at `count-20`, a low spike of 30 at `count-16`, a high spike of 40 at `count-10`, and a low spike of 20 at `count-6`. |
| `up_structure_mild` | Same places, with spikes 5, 5, 8, and 3. |
| `down_structure` | `strong_down`, then a high spike of 40 at `count-20`, a low spike of 15 at `count-16`, a high spike of 25 at `count-10`, and a low spike of 30 at `count-6`. |
| `break_retest` | Flat high 102, low 100, close 101. Low at `count-50` is 90. From `count-40` the bars are high 80, low 78, close 79. Bar `count-20` has high 90 and still closes at 79. |
| `short_series` | Ten copies of the flat bar. |

`count` is the length of that series. Spike offsets are from the end so the swings stay inside the S/R lookback and still have bars on the right to confirm.

A case file `case_<id>.json` has:

- `illustrates`: codes this case must contain.
- `why`: the rule the case is for.
- `settings`: catalog env names (`HERMES_COIN_TREND_...`). An empty object is the catalog default. Values are strings, the same way the loader reads an env mapping.
- `opens`: `[symbol, side]` pairs, the `opens` argument of `evaluate_cards`.
- `cards`: `series` plus symbol, side, entry, stop, leverage, confidence, and `prior_stop` / `prior_leverage` / `prior_score` when the case reprices. `case_bad_card` sets `side` to a number so scoring raises.
- `expected`: one verdict per card, in card order.
- `order_sensitive`: set only on `case_mutex_input_order`. See the mutex note below.
- `require_passed`: set on `case_passed_all`.

Floats in `expected` are `round(value, 6)`, half to even. The test rounds the live verdict the same way and then requires equality. Null stays null. `codes`, `passed`, `structure`, `ema_slope`, `symbol`, `side`, and `gated_leverage` are exact.

`case_sr_unavailable` sets `COIN_TREND_ATR_PERIOD` to the catalog maximum. `bar_limit` under that override is longer than the stored series, so the last bar has ADX and no ATR. A valid series that already has `bar_limit` bars under one config also has an ATR sample, because `bar_limit` covers the ATR warm-up. The loader would have fetched that longer window. The golden calls `evaluate_cards` with the bars in the file, which is the missing-ATR path.

`case_adx_skip`, `case_di_against`, `case_structure_against`, and `case_sr_break_retest_ok` turn DI alignment or structure off so the named code is the one that decides. The `why` line on each file says which switch is off and why the series would otherwise carry a second code.

| Case | What it shows |
| --- | --- |
| `case_insufficient_bars` | `short_series` stops at `insufficient_bars` |
| `case_bad_side` | side `flat` |
| `case_bad_card` | side is a number, so the card raises |
| `case_adx_skip` | flat bars, ADX below the skip floor |
| `case_adx_gray` | the step cycle, ADX in the gray band, catalog settings |
| `case_di_against` | long on `strong_down` |
| `case_structure_against` | long on `down_structure` (`LH+LL`) |
| `case_structure_missing` | long on `strong_up` |
| `case_short_at_support` | short entry is the low at `count-6` on `down_structure` |
| `case_long_at_resistance` | long entry is the high at `count-10` on `up_structure` |
| `case_sr_ok` | short on `down_structure` with the entry above the swing lows |
| `case_sr_break_retest_ok` | short entry at the broken support, retest holds below |
| `case_sr_unavailable` | ATR period at the catalog maximum |
| `case_reprice_keep_original` | prior score above the card, prior stop and leverage kept |
| `case_reprice_allowed` | tighter stop and lower leverage taken |
| `case_reprice_leverage_capped` | tighter stop taken, higher leverage refused |
| `case_reprice_stop_invalid` | long stop above the entry, no prior |
| `case_passed_all` | `up_structure` long passes every gate |
| `case_mutex_by_score` | higher score wins over higher confidence |
| `case_mutex_by_confidence` | equal scores, higher confidence wins |
| `case_mutex_by_symbol` | equal score and confidence, `ADAUSDT` before `XRPUSDT` |
| `case_mutex_input_order` | equal score, confidence, and symbol; earlier card wins |
| `case_mutex_open` | an open ETH long already fills the slot |
| `case_long_and_short` | BTC long and BTC short both pass |

Mutex sort is higher score, then higher confidence, then symbol A–Z. The sort is stable. When score, confidence, and symbol all tie, the earlier card in `evaluate_cards` keeps the slot. Reversing any other case leaves each card's verdict unchanged. Reversing `case_mutex_input_order` swaps `mutex_ok` and `mutex_majors`, and with them `passed`.

Run the pin from the repo root:

```bash
scripts/check.sh tests/jarvise_trader_s4 tests/coin_trend_gates
```

That runs format, ruff, mypy, and both test trees. The golden file alone is `tests/jarvise_trader_s4/test_baseline_v1_golden.py`.

## Version changes

A change to `coin_trend_gates.py` that changes a golden output moves the pin to `coin-trend-baseline-v2`: a new note, a new fixtures directory, a changelog entry, and reviewer confirmation. The test fails while the v1 sha256 and the v1 expected verdicts still describe the old file.

A behaviour-neutral change keeps the golden output. Refresh the pinned sha256 and the pinned commit in this note, and add a changelog line. Do not copy the old hash forward.

The S4 offline report prints `baseline_version` and this sha256 in its header on every run.

## Changelog

### coin-trend-baseline-v1 — 2026-12-08

First pin. `src/jarvise_trader/coin_trend_gates.py` at `86eb8670e28f34782d0efe28d222a00acf08f14c`. Synthetic series, one golden per verdict code, and `tests/jarvise_trader_s4/test_baseline_v1_golden.py`. G5 is outside this version.
