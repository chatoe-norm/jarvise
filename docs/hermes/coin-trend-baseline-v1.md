# Coin-trend baseline v1

baseline_version: coin-trend-baseline-v1
pinned_file: src/jarvise_trader/coin_trend_gates.py
pinned_commit: 86eb8670e28f34782d0efe28d222a00acf08f14c
pinned_commit_short: 86eb867
sha256: cb78f62a04178b0af464b0f33dc20c0cb28207c850902ce877c44b512dfce261
pinned_date: 2026-12-08

This note pins the G0–G5 baseline used by the S4 offline evaluation. The behaviour pin is `src/jarvise_trader/coin_trend_gates.py` together with what it imports (`indicators.py`, `structure.py`) and the `COIN_TREND_*` catalog defaults, checked by the golden cases under `tests/fixtures/coin_trend_baseline_v1/`. The sha256 is the authoritative pin. It is the hash of `coin_trend_gates.py` after CRLF bytes are replaced with LF. `pinned_commit` is informational.

## Purpose

Baseline v1 is the behaviour of `coin_trend_gates.py` plus what it imports (`indicators.py`, `structure.py`) and the `COIN_TREND_*` catalog defaults `gate_config` reads. It is not the full G0–G5 rule set from the historical planning notes. G5 (a BTC 5m filter, a funding and settlement window, and an event calendar) is outside v1. A later version has to add the code and a new golden set before those checks exist.

`hermes-coin-trend-plan-draft.md` is historical only. Do not cite it as the baseline.

The golden calls `evaluate_cards`. It does not place orders, write the ledger, or read a market feed. Live trading stays off.

## Gate map

Lines are the pinned file. `In v1` means the check is part of this baseline. A log-only row is computed for the shadow log and leaves `passed` unchanged. An absent row has no code in this file. `sha only` means the check is in the pinned file but no golden case exercises it, so only the sha256 pin guards it.

| Gate | Symbol | Line | Kind | In v1 |
| --- | --- | --- | --- | --- |
| G0 card shape | `insufficient_bars` | 136 | pass/fail | yes |
| G0 card shape | `bad_side` | 137 | pass/fail | yes |
| G0 card shape | `bad_card` | 138 | pass/fail | yes |
| G0 block set | `_GATE_BLOCK` | 140 | pass/fail codes | yes |
| G0 pass set | `_PASS_BLOCK` | 156 | pass/fail, adds `mutex_majors` | yes |
| G0 invalid bar marker | `bad_bar` | 45 | docstring, not a verdict code | no |
| G0 invalid bar marker | `bad_bar` | 915 | log emission in `_metric_ohlc`, not a verdict code | no |
| G0 closed 4h bars | `closed_before` | 729 | loader, pinned by sha only | sha only |
| G0 closed 4h bars | `load_4h_ohlc` | 742 | loader | yes |
| G0 card expiry and time window | `—` | — | absent | no |
| G1 ADX band and DI | `regime_codes` | 435 | pass/fail | yes |
| G1 swing structure | `structure_label` | 461 | pass/fail | yes |
| G1 swing structure | `structure_codes` | 478 | pass/fail | yes |
| G1 EMA and slope | `_ema_read` | 1478 | log-only, pinned output | yes |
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

`evaluate_cards` does not call `closed_before`. The loader does. The golden does not exercise `closed_before`. `tests/coin_trend_gates` covers it, and the row stays pinned by sha only. The golden passes bars that are already closed. `bad_bar` is a null reason on the shadow log. The gate map names both the docstring and the emission in `_metric_ohlc`. It is not in `_GATE_BLOCK`, so it is not a pass/fail code. `symbol_open` needs only the open book. Only `risk_cap` needs `loss_at_stop` and a wallet. This baseline feeds neither, so `evaluate_cards` has no risk number. Its occupancy argument is `opens`: pairs of symbol and side. That is separate from `OpenBook`.

`_PASS_BLOCK` is the gate block plus `mutex_majors`. A card can carry `reprice_keep_original`, `reprice_allowed`, or `reprice_leverage_capped` and still pass. `reprice_stop_invalid` is in the gate block, so that card fails and is not eligible for a mutex slot.

## Verdict fields

`codes` is the ordered tag list. Regime comes first, then structure, then one S/R code, then a reprice code when a prior card exists or the stop is on the wrong side of entry, then a mutex code when the symbol is a major and the card is still eligible.

`passed` is true when no code is in `_PASS_BLOCK`.

`score` is the weighted sum. The weights are `COIN_TREND_SCORE_W_ADX`, `COIN_TREND_SCORE_W_DI`, `COIN_TREND_SCORE_W_STRUCTURE`, and `COIN_TREND_SCORE_W_SR` in the settings table. ADX contributes only in the trend band. DI contributes only when it agrees with the side. Structure contributes only for `HH+HL` on a long or `LH+LL` on a short. S/R contributes only for `sr_ok` and `sr_break_retest_ok`. The DI term uses `min(abs(+DI − −DI), 100)`. On valid OHLC that spread does not exceed 100, because each bar's +DM and −DM are at most that bar's true range and the Wilder smooth keeps the inequality. A spread above 100 is not reachable through `evaluate_cards`, so removing the cap does not change a golden. The cap is pinned by sha only.

`gated_stop` and `gated_leverage` are the stop and leverage an enforce mode would send. Relative to the prior card, leverage is never above the prior leverage, and a stop is never wider than the prior stop. With no prior card, the card's own stop and leverage are kept when the stop is on the protecting side of entry. A stop equal to the entry is not on that side.

`adx`, `plus_di`, and `minus_di` are the last bar only. A missing sample stays null. An older ADX sample is not reused. The golden shows that with a zero true-range last bar and `COIN_TREND_ADX_PERIOD` at its catalog minimum: the newest ADX is missing, an older ADX exists, and the verdict is `insufficient_bars`.

`atr` is the last bar only. A missing newest ATR with an older finite ATR is not reachable through `evaluate_cards` on valid OHLC. Once Wilder ATR has seeded, it stays finite through the last bar. That no-reuse rule is pinned by sha only.

`structure` is `HH+HL`, `LH+LL`, `mixed`, or `missing`.

`sr_level` is the locked or unlocked level. It is null when `sr_ok` has nothing in the buffer, and when the code is `sr_unavailable`.

`ema50` and `ema_slope` are not a gate. They are pinned as logged output: the golden compares `ema50` and `ema_slope` exactly. `ema_slope` is `up`, `down`, `flat`, or null. The logged EMA may reuse an older finite sample (`_ema_read`).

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
| `reprice_allowed` | The gain is at or above the minimum. An equal or tighter stop distance keeps the proposed stop. Leverage at or below the prior leverage is kept |
| `reprice_leverage_capped` | The gain is at or above the minimum, and a higher leverage stays at the prior leverage |
| `reprice_stop_invalid` | The stop that would be sent is on the wrong side of entry, including a stop equal to the entry |

Exactly the skip floor is gray. Exactly the trend minimum is a trend. Equal +DI and −DI is not aligned with either side.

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

The rows are literal data. They were quantized to four decimal places from `build_series` in `tests/jarvise_trader_s4/test_baseline_v1_golden.py`. There is no RNG and no market print. Gate thresholds stay in the settings table. The series shapes live in `build_series`; this note does not copy the recipe.

Every full series has `bar_limit` bars under the default `GateConfig`. `short_series` is ten flat bars, shorter than the ADX warm-up, so the last bar has no ADX. `adx_end_hole` is the same length as `strong_up`, with the last bar collapsed onto the previous close so its true range is zero.

A case file `case_<id>.json` has:

- `illustrates`: codes this case must contain.
- `why`: the rule the case is for.
- `settings`: catalog env names (`HERMES_COIN_TREND_...`). An empty object is the catalog default. Values are strings, the same way the loader reads an env mapping. The test rejects a key that is not in the catalog env set.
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
| `case_adx_end_hole` | `COIN_TREND_ADX_PERIOD` at 1 and a zero true-range last bar; the newest ADX is missing and an older sample is not reused |
| `case_bad_side` | side `flat` |
| `case_bad_card` | side is a number, so the card raises |
| `case_adx_skip` | flat bars, ADX below the skip floor |
| `case_adx_exact_skip_floor` | flat ADX 0 with the skip floor set to 0, so the band is gray |
| `case_adx_exact_trend_min` | flat ADX 0 with both ADX thresholds at 0, so the band is a trend |
| `case_adx_gray` | the step cycle, ADX in the gray band, catalog settings |
| `case_di_equal` | flat bars, +DI equals −DI, so a long is `di_against` |
| `case_di_against` | long on `strong_down` |
| `case_structure_against` | long on `down_structure` (`LH+LL`) |
| `case_structure_missing` | long on `strong_up` |
| `case_short_at_support` | short entry is the low at `count-6` on `down_structure` |
| `case_long_at_resistance` | long entry is the high at `count-10` on `up_structure` |
| `case_sr_ok` | short on `down_structure` with the entry above the swing lows |
| `case_sr_break_retest_ok` | short entry at the broken support, retest holds below |
| `case_sr_unavailable` | ATR period at the catalog maximum |
| `case_sr_buffer_edge` | short entry just outside the default S/R buffer |
| `case_sr_buffer_wider` | the same entry with `COIN_TREND_SR_BUFFER_ATR` at 1.0, inside the wider buffer |
| `case_reprice_keep_original` | prior score above the card, prior stop and leverage kept |
| `case_reprice_exact_gain` | prior score 0 and the minimum set to this card's score, so the gain sits on the threshold and the reprice is taken |
| `case_reprice_equal_leverage` | the proposed leverage equals the prior leverage and is kept |
| `case_reprice_equal_stop` | the proposed stop and the prior stop are the same distance from entry; the proposed stop is kept |
| `case_reprice_prior_score_missing` | a prior stop and leverage with no prior score stays on the original |
| `case_reprice_allowed` | tighter stop and lower leverage taken |
| `case_reprice_leverage_capped` | tighter stop taken, higher leverage refused |
| `case_reprice_stop_invalid` | long stop above the entry, no prior |
| `case_reprice_stop_invalid_prior` | a prior card exists, the gain clears, and the stop that would be sent is still on the wrong side |
| `case_stop_equals_entry` | long stop equal to the entry, no prior |
| `case_passed_all` | `up_structure` long passes every gate |
| `case_mutex_by_score` | higher score wins over higher confidence |
| `case_mutex_by_confidence` | equal scores, higher confidence wins |
| `case_mutex_by_symbol` | equal score and confidence, `ADAUSDT` before `XRPUSDT` |
| `case_mutex_input_order` | equal score, confidence, and symbol; earlier card wins |
| `case_mutex_open` | an open ETH long already fills the slot |
| `case_non_major` | a LINK long is not a major, and an open LINK long does not fill the majors slot |
| `case_open_deduped` | the same ETH long open listed twice still uses one slot when two slots are allowed |
| `case_long_and_short` | BTC long and BTC short both pass |

Mutex sort is higher score, then higher confidence, then symbol A–Z. The sort is stable. When score, confidence, and symbol all tie, the earlier card in `evaluate_cards` keeps the slot. Reversing any other case leaves each card's verdict unchanged. Reversing `case_mutex_input_order` swaps `mutex_ok` and `mutex_majors`, and with them `passed`.

Run the pin from the repo root:

```bash
scripts/check.sh tests/jarvise_trader_s4 tests/coin_trend_gates
```

That runs format, ruff, mypy, and both test trees. The golden file alone is `tests/jarvise_trader_s4/test_baseline_v1_golden.py`.

## Version changes

v1 is the behaviour of `coin_trend_gates.py` plus what it imports (`indicators.py`, `structure.py`) and the `COIN_TREND_*` catalog defaults. Any change that alters a golden output, in any of those files or in a `COIN_TREND_*` catalog default, moves the pin to `coin-trend-baseline-v2`: a new note, a new fixtures directory, a changelog entry, and reviewer confirmation. The test fails while the v1 sha256 and the v1 expected verdicts still describe the old output. Do not add sha pins for the other files. The sha256 line in this note is only `coin_trend_gates.py`.

The sha256 is the authoritative pin. Compute it after replacing CRLF with LF. `pinned_commit` is informational. The test checks only its format: 40 lowercase hex characters, a short hex prefix of at least 7, and that the full value starts with the short one. It does not resolve the commit. Refresh that commit in a follow-up: the commit that edits the file cannot name itself, and a squash merge rewrites it.

A change that leaves every golden verdict the same keeps this version. Refresh the sha256 and add a changelog line. Do not copy the old hash forward. Also refresh the gate-map line numbers. The test checks that each symbol still appears on its stated line, and the sha256 failure message names that refresh.

The later S4 offline report (E3) must print `baseline_version` and this sha256 in its header on every run. This note does not add that report.

## Changelog

### coin-trend-baseline-v1 — 2026-12-08

First pin. `src/jarvise_trader/coin_trend_gates.py` at `86eb8670e28f34782d0efe28d222a00acf08f14c`. Synthetic series, one golden per verdict code, and `tests/jarvise_trader_s4/test_baseline_v1_golden.py`. G5 is outside this version.

Same code pin, same day. Boundary cases added for the ADX skip floor, the ADX trend minimum, equal DI, reprice equality, a missing prior score, an invalid stop with a prior card, a stop equal to entry, a non-major name, a repeated open, and the S/R buffer. `closed_before`, a missing newest ATR, and the DI spread cap above 100 are pinned by sha only.
