# Partner deposit FX from Binance TH (2026-12-01)

## Goal

Partner Mini App deposit quotes use the live Binance TH `USDTTHB` **ask** (no markup). If the market call fails, fall back to `JARVISE_PARTNER_THB_PER_USDT` (env). The QR amount and the admin-recorded USDT quote stay aligned via a short-lived HMAC quote token.

## Decision

1. Fetch `GET https://api.binance.th/api/v1/ticker/bookTicker?symbol=USDTTHB` with a 3s timeout.
2. Accept only a matching symbol and a finite ask with `20 <= rate <= 80`.
3. On any failure, return env rate with source `env`. Do **not** keep a last-known market value across failures.
4. Cache success 30s and failure 15s (in-process).
5. Card deposit gate mints a 10-minute HMAC quote (`partner_id|rate|source|expires`) keyed from the partner web key under a dedicated HKDF label.
6. `POST /deposit` optional `quote_token`: valid → locked rate; missing/expired/tampered/other partner → current resolve and flag the admin Telegram line. Never reject the deposit for a bad quote. Never accept a client-supplied raw rate.

## Rejected options

- **Submit-time rate only:** the QR could show one THB amount while the ledger USDT (THB÷rate) differs if the market moved between scan and submit.
- **DB-stored quote row:** would need a schema/migration for a short-lived UI lock; HMAC token reuses the existing partner web key without ledger changes.

## Surfaces

- `/api/partner/meta`: `thb_per_usdt` + `source`
- `/api/partner/me` deposit gate: rate, source, `expires_at_ms`, `quote_token`
- Deposit admin Telegram: rate, source, env / requote warnings
- `_send_pending`: effective THB/USDT from satang ÷ quoted USDT
- Mini App: QR uses locked rate; env label; on expiry hide QR and offer reload; submit stays; entered THB never auto-changes

## Hard rules

Live off; VPS `.env` owner-edited; PromptPay unchanged; deposit confirm stays Telegram-admin; Hermes untouched.
