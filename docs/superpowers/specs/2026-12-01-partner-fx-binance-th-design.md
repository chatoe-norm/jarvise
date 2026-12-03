# Partner deposit FX from Binance TH (2026-12-01)

## Goal

Partner Mini App deposit quotes use the live Binance TH `USDTTHB` **ask**, plus an optional owner spread (`JARVISE_PARTNER_FX_SPREAD_BPS`, default 0). If the market call fails, fall back to `JARVISE_PARTNER_THB_PER_USDT` (env). The QR amount and the admin-recorded USDT quote stay aligned via a short-lived HMAC quote token.

## Decision

1. Fetch `GET https://api.binance.th/api/v1/ticker/bookTicker?symbol=USDTTHB` with a 3s timeout.
2. Accept only a matching symbol and a finite ask with `20 <= rate <= 80`.
3. On any failure, return env rate with source `env`. Do **not** keep a last-known market value across failures.
4. Cache success 30s and failure 15s (in-process).
5. Card deposit gate mints a 10-minute, single-use HMAC quote (`v2|partner_id|base_rate|source|spread_bps|expires|quote_id`) keyed from the partner web key under a dedicated HKDF label. If the key cannot be read, the card still shows the rate without a token.
6. `POST /deposit` optional `quote_token`: valid and unused → locked rate; missing/expired/tampered/other partner/already used → current resolve and flag the admin Telegram line. Never reject the deposit for a bad quote. Never accept a client-supplied raw rate.

## Rejected options

- **Submit-time rate only:** the QR could show one THB amount while the ledger USDT (THB÷rate) differs if the market moved between scan and submit.
- **DB-stored quote row at mint time:** a write on every card load for a short-lived UI lock. Instead the token stays stateless and only the `quote_id` actually used is stored on the request (migration 44), which is enough to make tokens single-use.

## Surfaces

- `/api/partner/meta`: `thb_per_usdt`, `base_thb_per_usdt`, `spread_bps`, `source`
- `/api/partner/me` deposit gate: rate, base rate, spread, source, `max_deposit_thb`, `expires_at_ms`, `ttl_ms`, `server_now_ms`, `quote_token`
- Deposit admin Telegram: rate, source, market + spread, env / requote warnings
- `_send_pending`: the stored FX record (migration 44); older rows fall back to satang ÷ quoted USDT
- Mini App: QR uses the locked rate and only appears for an amount the API accepts (≤2 dp, ≤ max); env label; on expiry hide QR, warn before submit, offer reload; entered THB never auto-changes

## Hard rules

Live off; VPS `.env` owner-edited; PromptPay unchanged; deposit confirm stays Telegram-admin; Hermes untouched.

## Fix round (2026-12-03, PR #434 review)

- **Bounds:** the env fallback must be 20..80, otherwise 36. Quote tokens carry the base rate and spread and are refused when either is out of bounds or the source is not `binance_th`/`env`.
- **Spread:** `JARVISE_PARTNER_FX_SPREAD_BPS` is an integer 0..500 (default 0, above 500 capped, invalid = 0). Final rate = base × (1 + bps/10000), rounded up to 8 dp. The quote, the admin Telegram line, the pending-card resend and the `partner_deposit_fx` log line all show it.
- **Amounts:** `amount_thb` must have at most 2 decimals and be at most ฿10,000,000 (400 `bad_amount_precision` / `above_max_deposit`). Satang and USDT come from the same 2-dp amount; USDT is rounded down to 6 dp.
- **Single-use quotes:** each token has a random `quote_id`. A deposit stores it (unique partial index), so the same token can never lock a rate for a second request, even after a cancel; a reused token is re-quoted and flagged (`requote_reason = used`).
- **Durable record (migration 44):** nullable `partner_request.deposit_fx_rate`, `deposit_fx_base_rate`, `deposit_fx_source`, `deposit_fx_spread_bps`, `deposit_fx_quote_id`, `deposit_fx_quote_expires_at_ms`, `deposit_fx_requoted`, written in the same INSERT as the request.
- **Cache:** one immutable record under a lock with a re-check (one fetch per miss); failures log at warning and always use env; a last-known market rate is never reused.
- **Mini App:** expiry = card arrival time + server remaining time (not the device clock); the success message shows the rate used and says when it was re-quoted; shortcut THB rounds up.
- **Slip first (round 2):** the slip file is written before the request, and the request INSERT carries `slip_relpath`. A slip write failure returns 503 `slip_store_failed` with no request and the quote unused; a refused request removes its slip file. A concurrent second use of a quote hits the unique index and returns 409 `quote_used`.
