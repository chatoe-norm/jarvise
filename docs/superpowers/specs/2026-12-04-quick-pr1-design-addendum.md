# Quick live PR-1 (foundations): design addendum

Status: Draft for team review. Docs only; no code in this commit.
Parent spec: `docs/superpowers/specs/2026-12-04-quick-live-execution-design.md` (v6.1), §9 PR-1 row (line 812). Base: branch point origin/main `677abab`; latest origin/main `6c7284a` (PR #453 added migration 47).
Review folded in: Project Architecture's review of the five PR-1 design points (2026-12-04). Differences from the parent spec are listed in §8.

PR-1 row: `quick_live/` skeleton, `ExecIdentity` (both key fingerprints, credential era), client protocol + `PaperAdapter` + `FakeBinance`, migration (identity, attempts incl. dispatch records and one-shot `PLANNED` rows, events, heartbeat, `rate_state`, ledger tables with namespaced dedup keys and watermarks; additive), mode parsing, inert registry keys (§5). Exit: Main byte-identical; migration idempotent; adapter-raises pin.

Out of scope: PR-1b, PR-2a (leases, fencing, stamping), PR-2b (ledger logic), PR-2c/2d/2e (§13d), PR-3 (transport, `BinanceAdapter`).

## 1. Migration number

`MIGRATIONS` in `src/jarvise_ingest/db.py` on the branch point `677abab` ended at 46 `partner_fee_settings`. Latest origin/main `6c7284a` ends at **47 `partner_condition_settings`** (PR #453). The spec's "migration 46" is taken, and so is 47. PR-1 plans **48**, but takes **whatever number is free at merge**; re-check right before merge.

Strictly additive and idempotent: `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS`, `CREATE TRIGGER IF NOT EXISTS`; no `ALTER` of existing tables; no data writes. `repair=True`, so a partial apply is completed on the next open.

**Rollback risk.** `src/jarvise/cli.py` has strict `user_version != SCHEMA_VERSION` checks (around lines 573, 658, 835; see the rollback note in `db.py` near line 2354 on `6c7284a`). After the PR-1 migration runs, code from before PR-1 sees the new `user_version` (48 if 48 is used) while its own `SCHEMA_VERSION` is 47 and exits with "schema mismatch". Jobs, web and cli must be deployed together, and a rollback must roll back all of them together (or restore a DB backup taken before it).

### SCHEMA_VERSION re-pin list (47 → new number, currently 48)

tests/test_assist_cancel_owner.py:58, tests/test_assist_card_sizing.py:350, tests/test_assist_exit_log.py:483, tests/test_assist_journal.py:48, tests/test_assist_pause_reason.py:35, tests/test_assist_quick.py:113, tests/test_assist_quick_config.py:84, tests/test_assist_quick_execute_a1.py:1383, tests/test_assist_quick_m1a1_round1.py:476, tests/test_assist_week_loss_4r.py:375, tests/test_partner_deposit_fx_hardening.py:541, tests/test_partner_fx.py:202, tests/test_partner_kyc.py:77, tests/test_partner_ledger_l1.py:199, tests/test_partner_settings.py:126, tests/test_partner_store.py:40, tests/test_partner_web_auth.py:111.
Not changed: tests/test_partner_ledger_l1.py:101 and tests/test_partner_owner_deposit_a2.py:96 pin 36.

## 2. DDL (PR-1 migration, planned 48)

Conventions: epoch-ms `INTEGER` timestamps. Prices, qty and U amounts are `TEXT` decimal strings (as `assist_exec_intent.ref_price`). Enums are `CHECK` constraints. Venue: `CHECK (venue IN ('demo','live','paper'))`.

### 2.1 Identity — `assist_quick_identity`

One row per stamped Quick intent (§3.1). Writing stamps is PR-2a.

```sql
CREATE TABLE IF NOT EXISTS assist_quick_identity (
    intent_id        TEXT PRIMARY KEY,          -- assist_exec_intent.id, no FK (§7 Q5)
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,             -- stable account fingerprint (§3.2)
    trade_key_fp     TEXT NOT NULL,             -- key fingerprint (§3.1)
    read_key_fp      TEXT NOT NULL,
    trade_key_id     TEXT NOT NULL,             -- short non-secret label
    read_key_id      TEXT NOT NULL,
    credential_era   INTEGER NOT NULL CHECK (credential_era >= 0),
    origin           TEXT NOT NULL CHECK (origin IN ('quick')),
    cfg_version      INTEGER NOT NULL,
    position_gen     INTEGER NOT NULL DEFAULT 0 CHECK (position_gen >= 0),
    symbol           TEXT NOT NULL,
    stamped_at_ms    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assist_quick_identity_acct_symbol
    ON assist_quick_identity (venue, account_fp, symbol);
```

### 2.2 Attempts, dispatch record, one-shot PLANNED — `assist_quick_attempt`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_attempt (
    attempt_id            TEXT PRIMARY KEY,
    intent_id             TEXT NOT NULL,
    venue                 TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp            TEXT NOT NULL,
    symbol                TEXT NOT NULL,
    leg                   TEXT NOT NULL CHECK (leg IN ('entry','sl','tp1','tp2','close','limit','cancel','trim')),
    leg_gen               INTEGER NOT NULL DEFAULT 0,
    position_gen          INTEGER NOT NULL DEFAULT 0,
    epoch                 INTEGER,              -- lease epoch, PR-2a
    client_order_id       TEXT NOT NULL,        -- jv-<intent12>-<leg><gen>, <= 36 chars
    state                 TEXT NOT NULL CHECK (state IN (
                              'PLANNED','RECORDED','SENT','ACCEPTED_NOT_TERMINAL',
                              'TERMINAL','UNKNOWN_HELD')),
    terminal_outcome      TEXT CHECK (terminal_outcome IN ('FILLED','CANCELED','EXPIRED','REJECTED')
                                      OR terminal_outcome IS NULL),
    planned_slot          TEXT CHECK (planned_slot IN ('sl0','sl1','c0') OR planned_slot IS NULL),
    planned_used          INTEGER NOT NULL DEFAULT 0 CHECK (planned_used IN (0,1)),
    dispatch_signed_ts_ms INTEGER,              -- immutable dispatch record (§3.2 item 1)
    dispatch_recv_window_ms INTEGER,
    dispatch_payload_hash TEXT,                 -- sha256 of signed payload, never the payload
    dispatch_lease_expires_mono_ms INTEGER,
    exchange_order_id     TEXT,
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    CHECK (state <> 'PLANNED' OR planned_slot IS NOT NULL),
    CHECK (planned_used = 0 OR planned_slot IS NOT NULL)
);
-- one row per protective slot per intent
CREATE UNIQUE INDEX IF NOT EXISTS uq_assist_quick_attempt_planned_slot
    ON assist_quick_attempt (intent_id, planned_slot) WHERE planned_slot IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_intent ON assist_quick_attempt (intent_id);
CREATE INDEX IF NOT EXISTS idx_assist_quick_attempt_symbol_state
    ON assist_quick_attempt (venue, account_fp, symbol, state);
```

One-shot flip (PR-2a): `UPDATE assist_quick_attempt SET planned_used = 1 WHERE attempt_id = ? AND planned_used = 0`; zero rows updated → nothing is sent.

### 2.3 Events — `assist_quick_event` (append-only, §7)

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

### 2.4 Heartbeat — `assist_quick_heartbeat`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_heartbeat (
    worker        TEXT PRIMARY KEY,             -- e.g. 'quick_guard'
    last_ok_ms    INTEGER NOT NULL,
    quick_mode    TEXT,
    guard_mode    TEXT,
    updated_at_ms INTEGER NOT NULL
);
```

### 2.5 Rate state — `assist_quick_rate_state`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_rate_state (
    venue             TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp        TEXT NOT NULL,
    kind              TEXT NOT NULL CHECK (kind IN ('ip_weight','account_orders')),
    used              INTEGER NOT NULL DEFAULT 0,
    limit_value       INTEGER,
    window_start_ms   INTEGER,
    cooldown_until_ms INTEGER,
    ban_until_ms      INTEGER,
    updated_at_ms     INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, kind)
);
```

### 2.6 Ledger — `assist_quick_ledger_entry`, `assist_quick_ledger_watermark`

```sql
CREATE TABLE IF NOT EXISTS assist_quick_ledger_entry (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    venue         TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp    TEXT NOT NULL,
    symbol        TEXT NOT NULL,                -- '' for account-wide resources
    resource      TEXT NOT NULL CHECK (resource IN ('risk','margin','slot','algo_slot')),
    source        TEXT NOT NULL CHECK (source IN ('intent','trade','snapshot')),
    source_id     TEXT NOT NULL,
    entry_kind    TEXT NOT NULL CHECK (entry_kind IN ('reservation','exposure','realised')),
    amount        TEXT NOT NULL,                -- decimal string
    state         TEXT NOT NULL CHECK (state IN ('open','consumed','released')),
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    UNIQUE (venue, account_fp, symbol, resource, source, source_id)
);
CREATE INDEX IF NOT EXISTS idx_assist_quick_ledger_symbol
    ON assist_quick_ledger_entry (venue, account_fp, symbol, resource);

CREATE TABLE IF NOT EXISTS assist_quick_ledger_watermark (
    venue            TEXT NOT NULL CHECK (venue IN ('demo','live','paper')),
    account_fp       TEXT NOT NULL,
    symbol           TEXT NOT NULL,
    server_ts        INTEGER,                   -- ts_S of newest bound snapshot
    last_trade_id    INTEGER,                   -- trade_S bound to S
    applied_trade_id INTEGER,                   -- last trade id reflected in the ledger (§4.5)
    updated_at_ms    INTEGER NOT NULL,
    PRIMARY KEY (venue, account_fp, symbol)
);
```

Ledger and (later) leases are keyed by the stable `account_fp`, not by a key fingerprint.

## 3. Fingerprints

### 3.1 Key fingerprints (stamp and mismatch refusal)

- `trade_key_fp = sha256(venue || sha256(BINANCE_TRADE_API_KEY))`, truncated to **at least 128 bits** (32 hex chars).
- `read_key_fp` likewise from `BINANCE_API_KEY`.
- No signed call. The raw key and the inner hash are never stored or logged.
- A `*_key_fp` mismatch between a stamp and the current key → refuse the action (no write), alert.
- Truncation `quick_fp_hex_len`: default 32, range 32–64 (§4).

### 3.2 Stable account fingerprint

- `account_fp = sha256(venue || exchange account uid)`, truncated to `quick_fp_hex_len`.
- The uid is fetched **once** at `check-key`/onboarding through a signed **read**, then persisted. Never fetched on a hot path.
- **Fallback:** a per-venue, owner-confirmed account label in config (e.g. `quick_account_label_live`, `quick_account_label_demo`), used as the uid input when no uid is stored.
- **Open decision for Chana:** whether the signed-read uid fetch is allowed at all (it is a signed call, though read-only). Until decided, only the fallback label is proposed.

Key rotation on the same account changes `trade_key_fp`/`read_key_fp` but not `account_fp`, so ledger and lease keys stay stable.

## 4. Inert registry keys (PR-1 only)

Separate registry `quick_live/settings_inert.py`, **not** in `QUICK_CONFIG`; hidden from the `q settings` UI; no callback reads or writes these keys.

| Key | Alias | Default | Range |
|---|---|---|---|
| `quick_fp_hex_len` | `fplen` | 32 | 32–64 |
| `quick_db_busy_ms` | `dbbusy` | 3000 | 500–15000 |

Account-label fallback (§3.2), only if Chana accepts it: `quick_account_label_live` / `quick_account_label_demo` (text, default empty).

Known drift, not changed here: `quick_be_offset_pct` code default 0.2 / range 0–1 vs spec 0.10 / 0.02–0.5 (PR-5). `quick_night_start`, `quick_night_end`, `quick_auto_be_time` removals (PR-1b).

## 5. Mode parser (not wired)

`quick_live/mode.py::parse_quick_execute_mode(raw, assist_mode)`:
- trim, lowercase;
- `off|dryrun|testnet|live` → same;
- `on` (legacy) → follows `assist_execute_mode()`, flagged deprecated;
- unknown or empty → `off`;
- logs once per process when it maps an unknown value or sees legacy `on`.

Not called from `quick_execute_enabled()` or any existing path. `quick_execute_enabled()` stays `on` ∧ `ASSIST_EXECUTE∈{testnet,live}`. Precedence between the new parser and the existing gate is decided later. No compose/`.env.example` change; no flag enabled. `JARVISE_QUICK_GUARD` not parsed in PR-1.

## 6. Skeleton and tests

`src/jarvise_assist/quick_live/`: `__init__.py`, `identity.py` (frozen `ExecIdentity` + serialisation), `client.py` (`QuickExecClient` protocol, fully typed, only methods the spec names; `PaperAdapter` raises on every signed write), `mode.py`, `settings_inert.py`.
`FakeBinance` only under `tests/quick_live/`. No `BinanceAdapter`, no empty stubs. Nothing in `src/` imports a trade client from `quick_live/`.

Tests:
1. Migration: fresh DB → new version; running `migrate` twice is a no-op; upgrade from 47 leaves existing tables' schema unchanged.
2. Schema introspection matches §2 (columns, CHECKs, indexes, UNIQUE).
3. Append-only triggers reject UPDATE/DELETE on events.
4. Ledger UNIQUE dedup; planned-slot unique index.
5. `ExecIdentity` round-trip.
6. Key fingerprints: demo ≠ live for the same key; length ≥ 32 hex; raw key/inner hash absent from rows, logs, repr. `account_fp` stable across key change.
7. Adapter-raises pin: `PaperAdapter` raises on every signed-write method.
8. Mode parser table, including legacy `on`, empty, unknown.
9. Pin: `quick_execute_enabled()` returns the same result as today for every `JARVISE_QUICK_EXECUTE` value (`unset`, `off`, `on`, `dryrun`, `testnet`, `live`, junk) × `ASSIST_EXECUTE` values.
10. Aliases unique; do not collide with `xr: xc: xx: ms: ey: ec: qk: qr:`; callback ≤ 64 bytes at max id length. No callback writes hidden keys; `q settings` does not list them.
11. Main byte-identical: no diff in existing `src/` files except the migration list in `db.py` and the SCHEMA_VERSION pins.
12. ruff format/check, mypy, full pytest with coverage.

## 7. Open questions

- **Q1 (Chana):** allow a one-time signed READ to fetch the exchange account uid for `account_fp`? Fallback: owner-confirmed per-venue label.
- **Q2:** event append-only triggers vs backup/restore.
- **Q3:** parse `JARVISE_QUICK_GUARD` in PR-1 or PR-4a? Proposal: PR-4a.
- **Q4:** `cfg_version` type (proposed INTEGER).
- **Q5:** no FK from identity to `assist_exec_intent`.
- **Q6:** protocol method list — the spec names no methods for `QuickExecClient`; needs a list before code.
- **Q7:** Project Architecture asked for a partial unique index on `intent_id WHERE state='PLANNED'`. That allows only **one** PLANNED row per intent, but §3.2 pre-records three (`sl0`, `sl1`, `c0`). The DDL above uses the per-slot index `(intent_id, planned_slot) WHERE planned_slot IS NOT NULL` instead. Confirm with Project Architecture.

## 8. Differences from the parent spec

- Migration number 48 (or next free at merge), not the spec's 46.
- Table/column definitions are new.
- "Both key fingerprints" in the PR-1 row are **key** fingerprints; the stable `account_fp` is added separately (Project Architecture).
