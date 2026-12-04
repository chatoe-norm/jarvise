# Quick live PR-1 (foundations): design addendum

Status: Draft, fix round 1 (Chana approved t578u). Docs only; no code in this commit.
Parent spec: `docs/superpowers/specs/2026-12-04-quick-live-execution-design.md` (v6.1), §9 PR-1 row (line 812).
Base: origin/main `6c7284a` (branch rebased onto it).
Reviews folded in: Project Architecture (five design points), Claude design r1, Codex design r1. Fix mapping in §9.

PR-1 row: `quick_live/` skeleton, `ExecIdentity` (both key fingerprints, credential era), client protocol + `PaperAdapter` + `FakeBinance`, migration (identity, attempts incl. dispatch records and one-shot `PLANNED` rows, events, heartbeat, `rate_state`, ledger tables with namespaced dedup keys and watermarks; additive), mode parsing, inert registry keys (§5). Exit: Main byte-identical; migration idempotent; adapter-raises pin.

Out of scope: PR-1b, PR-2a (leases, fencing, stamping), PR-2b (ledger logic), PR-2c/2d/2e (§13d), PR-3 (transport, `BinanceAdapter`).

Two decisions are written as defaults **pending Chana confirmation**: Q1 account-uid source (§3.2) and Q2 key rotation with an open Quick trade (§3.3).

## 1. Migration number

`MIGRATIONS` in `src/jarvise_ingest/db.py` on origin/main `6c7284a` ends at **47 `partner_condition_settings`** (PR #453). The spec's "migration 46" and 47 are taken. PR-1 plans **48**, but takes **whatever number is free at merge**; re-check right before merge.

Strictly additive and idempotent: `CREATE TABLE IF NOT EXISTS`, `CREATE [UNIQUE] INDEX IF NOT EXISTS`, `CREATE TRIGGER IF NOT EXISTS`; no `ALTER` of existing tables; no data writes. `repair=True`.

**Rollback plan.** `src/jarvise/cli.py` has strict `user_version != SCHEMA_VERSION` checks (lines 573, 658, 835, 929, 1043; rollback note in `db.py` near line 2354). `src/jarvise_ingest/db_cli.py`, `src/jarvise_web/admin_partner_api.py` and `src/jarvise_assist/watch.py` also import `SCHEMA_VERSION`.
- After the PR-1 migration runs, the DB has `user_version = 48`. Code from before PR-1 expects 47 and exits with "schema mismatch".
- Deploy jobs, web and cli together.
- **Rolling back code alone is not enough**: the DB stays at 48. A rollback needs either (a) a **coordinated DB restore** of a backup taken before migration 48, together with the old code, or (b) schema-compatible code (old behaviour with `SCHEMA_VERSION = 48`). The additive new tables are ignored by old code, so (b) is possible, but it is a code change.
- Deploy step: take a SQLite backup (`sqlite3 .backup`) before the first start of the new code.

### SCHEMA_VERSION re-pin list (47 → new number, currently 48)

Literal `== 47` pins (17):
tests/test_assist_cancel_owner.py:58, tests/test_assist_card_sizing.py:350, tests/test_assist_exit_log.py:483, tests/test_assist_journal.py:48, tests/test_assist_pause_reason.py:35, tests/test_assist_quick.py:113, tests/test_assist_quick_config.py:84, tests/test_assist_quick_execute_a1.py:1383, tests/test_assist_quick_m1a1_round1.py:476, tests/test_assist_week_loss_4r.py:375, tests/test_partner_deposit_fx_hardening.py:541, tests/test_partner_fx.py:202, tests/test_partner_kyc.py:77, tests/test_partner_ledger_l1.py:199, tests/test_partner_settings.py:126, tests/test_partner_store.py:40, tests/test_partner_web_auth.py:111.

Also required (Claude r1 MAJOR 1):
- `tests/test_db_durability.py:152` — the expected list of per-migration `repair` flags; append one `True` for 48.
- `data/analytics/mvas-schema.sql:4` — comment `current SCHEMA_VERSION = 47` → `48` (checked by `tests/test_db_durability.py:262`). Migration-created tables are not mirrored there today (e.g. `assist_quick_config`, `partner_settings`), so the new tables are not added to it.

Not changed: tests/test_partner_ledger_l1.py:101 and tests/test_partner_owner_deposit_a2.py:96 pin 36.

## 2. DDL (PR-1 migration, planned 48)

Conventions: epoch-ms `INTEGER` timestamps. Prices, qty and U amounts are `TEXT` decimal strings. Enums that the spec fixes are `CHECK` constraints. Enums expected to grow (`origin`, rate `kind`, event `kind`) have **no** `CHECK`; `repo` validates them, so later values need no table rebuild. Venue: `CHECK (venue IN ('demo','live','paper'))`. Text primary keys are `NOT NULL` explicitly (SQLite otherwise allows NULL in a rowid-table PK).

### 2.1 Identity stamp — `assist_quick_identity`

One row per stamped Quick intent (§3.1). Writing stamps is PR-2a.

```sql
CREATE TABLE IF NOT EXISTS assist_quick_identity (
    intent_id        TEXT NOT NULL PRIMARY KEY,  -- assist_exec_intent.id, no FK (§7 Q5)
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,             -- stable account fingerprint (§3.2)
    trade_key_fp     TEXT NOT NULL,             -- key fingerprint (§3.1)
    read_key_fp      TEXT NOT NULL,
    trade_key_id     TEXT NOT NULL,             -- short non-secret label
    read_key_id      TEXT NOT NULL,
    credential_era   INTEGER NOT NULL CHECK (credential_era >= 0),
    origin           TEXT NOT NULL,             -- 'quick'; grows when Main stamps (PR-2c)
    cfg_version      INTEGER NOT NULL,
    position_gen     INTEGER NOT NULL DEFAULT 0 CHECK (position_gen >= 0),
    audit_degraded   INTEGER NOT NULL DEFAULT 0 CHECK (audit_degraded IN (0,1)),  -- §3.2 DB-failure flag
    symbol           TEXT NOT NULL,
    stamped_at_ms    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assist_quick_identity_acct_symbol
    ON assist_quick_identity (venue, account_fp, symbol);
```

### 2.2 Account identity and credential era — `assist_quick_account` (new)

One row per venue. Holds the current canonical account identity, its source, the current key fingerprints and the durable credential-era counter (§4.2 (a) "bump"). The raw uid and any key are never stored.

```sql
CREATE TABLE IF NOT EXISTS assist_quick_account (
    venue               TEXT NOT NULL PRIMARY KEY CHECK (venue IN ('demo','live','paper')),
    account_fp          TEXT NOT NULL,
    fp_source           TEXT NOT NULL CHECK (fp_source IN ('uid','label')),
    fp_scheme           TEXT NOT NULL,           -- 'jvq-acctfp-v1'
    trade_key_fp        TEXT NOT NULL,
    read_key_fp         TEXT NOT NULL,
    credential_era      INTEGER NOT NULL DEFAULT 0 CHECK (credential_era >= 0),
    rotation_pending    INTEGER NOT NULL DEFAULT 0 CHECK (rotation_pending IN (0,1)),  -- §3.3
    confirmed_by_owner  INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_by_owner IN (0,1)),
    confirmed_at_ms     INTEGER,
    updated_at_ms       INTEGER NOT NULL
);
```

### 2.3 Attempts, dispatch record, one-shot PLANNED — `assist_quick_attempt`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_attempt (
    attempt_id            TEXT NOT NULL PRIMARY KEY,
    intent_id             TEXT NOT NULL,
    venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp            TEXT NOT NULL,
    symbol                TEXT NOT NULL,
    leg                   TEXT NOT NULL CHECK (leg IN ('entry','sl','tp1','tp2','close','limit','cancel','trim')),
    leg_gen               INTEGER NOT NULL DEFAULT 0,
    position_gen          INTEGER NOT NULL DEFAULT 0,
    epoch                 INTEGER,              -- lease epoch, PR-2a
    client_order_id       TEXT NOT NULL,        -- id prefix decided by §13d M-1; not fixed here
    state                 TEXT NOT NULL CHECK (state IN (
                              'PLANNED','RECORDED','SENT','ACCEPTED_NOT_TERMINAL',
                              'TERMINAL','UNKNOWN_HELD','ABORTED','WRITTEN_OFF')),
    terminal_outcome      TEXT CHECK (terminal_outcome IN ('FILLED','CANCELED','EXPIRED','REJECTED')
                                      OR terminal_outcome IS NULL),
    planned_slot          TEXT CHECK (planned_slot IN ('sl0','sl1','c0') OR planned_slot IS NULL),
    planned_used          INTEGER NOT NULL DEFAULT 0 CHECK (planned_used IN (0,1)),
    dispatch_signed_ts_ms INTEGER,              -- immutable dispatch record (§3.2 item 1)
    dispatch_recv_window_ms INTEGER,
    dispatch_payload_hash TEXT,                 -- sha256 of signed payload, never the payload
    dispatch_lease_expires_mono_ms INTEGER,     -- local fence within one process
    dispatch_lease_expires_wall_ms INTEGER,     -- audit/takeover view after restart
    exchange_order_id     TEXT,
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    CHECK (state <> 'PLANNED' OR planned_slot IS NOT NULL),
    CHECK (planned_used = 0 OR planned_slot IS NOT NULL),
    CHECK ((state = 'TERMINAL') = (terminal_outcome IS NOT NULL)),
    UNIQUE (venue, account_fp, client_order_id)
);
-- PLANNED slots (sl0, sl1, c0) exist once per intent: no entry retry under the same intent,
-- and not per position_gen.
CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_planned_slot
    ON assist_quick_attempt (intent_id, planned_slot);
CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_exchange_order
    ON assist_quick_attempt (venue, account_fp, symbol, exchange_order_id)
    WHERE exchange_order_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_intent ON assist_quick_attempt (intent_id);
CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_symbol_state
    ON assist_quick_attempt (venue, account_fp, symbol, state);

-- Immutable dispatch record: once any dispatch_* column is set it cannot change.
CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_dispatch_immutable
BEFORE UPDATE OF dispatch_signed_ts_ms, dispatch_recv_window_ms, dispatch_payload_hash,
                 dispatch_lease_expires_mono_ms, dispatch_lease_expires_wall_ms
ON assist_quick_attempt
WHEN (OLD.dispatch_signed_ts_ms IS NOT NULL AND NEW.dispatch_signed_ts_ms IS NOT OLD.dispatch_signed_ts_ms)
  OR (OLD.dispatch_recv_window_ms IS NOT NULL AND NEW.dispatch_recv_window_ms IS NOT OLD.dispatch_recv_window_ms)
  OR (OLD.dispatch_payload_hash IS NOT NULL AND NEW.dispatch_payload_hash IS NOT OLD.dispatch_payload_hash)
  OR (OLD.dispatch_lease_expires_mono_ms IS NOT NULL AND NEW.dispatch_lease_expires_mono_ms IS NOT OLD.dispatch_lease_expires_mono_ms)
  OR (OLD.dispatch_lease_expires_wall_ms IS NOT NULL AND NEW.dispatch_lease_expires_wall_ms IS NOT OLD.dispatch_lease_expires_wall_ms)
BEGIN SELECT RAISE(ABORT, 'dispatch record is immutable'); END;
```

- `ABORTED`: fenced abort, persisted but never sent (§8b fencing). `WRITTEN_OFF`: an UNKNOWN attempt written off (§3.2 item 7); late materialisation is adopted into its own row, never duplicated (the UNIQUE on client/exchange order id enforces this).
- One-shot flip (PR-2a): `UPDATE assist_quick_attempt SET planned_used = 1 WHERE attempt_id = ? AND planned_used = 0`; zero rows updated → nothing is sent.

### 2.4 Events — `assist_quick_event` (append-only, §7)

```sql
CREATE TABLE IF NOT EXISTS assist_quick_event (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id     TEXT,
    attempt_id    TEXT,
    venue         TEXT CHECK (venue IN ('demo','live','paper') OR venue IS NULL),
    symbol        TEXT,
    kind          TEXT NOT NULL,
    epoch         INTEGER,
    detail_json   TEXT,                         -- no secrets
    created_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assist_quick_event_intent ON assist_quick_event (intent_id, id);
CREATE TRIGGER IF NOT EXISTS assist_quick_event_no_update
    BEFORE UPDATE ON assist_quick_event BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS assist_quick_event_no_delete
    BEFORE DELETE ON assist_quick_event BEGIN SELECT RAISE(ABORT, 'append-only'); END;
```

Retention: `jarvise db prune` (`src/jarvise_ingest/retention.py`) only prunes `PRUNABLE_TABLES` (order_book_microstructure, exchange_balances, derivatives_analytics). `assist_quick_event` is not in that list, so prune never touches it and the delete trigger cannot break prune. Any future Quick-event retention needs an explicit design (see §7).

### 2.5 Heartbeat — `assist_quick_heartbeat`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_heartbeat (
    worker        TEXT NOT NULL PRIMARY KEY,    -- e.g. 'quick_guard'
    last_ok_ms    INTEGER NOT NULL,
    quick_mode    TEXT,
    guard_mode    TEXT,
    updated_at_ms INTEGER NOT NULL
);
```

### 2.6 Rate state — `assist_quick_rate_state`

Binance has several limit windows (e.g. order count 10 s and 1 min), and IP weight is per IP, not per account. The key therefore includes `scope` and `interval_s`. `interval_s` comes from `exchangeInfo.rateLimits` at runtime, not a constant.

```sql
CREATE TABLE IF NOT EXISTS assist_quick_rate_state (
    venue             TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    scope             TEXT NOT NULL CHECK (scope IN ('ip','account')),
    scope_id          TEXT NOT NULL,            -- account_fp for 'account'; egress IP label for 'ip'
    kind              TEXT NOT NULL,            -- 'ip_weight' | 'account_orders' (grows)
    interval_s        INTEGER NOT NULL CHECK (interval_s > 0),
    used              INTEGER NOT NULL DEFAULT 0,
    limit_value       INTEGER,
    window_start_ms   INTEGER,
    cooldown_until_ms INTEGER,
    ban_until_ms      INTEGER,
    updated_at_ms     INTEGER NOT NULL,
    PRIMARY KEY (venue, scope, scope_id, kind, interval_s)
);
```

### 2.7 Ledger — `assist_quick_ledger_entry`, `assist_quick_ledger_watermark`

The spec's dedup key is `(venue, account_fp, symbol, resource, source, source_id)`. `entry_kind` is **added** to it so one fill can carry both an exposure change and a realised segment. Funding payments are income events and use `source='income'`. Realised rows carry the exchange event time for day attribution (§4.3: segment belongs to the day of its exchange event time, by `quick_day_reset_time`).

```sql
CREATE TABLE IF NOT EXISTS assist_quick_ledger_entry (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp            TEXT NOT NULL,
    symbol                TEXT NOT NULL,        -- '' for account-wide resources
    resource              TEXT NOT NULL CHECK (resource IN ('risk','margin','slot','algo_slot')),
    source                TEXT NOT NULL CHECK (source IN ('intent','trade','snapshot','income')),
    source_id             TEXT NOT NULL,        -- intent_id | trade_id | snapshot_server_ts | income tranId
    entry_kind            TEXT NOT NULL CHECK (entry_kind IN ('reservation','exposure','realised')),
    amount                TEXT NOT NULL,        -- decimal string
    state                 TEXT NOT NULL CHECK (state IN ('open','consumed','released')),
    exchange_event_ts_ms  INTEGER,              -- required for entry_kind='realised'
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    UNIQUE (venue, account_fp, symbol, resource, source, source_id, entry_kind),
    CHECK (entry_kind <> 'realised' OR exchange_event_ts_ms IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_assist_quick_ledger_symbol
    ON assist_quick_ledger_entry (venue, account_fp, symbol, resource);

CREATE TABLE IF NOT EXISTS assist_quick_ledger_watermark (
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,
    symbol           TEXT NOT NULL,             -- '' for account-wide streams
    stream           TEXT NOT NULL CHECK (stream IN ('positions','open_orders','algo_orders','trades','income')),
    server_ts        INTEGER,
    last_trade_id    INTEGER,
    applied_trade_id INTEGER,                   -- last trade id reflected in the ledger (§4.5)
    updated_at_ms    INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, symbol, stream)
);
```

Ledger and (later) leases are keyed by the stable `account_fp`.

## 3. Fingerprints

### 3.1 Key fingerprints — code constant, defined encoding

- Length is a **code constant** `FP_HEX_LEN = 32` (128 bits), with scheme tag `jvq-keyfp-v1`. Not a runtime setting.
- Byte encoding (UTF-8 text parts, `\x00` separators, inner digest as **raw 32 bytes**):
  `trade_key_fp = hex(sha256(b"jvq-keyfp-v1\x00" + venue + b"\x00" + sha256(api_key_utf8).digest()))[:32]`
  `read_key_fp` likewise from `BINANCE_API_KEY`.
- No signed call. Raw key and inner hash are never stored or logged.
- Known-answer vectors (api_key = `test-api-key`):
  - live: `6f9a0b10275f4e7e1d9ba6385a734978`
  - demo: `43cf4aea3bcb70b68e827467886886f2`

### 3.2 Stable account fingerprint — Q1 default, pending Chana confirmation

- Encoding: `account_fp = hex(sha256(b"jvq-acctfp-v1\x00" + venue + b"\x00" + fp_source + b"\x00" + value))[:32]`, `fp_source ∈ {uid, label}`. Including `fp_source` makes uid and label namespaces distinct.
- **Path A (uid):** fetched **once** at `check-key`/onboarding via a signed **read**, never on a hot path; only the derived `account_fp` is persisted in `assist_quick_account`. Whether futures endpoints on fapi/demo-fapi return a uid is unverified (spot `GET /api/v3/account` does). If no futures uid exists, only Path B is available.
- **Path B (label fallback):** a per-venue account label that the owner confirms. Written only by an **owner-only CLI step** (not a Telegram callback, not `q settings`), which sets `confirmed_by_owner = 1`. An **empty or whitespace label is refused**; no fingerprint is computed.
- A label does **not** bind to the actual exchange account; it is weaker than a uid. Say so in the owner prompt.
- `fp_source` is recorded in `assist_quick_account`. The canonical `account_fp` is **persisted once and never recomputed** from a changed length or a changed source. Switching label → uid is an explicit owner-confirmed migration that rewrites ledger/lease/rate keys in one transaction (later PR; not PR-1).
- **Pending Chana confirmation:** default = Path A if a futures uid endpoint exists on both hosts, else Path B.

Vectors (value = `123456`): live uid `161c61d658b8301820f7024eed2d3448`, live label `6676042254d670a4faeb8ea8c89fc384`, demo uid `7c98d65fcbf97acbbdd86eaa55568844`, demo label `9d90c81999cd723dd0f143c2df8fafa0`.

### 3.3 Key rotation with an open Quick trade — Q2 default, pending Chana confirmation

- `account_fp` and venue unchanged, but `trade_key_fp`/`read_key_fp` differ, or `credential_era` differs:
  - set `rotation_pending = 1` in `assist_quick_account`;
  - **refuse new actions** (entries, new management writes, callbacks/confirms from the old era);
  - **keep protective stops** already on the exchange; the guard does not cancel them;
  - alert the owner.
- Management continues **only after the owner confirms it is the same account**. On confirm: `rotation_pending = 0`, update stored key fps, and the stamped intents keep their `account_fp`.
- Venue or `account_fp` mismatch → refuse (no write), alert. No owner override in this addendum.
- **Pending Chana confirmation.**

## 4. Inert registry keys (PR-1 only)

Separate registry `quick_live/settings_inert.py`, **not** in `QUICK_CONFIG`; hidden from `q settings`; no callback reads or writes these keys.

| Key | Alias | Default | Range |
|---|---|---|---|
| `quick_db_busy_ms` | `dbbusy` | 3000 | 500–15000 |

`quick_fp_hex_len` was removed from the registry (now code constant, §3.1).

Known drift, not changed here: `quick_be_offset_pct` code default 0.2 / range 0–1 vs spec 0.10 / 0.02–0.5 (PR-5). `quick_night_start`, `quick_night_end`, `quick_auto_be_time` removals (PR-1b).

## 5. Mode parser (not wired)

`quick_live/mode.py::parse_quick_execute_mode(raw, assist_mode)`:
- trim, lowercase; `off|dryrun|testnet|live` → same;
- `on` (legacy) → follows `assist_execute_mode()` (`JARVISE_ASSIST_EXECUTE`), flagged deprecated;
- unknown or empty → `off`; logs once per process for unknown or legacy `on`.

Not called from `quick_execute_enabled()` (`quick_execute.py:84`, re-exported at `execute.py:285`) or any existing path. Precedence decided later. No compose/`.env.example` change; no flag enabled. `JARVISE_QUICK_GUARD` not parsed in PR-1.

## 6. Skeleton, protocol and tests

`src/jarvise_assist/quick_live/`: `__init__.py`, `identity.py` (frozen `ExecIdentity` + serialisation), `client.py` (`QuickExecClient` protocol, fully typed; `PaperAdapter`), `mode.py`, `settings_inert.py`.
`FakeBinance` only under `tests/quick_live/`. No `BinanceAdapter`, no empty stubs. Nothing in `src/` imports a trade client from `quick_live/`.

**`QuickExecClient` protocol (proposed list, from public `BinanceTradeClient` methods, `execute.py:369+`):**

| Kind | Protocol method | Wraps |
|---|---|---|
| read | `position_risk(symbol)` | `position_risk` |
| read | `open_orders(symbol)` | `open_orders` |
| read | `open_algo_orders(symbol)` | `open_algo_orders` |
| read | `query_order_by_client_id(symbol, client_id)` | `query_order_by_client_id` |
| read | `query_algo_by_client_id(symbol, client_id)` | `query_algo_by_client_id` |
| read | `mark_price(symbol)` | `mark_price` (public) |
| signed write | `market_order(...)` | `market_order` |
| signed write | `place_algo_stop(...)` | `place_algo_stop` |
| signed write | `cancel_order(...)` | `cancel_order` |
| signed write | `cancel_algo(...)` | `cancel_algo` |
| signed write | `cancel_algo_by_client_id(...)` | `cancel_algo_by_client_id` |

`userTrades` and income reads are added when PR-2b/PR-4a need them. `PaperAdapter`: raises `SignedWriteRefused` on every signed-write method; **no network I/O in PR-1**. The dry-run mark (§4.2) is supplied by an injected read-only mark provider; in PR-1 tests it is a stub.

Tests:
1. Migration: fresh DB → new version; `migrate` twice is a no-op; upgrade from 47 leaves existing tables unchanged.
2. Schema introspection matches §2 (columns, `NOT NULL` on text PKs, CHECKs, indexes, UNIQUE, triggers).
3. Text PK NULL rejected (identity, attempt, heartbeat, account).
4. Append-only triggers reject UPDATE/DELETE on events; `db prune` unaffected.
5. Dispatch-record trigger rejects changing a set `dispatch_*` column; allows setting a NULL one once.
6. Ledger UNIQUE: exposure + realised for the same trade coexist; income funding row stored with event time; realised without event time rejected.
7. Attempt order-id UNIQUE and exchange-order partial unique; planned-slot unique.
8. Watermark PK includes `stream`; rate PK includes `scope`, `interval_s`.
9. `ExecIdentity` round-trip.
10. Fingerprints: known-answer vectors (§3.1, §3.2); demo ≠ live; length 32; raw key/inner hash absent from rows, logs, repr; `account_fp` unchanged across key rotation; empty label refused.
11. Adapter-raises pin: `PaperAdapter` raises on every signed-write method in the table; no network.
12. Mode parser table.
13. Pin: `quick_execute_enabled()` unchanged for every `JARVISE_QUICK_EXECUTE` value (`unset`, `off`, `on`, `dryrun`, `testnet`, `live`, junk) × `JARVISE_ASSIST_EXECUTE` values.
14. Aliases unique; do not collide with `xr: xc: xx: ms: ey: ec: qk: qr:`; callback ≤ 64 bytes at max id length; no callback writes hidden keys; `q settings` does not list them.
15. Main byte-identical: no diff in existing files except `src/jarvise_ingest/db.py` (migration list), the SCHEMA_VERSION pins, `tests/test_db_durability.py` repair list and `data/analytics/mvas-schema.sql` version comment.
16. Rotation default (§3.3): pending rotation refuses new actions, keeps protective stops.
17. ruff format/check, mypy, full pytest with coverage.

## 7. Open questions

- **Q1 (pending Chana confirmation):** account uid via one-time signed READ at `check-key`, with owner-confirmed label fallback. Both paths in §3.2; `fp_source` recorded. Futures uid availability on fapi/demo-fapi unverified.
- **Q2 (pending Chana confirmation):** key rotation with open Quick trade: continue management only after owner confirms same account; until then refuse new actions, keep protective stops (§3.3).
- **Q3:** event retention for `assist_quick_event` (append-only triggers block DELETE); not in `db prune` list today.
- **Q4:** parse `JARVISE_QUICK_GUARD` in PR-1 or PR-4a? Proposal: PR-4a.
- **Q5:** no FK from identity to `assist_exec_intent`; `cfg_version` type INTEGER.
- **Q6:** protocol method list (§6) is proposed; confirm.
- **Q7:** Project Architecture's partial unique index on `intent_id WHERE state='PLANNED'` vs per-slot `(intent_id, planned_slot)`; per-slot used because §3.2 pre-records three slots.

## 8. Differences from the parent spec

- Migration number 48 (or next free at merge), not the spec's 46.
- Table/column definitions are new.
- "Both key fingerprints" are key fingerprints; stable `account_fp` added separately (Project Architecture).
- Ledger dedup key extended with `entry_kind`; `source` adds `income`.
- Inert keys are in a separate registry, while §5 says the `quick_config` registry; PR-1 registers one key.
- `assist_exec_log` gaining `epoch`/`attempt_id` (§7) is deferred (would `ALTER` an existing table).
- Ledger tables are named `assist_quick_*` although §4.5 describes one ledger shared by Main and Quick.

## 9. Fix mapping (r1 → this revision)

| Finding | Fix |
|---|---|
| Claude M1 re-pin list incomplete | §1 adds durability :152 and mvas-schema :4; test 15 allow-list |
| Claude M2 key rotation vs mismatch | §3.3 Q2 default |
| Claude M3 fp length runtime | §3.1 code constant + scheme tag |
| Claude M4 label fallback gaps | §3.2 empty refused, owner CLI write, fp_source, weaker-than-uid |
| Claude M5 no account/era storage | §2.2 `assist_quick_account` |
| Claude M6 missing attempt states / growing enums | §2.3 ABORTED, WRITTEN_OFF; growing enums no CHECK |
| Claude M7 order-id uniqueness | §2.3 UNIQUE client id + partial exchange id |
| Claude M8 ledger entry_kind | §2.7 UNIQUE includes entry_kind |
| Claude M9 watermark stream | §2.7 PK includes stream |
| Claude M10 protocol methods | §6 method table |
| Claude m11 jv- prefix | §2.3 comment defers to §13d M-1 |
| Claude m12 immutable dispatch, wall expiry | §2.3 trigger + wall column |
| Claude m13 audit_degraded | §2.1 column |
| Claude m14 rate windows | §2.6 scope + interval_s |
| Claude m15 §8 deviations | §8 |
| Claude m16 encoding | §3.1, §3.2 + vectors |
| Claude m17 uid endpoint | §3.2 unverified note |
| Claude m18 PLANNED once per intent | §2.3 comment |
| Claude m19 retention | §2.4 + Q3 |
| Claude n20 cli 929/1043 | §1 |
| Claude n21 env name / pinned function | §5, test 13 |
| Claude n22 redundant WHERE | removed |
| Claude n23 terminal CHECK | §2.3 |
| Claude n24 rebase | done onto `6c7284a` |
| Codex M account identity change | §3.2 persisted canonical, transition rule |
| Codex M ledger incomplete | §2.7 entry_kind, income, event ts |
| Codex M rollback | §1 DB restore / compatible code |
| Codex m text PK NOT NULL | §2 explicit NOT NULL |
