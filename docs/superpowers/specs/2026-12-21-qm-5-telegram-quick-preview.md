# QM-5 — Telegram read-only Quick review and Option B preview

Date: 2026-12-21

Status: Owner decision 2026-12-21. QM-5 is Telegram, not PWA `/quick`. PWA `/quick` and QM-8 are deferred. This file changes no live flag and does not merge the QM-5 PR.

QM-1 `review_symbol` / `preview_order` already exist and stay unchanged. QM-5 calls those services from Telegram. It places no order, writes no SQLite, and does not edit `quick_live`.

`JARVISE_LIVE_TRADING` stays false. `JARVISE_QUICK_EXECUTE` stays off. `quick_entry_types` stays `market`. The VPS `.env` stays owner-edited only.

## Scope

In scope:

- Telegram entry `qp:` from the Quick menu.
- Owner picks a symbol from the Quick universe / market-scan list, then `LONG` or `SHORT`.
- Read-only review plus the Option B 9-field preview.
- Non-blocking listener worker, fail-closed reads, Thai mobile copy.

Out of scope:

- PWA `/quick` and QM-8 deep-link.
- Order submission, Submit / Confirm / Execute buttons, `quick_live` edits, schema, flags, env.
- Caller `risk_pct` override.
- Changing QM-1 sizing, stops inside the service, or live gates.

## Files

| Path | Role |
| --- | --- |
| `src/jarvise_assist/quick_preview_tg.py` | `qp:` callbacks, background worker, Thai 9-field render. |
| `src/jarvise_assist/listen.py` | Route `qp:` without blocking `xx:` / `ms:`. |
| `src/jarvise_assist/quick.py` | Add the Quick-menu preview button. Existing `qk:` / `qs:` / `qc:` rows stay. |
| `tests/test_quick_preview_tg.py` | Format, refusal, read-only, key-safe, and listener tests. |
| `docs/superpowers/specs/2026-12-21-qm-5-telegram-quick-preview.md` | This spec. |
| `docs/superpowers/specs/2026-12-20-quick-menu-v1.md` | Records the 2026-12-21 owner decision. |

Do not edit `quick_live`, schema, `evaluator.py`, `evaluator_params.py`, `bundle.py`, `trend_view.py`, or Main sizing.

## Telegram entry

Quick menu adds `👁 พรีวิว Quick` with callback `qp:`.

| Callback | Action |
| --- | --- |
| `qp:` | Symbol list: `ASSIST_SYMBOLS`, explore symbols, and fresh `latest_scan` rows. |
| `qp:s:SYMBOL` | `LONG` / `SHORT` picker. |
| `qp:p:SYMBOL:long` or `qp:p:SYMBOL:short` | Review + 9-field preview. |
| `qp:r:SYMBOL:long` or `qp:r:SYMBOL:short` | Refresh the same preview. |

Existing `q <SYMBOL>`, `qk:`, `qs:`, `qc:`, `qg:`, `quick_m1a1`, and Main callbacks stay unchanged.

QM-1 preview needs a caller stop. After the side pick, QM-5 reads the latest stored 4h `atr_14` from the same read-only DB the review service uses for that symbol: main DB for core, `assist-explore.db` for explore, `assist-scan.db` for scan. Every connection is `mode=ro` with `PRAGMA query_only=ON`. QM-5 supplies `stop = mark ∓ 1.5 × ATR`. Entry stays omitted so the service uses mark. If ATR is missing, the service fail-closes as `size_failed`. QM-5 does not pass `risk_pct`. The picker list is capped at 90 symbols.

## Non-blocking worker

PR #521 pattern:

- `answer_fn` runs immediately.
- Exchange and service work runs on a daemon thread.
- The worker opens its own `mode=ro` SQLite connections and its own `build_futures_client()`, closed on exit.
- Every futures client this module builds is tagged `venue="live"` because `FAPI_BASE` is mainnet. A caller-injected reader is not tagged. That tag lets QM-1 fail closed with `venue_mismatch` on a paper or demo ledger.
- The inner worker owns `httpx.Client(timeout=DEFAULT_TIMEOUT_S)` from `jarvise_ingest.http`. Preview is display-only, and `get_json` failures feed the shared Redis circuit breaker used by `watch.py`, so preview must not use a shorter HTTP timeout. `PREVIEW_TIMEOUT_S` protects UX, and worker slots stay bounded.
- The worker never shares the listener SQLite connection or futures client.
- A timeout budget fail-closes the preview. The reserved worker slot stays occupied until the inner thread finishes and closes its client.
- At most `PREVIEW_WORKERS` (2) inner preview threads run at once, including after an outer timeout.
- `xx:` and `ms:` stay on the listener thread and must still run while a `qp:` worker is blocked.

`assert_key_safe()` runs before any signed account read. Failure sends a fail-closed Thai message, performs zero signed account reads, and logs `type(exc).__name__` only.

## Message format

Thai, mobile-readable:

- Symbol, side, decision (`pass` / `fail` / `stale` / `unavailable`), freshness.
- On refusal: `blocks` then `warnings`, each with `reason.text_th` and the raw code. These lines sit above the Option B block.
- Option B fields in this exact order: `entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`.
- Money and quantity strings stay verbatim. No float rounding.
- When a preview dict exists and `tif is None`, `tif` renders as `MARKET`.
- When there is no preview dict, `tif` renders as `—`.
- `None` fields, including `tp1`, `tp2`, and refusal nulls, render as `—`.
- When `sl` is present, one Thai line states that SL is the system assumption of 1.5×ATR 4h from mark and that size is computed from that stop.
- Footer states that QM-5 is a read-only preview and execution is off.

Inline keyboard may include only read-only actions: switch `LONG` / `SHORT`, `🔄 รีเฟรช`, pick another symbol. Zero Submit / Confirm / Execute / Place Order buttons, even when `can_submit=true`.

## Read-only and fail-closed

- Never call `open_db()`.
- Never write SQLite.
- Never place an order or call a trade client.
- Missing DB, unsafe key, unavailable account, or timeout fail closed.
- A missing main DB fails closed before any signed exchange read.
- Preview `can_submit` is informational and never grants execution.

## Unchanged rules

- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe.
- Main assist advice stays on the seven universe symbols.
- Option B preview parity, including the non-relaxing override invariant.
- Quick streak default 2, Quick 40% margin cap, Main 95% sizing.
- `quick_entry_types=market`.
- Live Quick gates, schema, and order paths.
- VPS `.env` and secrets.

## Flags

None. QM-5 adds no env var and no runtime switch.
