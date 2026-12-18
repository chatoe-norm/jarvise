# Market scan and Quick limit entries

**Owner approved 2026-12-18**

Extends the [2026-12-04 Quick live execution design](2026-12-04-quick-live-execution-design.md), especially §0 item 6, §3.4, §5.5, and §9. The proposal keeps `JARVISE_LIVE_TRADING=false` and leaves the VPS `.env` under owner control.

## Scope

Coin Trend (🔎) currently calls `scan_signal_candidates` on tap for the seven `ASSIST_SYMBOLS`. The proposed market view reads a cache refreshed by a background job every 4h. Each market row displays the symbol, trend, 4h analyzer confidence, and 24h quote volume, with a ⚡ Quick button that opens the symbol's Quick screen. Tapping ⚡ does not submit an order. Market rows carry no Main entry, stop, size, or Main buttons.

Main ideas, Main buttons, Main signals, and Main orders remain limited to the seven `ASSIST_SYMBOLS`. The scan list is separate from the owner universe and never writes `universe_membership`. Quick execution requires `quick_exec_universe` to allow the symbol at preview and confirm. Scan membership grants no execution permission. Existing Quick and combined portfolio caps apply.

Use `explore_db_path` and `run_assist_explore` as the precedent for isolated candle and analysis storage. Keep the market-scan cache and Quick scan outcomes separate from Main inputs. Store the snapshot and candle timestamps so the UI can show cache age and withhold actionable previews when required inputs are missing or stale. Opening Coin Trend does not refresh the market scan.

## Scan universe

1. Join the public responses from `GET /fapi/v1/exchangeInfo` and `GET /fapi/v1/ticker/24hr` by symbol.
2. Require `status=TRADING`, `contractType=PERPETUAL`, and `quoteAsset=USDT`. Exclude base assets USDC, FDUSD, TUSD, USDP, DAI, and BUSD.
3. Require at least 200 closed 4h bars per symbol. Apply any existing analyzer warm-up and freshness requirements as well.
4. Select the top N eligible contracts by numeric 24h `quoteVolume` descending. N is configurable from 10 to 100, with a default of 40.

## Score

Use the existing 4h analyzer confidence as the Coin Trend score. Quote volume selects the scan list. The 0.55/0.70 confidence floors and analyzer formula stay unchanged, as do the existing 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.

## Quick screen

The Telegram **หาเหรียญ Quick** scanner evaluates the scan list using closed candles. Its card proposes the limit entry, stop, TP1, TP2, quantity, and leverage. The 4h cache provides trend context. The screen uses fresh closed 15m inputs at evaluation.

| Setting or rule | Default |
| --- | --- |
| Trend | Fresh 4h analyzer action of `long` or `short`, using the existing confidence floors. |
| Pullback | `abs(close − EMA20) ≤ 0.5 × ATR14` on 15m. Close is above EMA20 for longs and below EMA20 for shorts. |
| Momentum | 15m RSI14 from 40 through 60, inclusive. |
| Limit | 15m EMA20 rounded to tick. Refuse if marketable against the current best ask (buy) or bid (sell), including at send. |
| Stop | Limit minus 1.5 × 15m ATR14 for longs, plus 1.5 × 15m ATR14 for shorts. Cap distance from the limit using existing `quick_stop_far_pct`. Apply venue tick and stop guards to the resulting stop. |
| Profit targets | TP1 at 1R for 50% of quantity, TP2 at 2R for the remainder. R is the distance from the rounded entry to the final stop. |
| Sizing | Use `build_bot_plan` with the proposed limit and final stop. Existing risk, margin, and exchange minimums apply. Leverage is at most 5×. |

Log every scan hit under cohort `quick_scan_v1`, including hits the owner never taps. Record the symbol, side, source candle times, screen inputs, and proposed levels so subsequent outcomes can be measured independently of orders.

## Limit order flow

Once enabled, the owner-only **ยืนยันตั้ง limit** tap revalidates the preview, current quote, symbol eligibility, existing Quick execution safety gates, and shared risk admission. An unfilled limit counts as one concurrent trade and reserves its full planned risk until terminal.

1. Send `STOP_MARKET` with explicit quantity, `reduceOnly=true`, and `workingType=MARK_PRICE`. Read back the venue order and verify it is working with the expected identity, side, quantity, and trigger.
2. Send the two `TAKE_PROFIT` orders with explicit quantities and `reduceOnly=true` for the proposed ladder. Verify the protective orders before dispatching the entry. Pre-entry TP placement changes the timing described in the December 4 design §3.4. The sequence requires affirmative testnet evidence that the stop and TPs can coexist while flat and behave safely through zero, partial, and complete fills. Failure or an ambiguous response blocks entry dispatch and goes through Quick reconciliation.
3. Send the entry as `LIMIT` with `timeInForce=GTD`. The `quick_limit_ttl_min` default is 60 minutes, with an 11-minute floor and a 60-minute maximum under the [L-2 amendment](#l-2-amendment-owner-2026-12-18). Round `goodTillDate` up to whole-second precision and ensure it is strictly more than 600 seconds ahead. The venue auto-cancels at GTD expiry and can delay cancellation in extreme conditions. Cleanup follows terminal read-back. [Binance USDⓈ-M New Order](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade#new-order-trade)

The fresh book check can reject a crossing price at dispatch, but the book can move before Binance accepts the order. GTD and post-only GTX are separate time-in-force values. The proposed GTD flow must demonstrate how it satisfies the never-marketable requirement before activation.

The Telegram reply lists every order and its price or trigger price, its confirmed status, and a ❌ cancel button for the working entry. Cancel requests and GTD expiry go through Quick settlement. After the entry remainder is confirmed terminal, the guard removes leftover SL/TP orders and preserves or resizes protection for any remaining filled position. A zero-fill expiry or cancel leaves no Quick SL/TP orders behind. If the SL triggers before a fill or after a partial fill, the guard cancels the working remainder within the PR-4b SLA when the guard is operational. It queries for late fills and protects or closes any residual before declaring the trade settled.

A fill can land before the cancel is confirmed. A guard outage can leave a resting entry after its pre-stop is consumed. The [L-2 amendment](#l-2-amendment-owner-2026-12-18) governs activation and records the owner's acceptance of that residual risk.

The scanner never falls back to a `MARKET` entry. At the owner flip (step G), typed `q SYMBOL` also uses `LIMIT` entries. `MARKET` is reserved for exits and emergency closes.

## L-2 amendment (owner, 2026-12-18)

Binance USDⓈ-M REST offers no venue-linked cancellation of a limit remainder when its pre-stop is consumed. The owner waived venue-backed proof for L-2 for Quick limits. [Binance USDⓈ-M Trade API](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)

Limits may be enabled only when **all** of the following conditions hold, with recorded evidence for each.

1. **(a)** The PR-4b protective guard and its `WORKING_LIMIT` fast lane are deployed and running.
2. **(b)** Every Quick limit uses venue-enforced `GTD` with `quick_limit_ttl_min` ≤ 60.
3. **(c)** The external watchdog alerts on guard heartbeat loss.
4. **(d)** Testnet evidence records pre-stop → partial fill → stop trigger → remainder cancel → late-fill protect-or-close within the PR-4b SLA.
5. **(e)** L-1, L-3, D-3, and D-4 still hold unchanged.
6. **(f)** The first live stage runs at the reduced §5.5 stage risk.

The owner accepts the residual race of a remainder fill during a guard outage longer than the SLA.

## Flags

| Setting | Default and activation |
| --- | --- |
| `JARVISE_ASSIST_MARKET_SCAN` | Off. Gates the 4h cache refresh and market Coin Trend view. |
| `JARVISE_QUICK_SCAN` | Off. Gates the Quick scanner and its card entry points. |
| `quick_entry_types` | `market`. Limit activation requires recorded evidence for every condition in the [L-2 amendment](#l-2-amendment-owner-2026-12-18), including the existing L-1, L-3, D-3, and D-4 gates. The owner explicitly enables limits after the release gates pass. |

## PR order

PR-1, PR-1b, PR-2a through PR-2e, PR-3, PR-4a, and PR-7 are merged. The protective guard (PR-4b), TP ladder (PR-5), and limit core and UX (PR-6a/6b) are pending.

| Step | Scope |
| --- | --- |
| B | Market scan core, isolated cache, and 4h job behind the flag. |
| C | Cached Coin Trend market rows and ⚡ Quick navigation. |
| D | Quick screen, preview cards, and `quick_scan_v1` logging. No order submission. |
| E | PR-4b protective guard. |
| F | PR-6a limit core and PR-6b Telegram limit UX, with the PR-5 TP ladder prerequisite landed before limit activation. |
| Owner flips | Record the evidence required by the L-2 amendment and satisfy the existing §5.5 staged rollout gates before owner-only activation. |
| G | At the owner flip, remove the Quick market entry button and switch typed `q SYMBOL` to `LIMIT` entries. |

## Owner decisions

1. Approved: market rows display-only, top N default 40 (10-100); Main stays on the seven ASSIST_SYMBOLS.
2. Approved: score = existing 4h analyzer confidence; no new formula.
3. Approved: Quick screen defaults as in the table; outcomes measured through cohort quick_scan_v1 before any default change.
4. Approved: quick_limit_ttl_min default 60, floor 11.
5. Approved: at the owner flip (step G), typed `q SYMBOL` also uses LIMIT entries; MARKET stays for exits and emergency closes only.
6. Approved, option ก: L-2 amended as described in the [L-2 amendment](#l-2-amendment-owner-2026-12-18).
