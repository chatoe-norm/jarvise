# QM-4 — Quick API contract and integration tests

Date: 2026-12-21

Status: Owner-named QM-4. This file changes no behaviour by itself, turns on no flag, and does not merge the QM-4 PR.

QM-1 `review_symbol` / `preview_order`, QM-2 `load_1h_klines`, and QM-3 `/api/quick/market|review|preview` already exist and stay unchanged. QM-4 adds the exhaustive HTTP contract matrix against those real services. QM-5 PWA and QM-6 execution stay out of this step.

`JARVISE_LIVE_TRADING` stays false. `JARVISE_QUICK_EXECUTE` stays off. `quick_entry_types` stays `market`. The VPS `.env` stays owner-edited only.

## Scope

In scope:

- Contract and integration tests only.
- Real FastAPI `TestClient(app)` against the QM-3 routes.
- Real QM-1 `review_symbol` / `preview_order` and QM-2 `load_1h_klines`.
- Injection only through the QM-3 hooks: `quick_api.reader`, `quick_api.klines_get`, and `JARVISE_DB` / `db_path()`.
- Zero network.
- The contract matrix in this spec.

Out of scope:

- Any edit under `src/`.
- QM-5 PWA `/quick` and QM-6 execution.
- Edits to QM-1, QM-2, or QM-3 modules, schema, flags, env, PWA, Telegram, or VPS.
- Writing SQLite, placing orders, or granting execution authority.
- Reusing the QM-3 fake `review_symbol` / `preview_order` success path.

## Files

| Path | Role |
| --- | --- |
| `docs/superpowers/specs/2026-12-21-qm-4-quick-api-contract-tests.md` | This spec. |
| `tests/test_quick_api_contract.py` | Exhaustive HTTP contract matrix. No network. No `src/` edits. |

Do not edit any file under `src/`, QM-1/QM-2/QM-3 modules, schema, flags, env, PWA, or Telegram.

## Test design

`tests/test_quick_api_contract.py` uses `TestClient(app)`, real `review_symbol` / `preview_order` / `load_1h_klines`, and only the QM-3 hooks. Auth and host helpers may be reused from `tests/test_quick_api.py` where that stays clean.

Seed helpers follow `tests/test_quick_review_service.py` (`FakeReader`, `_db`, `_raise_live_caps`, `_insert_closed_bot_loss`, `_pos`), with two HTTP-specific adaptations:

- The API does not pass `now_ms`, so candles, analysis, account, and the day record must be current wall-clock / current Bangkok day. Copying QM-1 `_NOW` (`2025-12-19`) would fail closed as stale / `day_record_missing`.
- Reader identity uses `review_key_fingerprint` from `jarvise_assist.quick_review_ledger`, not a `quick_live` import.

After `open_db` seeding, close connections and `PRAGMA wal_checkpoint(TRUNCATE)` so the read-only snapshot is stable. Clear the QM-2 kline cache in an autouse fixture.

## Invariants

- Option B 9 fields stay in order: `entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`.
- Money fields `entry` / `sl` / `tp1` / `size` / `margin` are JSON strings, never floats. `tp2` may be null.
- Current market state keeps `entry_type="MARKET"` and `tif=null`.
- `risk_pct` is not applied. Preview with `&risk_pct=1.9` returns the same `size` and `margin` as without it, through the real service.
- Fail-closed service refusals return HTTP 200 with a structured payload and `can_submit=False`. They never return HTTP 500.
- SQLite stays read-only. Review, preview, and market never call `open_db()`. A missing `JARVISE_DB` path creates no `.db`, `-wal`, or `-shm` file.
- On a WAL-mode ledger, `mode=ro` reads may create a 0-byte `-wal` and a 32 KB `-shm` reader lock. Main DB SHA-256, mtime, and `PRAGMA data_version` stay unchanged. A present `-wal` after GET must be 0 bytes. Do not add `immutable=1`; live WAL DBs have concurrent writers.
- On a DELETE-mode ledger, the three GET routes create no `-wal` or `-shm` files and leave main DB SHA-256 unchanged.
- Auth and host stay fail-closed: unset auth → 503; missing or wrong auth → 401; partner public host + valid owner auth → 404.

## Contract matrix

### a) End-to-end Option B

Seed a valid DB and a matching fake reader. Call `/api/quick/preview?symbol=BTCUSDT&side=long&entry=...&stop=...&leverage=5` and the matching review URL.

Assert:

- The 9 fields in order.
- Money fields are JSON strings.
- `entry_type == "MARKET"`, `tif is None`.
- Review top-level keys: `decision`, `reasons`, `freshness`, `preview`.
- `risk_pct` immunity through the real service.

### b) Real fail-closed refusals through HTTP

HTTP 200, structured payload, `can_submit=False`, never 500:

- `venue_mismatch`: paper ledger + reader `venue="live"`.
- `account_unavailable`: reader raises.
- `margin_hard_block`: existing + new margin over the Quick-only 40% cap.
- Streak cap 2: two closed bot losses → refusal code `streak_lock` (source `quick_max_consec_losses`).
- `universe`: `LINKUSDT` outside default `core_explore`.
- `stop_wrong_side` (long stop at or above entry), `stop_far` (stop farther than `quick_stop_far_pct`, default 20%), non-numeric `entry` or `stop`.

### c) Market + QM-2 klines

- Seeded `assist_explore_symbols` and stored `quick_exec_universe`.
- Fresh `assist-scan.db` → `latest_scan` object; stale scan (`age > MARKET_SCAN_MAX_AGE_MS`) → `null`.
- `limit=10` SQLite hit: seed exactly 10 fresh closed 1h bars → `source == "sqlite"`.
- HTTP fallback via `quick_api.klines_get` when SQLite is short.
- Upstream getter failure → `ok is False`, structured `reason`, HTTP 200.
- `limit=1` and `limit=SHADOW_BARS_1H` → 200; `0` and `SHADOW_BARS_1H+1` → 422.

### d) Read-only HTTP and SQLite

- `POST` / `PUT` / `PATCH` / `DELETE` on the three routes with valid auth → 405.
- After all three GETs on a seeded WAL DB: main DB SHA-256 unchanged, `PRAGMA data_version` unchanged, main-db mtime unchanged, `open_db` never called. SQLite may create a 0-byte `-wal` and a 32 KB `-shm` reader lock. If `-wal` exists after the GETs, its byte size is `0`.
- After all three GETs on a DELETE-mode DB: no `-wal` or `-shm` sidecar files, main DB SHA-256 unchanged.
- Missing `JARVISE_DB` path creates no `.db`, `-wal`, or `-shm` file.
- Partner host + valid owner auth → 404; unset auth → 503; bad/missing auth → 401.
- `" btcusdt "` normalizes to `BTCUSDT`; invalid symbol/leverage → 422.

## Defect rule

A real `src/` bug or HTTP 500 is reported, not patched in this PR. WAL `mode=ro` reader sidecars are expected and are not a defect. If any case returns 500, or a GET writes WAL frames, mutates the main DB, or creates sidecars on a DELETE-mode DB, stop and report the repro. Do not patch `src/`. Do not add `immutable=1`.

## Unchanged rules

QM-4 leaves these unchanged:

- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe. Agents do not add or remove symbols.
- Main assist advice, Main signals, and Main orders stay on the seven universe symbols.
- Option B preview parity.
- Live Quick gates, live registry defaults, schema, and order paths.
- VPS `.env` and secrets.
- `quick_entry_types=market` until a separate owner flip with the recorded L-2 evidence.
- `quick_max_consec_losses=2`.
- QM-1 review, QM-2 klines loader, and QM-3 route behaviour.

## Flags

None. QM-4 adds no env var, no compose forward, and no runtime switch.

| Flag or setting | QM-4 |
| --- | --- |
| `JARVISE_LIVE_TRADING` | Stays false. Not touched. |
| `JARVISE_QUICK_EXECUTE` | Stays off. Not touched. |
| `JARVISE_ASSIST_EXECUTE` | Not touched. |
| `quick_entry_types` | Stays `market`. |
| `quick_max_consec_losses` | Stays 2. |
| Quick-only margin cap | Stays 40%. |
| Main sizing | Stays 95%. |
