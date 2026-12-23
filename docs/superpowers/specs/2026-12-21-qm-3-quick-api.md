# QM-3 — read-only Quick API

Date: 2026-12-21

Status: Owner-named QM-3. This file changes no behaviour by itself, turns on no flag, and does not merge the QM-3 PR.

QM-1 `review_symbol` / `preview_order` and QM-2 `load_1h_klines` already exist and stay unchanged. QM-3 adds three authenticated GET routes. QM-4 contract tests, QM-5 PWA, and QM-8 Telegram stay out of this step.

`JARVISE_LIVE_TRADING` stays false. `JARVISE_QUICK_EXECUTE` stays off. `quick_entry_types` stays `market`. The VPS `.env` stays owner-edited only.

## Scope

In scope:

- Three read-only GET endpoints under `/api/quick/`.
- Owner Basic Auth through `Depends(require_auth)`.
- Query validation that fails closed with 422 before the QM-1 or QM-2 service runs.
- Read-only SQLite. Review and preview pass `db_path()` into the QM-1 service. Market opens the main DB with `mode=ro` and `PRAGMA query_only=ON`.
- Focused tests for auth, partner-host 404, validation, market/review/preview shapes, and read-only SQLite.

Out of scope:

- QM-4 exhaustive contract and integration tests.
- QM-5 PWA `/quick` and QM-8 Telegram.
- Edits to `quick_klines_1h.py`, `quick_review_service.py`, `quick_live`, schema, flags, env, or VPS.
- Writing SQLite, placing orders, or granting execution authority.

## Files

| Path | Role |
| --- | --- |
| `src/jarvise_web/quick_api.py` | Three GET routes, query validation, read-only market worker. |
| `src/jarvise_web/app.py` | Mount the router after `require_auth` is defined. |
| `tests/test_quick_api.py` | Focused auth, host, validation, and payload tests. No network. |
| `docs/superpowers/specs/2026-12-21-qm-3-quick-api.md` | This spec. |

Do not edit `quick_klines_1h.py`, `quick_review_service.py`, `quick_live`, schema, PWA, Telegram, or VPS `.env`.

## Auth

Every route uses `_: None = Depends(require_auth)`.

| Condition | Status | Body |
| --- | --- | --- |
| `WEB_BASIC_AUTH_USER` or `WEB_BASIC_AUTH_PASSWORD` unset | 503 | `auth_not_configured` |
| Missing or wrong Basic credentials | 401 | existing `require_auth` detail |
| Valid owner credentials | continue | — |

On `JARVISE_PARTNER_PUBLIC_HOST`, any `/api/quick/*` path is 404, same as every other non-`/api/partner/*` route.

## Query validation

Shared rules:

- `symbol`: strip and upper-case, then must match `^[A-Z0-9]+USDT$`. Otherwise 422.
- `leverage`: `int | None`, `ge=1`, `le=125`. A non-int never reaches `preview_order`.
- `limit`: `int`, default `SHADOW_BARS_1H`, `ge=1`, `le=SHADOW_BARS_1H`.
- `entry` and `stop` stay strings and pass through to the service.
- Money fields stay strings in JSON.
- `risk_pct` is not exposed; preview sizes with the live Quick risk (Option B).

Invalid query params return 422. A structured fail-closed service payload returns 200.

## Endpoints

All three routes are `async def` and run blocking work in `asyncio.to_thread(...)`.

### `GET /api/quick/market`

Optional `symbol` and `limit`.

The worker opens the main DB read-only when the file exists. The response always includes:

| Field | Source |
| --- | --- |
| `quick_exec_universe` | `get_quick_config`. Default `core_explore` if config cannot be read. |
| `core_symbols` | `ASSIST_SYMBOLS` |
| `explore_symbols` | `list_explore_symbols`. Empty list if the table or DB is missing. |
| `latest_scan` | `market_scan.latest_scan(..., max_age_ms=MARKET_SCAN_MAX_AGE_MS)`, or `null` if missing or stale. |

Missing DB or missing tables fail closed: empty explore list, default universe if config cannot be read, `latest_scan=null`.

If `symbol` is set, the response also includes `klines` from `load_1h_klines(symbol, now_ms=..., conn=ro_conn, limit=limit)` as `{symbol, ok, bars, reason, source, latest_closed_open_ms}`.

### `GET /api/quick/review`

Required `symbol`. Optional `side`, `entry`, `stop`, `leverage`.

Calls `review_symbol(db_path(), ...)` and returns `decision`, `reasons`, `freshness`, and `preview`.

### `GET /api/quick/preview`

Required `symbol` and `side`. Optional `entry`, `stop`, `leverage`.

Calls `preview_order(db_path(), ...)` and returns the Option B payload unchanged.

Nine fields stay in order: `entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`.

Current market state keeps `tif=null` and `entry_type="MARKET"`.

## Read-only DB

- Never call `open_db()`.
- Review and preview pass `db_path()` into the QM-1 service. That service already opens every database with `mode=ro` and `PRAGMA query_only=ON`.
- Market opens `file:...?mode=ro` and sets `PRAGMA query_only=ON`, matching the admin partner read-only helper.
- A missing DB file does not create a ledger.

## Account reader

The default Binance reader used by `review_symbol` and `preview_order` is the existing signed read-only client. Missing credentials fail closed as `account_unavailable`. QM-3 does not add a trade client and does not place orders.

Module-level callables (`review_symbol`, `preview_order`, `load_1h_klines`, `db_path`, reader and get hooks) let tests inject fakes with no network.

## Pin

`quick_api.py` and `app.py` must not contain `jarvise_assist.quick_live`, `import quick_live`, or `parse_quick_execute_mode`, including comments. [`tests/quick_live/test_pins.py`](../../../tests/quick_live/test_pins.py) already scans non-allowlisted `src`. The QM-3 test file also pins the new module.

## QM-3 vs QM-4

QM-3 adds the three routes and focused tests. QM-4 owns the exhaustive contract matrix and integration coverage.

## Flags

None. QM-3 adds no env var, no compose forward, and no runtime switch.

| Flag or setting | QM-3 |
| --- | --- |
| `JARVISE_LIVE_TRADING` | Stays false. Not touched. |
| `JARVISE_QUICK_EXECUTE` | Stays off. Not touched. |
| `JARVISE_ASSIST_EXECUTE` | Not touched. |
| `quick_entry_types` | Stays `market`. |
| `quick_max_consec_losses` | Stays 2. |
| Quick-only margin cap | Stays 40%. |
| Main sizing | Stays 95%. |

## Unchanged rules

QM-3 leaves these unchanged:

- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe. Agents do not add or remove symbols.
- Main assist advice, Main signals, and Main orders stay on the seven universe symbols.
- Option B preview parity.
- Live Quick gates, live registry defaults, schema, and order paths.
- VPS `.env` and secrets.
- `quick_entry_types=market` until a separate owner flip with the recorded L-2 evidence.
- QM-1 review and QM-2 klines loader behaviour.
