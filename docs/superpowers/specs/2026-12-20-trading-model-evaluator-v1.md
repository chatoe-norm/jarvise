# Trading Model Evaluator v1

Date: 2026-12-20

Status: P0 docs only. This file specifies a future pure module. It changes no behaviour, turns on no flag, edits no `src/` or `tests/` file, and does not block Main or Quick admission.

Owner decisions of 2026-12-20 are locked in this spec:

- **D1.** The evaluator is display/shadow only in P1–P2. Blocking Main admission needs a passed pre-registered replay (P3) plus a separate owner-approved prompt.
- **D2.** Main sizing stays at 95% of available. The 40% margin cap is Quick review only.
- **D3.** Combined open-position display cap Main + Quick `<= 2` is display only. It does not change admission.
- **D4.** Later Quick Menu steps are named in [`2026-12-20-quick-menu-v1.md`](2026-12-20-quick-menu-v1.md). Each named step still needs its own spec before implementation.

`JARVISE_LIVE_TRADING` stays false. `quick_entry_types` stays `market`. Floors 0.55/0.70, the analyzer formula, the Main 1.5× ATR stop, `flat_exit`, `same_side_hold`, the owner-controlled universe, Quick streak 2, and Option B preview parity stay unchanged. The VPS `.env` stays owner-edited only.

Companion code on `origin/main` (`51915d50`):

- [`src/jarvise_review/bundle.py`](../../../src/jarvise_review/bundle.py): `gate_params`, `close_is_stale`, `build_review_bundle`
- [`src/jarvise_review/structure_gate.py`](../../../src/jarvise_review/structure_gate.py): `reachable_r_from_limit`, `wilder_adx`, `swings`
- [`src/jarvise_assist/sizing.py`](../../../src/jarvise_assist/sizing.py): `TARGET_R`, `size_signal`, `shared_leverage_needed`, `assign_shared_leverage`, `round_level_to_tick`, `below_min_notional`, `floor_to_step`
- [`src/jarvise_assist/quick_review_service.py`](../../../src/jarvise_assist/quick_review_service.py): `REVIEW_MARGIN_HARD_BLOCK_PCT`, `REFUSAL_ORDER`, `review_symbol`, `preview_order`
- [`src/jarvise_assist/quick_scan.py`](../../../src/jarvise_assist/quick_scan.py): `screen()`, `_book_check`
- [`src/jarvise_analyze/engine.py`](../../../src/jarvise_analyze/engine.py): analyzer `regime_state` from EMA20/EMA200
- [`src/jarvise_trader/portfolio.py`](../../../src/jarvise_trader/portfolio.py): directional `"uncovered"` pre-check, then `_coverage_gap`
- [`src/jarvise_trader/size.py`](../../../src/jarvise_trader/size.py): `_liquidation_distance`
- [`src/jarvise_trader/regime.py`](../../../src/jarvise_trader/regime.py): `ADX_RANGE` comparison used by `classify_series`
- [`src/jarvise_trader/catalog.py`](../../../src/jarvise_trader/catalog.py): `REVIEWER_*`, `ADX_RANGE`, `STOP_LIQ_*`

## Scope

P0 writes this spec. Later phases implement it. This spec does not add `src/jarvise_review/evaluator.py`.

In scope:

- A pure evaluator that scores one mode-scoped card and returns a display verdict.
- Catalog-keyed thresholds, mark-price chase, and a display-only suggested limit.
- Golden-fixture expected outcome for BTCUSDT SHORT 2026-12-20.
- P1–P4 phasing, including the P2 trial-filter label.

Out of scope:

- Any Main or Quick admission change.
- Edits to `bundle.py`, `quick_review_service.py`, `quick_scan.py`, `quick_live`, schema, flags, env, or catalog.
- Applying the Quick 40% margin cap to Main.
- Merging Main and Quick verdicts for one symbol.
- Putting a suggested limit inside the nine Option B preview fields.
- Adding the two proposed pullback catalog keys. Those keys wait for owner approval in P1.

## Module contract

Future module: `src/jarvise_review/evaluator.py`.

### Purity

The evaluator is a pure function of plain data.

It must not:

- Perform I/O, open SQLite, call the exchange, or read Redis.
- Read the clock. `now_ms` is an input.
- Import `jarvise_assist.quick_review_service` or `jarvise_assist.quick_live`.
- Call `_book_check`, `review_symbol`, `preview_order`, `screen()`, `classify_series`, `assign_shared_leverage`, `shared_leverage_needed`, `_liquidation_distance`, or `_coverage_gap`.
- Read settings or env. The caller resolves every catalog key and passes the numbers.

Allowed pure helpers, if P1 uses them: `close_is_stale`, `reachable_r_from_limit`, `swings`, `floor_to_step`, `below_min_notional`, `round_level_to_tick`, and `TARGET_R`.

### Inputs

Required inputs, all plain data:

| Input | Role |
| --- | --- |
| `mode` | `"main"` or `"quick"`. Any other value fails closed. |
| `bundle` | Output of `build_review_bundle` for the same mode. |
| `analyzer_regime` | Analyzer `regime_state` already computed by the caller. Logged only. Not a veto input. |
| `mark_price` | Chase and location price. |
| `best_bid`, `best_ask` | Non-crossing check. |
| `tick`, `step`, `min_qty`, `min_notional` | Tick rounding and lot floors. |
| `sizing` | Already-computed sizing result for this mode. |
| `available_balance`, `max_leverage` | `Decimal` values, same type as `sizing.py`, for the Main max-leverage notional cap. |
| `maintenance_rate`, `liq_fee_rate` | Fractions used by the liquidation-distance formula. |
| `quick_refusal_codes` | Codes from the market `review_symbol` / `preview_order` preview. Quick only. Empty on Main. Reused unchanged for a limit candidate. |
| `open_counts` | Open-position counts per mode: Main, Quick, and combined. |
| `now_ms` | Evaluation time. |
| `symbol_4h` | Closed 4h rows. The bundle does not carry klines; suggested-limit recheck needs them. |
| `atr_1h` | 1h ATR already computed for the card. |
| `atr_4h` | 4h ATR already computed for the card. Main pullback uses this. |
| `last_4h_close_ms` | Close time of the last closed 4h bar. |
| `last_1h_close_ms` | Close time of the last closed 1h bar. |
| `thresholds` | Catalog numbers listed below. |
| `gtd_ttl_min` | Caller-supplied GTD TTL in minutes, inside the approved 11–60 window. |
| `next_4h_close_ms` | Next 4h close after `now_ms`. |
| `stop_distance` | Mode stop distance already chosen by the card or Quick screen. |
| `fallback_target` | Main: card target from `TARGET_R`. Quick: TP2 from `quick_tp2_r`. |

Missing required input fails closed to `NO_TRADE` with a missing-input reason. The evaluator does not fetch a replacement. A missing `analyzer_regime` is logged as unavailable and does not by itself veto.

### Mode scope

Evaluate one mode at a time. A Main card never reads Quick refusal codes. A Quick card never reads Main one-tap state. The same symbol may have two independent evaluator results, one per mode. Never merge those verdicts.

## Price source

Chase uses `mark_price`. Freshness uses bar close times, not mark.

Inside the evaluator only, mark-price chase replaces the bundle `max_chase` check, which still uses the last 4h close. `bundle.py` stays unchanged in P0–P2. Bundle `computed.chase_r` remains the last-close diagnostic.

Chase in R:

- LONG: `(mark_price - entry) / risk`
- SHORT: `(entry - mark_price) / risk`

`risk` is the mode stop distance. Pass when chase `<= REVIEWER_MAX_CHASE_R`. A negative chase (mark better than entry) passes. A failed mark chase is a location failure and produces `WAIT` when every hard Tier 1 check passed.

Freshness uses `close_is_stale` on both closes:

- `close_is_stale(now_ms, last_4h_close_ms, 4h_ms, REVIEWER_MAX_STALE_BARS)`
- `close_is_stale(now_ms, last_1h_close_ms, 1h_ms, REVIEWER_MAX_STALE_BARS)`

A stale 4h close or a stale 1h close is `NO_TRADE`.

Non-crossing uses `best_bid` / `best_ask` with the same marketable rule as `_book_check`:

- LONG is crossing when `limit >= best_ask`
- SHORT is crossing when `limit <= best_bid`

A crossing suggested limit is rejected. The evaluator does not call `_book_check`. `_book_check` takes a connection and reads Quick config; it is not a pure helper.

## Thresholds

Every numeric gate is a catalog key. The evaluator stores no threshold literals, except the Main 95% available factor already used by `shared_leverage_needed`.

Keys the evaluator reads:

- `REVIEWER_MIN_R_MAIN`
- `REVIEWER_MIN_R_QUICK`
- `REVIEWER_ADX_MIN`
- `REVIEWER_ADX_RISING_MIN_DELTA`
- `REVIEWER_DI_GAP_MIN`
- `REVIEWER_OPPOSING_ZONE_ATR`
- `REVIEWER_STOP_BUFFER_ATR`
- `REVIEWER_TP_BEFORE_EDGE_ATR`
- `REVIEWER_MAX_STALE_BARS`
- `REVIEWER_MAX_CHASE_R`
- `REVIEWER_SWING_FRACTAL_K`
- `REVIEWER_ZONE_LOOKBACK_4H`
- `REVIEWER_ATR_PERIOD`
- `REVIEWER_ADX_PERIOD`
- `REVIEWER_MIN_BARS_4H`
- `REVIEWER_LOCAL_RANGE_BARS`
- `REVIEWER_LOCAL_RANGE_ATR_MULT`
- `REVIEWER_MID_RANGE_PCT_LOW`
- `REVIEWER_MID_RANGE_PCT_HIGH`
- `ADX_RANGE`
- `STOP_LIQ_BUFFER_PCT`
- `STOP_LIQ_BUFFER_ATR_MULT`
- `STOP_LIQ_MIN_TICKS`

`REVIEWER_MAX_CHASE_R` is a mark-price chase input. It belongs to location / `WAIT`, not freshness.

The swing, lookback, ATR, ADX period, and minimum 4h bar keys are required because `reachable_r_from_limit`, `open_air`, and the bundle already take those `gate_params` values. Callers must pass the `gate_params` values. Function defaults that happen to match today's catalog are not a substitute.

`r_min` is `REVIEWER_MIN_R_MAIN` when `mode="main"` and `REVIEWER_MIN_R_QUICK` when `mode="quick"`.

Proposed P1 keys, not in the catalog today, and **owner approval required in P1**:

- `REVIEWER_MAX_PULLBACK_ATR4H_MAIN`, proposed default `2.0`
- `REVIEWER_MAX_PULLBACK_ATR1H_QUICK`, proposed default `1.5`

P0 does not add those keys to `catalog.py`.

## ADX source

The evaluator uses one ADX source: bundle Wilder ADX on the card's 4h klines. Both the FLAT veto and Tier 2 read that source.

FLAT veto: bundle `computed.adx_4h <= ADX_RANGE`. That is the same catalog key and the same `<=` comparison as `regime.classify_series`. The evaluator does not apply the `RANGE_EMA_PCT` distance band, and it does not call `classify_series`.

The analyzer regime is EMA20/EMA200 based. A Main signal implies `trend_up` or `trend_down`. `analyzer_regime` is therefore logged as context only. It is not a veto input.

Tier 2 ADX items read bundle computed values: `adx_4h`, `adx_delta3`, `plus_di`, `minus_di`, `di_gap`.

## Bundle check mapping

`build_review_bundle` emits 12 checks. The evaluator maps every one of them. P2 `tap.py` shows the evaluator verdict as the headline and these 12 checks as detail. One verdict per card.

| Bundle check | Evaluator role |
| --- | --- |
| `adx_min` | Tier 2 trend |
| `adx_rising` | Tier 2 trend |
| `di_gap` | Tier 2 trend |
| `structure` | Structure states `aligned` / `mixed` / `counter` |
| `stop_beyond_swing` | Tier 1 hard veto |
| `majors_mutex` | Tier 1 Main cap |
| `reachable_r` | Location. Failure is `WAIT` |
| `opposing_zone_distance` | Location. Failure is `WAIT` |
| `max_chase` | Location, using mark price. Failure is `WAIT` |
| `not_local_range` | Tier 2 location deduction only; not a WAIT trigger |
| `not_mid_range` | Location. Failure is `WAIT` |
| `btc_check` | Tier 2 context points |

## Structure states

Use the last two confirmed 4h swing highs and swing lows from the bundle, with `REVIEWER_SWING_FRACTAL_K`.

| State | LONG | SHORT | Effect |
| --- | --- | --- | --- |
| `aligned` | HH and HL | LH and LL | No structure veto. Grade A remains possible. |
| `counter` | LH and LL | HH and HL | Tier 1 veto. `NO_TRADE`. |
| `mixed` | any other pair, including a missing second swing | same | Score deduction. No Grade A. Not a veto. |

The golden fixture SHORT with HH+HL is `counter`.

## Tier 1

In P1–P2 every Tier 1 result is display/shadow only. Main one-tap and Quick preview admission stay as they are.

Hard `NO_TRADE` when any of these fail:

1. **Freshness.** Last 4h close or last 1h close is stale under `close_is_stale` and `REVIEWER_MAX_STALE_BARS`.
2. **FLAT.** Bundle `adx_4h <= ADX_RANGE`.
3. **Structure counter.** 4h structure state is `counter`.
4. **Stop beyond swing.** Stop-beyond distance is below `REVIEWER_STOP_BUFFER_ATR * atr_1h`. Missing swing extreme fails closed.
5. **Liquidation buffer.** See below.
6. **Mode caps.** See below. On Main this includes `majors_mutex`.
7. **Order feasibility.** See below.

Location and reachable-R failures are not hard vetoes. They produce `WAIT` when every hard Tier 1 check passed. Location means any of: mark chase above `REVIEWER_MAX_CHASE_R`, opposing-edge distance below `REVIEWER_OPPOSING_ZONE_ATR * atr_1h`, or `not_mid_range` fail. `not_local_range` is a Tier 2 location deduction only and is not a WAIT trigger. Reachable R means bundle or recomputed reachable R below `r_min`.

### Liquidation buffer

The pre-trade estimate exists today only as private `size._liquidation_distance`. `portfolio.coverage_label` first applies a directional `"uncovered"` check, then `_coverage_gap`. The evaluator copies both formulas and does not call those helpers.

Distance from entry to approximate liquidation:

`entry / leverage - entry * maintenance_rate - entry * liq_fee_rate`

LONG liquidation price = `entry - distance`. SHORT liquidation price = `entry + distance`. Missing maintenance rate, liq fee rate, leverage, or a non-positive distance fails closed.

Directional gap, from [`src/jarvise_trader/portfolio.py`](../../../src/jarvise_trader/portfolio.py) lines 484-488:

- LONG: `gap = stop - liquidation`
- SHORT: `gap = liquidation - stop`

A stop beyond liquidation makes `gap <= 0` and fails closed. Absolute gap is not enough.

Then apply the buffer:

- `buffer = max(liquidation * STOP_LIQ_BUFFER_PCT / 100, STOP_LIQ_BUFFER_ATR_MULT * atr_1h)`
- Fail when `gap <= 0`
- When tick is known, fail when `gap <= STOP_LIQ_MIN_TICKS * tick`
- Fail when `gap < buffer`
- When tick is unknown and both buffers are zero, fail closed

### Mode caps

- **Quick.** Honour `REVIEW_MARGIN_HARD_BLOCK_PCT` (40% combined margin after rounding) by consuming the Quick refusal code `margin_hard_block`. Also honour every other blocking Quick refusal code supplied by the caller. Those codes come from the market preview and are reused unchanged for a limit candidate. The evaluator does not recompute the 40% rule and does not import the review service.
- **Main.** Sizing stays at 95% of available through `assign_shared_leverage`. A missing or failed Main sizing result is `NO_TRADE`. The evaluator does not apply the 40% Quick margin cap to Main. A failed bundle `majors_mutex` is a Main Tier 1 cap.
- **Main candidate notional.** For a suggested-limit candidate, `candidate_notional = qty * candidate_entry`. Pass when `candidate_notional <= available_balance * 0.95 * max_leverage`, the same rule as `shared_leverage_needed`. Fail with `margin_cap_exceeded_at_max_lev` when exceeded. Missing `available_balance` or `max_leverage` fails closed.
- **Combined display cap.** If Main open count + Quick open count `>= 2` (already at the cap), record display reason `combined_open_cap`. D3 keeps this display only. It does not change admission, and P1–P2 still cannot block one-tap.

### Order feasibility

Use the supplied sizing quantity. Floor with `floor_to_step`. Fail when `below_min_notional` is true for `min_qty` and `min_notional`. Never raise size to the exchange minimum.

## Tier 2 คุณภาพ

Display only until a passed P3 replay. Weights are **PROVISIONAL**:

| Bucket | Weight | Source |
| --- | --- | --- |
| Trend | 35 | 25 points from bundle `adx_4h`, `adx_delta3`, `di_gap`, and dominant DI vs side. 10 points from `btc_check` context. |
| Structure | 35 | Structure state, stop beyond swing |
| Location | 15 | Mark chase, opposing-zone distance, local range, mid range |
| Payoff room | 15 | Uncapped `room_r`, or `open_air` |

Score is the weighted sum on a 0–100 scale. P1 records the breakdown. P1 does not retune the weights. The numeric score does not change the verdict in P1–P2.

### ADX bands

- Bundle `adx_4h <= ADX_RANGE`: FLAT veto. Trend ADX points are 0.
- Partial band: `ADX_RANGE < adx_4h < REVIEWER_ADX_MIN`. Award partial trend points. This is not a veto and not WAIT.
- Full band: `adx_4h >= REVIEWER_ADX_MIN`. Full ADX points when DI gap and rising rules also hold.
- Rising: `adx_delta3 >= REVIEWER_ADX_RISING_MIN_DELTA`.
- Falling ADX with `adx_4h >= REVIEWER_ADX_MIN`: score deduction only. Never WAIT. `PASS_A` also requires `adx_delta3 >= 0`.

DI gap uses `REVIEWER_DI_GAP_MIN` and requires the dominant DI to match the side.

`btc_check` contributes the 10 context points inside Trend. A failed BTC check reduces those points. It is not a Tier 1 veto and not WAIT.

### Payoff room

**Choice: score uncapped `room_r`.**

Main target is `entry ± TARGET_R * risk` with `TARGET_R = 2`. Quick TP2 uses `quick_tp2_r` (default 2). `reachable_r_from_limit` caps by that target only when `fallback_target` is passed. Target capping therefore limits Main reachable R to `<= 2.0`. A 15-point payoff scale cannot use that capped value.

`room_r` is the uncapped structural room:

- Find the opposing 4h edge the same way as `reachable_r_from_limit`, without applying `fallback_target`.
- Subtract `REVIEWER_TP_BEFORE_EDGE_ATR * atr_1h` from the distance to that edge.
- Divide by the mode risk.

Room state `open_air`:

- Valid 4h klines (`len(symbol_4h) >= REVIEWER_MIN_BARS_4H`) and `atr_1h` present, with no opposing swing inside `REVIEWER_ZONE_LOOKBACK_4H`, set room state to `open_air` and award the full 15 payoff points.
- Missing or invalid klines, or missing `atr_1h`, score 0 payoff points and fail closed.
- The state name is `open_air`.

Reachable R for Tier 1 / WAIT still uses the capped `reachable_r_from_limit` result, with `fallback_target` passed.

### Grade

- `PASS_A`: hard Tier 1 passed, location and reachable R passed, `structure == aligned`, bundle `adx_4h >= REVIEWER_ADX_MIN`, and `adx_delta3 >= 0`.
- `PASS_B`: every other passing card. That includes mixed structure, ADX below `REVIEWER_ADX_MIN`, or negative `adx_delta3`.
- Mixed structure never yields `PASS_A`.
- The numeric score does not change the verdict in P1–P2. Any score floor is decided after P3.

P1 may record the numeric score beside the grade. The grade names stay `PASS_A` and `PASS_B`.

## WAIT and suggested limit

`WAIT` comes only from location or reachable-R failures, and only when every hard Tier 1 check passed.

### Stop distance

Keep the mode's existing distance. Never derive stop distance from a swing.

- Main: the card's `|entry - stop|`, the locked 1.5× ATR stop.
- Quick: `screen()` distance `min(1.5 * ATR15m, far_cap)`.

When a candidate entry moves, recompute the stop from that same distance, then round with `round_level_to_tick(..., kind="stop")`.

### Candidate generator

The generator is a window, not a proof. The opposing-edge set changes as the entry moves, so every candidate is rechecked.

Anchors are 4h swing prices on the entry side inside `REVIEWER_ZONE_LOOKBACK_4H`:

- LONG: swing lows at or below mark
- SHORT: swing highs at or above mark

Each anchor price `p` uses its own opposing edge `edge_p = opposing_edge(side, p)`. Keep `p` when `edge_p` is missing. Otherwise:

- LONG: keep `p` only when `p <= (edge_p - buffer) - r_min * risk`
- SHORT: keep `p` only when `p >= (edge_p + buffer) + r_min * risk`

`buffer` is `REVIEWER_TP_BEFORE_EDGE_ATR * atr_1h`. The later reachable-R recheck still uses the candidate entry.

Skip an anchor when `|mark_price - candidate_entry|` exceeds the mode pullback cap:

- Main: `REVIEWER_MAX_PULLBACK_ATR4H_MAIN * atr_4h` (proposed P1 default 2.0, owner approval required in P1)
- Quick: `REVIEWER_MAX_PULLBACK_ATR1H_QUICK * atr_1h` (proposed P1 default 1.5, owner approval required in P1)

If no in-range anchor remains, the reason is `no_structural_anchor_in_window`.

Anchor priority, used only as a tie-break: nearer swing first, then older swing index.

### Recheck

For each remaining anchor candidate:

1. Round the entry favorably to tick. LONG floors. SHORT ceils.
2. Recompute the stop from `stop_distance` and round with `round_level_to_tick(kind="stop")`.
3. Recompute the target from the rounded entry. Main uses `TARGET_R`. Quick uses `quick_tp2_r`. Round the target with `round_level_to_tick(kind="target")`.
4. Recheck with `reachable_r_from_limit`, passing `fallback_target`, `atr_1h`, and the `gate_params` values `swing_k`, `zone_lookback_4h`, and `tp_before_edge_atr`.
5. Pass the reachable-R check iff the result is `>= r_min`. No epsilon.
6. Recheck `opposing_zone_distance` against `REVIEWER_OPPOSING_ZONE_ATR * atr_1h` at the candidate entry.
7. Recompute `range_pos` at the rounded candidate entry with the bundle `range_low` / `range_high` and `REVIEWER_MID_RANGE_PCT_LOW` / `REVIEWER_MID_RANGE_PCT_HIGH`, using the same rule as bundle `not_mid_range`. Fail the candidate when `range_pos` is missing or inside the mid band.
8. Recheck `stop_beyond_swing` against `REVIEWER_STOP_BUFFER_ATR * atr_1h` using the recomputed stop.
9. Then require `floor_to_step` quantity, `below_min_notional` false, liquidation buffer pass, non-crossing limit, and the mode margin cap.

Pick the passing candidate closest to `mark_price`. If two candidates are equally close, use anchor priority.

### Display block

A passing candidate fills a separate display-only `suggested_limit` object:

- `entry`, `stop`, `target`, `qty`
- `expiry_ms = min(now_ms + gtd_ttl_min * 60_000, next_4h_close_ms)`
- `limit_invalidation_price` = the rounded candidate stop

`gtd_ttl_min` must already sit in the approved 11–60 minute window. The evaluator does not invent a TTL.

`suggested_limit` never enters the nine Option B fields (`entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`). Preview stays `entry_type=MARKET` and `tif=null` while `quick_entry_types=market`.

If no candidate passes, verdict is `NO_TRADE` with one primary reason:

- `no_feasible_limit_window` — the generator window is empty or every in-window candidate fails reachable R, location, mid range, stop-beyond-swing, liquidation, or non-crossing
- `no_structural_anchor_in_window` — no 4h swing anchor sits inside the window, or every anchor is outside the pullback cap
- `margin_cap_exceeded_at_max_lev` — every otherwise passing candidate fails the mode margin cap at max leverage
- `below_min_notional` — every otherwise passing candidate fails lot or notional floors

## Output contract

```text
{
  mode,
  verdict,            # PASS_A | PASS_B | WAIT | NO_TRADE
  reasons,            # up to 3 primary reason codes
  score,              # provisional breakdown: trend, structure, location, payoff, total
  structure_state,    # aligned | mixed | counter
  analyzer_regime,    # logged context only; not a veto
  room_state,         # room_r | open_air | unavailable
  suggested_limit     # object or null
}
```

`suggested_limit` is non-null only on `WAIT` with a passing candidate. `PASS_A`, `PASS_B`, and `NO_TRADE` return `suggested_limit: null`.

Primary reasons use at most three codes, in this order: hard Tier 1, then location / reachable R, then suggested-limit failure. Within hard Tier 1, reasons follow the numbered Tier 1 list: freshness, FLAT, structure counter, stop beyond swing, liquidation, mode caps, order feasibility. Within location: reachable R, opposing zone, mark chase, mid range. Extra diagnostics may sit beside `reasons` and do not increase that cap.

## Golden fixture

Expected outcome is recorded now. P1 freezes the input data. P0 writes no payload.

| Field | Value |
| --- | --- |
| Symbol | BTCUSDT |
| Side | SHORT |
| Date | 2026-12-20 |
| Source id | `aei_20911b529d7b45a3` |
| as_of | 2026-12-20T22:12:35.203+07:00 (`as_of_ms` `1797779555203`) |
| Bundle ADX | 15.955108 |
| Bundle ADX delta | -3.701617 |
| 4h swings | HH+HL |
| Reachable R | -0.055311 |
| Analyzer regime | `trend_down` (context only) |
| Expected verdict | `NO_TRADE` |
| Expected reasons | include FLAT and structure counter, in that order |

The review prints 6 significant digits; 15.95 / -3.70 / -0.055 are truncated quotes.

FLAT fires because bundle ADX `15.95 <= ADX_RANGE 20`. HH+HL on a SHORT is `counter`. A third hard reason may appear. The reasons cap stays 3. Reachable R `-0.055` is below `REVIEWER_MIN_R_MAIN`. Hard Tier 1 already fails, so the fixture is `NO_TRADE`, not `WAIT`.

`analyzer_regime = trend_down` is recorded as context and is not used for the veto. The analyzer regime is EMA20/EMA200 based, and a Main SHORT implies `trend_down`, so a label-based FLAT veto would never fire on this card.

P1 freezes closed 4h and 1h BTCUSDT klines with a fixed `endTime`. Closed bars are immutable. P1 also freezes the card `entry`, `stop`, and `target`. P0 writes no kline payload.

## P2 UX

P2 may show the evaluator line on Main review surfaces (`tap.py`) and on `trend_view.py`. `tap.py` shows the evaluator verdict as the headline and the 12 bundle checks as detail. One verdict per card.

While Main one-tap stays allowed, the line is labelled:

`ตัวกรองทดลอง — ยังไม่ล็อกการเข้าไม้`

That label keeps a `NO_TRADE` or `WAIT` display from reading as a contradicting admission. P2 still does not disable one-tap.

2026-12-23: removed from 🔎 after P3 (#552, window A FAIL). 🔍 on signal cards still shows the evaluator.

## Phasing

| Phase | Work | Admission |
| --- | --- | --- |
| P0 | This spec, plus QM-2..QM-8 names | Unchanged |
| P1 | Pure `evaluator.py` and golden fixture. Shadow log only. Proposed pullback keys need owner approval. | Unchanged |
| P2 | Display-only line in `tap.py` and `trend_view.py`, with the trial-filter label. Headline verdict, 12 checks as detail. | Unchanged. Main one-tap stays allowed. |
| P3 | Pre-registered replay on a copy of `data/analytics/jarvise-vps-ledger-ro.db`. Window, one decision cell, and pass criteria written before running. | Unchanged |
| After P3 | Owner-approved Main block only if P3 passes, and only with a separate prompt. Any score floor is decided after P3. | Unchanged until that prompt |
| P4 | PWA `/quick` after QM-5 | Unchanged by this spec |

P3 works on a DB copy. It never writes the original or the VPS ledger. Research notes stay out of Qdrant `jarvise_doctrine` and out of the paper ledger.

## Unchanged rules

This spec and every later evaluator phase leave these unchanged:

- Live trading off. `JARVISE_LIVE_TRADING=false`.
- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe.
- Quick streak 2.
- `quick_entry_types=market`.
- Option B preview parity, including the nine fields, `tif=null`, and the Quick-only 40% margin block.
- Main 95% available sizing.
- VPS `.env` and secrets.
- `bundle.py` chase source through P2.
- Catalog keys. The two pullback keys stay proposals until owner approval in P1.

## Ship

- Docs-only P0 PR.
- Do not merge until Claude review approves.
- No `src/` or `tests/` change in this PR.
