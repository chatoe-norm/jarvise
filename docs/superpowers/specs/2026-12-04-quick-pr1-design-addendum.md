# Quick live PR-1 (foundations): design addendum

Status: Draft, fix round 3 of 3, FINAL (Chana approved t579u). Docs only; no code in this commit.
Parent spec: `docs/superpowers/specs/2026-12-04-quick-live-execution-design.md` (v6.1), §9 PR-1 row (line 812).
Base: origin/main `6c7284a` (branch rebased onto it).
Reviews folded in: Project Architecture (five design points), Claude design r1, Codex design r1, Claude design r2, Codex design r2, Claude design r3, Codex design r3. Fix mappings in §9.

PR-1 row: `quick_live/` skeleton, `ExecIdentity` (both key fingerprints, credential era), client protocol + `PaperAdapter` + `FakeBinance`, migration (identity, attempts incl. dispatch records and one-shot `PLANNED` rows, events, heartbeat, `rate_state`, ledger tables with namespaced dedup keys and watermarks; additive), mode parsing, inert registry keys (§5). Exit: Main byte-identical; migration idempotent; adapter-raises pin.

Out of scope: PR-1b, PR-2a (leases, fencing, stamping), PR-2b (ledger logic), PR-2c/2d/2e (§13d), PR-3 (transport, `BinanceAdapter`).

**Chana's decisions (2026-12-04), recorded as decided:**
- **Q1 — account identity source:** the **owner-confirmed label** path is used for this stage. The uid path is **deferred** until a supported futures endpoint that returns the account uid is verified (§3.2).
- **Q2 — key rotation with an open Quick trade:**
  - (1) While the owner's rotation confirmation is pending, **only protective actions** are allowed: re-place/restore a stop, reduce, close. **No new entry and no increase** (§3.3).
  - (2) After the owner confirms it is the same account, the current key fingerprints are compared against **`assist_quick_account`** (the current canonical row). The stamp key fingerprints in `assist_quick_identity` are **audit-only** from then on. Old previews/callbacks are still rejected after rotation (§3.3).

## 1. Migration number

`MIGRATIONS` in `src/jarvise_ingest/db.py` on origin/main `6c7284a` ends at **47 `partner_condition_settings`** (PR #453). The spec's "migration 46" and 47 are taken. PR-1 plans **48**, but takes **whatever number is free at merge**; re-check right before merge.

Strictly additive and idempotent: `CREATE TABLE IF NOT EXISTS`, `CREATE [UNIQUE] INDEX IF NOT EXISTS`, `CREATE TRIGGER IF NOT EXISTS`; no `ALTER` of existing tables; no data writes. `repair=True`.

**Rollback plan.** `src/jarvise/cli.py` has strict `user_version != SCHEMA_VERSION` checks (lines 573, 658, 835, 929, 1043; rollback note in `db.py` near line 2354). `src/jarvise_ingest/db_cli.py` and `src/jarvise_web/admin_partner_api.py` also import `SCHEMA_VERSION`. (`src/jarvise_assist/watch.py` only mentions it in a comment at line 1431; it does not import it.)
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

One row per venue. Holds the current canonical account identity, its source, the **current accepted** key fingerprints and the durable **per-venue** credential-era counter (§4.2 (a) "bump"; per-venue rule in §3.3). The raw uid, the raw label and any key are never stored.

```sql
CREATE TABLE IF NOT EXISTS assist_quick_account (
    venue               TEXT NOT NULL PRIMARY KEY CHECK (venue IN ('demo','live','paper')),
    account_fp          TEXT NOT NULL,
    fp_source           TEXT NOT NULL CHECK (fp_source IN ('uid','label')),
    fp_scheme           TEXT NOT NULL,           -- 'jvq-acctfp-v1'
    trade_key_fp        TEXT NOT NULL,
    read_key_fp         TEXT NOT NULL,
    credential_era      INTEGER NOT NULL DEFAULT 0 CHECK (credential_era >= 0),  -- per venue (§3.3)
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
    exchange_order_id     TEXT,                 -- the order this attempt created; 'algo:' prefix for algo ids (see note below)
    target_client_order_id   TEXT,              -- cancel only: client id of the targeted order; never in a UNIQUE
    target_exchange_order_id TEXT,              -- cancel only: exchange id of the targeted order; never in a UNIQUE
    created_at_ms         INTEGER NOT NULL,
    updated_at_ms         INTEGER NOT NULL,
    CHECK (leg = 'cancel' OR (target_client_order_id IS NULL AND target_exchange_order_id IS NULL)),
    CHECK (leg <> 'cancel' OR target_client_order_id IS NOT NULL OR target_exchange_order_id IS NOT NULL),
    CHECK (leg <> 'cancel' OR exchange_order_id IS NULL),  -- a cancel has no exchange id of its own (Claude r3 MINOR 4)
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

-- Attempts are never deleted: a PLANNED id is never reused, and the dispatch record cannot be
-- removed by deleting its row. Known SQLite limit: INSERT OR REPLACE deletes without firing
-- BEFORE DELETE triggers unless PRAGMA recursive_triggers = ON, so repo never uses
-- INSERT OR REPLACE / REPLACE on this table (test 5b).
CREATE TRIGGER IF NOT EXISTS assist_quick_attempt_no_delete
BEFORE DELETE ON assist_quick_attempt
BEGIN SELECT RAISE(ABORT, 'attempts are never deleted'); END;
```

**`orderId` vs `algoId` in one column (Claude r4 NIT).** `exchange_order_id` and `target_exchange_order_id`, and the partial unique index `uq_assist_quick_attempt_exchange_order`, hold both regular order ids and algo order ids, like the existing `order_or_algo_id` (`execute.py:806`, `:874`). Whether the two id spaces can overlap numerically for one symbol is unverified. Rule for PR-2a, which records ids: a regular order id is stored as its decimal string; an **algo order id is stored with the prefix `algo:`** (e.g. `algo:12345`), in both columns. The prefix keeps the two id spaces apart inside the UNIQUE. PR-1 only creates the columns.

**Cancel attempts (Codex r2 F2).** A `leg='cancel'` row records the order it cancels in `target_client_order_id` / `target_exchange_order_id`. Those columns are in no UNIQUE index, so a cancel can target an order whose creation attempt already holds the same `exchange_order_id`, and a cancel retry gets its own row. A Binance cancel response returns the **target's** `orderId`, never an id of its own. That `orderId` goes **only** into `target_exchange_order_id`; a cancel row's own `exchange_order_id` is always NULL, enforced by `CHECK (leg <> 'cancel' OR exchange_order_id IS NULL)`. Without it, storing the response `orderId` on the cancel row would hit `uq_assist_quick_attempt_exchange_order` against the creation attempt, and the cancel could not be recorded. The CHECKs enforce: only cancel rows carry targets, every cancel row names at least one target, and no cancel row has its own `exchange_order_id`. A cancel row's own `client_order_id` (NOT NULL) is a fresh id for the cancel attempt, never the target's client id; otherwise it would collide with the creation attempt's `UNIQUE (venue, account_fp, client_order_id)`.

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

**Realised and income rows (Claude r2 MINOR 5).**
- **One net signed row per exchange trade** (`source='trade'`, `source_id` = that `userTrades` trade id): `amount = realizedPnl + fee_signed`, with `fee_signed = −abs(fee)` (spec §4.3 "Signed cash flows"; "fees are costs"). Worked example: realizedPnl −10, commission 1 → `amount = −11`. PnL and commission are never two rows. "Trade" here is one `userTrades` fill, i.e. one spec §4.3 segment. Several fills of one Quick position are several rows, one per trade id, so each keeps its own `exchange_event_ts_ms` for day attribution.
- A funding payment is its own row: `source='income'`, `source_id` = income `tranId`, `entry_kind='realised'`.
- **State:** realised and income rows are booked facts, not reservations, so they are inserted with `state='consumed'` and never move to `open` or `released`. (`open`/`released` describe reservations; `consumed` on a reservation means it moved to exposure.)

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
  where `api_key` = `BINANCE_TRADE_API_KEY`. `read_key_fp` likewise from `BINANCE_API_KEY`.
- No signed call. Raw key and inner hash are never stored or logged.
- Known-answer vectors (api_key = `test-api-key`):
  - live: `6f9a0b10275f4e7e1d9ba6385a734978`
  - demo: `43cf4aea3bcb70b68e827467886886f2`

### 3.2 Stable account fingerprint — Q1 decided by Chana (2026-12-04): owner-confirmed label

- Encoding: `account_fp = hex(sha256(b"jvq-acctfp-v1\x00" + venue + b"\x00" + fp_source + b"\x00" + value))[:32]`, `fp_source ∈ {uid, label}`. Including `fp_source` makes uid and label namespaces distinct. For this stage `fp_source = 'label'`.
- **Decision (Q1, Chana, 2026-12-04):** account identity uses the **owner-confirmed label** path for this stage.
- **Label path (this stage):** a per-venue account label that the owner chooses and confirms.
  - **Normalisation before hashing, in this order:**
    1. Unicode NFC normalisation;
    2. trim leading and trailing whitespace (Unicode `str.strip()`, which also removes NBSP and ideographic space);
    3. **reject invisible format characters:** if any character has Unicode general category `Cf` (e.g. zero-width space U+200B, ZWNJ U+200C, ZWJ U+200D, BOM U+FEFF), the label is **refused**; it is not stripped silently;
    4. **case is preserved** (no case folding). Reason: case folding (especially `.lower()`) is locale-dependent for some scripts, and a label is an owner-chosen token. Consequence: `"Main"` and `"main"` are different labels and give different fingerprints. The owner prompt shows the exact normalised label that will be stored.
  - An **empty label after normalisation is refused**; no fingerprint is computed.
  - Written only by an **owner-only CLI step** (not a Telegram callback, not `q settings`), which sets `confirmed_by_owner = 1` and `confirmed_at_ms`.
  - A label does **not** bind to the actual exchange account; it is weaker than a uid. The owner prompt says so. This is why a key-fingerprint change always needs the owner's "same account" confirmation (§3.3).
- **uid path (deferred):** a one-time signed READ at `check-key` that returns the exchange account uid. It is **not used in this stage**: no supported futures endpoint on fapi/demo-fapi that returns a uid has been verified (the documented USD-M futures account responses do not expose one). It can be enabled later only after such an endpoint is verified on both hosts. Switching label → uid is then an explicit owner-confirmed migration that rewrites ledger/lease/rate keys in one transaction (later PR; not PR-1).
- `fp_source` is recorded in `assist_quick_account`. The canonical `account_fp` is **persisted once and never recomputed** from a changed length, normalisation or source.

**Which PR writes the account row (Claude r2 MINOR 4).** PR-1 only creates `assist_quick_account` (empty). The owner-only label CLI is **PR-2a**, together with identity stamping, because a stamp needs the canonical `account_fp` and the CLI is a Quick-only command (no Main file changes). **Before the venue's row exists** (or while `confirmed_by_owner = 0`): Quick is not armed on that venue. No Quick intent is stamped and no Quick write is sent; reads and alerts only. Existing Main behaviour is unaffected.

Vectors (`fp_source = label`, value = `123456`): live `6676042254d670a4faeb8ea8c89fc384`, demo `9d90c81999cd723dd0f143c2df8fafa0`.
Normalisation vectors (live, label): `"  123456  "` → `6676042254d670a4faeb8ea8c89fc384` (same as `123456`); `"Main"` → `8bfe55a949bb1441a7e09959505abbbc`; `"main"` → `6f7969f1bacbbf4378c36781e9501616` (case preserved, so different).
Cf-rejection vectors (live, label): `"\u200bMain"`, `"Main\u200c"`, `"\ufeffMain"`, `"Ma\u200din"` → **refused** (no fingerprint computed).
Deferred uid vectors (encoding only, not used in this stage; value = `123456`): live uid `161c61d658b8301820f7024eed2d3448`, demo uid `7c98d65fcbf97acbbdd86eaa55568844`.

### 3.3 Key rotation with an open Quick trade — Q2 decided by Chana (2026-12-04)

**Credential era is per venue.** `assist_quick_account` has one row per venue, so `credential_era` is a per-venue counter. It is bumped in two owner-only cases:
1. when the owner confirms a key rotation for that venue (below);
2. by an explicit owner-only CLI step **"bump era (venue)"** in **PR-2a** (same command family as the label and rotation-confirm steps). It is used at the spec §4.2(a) demo-window steps that say "bump the credential era": pre-window step 6 (line 344) and post-window step 2 (line 351). It increments that venue row's `credential_era` by 1 and changes nothing else (accepted keys and `rotation_pending` unchanged). Previews, callbacks and confirms issued before the bump then fail the token-era check.

A live→demo→live mode window does not bump an era automatically: no automatic code path bumps it. The spec's two demo-window bumps are done by the owner with "bump era (venue)". If the key fingerprints of a venue changed, that is handled as a rotation of that venue. The demo-window bumps not being automatic is recorded in §8. Stamps record the era of their own venue at stamp time.

**Detection.** For the venue's `assist_quick_account` row, compare the key fingerprints computed from the current env (`BINANCE_TRADE_API_KEY`, `BINANCE_API_KEY`) with the row's accepted `trade_key_fp`/`read_key_fp`. If `account_fp` and venue match but a key fingerprint differs: set `rotation_pending = 1` (if not already) and alert the owner. Detection never bumps the era and never changes the accepted key fingerprints.

**`rotation_pending` is cleared only by the owner's confirmation.** If the env keys go back to the accepted ones while a rotation is pending, `rotation_pending` **stays 1** and the pending rules below still apply, until the owner confirms. The current key fps may then equal the accepted ones while `rotation_pending = 1`; `keys_accepted` still returns false because of the pending flag, and the pending rules win.

**While `rotation_pending = 1` (decision 1):**
- **Allowed: protective actions only** — re-place/restore a protective stop (including resizing it after a TP or partial fill), reduce, close.
- **Refused: new entry and increase**, including entry/increase previews, callbacks and confirms. The era is not bumped until confirmation, so while pending these are refused by action class, not by era.
- Protective stops already on the exchange stay; the guard does not cancel them.
- **Ownership gate (spec §3.5.3, line 236):** every protective write while pending still requires the **complete fresh trade checkpoint against the stamped `position_gen`** (re-ingest trades to the end, recompute the residual). If the checkpoint fails or is incomplete, or the consistency check quarantines the generation (line 234), **no write is sent** and the **urgent repeating alert** is raised. This matters on the label path, where the guard cannot tell whether the new key belongs to a different account: the checkpoint stops a reduce-only close or stop from being sent to another account's same-symbol position. This names the gate; it does not change Chana's Q2(1) decision.
- Protective actions are signed with the **currently configured** keys. If a protective write fails (for example because the new key belongs to another account or lacks permission), the guard raises an **urgent repeating alert** and retries on the next pass; it never stops trying to protect. Consistent with spec §0(e) "No naked-position 'pause'" (line 37) and O-7 "no path that leaves a managed Quick naked on purpose" (line 988), and with `freeze_new`, where "new exposure is refused ... but protective and exit writes stay allowed" (lines 326-328).

**Owner confirmation (decision 2, option (a)).** Management continues normally **only after the owner confirms it is the same account**, through an owner-only CLI step (PR-2a, same command family as the label step). In one transaction:
- `rotation_pending = 0`;
- `trade_key_fp`/`read_key_fp` ← the current key fingerprints (they become the accepted keys);
- `credential_era` ← `credential_era + 1`;
- `account_fp` unchanged.

After confirmation, the **baseline for the key check is `assist_quick_account`**: an action is allowed when the current key fingerprints equal the accepted ones in that row (and venue and `account_fp` match). The stamp's `trade_key_fp`, `read_key_fp`, `trade_key_id`, `read_key_id` and `credential_era` in `assist_quick_identity` are **audit-only** from detection onward (while pending and after confirmation): they record what was current at stamp time and are never rewritten and never used to refuse an action. Otherwise the protective actions allowed while pending would be refused by a stamp-vs-current key mismatch. This refines spec §3.1 line 122 ("builds its client from the stamp ... fingerprint differs → refuse") for key fingerprints and era; the venue and `account_fp` checks of that line stay (listed in §8).

**Old previews, callbacks and confirms stay rejected.** Every preview/callback/confirm token carries the `credential_era` current when it was issued (the era of the venue's `assist_quick_account` row at issue time). At use, it is refused when that era differs from the row's current `credential_era` (older, or newer, which cannot be genuine). Because the era is bumped at confirmation, tokens issued before the rotation — and tokens issued while it was pending, which carry the pre-rotation era — are refused after confirmation, including after a restart (the era is in the DB).

**Restart.** `rotation_pending`, the accepted key fingerprints and `credential_era` are persisted in `assist_quick_account`, so the same decisions hold after a restart.

**Mismatch.** Venue or `account_fp` mismatch → refuse (no write), alert. No owner override in this addendum.

**PR-1 scope.** PR-1 ships the schema and a **pure policy function** `rotation_policy(rotation_pending, action_class, token_era, current_era)` in `quick_live/identity.py` (no I/O):
- `action_class` ∈ {`entry`, `increase`, `protective` (re-place/restore stop, reduce, close)}, classified by what the action does, whether it comes from the guard or from a preview/callback/confirm.
- `token_era`: the era carried by the preview/callback/confirm token, or `None` for guard/worker actions.
- Rules, in order: (1) `token_era` is not `None` and `token_era != current_era` → `refuse` (older **or newer**; a newer token era cannot be genuine, so fail closed); (2) `rotation_pending` and `action_class` ∈ {`entry`, `increase`} → `refuse`; (3) otherwise → `allow`.

| rotation_pending | action_class | token era vs current | Result |
|---|---|---|---|
| 0 | any | none / equal | allow |
| 0 | any | token older | refuse |
| 1 | `protective` | none / equal | allow |
| 1 | `entry`, `increase` | any | refuse |
| 1 | `protective` | token older | refuse |
| 0 or 1 | any | token newer | refuse (fail closed) |

**`keys_accepted` helper (Claude r3 MINOR 3).** PR-1 also ships a second pure function in `quick_live/identity.py`: `keys_accepted(current_trade_key_fp, current_read_key_fp, accepted_trade_key_fp, accepted_read_key_fp, rotation_pending) -> bool`. It returns true only when both current key fingerprints equal the accepted ones **and** `rotation_pending = 0`. So a rotation that is pending is never "accepted", even if the env keys reverted (NIT 2). Stamp key fingerprints are not inputs: they are audit-only. `rotation_policy` decides the action class; `keys_accepted` gates **entry, increase and normal management** (after the owner confirmed the rotation). **While a rotation is pending, a protective action needs `rotation_policy` = allow plus the §3.5.3 checkpoint, not `keys_accepted`** (Claude r4 MINOR): `keys_accepted` is false whenever `rotation_pending = 1`, and protective writes while pending are signed with the currently configured keys.

Neither function detects rotations, writes the account row or sends writes; the caller passes the values read from `assist_quick_account`. The guard and CLI use them from PR-2a/PR-4b.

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

`src/jarvise_assist/quick_live/`: `__init__.py`, `identity.py` (frozen `ExecIdentity` + serialisation; pure `rotation_policy` and `keys_accepted`, §3.3), `client.py` (`QuickExecClient` protocol, fully typed; `PaperAdapter`), `mode.py`, `settings_inert.py`.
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
| read | `symbol_filters(symbol)` | `symbol_filters` (public `exchangeInfo`; sizing) |
| signed read | `usdt_wallet_and_available()` | `usdt_wallet_and_available` (sizing) |
| signed write | `set_isolated(symbol)` | `set_isolated` (entry path) |
| signed write | `set_leverage(symbol, leverage)` | `set_leverage` (entry path) |
| signed write | `market_order(...)` | `market_order` |
| signed write | `place_algo_stop(...)` | `place_algo_stop` |
| signed write | `cancel_order(...)` | `cancel_order` |
| signed write | `cancel_algo(...)` | `cancel_algo` |
| signed write | `cancel_algo_by_client_id(...)` | `cancel_algo_by_client_id` |

**Excluded on purpose (Claude r3 NIT 3):**

| Method | Reason for exclusion |
|---|---|
| `assert_trade_key_safe` (`execute.py:482`) | Key-permission preflight against `/sapi/v1/account/apiRestrictions` (a different host, skipped on testnet) with a process-wide cache. It is an onboarding/`check-key` check, not a per-action execution call, and a Quick client must not depend on sapi. |
| `assert_account_modes` (`execute.py:513`) | Account-mode preflight (one-way position mode, single-asset margin) run once before entry (`execute.py:1841-1842`). Added to the protocol by the PR that owns entry preflight, not PR-1. |
| `all_open_orders` (`execute.py:639`) | Only concatenates `open_orders` and `open_algo_orders`, both already in the protocol. |
| `find_algo_by_client_id` (`execute.py:659`) | Scans `open_algo_orders` and returns `None` when not found; `query_algo_by_client_id` is the authoritative lookup and is in the protocol. |

`userTrades` and income reads are added when PR-2b/PR-4a need them. `PaperAdapter`: raises `SignedWriteRefused` on every **signed-write** method in the table (`set_isolated`, `set_leverage`, `market_order`, `place_algo_stop`, `cancel_order`, `cancel_algo`, `cancel_algo_by_client_id`); **no network I/O in PR-1**. Signed and public reads are served from injected stubs in PR-1 tests. The dry-run mark (§4.2) is supplied by an injected read-only mark provider; in PR-1 tests it is a stub.

Tests:
1. Migration: fresh DB → new version; `migrate` twice is a no-op; upgrade from 47 leaves existing tables unchanged.
2. Schema introspection matches §2 (columns, `NOT NULL` on text PKs, CHECKs, indexes, UNIQUE, triggers).
3. Text PK NULL rejected (identity, attempt, heartbeat, account).
4. Append-only triggers reject UPDATE/DELETE on events; `db prune` unaffected.
5. Dispatch-record trigger rejects changing a set `dispatch_*` column; allows setting a NULL one once.
5b. No-delete trigger rejects DELETE on attempts. `INSERT OR REPLACE` on an existing attempt is rejected only with `PRAGMA recursive_triggers = ON`; test documents the default-pragma behaviour and `repo` has no `REPLACE` on attempts (grep pin).
6. Ledger UNIQUE: exposure + realised for the same trade coexist; income funding row stored with event time; realised without event time rejected; a second realised row for the same trade id rejected; realised/income rows inserted with `state='consumed'`.
7. Attempt order-id UNIQUE and exchange-order partial unique; planned-slot unique. Cancel: creation attempt with `exchange_order_id=X`, then a `leg='cancel'` attempt with `target_exchange_order_id=X` succeeds, then a cancel retry (new attempt, same target) succeeds; cancel row without a target rejected; non-cancel row with a target rejected; a `leg='cancel'` row with its own `exchange_order_id` set (e.g. the response `orderId` of the target) rejected by CHECK; a cancel row with `exchange_order_id` NULL and `target_exchange_order_id=X` accepted while the creation attempt holds `exchange_order_id=X`.
8. Watermark PK includes `stream`; rate PK includes `scope`, `interval_s`.
9. `ExecIdentity` round-trip.
10. Fingerprints: known-answer vectors (§3.1, §3.2, including normalisation vectors); demo ≠ live; length 32; raw key/inner hash/raw label absent from rows, logs, repr; `account_fp` unchanged across key rotation; label trim (`"  123456  "` = `"123456"`); case preserved (`"Main"` ≠ `"main"`); empty/whitespace-only label refused; labels containing a `Cf` character (`"\u200bMain"`, `"Main\u200c"`, `"\ufeffMain"`, `"Ma\u200din"`) refused.
11. Adapter-raises pin: `PaperAdapter` raises on every signed-write method in the table; no network.
12. Mode parser table.
13. Pin: `quick_execute_enabled()` unchanged for every `JARVISE_QUICK_EXECUTE` value (`unset`, `off`, `on`, `dryrun`, `testnet`, `live`, junk) × `JARVISE_ASSIST_EXECUTE` values.
14. Aliases unique; do not collide with `xr: xc: xx: ms: ey: ec: qk: qr:`; callback ≤ 64 bytes at max id length; no callback writes hidden keys; `q settings` does not list them.
15. Main byte-identical: no diff in existing files except `src/jarvise_ingest/db.py` (migration list), the SCHEMA_VERSION pins, `tests/test_db_durability.py` repair list and `data/analytics/mvas-schema.sql` version comment.
16. Rotation policy (§3.3), two pure functions in `identity.py`, no DB:
    - `rotation_policy`: pending → `entry` and `increase` refused, `protective` allowed; not pending → all classes allowed when the token era is absent or equal; token era older or newer than current → refused (fail closed), whether pending or not.
    - `keys_accepted`: current fps = accepted fps and not pending → true; either key fp differs → false; fps equal but pending (keys reverted without owner confirmation) → false; stamp fps are not inputs, so a stamp with old key fps cannot change the result.
    - Codex's end-to-end sequence (detect rotation → protective allowed, entry refused → owner confirms → management action with new keys allowed → restart → still allowed, old-era preview/callback still refused) moves to **PR-2a**, where the account-row writer, confirmation CLI and guard exist.
17. ruff format/check, mypy, full pytest with coverage.

## 7. Questions

**Decided by Chana (2026-12-04):**
- **Q1:** account identity uses the owner-confirmed label path for this stage; uid path deferred until a supported futures endpoint is verified (§3.2).
- **Q2:** while a rotation confirmation is pending, only protective actions (re-place/restore stop, reduce, close); no new entry, no increase. After the owner confirms the same account, compare against `assist_quick_account`; stamp key fps are audit-only; old previews/callbacks stay rejected (§3.3).

**Open:**
- **Q3:** event retention for `assist_quick_event` (append-only triggers block DELETE); not in `db prune` list today. Attempts are never deleted (no-delete trigger, §2.3).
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
- Key rotation (Chana, 2026-12-04): after the owner confirms the same account, the key-fingerprint/era check uses the accepted keys in `assist_quick_account`, not the stamp (spec §3.1 line 122). Old previews/callbacks are refused by the era carried in the token (§3.3).
- Account identity uses an owner-confirmed label for this stage; the spec's "derived from the key's account" uid derivation is deferred (§3.2).
- Demo-window era bumps (Claude r3 MINOR 1): spec §4.2(a) pre-window step 6 and post-window step 2 say "bump the credential era". In this addendum no automatic path bumps the era; the owner performs those bumps with the explicit PR-2a owner-only CLI step "bump era (venue)" (§3.3). Otherwise the era is bumped only on an owner rotation confirmation.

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

### Fix round 2 (r2 → this revision)

| r2 finding | Fix |
|---|---|
| Claude r2 MAJOR 1 pending rotation blocks protection | §3.3 decision 1: protective actions allowed while pending (re-place/restore stop, reduce, close); no entry/increase; urgent repeating alert if a protective write fails |
| Claude r2 MAJOR 2 / Codex r2 F1 baseline after confirmation | §3.3 decision 2 option (a): compare against `assist_quick_account`; stamp key fps/era audit-only; token era check rejects old previews/callbacks; test 16 Codex sequence incl. restart |
| Claude r2 MINOR 1 protocol list | §6 adds `symbol_filters`, `usdt_wallet_and_available`, `set_isolated`, `set_leverage` |
| Claude r2 MINOR 2 test 16 not testable | test 16 tests pure `rotation_policy` in `identity.py` |
| Claude r2 MINOR 3 per-venue era | §2.2 comment, §3.3 "per venue" |
| Claude r2 MINOR 4 which PR writes account row | §3.2: PR-2a owner-only CLI; before row exists Quick not armed (no stamp, no write) |
| Claude r2 MINOR 5 realised rows | §2.7 one net signed row per exchange trade; `state='consumed'` |
| Claude r2 NIT 1 watch.py | §1 removed from import list |
| Claude r2 NIT 2 trade key env | §3.1 names `BINANCE_TRADE_API_KEY` |
| Claude r2 NIT 3 label normalisation | §3.2 NFC, trim, case preserved + vectors |
| Claude r2 NIT 4 attempt delete | §2.3 no-delete trigger; REPLACE limitation noted; test 5b |
| Codex r2 F2 cancel targets | §2.3 `target_client_order_id`, `target_exchange_order_id`, CHECKs; test 7 |
| Codex r2 F3 uid path conditional | §3.2 Q1 decision: label path; uid deferred |

### Fix round 3, FINAL (r3 → this revision)

| r3 finding | Fix |
|---|---|
| Claude r3 MINOR 1 demo-window era bump | §8 records the deviation; §3.3 adds PR-2a owner-only CLI "bump era (venue)" for §4.2(a) steps 6 and 2 |
| Claude r3 MINOR 2 checkpoint for protective writes while pending | §3.3 ownership gate: spec §3.5.3 fresh trade checkpoint against stamped `position_gen`; failure → no write + urgent alert |
| Claude r3 MINOR 3 test 16 not pure | §3.3 pure `keys_accepted` helper; test 16 uses only the two pure functions; Codex end-to-end sequence → PR-2a |
| Claude r3 MINOR 4 cancel row's own exchange id | §2.3 `CHECK (leg <> 'cancel' OR exchange_order_id IS NULL)`; response `orderId` only in `target_exchange_order_id`; test 7 |
| Claude r3 NIT 1 token_era > current_era | §3.3 rule (1) refuses any differing token era; table row |
| Claude r3 NIT 2 pending cleared only by owner | §3.3 "`rotation_pending` is cleared only by the owner's confirmation" |
| Claude r3 NIT 3 protocol exclusions | §6 "Excluded on purpose" table with reasons |
| Claude r3 NIT 4 Cf in labels | §3.2 normalisation step 3 rejects `Cf`; Cf-rejection vectors; test 10 |
