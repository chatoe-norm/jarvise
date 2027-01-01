# Quick live execution: ops runbook (skeleton)

Date: 2026-12-04

Status: Skeleton / draft, aligned with plan v6.1 (final). This document changes no flags and no behaviour. `JARVISE_QUICK_EXECUTE` stays off. Only Chana flips any flag, and never a VPS `.env` change without Chana's OK. `JARVISE_LIVE_TRADING` stays off.

Design spec: [docs/superpowers/specs/2026-12-04-quick-live-execution-design.md](../superpowers/specs/2026-12-04-quick-live-execution-design.md).

This page is the PR-9 skeleton from that spec §9, §4.2 and §13d. It is not an approval to open a testnet window, swap a key, enable limits, or enable Quick.

The spec body is the final plan v6.1. The two round-6 text items are closed in that spec: (1) the §8d cap test matches the all-in `proposed_U`; (2) restore is a separate per-symbol task, and the pass never waits on a restore. M-1, M-2 and M-3 are approved (M-1 on 2026-12-07 as option A; M-2 on 2026-12-07 12:22 with design decisions D1–D5, and the Redis unreadability rule as option A on 2026-12-07 13:11; M-3 on 2026-12-07 18:07 with design decisions D0–D10, default `observe`). M-4 still needs Chana's approval. Do not run a stage below, and do not treat this skeleton as approval to open a window, swap a key, or flip a flag. See [Open items pending v6 / Chana approval](../superpowers/specs/2026-12-04-quick-live-execution-design.md#open-items-pending-v6--chana-approval).

## Safety

- Never print `.env` values, API keys, private keys, or PEM contents. An `.env` backup is recorded by path only.
- The key swap and the key restore are owner-only steps. Compare fingerprints and key ids only. A mismatch aborts and keeps Main blocked.
- `check-key` output used here is the fingerprint and the withdraw/trade permission flags. Do not paste secrets from that output into chat, tickets, or this file.
- This runbook does not authorise a live order, a withdraw, or a transfer.

## Limits stay disabled

`quick_entry_types` default is **`market`**. Limit entries (GTD and GTX) stay off in both testnet options (a) and (b) until L-1, L-2 and L-3 all hold, each with recorded evidence (spec §3.4). Enabling limits is a settings change after that evidence, not a step in this skeleton.

## Proposals that touch Main

Copied from spec §13d (plan v6.1 final). M-1 was approved by Chana on 2026-12-07 as option A (read-only skip, no lease) and is the `quick_main_sweep_exempt` setting below. M-2 was approved by Chana on 2026-12-07 12:22 (D1–D5; Redis unreadability is option A, 2026-12-07 13:11) and is the venue-window gate below. M-3 was approved by Chana on 2026-12-07 18:07 (D0–D10) and is the shared-admission gate below. The shipped default stays `observe`. M-4 is not assumed approved. Safest default if that item is not approved:

| # | Proposal | Safest default if not approved |
|---|---|---|
| M-1 | Exempt Quick-owned ids from the Main `jv-` sweeps (`watch.py:190`, `watch.py:1784`, `execute.py:1430` `_orphan_cancel_after_close`, `execute.py:2885` pre-market). PR-2e. | Main unchanged; **limit entries stay disabled** (market-only). |
| M-2 | Window gate in the shared trade client (`venue_window` = `freeze_new` / `blocked`), covering futures and the spot `resolve_trade_auth` path. PR-2c. Approved 2026-12-07. | Gate is shipped. Option (a) still cannot run until the other preconditions below are done. |
| M-3 | Shared admission for Main new entries and Quick headroom. Approved 2026-12-07 18:07 (D0–D10). Default `observe`: Main entry confirms stay as they are today. `enforced` is an owner CLI change, not the shipped default. Live Quick stays refused in both modes. | Live Quick stays disabled until the owner sets `enforced` and the other live gates are met. |
| M-4 | Report change: existing Quick report (`quick.py:1140`) uses the ledger's day and gross-loss definition. | Report unchanged (display only). |

The PR-7 report change applies only if M-4 is approved. Until then the existing Quick report stays unchanged (display only). The card's cap line and enforcement read the ledger either way (spec §4.3, §9). Do not treat PR-7's report line as approved.

## Stages

Order from the spec: dry-run soak (Main stays live) → if (a), the window and restore → first live ramp. Chana chooses (a) or (b) at flip time (C-5). Recommendation in the spec: **(a)**.

### 1. Dry-run soak

- Mode: `JARVISE_QUICK_EXECUTE=dryrun`. No key change. Main stays live.
- `PaperAdapter` refuses every signed write. Paper entries and exits are simulated on the local journal. Dry-run entry is reachable only when mode is `dryrun`, the guard is `on`, and `q bot on` is set. Rows are venue `paper` and never reach a live client.
- `q bot on` arms the paper account once with label `paper-owner` if no row exists, then turns the toggle on. `q bot off` blocks new previews and confirms only. `q bot` shows toggle, mode, guard, account, and open paper trades.
- Fill model: a market entry or exit fills at the observed public mark; each fill charges the frozen Quick fee per side; there is no funding and no simulated wallet. When a stop and a take-profit both trigger on the same mark, the stop fills first.
- Exit (spec §8): at least `quick_soak_min_days` (default 3) and at least `quick_soak_min_trades` (default 10). No unprotected window longer than `quick_sla_detect_s`. Measured p99 inside the §3.5.9 formula. No duplicate attempts. Zero signed writes.
- Report: `jarvise assist quick-account soak-report [--db PATH] [--since-ms MS] [--until-ms MS]`. The command opens SQLite read-only and writes nothing. Start is `--since-ms`, otherwise the first `setting` event that set `quick_bot_enabled` to `on`. End is `--until-ms`, otherwise now. After a FAIL is fixed, pass a new `--since-ms` to restart the clock.
- Verdict `PASS` (exit 0): days and completed trades meet the minima, no trade is on hold, and every safety check passed. Verdict `FAIL` (exit 2): a signed write, duplicate, unprotected window, or latency bound failed, even if the day or trade minimum is not yet reached. Verdict `INSUFFICIENT` (exit 3): the run is short, a trade is `QUARANTINED` / `DETACHED` / `SETTLE_PENDING`, there is no start, or there is a trade but no `guard_pass` event. Trade PnL and R are information only.
- A deploy or restart while a paper trade is open can leave the position without a finished guard pass or a resting stop for longer than `quick_sla_detect_s` (default 45 s). That downtime counts as unprotected time.
- Result: TBD. Chana flips `dryrun`. This skeleton does not flip it.

### 2a. Testnet window (option (a), recommended)

Length `quick_testnet_window_min` (default 90, range 30–180). Window states (spec §4.2 (a), plan v6.1 final, with D2 option A where the spec differs): `closed → freeze_new → blocked → closed`. Stored in the DB and mirrored in Redis. Order the states `closed < freeze_new < blocked` and use `effective_state = max(DB state, Redis state)`. The DB row is authoritative.

Store rules (approved option A, plus H-C option 1 for a missing file or table):

- Window table present and no row, or Redis readable and missing key: that side is `closed`. A migrated database with no window row is `closed`.
- A missing database file or a missing window table: the DB side is `blocked`. `show` prints `db: unreadable` and `effective: blocked`.
- `REDIS_URL` unset, a Redis GET failure, or an unknown Redis value: the Redis side is `freeze_new`.
- DB unreadable, or a DB value that is not one of the three states: the DB side is `blocked`.

- effective `closed`: normal operation. Main matches today's requests, order, results, and copy.
- effective `freeze_new`: **new exposure is refused**, but protective and exit writes stay allowed. Protective means an HTTP DELETE of a futures order, algo order, batch cancel, or all-open-orders cancel, or a POST to a futures order or algo-order endpoint whose `reduceOnly` or `closePosition` is true (the exact string `true`, or boolean true). A batch order is protective only when every member is. Leverage, margin, position mode, spot, and any other path stay risk-adding even if they carry those flags. `freeze_new` is not a blanket block. An entry that fills during the drain can still get its stop.
- effective `blocked`: every signed write is refused except the allow-list. Signed GET reads are never gated. Spot `resolve_trade_auth` refuses unless the effective state is `closed`. The refusal is a fixed message with no key material. A missing key, while the window is closed, still returns no credentials.

M-2 (§13d) is approved and the gate is in the shared futures client and the spot auth path. Option (a) still cannot run: the other preconditions below are not done, and this page does not open a window. The window is time-boxed and does not restore the live key by itself. It keeps Main blocked until the post-window checklist is signed.

Preconditions in the spec, none of which this document performs: PR-1, PR-1b, PR-2a, PR-2b, PR-2c, PR-3, PR-4a, PR-4b, PR-5, PR-7 and PR-8 merged, and the dry-run soak done. PR-6a and PR-6b are preconditions only if limits are enabled. PR-2c touches Main execution (§13d M-2).

Run D-1…D-5. Run L-1 and L-2 only if limits are to be enabled. L-3 is M-1 (`quick_main_sweep_exempt`, approved 2026-12-07, option A, no lease).

Dispatch timing evidence: after a testnet close or trim, run `jarvise assist quick-account dispatch-report --venue demo --since-days 1`. Record `close_trim.count`, `close_trim.age_ms` p50/p90/p99/max, `close_trim.over_valid`, `close_trim.read_ms`, and the `stale_task` split (`barrier_record_or_task`, `fence`, `fence_checkpoint_age`, `total`). Unobserved legs report count 0. Timing events are never counted as refusals. The command opens SQLite read-only and writes nothing.

Probe orders are placed only by the owner-run `jarvise assist quick-demo-probe` CLI. It is demo-only: the base URL must be `https://demo-fapi.binance.com` and the venue must be `demo`, and both key fingerprints must match the stored demo row. The default is read-only (time, exchange limits, and symbol-scoped reads). `--order` places one far post-only limit and cancels it, and only after `--confirm quick-demo-probe:<SYMBOL>`. A live host is refused before any signed call. Writes are never retried. In `--evidence` mode the D-1 GET is read at most 3 times in total, 1 s apart, on `-2013`. After the D-1 DELETE is accepted, D-1 passes only when a GET by the same `clientAlgoId` returns `algoStatus` `CANCELED`. That post-cancel GET re-reads `NEW` or `-2013` at most 3 times in total, 1 s apart. Any other status or error fails D-1. A rejected or timed-out D-1 DELETE fails D-1, and its original response is kept in the evidence. The DELETE is never resent. Read-only mode still writes rate-state rows for venue `demo` in the local analytics database. A place that ends UNKNOWN can leave the GTX limit resting on the demo book; the owner checks open orders and cancels it there. Quick writes go through the Quick transport, not `BinanceTradeClient`. Main signing is unchanged. While the window is `blocked`, signed writes are limited to the spec §4.2 (a) allow-list: this probe, and origin=quick with stamped venue=demo and both fingerprints verified. The Quick transport and the Binance adapter refuse a probe allow unless the base URL is exactly `https://demo-fapi.binance.com` and the venue is `demo`. They refuse an allow whose venue does not match the transport, and they fill the trade and read fingerprints from the transport's own keys. Extend the window only by a new, explicit window.

### Venue-window commands

Owner-only, on the same `jarvise assist` CLI as the other owner commands. They do not place orders and they never print env values. A wrong confirm writes nothing.

```text
jarvise assist venue-window show
jarvise assist venue-window set closed --confirm venue-window:closed --reason "checklist signed"
jarvise assist venue-window set freeze_new --confirm venue-window:freeze_new --reason "drain"
jarvise assist venue-window set blocked --confirm venue-window:blocked --reason "key swap"
```

`set` checks the state, confirm, and reason before it opens the database. It then writes the DB row and an append-only audit row in one transaction, then one Redis `SET` of `jarvise:venue_window`. If that Redis write fails, the command reports `redis: failed` or `redis: unset` and stops. There is no retry. The DB row stays. The printed effective state is a fresh read of both stores after the write, using the store rules above (`REDIS_URL` unset or a failed mirror read counts as `freeze_new`). `show` is read-only and uses the same labels: DB, Redis, and effective.

### Shared admission

Owner-only. Approved 2026-12-07 18:07 with D0–D10. The default is `observe`. Nothing in this runbook switches it to `enforced`.

```text
jarvise assist shared-admission show
jarvise assist shared-admission set <observe|enforced> --confirm shared-admission:<mode> --reason "..."
```

`set` checks the mode, the confirm text, and the reason before it opens the database. A missing database file exits 2 and writes nothing. A wrong confirm exits 2 and writes nothing. There is no retry. One transaction writes `assist_quick_inert_setting` (`quick_ledger_shared_admission`) and one append-only row in `assist_shared_admission_audit`. `show` does not create a missing file and prints `shared-admission: unreadable` in that case. On an existing database it runs migrations, then prints the mode. The generic `q settings` setter cannot change this key; it returns `locked`.

| Setting | Default | Range | What it is |
|---|---|---|---|
| `quick_ledger_shared_admission` | observe | observe, enforced | Missing row is observe. Unreadable DB or unknown stored text is enforced. |
| `shared_reservation_ttl_s` | 600 | 60–3600 | Age after which a held Main reservation is ignored, and only when its intent is terminal or missing. |

`observe`: a Main new-entry confirm (`ey:` that is not origin quick) reads the mode row. It skips the headroom reads, the algo check, and the fold, and it does not insert a reservation. Quick does not add held Main rows. Release still looks up a held row and writes only when one exists. An unreadable mode fails closed: the confirm is treated as enforced, refuses `shared_unavailable`, and sends no order.

`enforced`: after the existing Main checks pass, and after the exchange reads, one `BEGIN IMMEDIATE` (busy timeout from `quick_db_busy_ms`, then restored) re-checks risk, margin, and algo slots, then inserts one `assist_shared_reservation` row (`source='main'`, `source_id` = the Main intent id). The row is in-flight headroom only. A filled position or a resting order is not reserved again. Release sets `released_at_ms` and `release_reason` and does not delete the row: `done` when the entry sequence finishes with the position visible, `failed` when a market order was logged (that release can leave a position), and `not_sent` when the sequence failed before that. A reservation exists only after Confirm, so a preview Cancel (`en:`) or a preview expiry does not release one. Each unreleased held Main reservation counts as one idea slot in the Main guard and the locked re-check. A Main row released inside the snapshot window takes an idea slot the same way. Quick in-flight does not take a Main slot. Each checker records the time before its exchange reads. Inside the locked re-check, a Main row released `done` or `failed` at or after that time still counts, and `not_sent`, `expired`, `cancelled`, and the other pre-send reasons do not. A Quick plan whose entry is terminal and filled at or after that time still counts. A missing or unreadable time still counts. Quick admission applies the same rule to Main rows. Recovery can still release a held row when that intent reaches a terminal status. `unknown` keeps the row until recovery writes a terminal status. A reservation older than `shared_reservation_ttl_s` is ignored by readers only when that intent is terminal or missing; a non-terminal intent keeps counting. A release that hits a database error is logged by exception class and leaves the row held. It does not change the owner text or the exchange calls. Reserved margin is notional divided by leverage and does not include the opening fee. A reservation stored while the account fingerprint is `unbound` is not seen by Quick after that account binds.

The Quick in-flight read inside the lock still scans the plan table linearly. That scan is fine at current sizes.

Only that Main new-entry path is gated. Reduce, exit, move-stop, order cancel, recovery stop placement, watch, spot, and origin-quick confirms are not.

Quick, when the mode is enforced, adds held Main `risk_usdt / unit` and `algo_slots` on top of its own headroom numbers. Live Quick admission still returns `live_admission_unavailable` before any of that, in both modes.

Known limitation, unchanged: Quick's Main price step returns `main_unpriced` for a non-reducing Main order, or an opening algo, that has no `risk_u`. Exchange orders do not carry `risk_u`, so a resting Main limit or opening algo would refuse every Quick admission. Main entries are market orders, so this stays latent.

| Setting | Default | Range | What it is |
|---|---|---|---|
| `JARVISE_VENUE_WINDOW_READ_TIMEOUT_S` | 3 | 0.2–30 | Redis socket timeout and SQLite busy wait for the window read. No cache. An invalid, non-finite, or out-of-range value uses 3 and logs a warning without the value. Jobs and web forward it. |
| `venue_window_hold_alert_min` | 30 | 5–180 | Minutes between repeat owner alerts while recovery holds a stop because the window is blocked. A missing or garbled value uses 30. Alert only: no order, and the 2 hour stale report stays. |

### 2b. Waiver (option (b))

See [Waiver requirements](#b-waiver-requirements-option-b). Main never leaves live. O-10 is met only if Chana waives or defers D-2…D-4 in writing. D-1 from a ledger copy is not affirmative evidence. Market-only is also the v6.1 (final) default, independent of (a) or (b).

### 3. First live ramp

- Live Quick entries also require `ASSIST_EXECUTE=live`, `check-key --assist-trade` ok, `JARVISE_QUICK_GUARD=on`, the external watchdog enabled, and `quick_ledger_shared_admission=enforced` (spec §4.1, §4.5, §13d M-3). M-3 is approved, and the shipped default remains `observe`, so live Quick stays refused until the owner sets `enforced` with the shared-admission command above. This page does not set it.
- Live Quick on a mixed position follows "release on mixed" (section "Mixed positions" below): the bot cancels its own orders, proves those cancels, then releases the whole position to the owner. It never sends a market close on a mixed position. Testnet evidence of that sequence is still required before live. Until then do not take the steps above for live.
- Under option (b): `quick_stage_live_risk_pct` 0.25 for the first `quick_stage_live_trades` (5) live trades, and `quick_max_concurrent` forced to `quick_stage_max_concurrent` (1). Chana reviews the first 5 trades. The first live ramp ends only on the owner's tap (spec §4.2 (b)).
- Spread defaults must already have passed [Spread-default validation](#spread-default-validation).
- Affirmative D-1…D-4, or a written waiver. D-5 is recorded with them. Limits stay disabled unless L-1, L-2 and L-3 hold.
- Result: TBD. Only Chana flips `live`.

## (a) Pre-window checklist

Copied from the spec §4.2 (a). Order is the safety property: freeze new exposure first, then drain, then the flat checks, then the complete block. Effective state is `max(DB, Redis)` under `closed < freeze_new < blocked`, with the store rules in [2a](#2a-testnet-window-option-a-recommended). Do not start the key swap until the earlier steps are signed. Never print the `.env` backup. These boxes are not a licence to run option (a); the preconditions above are still open.

- [ ] **1. Freeze new exposure first.** `jarvise assist venue-window set freeze_new --confirm venue-window:freeze_new --reason "..."`. From this instant no new entry (Main or Quick) can start. Protective and exit writes stay allowed: SL placement and replacement (`reduceOnly`), reduce-only closes, `closePosition`, and cancels.
- [ ] **2. Drain in-flight entries.** Wait for in-flight Main and Quick entry writes to reach a terminal outcome (spec §3.2), bounded by `quick_window_drain_s`. If an entry fills during the drain, its SL or emergency close is still allowed (`freeze_new`). Anything still UNKNOWN keeps the window from proceeding.
- [ ] **3. Authoritative checks.** Live positions = 0, open orders = 0, open algo orders = 0, non-terminal intents = 0, no `SETTLE_PENDING`, no armed legacy row, no pending preview or held callback. If a Main position is still open, the window does not proceed (protection stays allowed).
- [ ] **4. Then the complete block.** `jarvise assist venue-window set blocked --confirm venue-window:blocked --reason "..."`. Quiesce workers (jobs, listen, recovery, watch, scheduled auto-assist). While `blocked`, signed writes are only the allow-list in spec §4.2 (a): `jarvise assist quick-demo-probe` (demo host only, read-only unless `--order` or `--evidence`, both with `--confirm quick-demo-probe:<SYMBOL>`, never against live), and origin=quick with venue=demo and both fingerprints verified. The gate covers futures and the spot `resolve_trade_auth` path. Main stop placement is refused too. No filled position without a stop may be open when the window goes `blocked`.
- [ ] **5. Record fingerprints, not secrets.** On the VPS, read-only:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account key-fp --venue live`
  Record `trade_key_fp` and `read_key_fp`. Take an `.env` backup (never printed). Note the current credential era.
- [ ] **6. Owner-only key swap.** If a live account row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account bump-era --venue live --yes`. If a demo account row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account bump-era --venue demo --yes`. Do not run `bump-era` for a venue with no row; that command returns `not_armed`. Swap the keys to the demo keys (owner-only). Set `JARVISE_ASSIST_EXECUTE=testnet`, `JARVISE_QUICK_EXECUTE=testnet`, and `JARVISE_QUICK_GUARD=on`. Recreate the services that load `.env` ( `docker compose restart` keeps the old environment):
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate --no-deps jobs web`
  The listener and guard run in `jobs`. Chana's OK is required before any VPS `.env` edit.
- [ ] **7. Both keys swapped.** Inside the recreated listener container:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account key-fp --venue live`
  Both `trade_key_fp` and `read_key_fp` must differ from the step 5 values. If either is equal, abort and restore. Only then:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account key-fp --venue demo`
  If no demo row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account label --venue demo --label "..." --trade-key-fp <fp> --read-key-fp <fp> --yes`. If a demo row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account confirm-rotation --venue demo --trade-key-fp <fp> --read-key-fp <fp> --yes`. `confirm-rotation` already bumps the era; do not also `bump-era` after it. Then `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account setting set quick_max_concurrent 1 --yes`.

During the window, Main and account reads show errors because `BINANCE_API_KEY` and `BINANCE_TRADE_API_KEY` are demo keys and those paths still call the mainnet host. Quick card reads in testnet use mainnet public prices and demo signed GETs, so the demo key is not sent to mainnet.

**Run (this page does not open a window):** after step 7, record D-1…D-5 once, before the one Telegram trade:
`docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-demo-probe --symbol BTCUSDT --evidence --confirm quick-demo-probe:BTCUSDT > /opt/jarvise/data/quick-demo-evidence-BTCUSDT-$(date +%Y%m%dT%H%M%S).json`
The command prints one JSON document and writes no file; the owner saves that redirect. Each run uses a new file. Earlier evidence files must never be overwritten. The JSON's top-level `"ok"` is not the verdict; all five values in `"checks"` must be `"pass"`. Then one owner tap on `🧪 TESTNET ให้บอทเข้า`, then confirm. After the trade, `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account dispatch-report --venue demo --since-days 1`.

## (a) Post-window verification

All required before the block lifts. Copied from the spec §4.2 (a).

- [ ] **1. Terminal demo cleanup.** Flatten every demo position, cancel every demo order and algo order, and disarm every `venue=demo` row. Verify `positions=0, open orders=0, open algo=0` on the demo account.
- [ ] **2. Owner-only restore.** Stop workers. Restore the live keys from the `.env` backup (owner-only, never printed). If a live account row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account bump-era --venue live --yes`. If a demo account row exists: `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account bump-era --venue demo --yes`. The spec requires `JARVISE_ASSIST_EXECUTE=live` and `JARVISE_QUICK_EXECUTE=off`. Restore every other mode value from the `.env` backup. Recreate:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --force-recreate --no-deps jobs web`
  Chana's OK is required before any VPS `.env` edit.
- [ ] **3. Fingerprint match.** Inside `jobs`:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist quick-account key-fp --venue live`
  The printed `trade_key_fp` and `read_key_fp` must equal the values recorded in pre-window step 5. Require `match` true only if a live account row exists. A mismatch keeps Main blocked.
- [ ] **4. SQL audit (read-only).** No exec intent, watch registration or `assist_quick_trade` row created during the window is still non-terminal or armed. A demo callback replay is refused.
- [ ] **5. Owner lifts the block.** Only then `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist venue-window set closed --confirm venue-window:closed --reason "checklist signed"`. The lift is the audit row. Confirm with `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise assist venue-window show`.

## (b) Waiver requirements (option b)

Main never leaves live. Use this path only with a written waiver or deferral from Chana. Compensation, all settings (spec §4.2 (b)):

- [ ] Written waiver or deferral of D-2…D-4 is on file. D-1 from the ledger copy is recorded as **not** affirmative evidence.
- [ ] `quick_entry_types = market`. This is also the v6.1 (final) default, independent of (a) or (b). Limit entries (GTD and GTX) stay disabled until L-1, L-2 and L-3 hold.
- [ ] `quick_stage_live_risk_pct` 0.25 for the first `quick_stage_live_trades` (5) live trades.
- [ ] `quick_max_concurrent` forced to `quick_stage_max_concurrent` (1) during the ramp.
- [ ] An unknown 4xx is UNKNOWN and is queried, not treated as a clear reject.
- [ ] Chana reviews the first 5 trades. The ramp ends only on Chana's tap.

## D-1…D-5 evidence

A check passes only with a recorded demo response for the **actual adapter and endpoint** used by Quick: request id, response body, timestamp. History that is only "partly visible" in a ledger copy does not pass D-1. Do not paste secrets. Response bodies stored as evidence must be redacted of keys and signatures.

| Check | Evidence required | Result |
|---|---|---|
| D-1. Algo `POST /fapi/v1/algoOrder` on demo | Recorded demo response for the Quick adapter and this endpoint (request id, redacted response body, timestamp). A ledger-copy hint is not a pass. | TBD |
| D-2. Reduce-only STOP_MARKET accepted with no position open | Affirmative recorded demo response for that order on the Quick adapter. D-2 shows acceptance, not protection semantics. It does not by itself enable limits. | TBD |
| D-3. GTD minimum lead time | Recorded demo response confirming `goodTillDate` strictly more than 600 s, second precision. Informs `quick_limit_ttl_floor_min` (default 11). Required before limits are enabled. | TBD |
| D-4. Limit price-band error codes | Recorded demo responses naming the band codes. −4131 is the market counterparty check, not the band. Required before limits are enabled. | TBD |
| D-5. Stale timestamp → −1021 | A request signed with a stale timestamp is rejected with −1021 on both `/fapi/v1/order` and `/fapi/v1/algoOrder`. Informs spec §3.2. Does not create a fencing guarantee. | TBD |

## L-1…L-3 limit-enable evidence

Limits stay disabled until all three hold, for GTD and for GTX (spec §3.4). Evidence is recorded the same way as D-1…D-5: actual adapter, request id, redacted response, timestamp. Do not paste secrets.

| Check | Evidence required | If it does not hold |
|---|---|---|
| L-1. Venue-backed protection before the limit | Affirmative demo evidence that a reduce-only stop exists on the venue **before** the entry limit can fill: the stop is placed and verified first, and only then is the limit sent. | Limits stay disabled. |
| L-2. Consumed-stop coverage, including a bot outage | Affirmative evidence for a pre-stop that triggers (zero or partial fill) while the entry remainder is still working, including during a bot outage: either the venue itself cancels the remainder, or a second venue-resident stop covers later remainder fills. | Limits stay disabled. |
| L-3. No Main sweep of the Quick pre-stop | §13d M-1 is approved by Chana and merged (exempt Quick-owned ids, or an id prefix Main sweeps exclude). The exemption is `quick_main_sweep_exempt` (below). | Limits stay disabled until L-1 and L-2 hold as well. |

## Main sweep exemption

Hidden inert setting (not shown in `q settings`). Approved M-1, option A: no symbol lease.

| Setting | Alias | Default | Values |
|---|---|---|---|
| `quick_main_sweep_exempt` | `qswex` | `on` | `on` / `off` |

`on`: the four unscoped Main `jv-` sweeps (`watch.py` flat-check, `watch.py` orphan cancel, `execute.py` `_orphan_cancel_after_close`, `execute.py` pre-market) skip client ids Quick may still own on that symbol. Exempt states are `PLANNED` (including an unused slot), `RECORDED`, `SENT`, `ACCEPTED_NOT_TERMINAL`, `UNKNOWN_HELD`, and `WRITTEN_OFF`. `TERMINAL` is not exempt. `ABORTED` is not exempt: that row is written only before dispatch, so no order was sent.

`WRITTEN_OFF` stays exempt on purpose. Spec §3.2 item 7 adopts a written-off attempt that later shows up as an order, so Main must not delete it. `qswex off` is the global escape hatch.

The exempt set is read after the exchange open-algo list. `_orphan_cancel_after_close` reads it again before the direct sl0/sl1 cancels. An `assist_quick_order_ref` on the symbol contributes the same ids from its attempt when that attempt is exempt. The read is a SELECT on the caller's connection. A failed read cancels nothing on that symbol for that call.

`off` still reads the `assist_quick_inert_setting` row (one SELECT). It does not read `assist_quick_attempt` or `assist_quick_order_ref`. Those sweeps then cancel every `jv-` algo id.

A database without the migration 52 Quick tables fail-closes these Main `jv-` sweeps. The failure is logged with the exception class name only. Migration 53 runs on the first open_db in each process (repair=True). It adds the venue-window tables only. A missing window row is `closed`. A missing database file or a missing window table is `blocked`. `venue-window set` and `show` do not create a database file.

After a failed read, the close-triggered sweeps (the flat-check and the watch orphan cancel) are one-shot. The next Main pre-market sweep on that symbol is the retry. The flat site already sends its leftover notice.

The intent-scoped cleanup (`cancel_jv_orders_for_symbol` with `intent_id`) is unchanged. Limit entries stay disabled until L-1, L-2, and L-3 all hold.

## Spread-default validation

PR-4a logs spread, mark and last at every Quick confirm and every `quick_spread_sample_interval_s` (default 300 s) into `quick_spread_sample` (symbol, bid/ask spread bps, mark-last dev, quote age, ts). Read-only. Validate the defaults below against those **live spread logs before live**. Do not change a default from this page.

| Setting | v6.1 (final) default | What to check against the logs | Result |
|---|---|---|---|
| `quick_spread_bps_major` | 3 | 7 majors: admitted only at or under this, and under the hard ceiling | TBD |
| `quick_spread_bps_paxg` | 5 | PAXG: same | TBD |
| `quick_spread_pct_of_stop` | 5 (%) | Spread also ≤ this fraction of the stop distance | TBD |
| `quick_spread_hard_bps` | 10 | Nothing overrides this ceiling | TBD |
| `quick_mark_last_dev_pct` / `_paxg` | 0.15 / 0.25 | Mark vs last on majors / PAXG | TBD |
| `quick_entry_slip_pct` / `_paxg` | 0.10 / 0.15 | Entry slip vs planned entry | TBD |

Logging cadence and the quote-age keys are settings in spec §5.2 (`quick_quote_max_age_rest_ms` 3000; `quick_quote_max_age_ws_ms` 2000 stays inert until a WebSocket source exists). WebSocket quotes are a non-goal.

## Risk policy settings (PR-7b, read by admission)

These hidden inert keys are the bot-Quick risk policy. `admit_quick_entry` reads them inside the ledger transaction. It freezes a day record on the first attempt of the day that has a valid policy and a positive equity (USDT wallet plus unrealised PnL). Dry-run confirm (`qe:y`) calls `admit_quick_entry` on venue `paper`. A `live` venue is still refused before any read. Hand Quick is unchanged.

Before that confirm call-out PR, run `jarvise assist quick-account policy-check` read-only on the VPS. That needs owner OK. The seeded `quick_risk_pct` is 1.0 and the registry cap is 2U, so the check fails `cap_below_concurrent` until the owner picks a repair. Do not change the seed in code. PR-7b does not change it.

A mid-day `quick_risk_pct` edit stays `u_mismatch`. The new percentage applies on the next day record. Each day window is keyed by its start instant (`YYYY-MM-DD@HHMM`). Close time is the exit fill. A funding debit at that same millisecond counts toward the generation, and a day-window funding debit is counted on its exchange event time. `min(live equity, day-start equity)` sizing waits for the confirm call-out PR.

`quick_day_reset_time` defaults to **00:00 Asia/Bangkok** (decision D2). That is one value away from the spec's 07:30. The day starts at this clock. Before the reset time, the day is the previous calendar day.

A value of `0` turns that leg off: `quick_day_loss_cap_r`, `quick_day_loss_cap_pct`, and `quick_max_consec_losses`. `quick_unmapped_symbol_action` is not a setting. The only legal action is the constant `refuse`.

`quick_corr_groups` is `name=SYM,SYM;name=SYM`. Names are `[a-z0-9_]+`. Symbols are uppercase `[A-Z0-9]+USDT`. A symbol is in at most one group. The canonical text sorts groups by name and symbols by name. The default crypto group is the seven `ASSIST_SYMBOLS`. Gold is `PAXGUSDT`. A clock must be zero-padded `HH:MM` (`07:30`, not `7:30`).

Decimal text stored by the CLI drops trailing zeros, so the percent-cap default `1.0` is shown as `1`.

`jarvise assist quick-account setting set` and `clear` run the invariant check only for `quick_day_loss_cap_r`, `quick_day_loss_cap_pct`, `quick_cap_tol_pct`, `quick_max_concurrent`, `quick_cost_notional_per_u`, `quick_funding_horizon_h`, and `quick_funding_est_bps_per_8h`. The check refuses the write when the merged values break either comparison against the current `quick_risk_pct` and `quick_fee_bps_per_side`: `cap_U >= quick_max_concurrent` over enabled legs, and `cap_U × (1 + tol/100) >= quick_max_concurrent × (1 + c)`. The command prints `reason` `policy_invalid`, `detail` as the list of failed comparisons, plus `risk_pct` and `fee_bps_per_side` as the values it read. Reset time, groups, the streak keys, and the group cap write normally even when the current numbers already fail that check. At the registry default risk `0.5` and fee `6` bps, the defaults pass (`2 >= 2`, `2.04 >= 2.026`). The percent leg in U is `quick_day_loss_cap_pct / quick_risk_pct`. A database whose stored `quick_risk_pct` is above `0.5` can make the default percent leg smaller than `quick_max_concurrent`. On that already-invalid state, any invariant-key write that does not fix the invariant is refused too, including a write that does not make the numbers worse. `cap_U` is the minimum over the enabled legs. When the percent leg is that minimum, raising `quick_day_loss_cap_r` alone stays refused. The moves that pass are, at fee 6 bps and the default tolerance: lower `quick_max_concurrent`, raise `quick_day_loss_cap_pct` (or the leg that is the minimum) to at least `quick_max_concurrent × quick_risk_pct`, or set `quick_risk_pct` to `0.5`. At fee 30 bps the margin comparison can still fail a percent that passes at fee 6. The visible `quick_risk_pct` and `quick_fee_bps_per_side` are not checked when they are written. A pair that fails the comparison is refused at admission with `policy_invalid` and the comparison names in `detail`. At risk `1.0` and two slots, that percent leg is `2`. `jarvise assist quick-account streak-reenable --yes` clears only the streak lock and stamps `reenable_baseline_ms` from that command's clock. It does not clear the day cap. The Telegram command is a later PR.

| Key | Alias | Default | Range |
|---|---|---|---|
| `quick_day_loss_cap_r` | `qdcapr` | 2 | 0–10 (0 = leg off) |
| `quick_day_loss_cap_pct` | `qdcapp` | 1.0 | 0–10 (0 = leg off) |
| `quick_cap_tol_pct` | `qcaptol` | 2 | 0–10 |
| `quick_day_reset_time` | `qdreset` | 00:00 Asia/Bangkok | `HH:MM` |
| `quick_max_consec_losses` | `qstreak` | 2 | 0–20 (0 = off) |
| `quick_streak_min_r` | `qstrmin` | 0.1 | 0–1 |
| `quick_max_concurrent` | `qconc` | 2 | 1–5 |
| `quick_corr_groups` | `qgroups` | crypto = 7 majors; gold = PAXGUSDT | group list |
| `quick_group_same_dir_cap` | `qgrpcap` | 1 | 1–3 |
| `quick_cost_notional_per_u` | `qcostu` | 10 | 1–100 |
| `quick_funding_horizon_h` | `qfundh` | 8 | 0–24 |
| `quick_funding_est_bps_per_8h` | `qfundb` | 1 | 0–50 |

## PR-4a-1 (read side, not wired)

`QuickLedgerReader` and `run_feed_pass` are in the tree. Nothing schedules them yet: no jobs thread, no listen hook, and no confirm-path call. Migration 55 adds `assist_quick_feed_state`, `assist_quick_equity_sample`, `assist_quick_spread_sample`, and `assist_quick_alert_state`. The spread table stays empty until a later PR. The alert table holds the equity-sample failure streak: a failed sample alerts once and is not retried before `quick_equity_sample_interval_s`. The new inert keys are `quick_feed_interval_s` (30, range 5–600), `quick_equity_sample_interval_s` (300, range 0–3600, 0 = off), `quick_feed_stale_mult` (3, range 1–20), and `quick_alert_fail_passes` (3, range 1–20).

`jarvise assist quick-account clear-external` now does a fresh read for `--venue demo` or `--venue live`. Demo and live both use `BINANCE_API_KEY` plus `BINANCE_API_SECRET` or `BINANCE_API_PRIVATE_KEY_PATH`. A demo venue needs demo-host keys in those same variables. A paper venue, a demo/live venue with those variables unset, or a PEM that cannot be opened, returns `reader_unavailable` and writes nothing. A read key whose fingerprint is missing or does not match the stored `read_key_fp` for that venue and account returns `credential_mismatch` and writes nothing.

`policy-check` and `ledger-copy-check` open SQLite with `mode=ro` and write nothing. Their VPS runs are not done; Chana chooses the method. The seed `risk_pct` 1.0 check is `policy-check`: with the registry day-cap defaults it fails closed and prints a repair hint. `ledger-copy-check` counts open legacy Quick rows, plans, attempts, fills, unresolved attempts, and `assist_exec_log` rows whose endpoint mentions `algoOrder`. A ledger-copy hint is not D-1 evidence. It reads only tables named `assist_quick_%` plus `assist_exec_log`.

## PR-4a-2 (alert-only monitor)

The jobs process starts one daemon thread, `quick-monitor`, unless `JARVISE_QUICK_GUARD` is `off`. Unset, the mode is `alert`. `on` is the PR-4b protective mode (see "PR-4b" below); any other unknown value runs as `alert` and logs once. The thread owns a protection lane and a feed lane. While nothing is armed, a pass writes a heartbeat and makes no exchange call.

An alert-only protection pass reads up to `quick_guard_parallel` symbols at once. That is the full wave width. `quick_guard_pass_reserve` stays in the registry for PR-4b, which uses it to leave room for restore tasks. This PR does not subtract the reserve from the wave.

Turning the monitor off needs `JARVISE_QUICK_GUARD=off` in the jobs environment. That needs a compose line and a VPS `.env` value. This PR does not add either. Chana approves that change separately.

An attempt left at `ACCEPTED_NOT_TERMINAL` is queried and reported. The report can say it would mark the attempt terminal. This PR does not change the attempt state. An unarmed-position alert is raised only from positions a feed pass already read, and only while some other symbol is armed. With nothing armed there is no positions read and no such alert.

## PR-4a-3 (spread sampling and candle reader, off by default)

Spread sampling is **off** after merge: `quick_spread_sampling_on` defaults to `off`. While it is off, the monitor's third lane (`quick-sample`) wakes every `quick_spread_sample_interval_s` (300 s), reads the setting, and makes no request. The Quick confirm hook does nothing.

When the owner turns it on (`jarvise assist quick-account setting set quick_spread_sampling_on on --yes`, an owner action that this PR does not take), each cycle makes three unsigned GETs to the **live** public host (`fapi.binance.com`): all-symbols `ticker/bookTicker`, `premiumIndex` and `ticker/price`. No key, no signature. It writes one `assist_quick_spread_sample` row per Quick symbol (seven majors plus PAXGUSDT) with `venue=live`, `source=interval`, and deletes rows older than `quick_spread_retention_days` (30). The live host is used whatever the Quick execute mode is, because testnet spreads cannot validate live defaults. A 418/429 reply is recorded on the `live` venue, so it holds every later Quick read on the live venue too, signed ones included when Quick runs in live mode. That is the same IP. A hold skips the sample cycle; the lane does not stretch its interval. After the Quick confirm guards pass, a confirm also starts one background worker that reads the same three paths for that symbol and writes a `source=confirm` row if it finishes within `quick_confirm_sample_budget_ms` (1000). The budget bounds the result, not the thread: each read keeps a per-phase timeout of the budget rounded up to whole seconds, and a second confirm while a worker runs is skipped. The worker opens SQLite without running migrations. Known limit: in live Quick mode with sampling on, a worker write that lands between the registration transaction's first read and first write can make that registration fail with SQLite busy (the worker makes up to four writes: three rate observations and the sample insert). The confirm then fails closed and sends no order, as it already can with any other writer in the jobs process. Live Quick is not enabled; review this before it is. The confirm never waits for it, and a failure there never changes the confirm. `JARVISE_QUICK_GUARD=off` stops the sample lane with the rest of the monitor, and the confirm hook does nothing either.

`quote_age_ms` is the REST fetch age: local monotonic ms from sending the `bookTicker` request to recording the row. It is not the book's own `time` field, which is the last change of that book and is old on a quiet but current book such as PAXG. The three reads are sequential, so `mark_last_dev_pct` includes up to that age of drift between mark and last. Keep `quick_spread_sample_interval_s` at 60 or more: a slow cycle near the 30 s minimum can be taken for a stalled lane and restarted (harmless; the old lane's writes are fenced).

`jarvise assist quick-account spread-report [--symbol BTCUSDT] [--since-days 7] [--source interval|confirm|all]` opens SQLite with `mode=ro` and prints per-symbol p50/p90/p99/max of spread bps, mark-last deviation % and quote age, plus how many rows are beyond each registry threshold. `--source` defaults to `interval`; confirm rows are taken only at Quick confirms and are kept apart unless you pass `confirm` or `all`. `quick_spread_pct_of_stop` needs a stop distance and is not evaluated on a sample. Use it to fill the "Result" column of the Spread-default validation table. Rollback: `setting set quick_spread_sampling_on off --yes`.

New hidden keys: `quick_spread_sampling_on` (off), `quick_spread_sample_interval_s` (300, 30–3600), `quick_spread_retention_days` (30, 1–365), `quick_confirm_sample_budget_ms` (1000, 100–5000), the spec §5.2 thresholds `quick_spread_bps_major` / `_paxg` (3 / 5, 0.5–20), `quick_spread_pct_of_stop` (5, 1–25), `quick_spread_hard_bps` (10, 2–100), `quick_mark_last_dev_pct` / `_paxg` (0.15 / 0.25, 0.05–2), `quick_quote_max_age_rest_ms` (3000, 300–10000), and the candle keys `quick_candle_close_grace_s` (2, 0–30), `quick_candle_max_age_mult` (2, 1–5), `quick_candle_read_limit` (50, 5–1000). The thresholds are report-only in this PR. A write that puts `quick_spread_hard_bps` below either per-symbol threshold is refused with `spread_invariant:hard_bps`.

`quick_live/candles.py` reads futures klines (`1m 3m 5m 15m 1h 4h`), keeps closed bars only, and reports a gap or an old series as stale. Nothing calls it yet. The time stop and post-fill ATR (PR-5) will.

## PR-4a-4 (watchdog, coarse jobs health)

The web process starts one daemon thread, `quick-watchdog`. It reads SQLite only. It does not call Binance. The only network it can make is the existing Telegram `send_message` helper, and only after a claim row is inserted. `quick_unarmed_alert_on` stays on the guard: this thread does not read positions.

Before enabling the guard, run `jarvise assist quick-account policy-check` (SQLite `mode=ro`) and decide the seeded-risk repair. With the registry day-cap defaults the seed `risk_pct` 1.0 check fails closed until that repair is chosen.

Start spread logs with `jarvise assist quick-account setting set quick_spread_sampling_on on --yes`, let a soak of at least `quick_soak_min_days` (default 3) finish, then run `jarvise assist quick-account spread-report` and fill the Result column of the Spread-default validation table. Sampling stays off until that command.

Live Quick needs `JARVISE_QUICK_GUARD=on` (meaningful from PR-4b) and this watchdog. "watchdog alert tested" means: on one isolated demo or paper database that both web and jobs can see, not the live ledger, seed a fresh guard heartbeat and a D25-armed fixture on that same database, then stop jobs. Expect one Telegram alert within `quick_hb_miss_mult` × `quick_guard_interval_s` plus one `quick_watchdog_poll_s`. That bound is the staleness threshold plus one poll; it excludes SQLite and Telegram delays. Restart jobs and confirm the isolated jobs heartbeat advances and jobs `GET /healthz` `quick_guard_ok` recovers, and confirm the alert does not repeat inside `quick_alert_repeat_min`. A restart that does not advance the heartbeat is not a pass.

`quick_hb_miss_mult` × `quick_guard_interval_s` must exceed one guard pass (about 11 s per wave at the defaults). A product of those two settings that is shorter than a pass false-alerts.

The checked-in jobs Compose service does not forward `JARVISE_QUICK_GUARD`. The web container does not see `JARVISE_QUICK_GUARD`. This PR does not add a compose or env line.

Jobs does not write a heartbeat while the guard env is off (`start_quick_monitor` returns before any write), so switching jobs off means the previous heartbeat mode is left behind. A stale row is that old mode.

While a trade is armed, or the armed lookup fails, a stale heartbeat alerts whatever `guard_mode` says, including a stored `off`. A stored `off` stays silent only when nothing is armed and scope is `always`.

A missing heartbeat row is not off.

- Scope `armed` (the default) alerts when something is armed or the armed state cannot be read, and stays silent when the lookup succeeded and nothing is armed.
- The text is the same `ไม่มีแถว` page scope `always` already uses, listing the armed symbols, or `Quick` when that list is empty.
- Scope `always` alerts on a missing row either way. There is no startup grace.
- The page uses the same guard alert key as a stale heartbeat, so a later stale row inside `quick_alert_repeat_min` does not send again.
- D13 superseded by owner's decision 9 Dec 10:04 BKK.

The watchdog treats a row as stale from `updated_at_ms`. Jobs `/healthz` `quick_guard_ok` uses `last_ok_ms`. A guard that is alive but failing every pass still moves `updated_at_ms`, so the watchdog stays silent while `/healthz` says `quick_guard_ok` false. The guard's own alerts cover that. A heartbeat stamp further in the future than `max(threshold, 60 s)` is stale.

A dedup stamp (`claim_ms` or `last_sent_ms`) further ahead than the send lease is cleared on the watchdog's own keys. A stamp inside that lease can still mute for the lease after a clock rollback that stays inside the heartbeat skew. That is the within-skew limit.

`quick_alert_send_timeout_s` is the send budget. Each httpx phase (connect, read, write, pool) is that budget divided by four, and at least one second. The claim lease is the sum of those phases plus 2 seconds, so it covers the worst-case send. Another process may claim once the lease has expired, and not before.

If startup keeps failing, the web log shows `quick watchdog start gave up` once at CRITICAL. The watchdog is down. `jarvise_quick_watchdog_last_poll_ms` stays missing until a poll finishes.

Rate alerts follow `quick_watchdog_scope`. Scope `armed` pages for a 418 ban or a 429 cooldown only while something is armed or the armed lookup failed. Scope `always` pages either way. Ban and cooldown are separate keys per venue. An active ban suppresses that venue's cooldown page; a later 418 still pages on the ban key. When a trade is armed, the owner may get both the watchdog's rate page and the guard's own `rate_ban` page. The keys differ. A recovery does not delete `last_sent_ms`; the next alert waits for `quick_alert_repeat_min`. If Telegram accepts a send and the sent-mark fails, this process retries only the mark, including on a poll with nothing else to send, and does not send that page again until `quick_alert_repeat_min` has passed. Another process can still send once the claim lease described above expires. That is the duplicate window.

Jobs `GET /healthz` adds `quick_guard_ok` and `quick_guard_last_ok_age_s`. `quick_guard_ok` is true only while the guard row exists, `guard_mode` is not off, `last_ok_ms` is newer than the same miss bound, and the stamp is not further in the future than the tolerated skew. The age is whole seconds since `last_ok_ms`, or null when the row or the stamp is missing or the stamp is beyond that skew. The probe reads one row with a one-second busy budget. A lock, timeout, or other failed read keeps HTTP 200 and sets `quick_guard_ok` false with a null age. Modes stay off that body. `quick_mode`, `guard_mode`, and `last_ok_ms` are gauges on the token-gated `GET /metrics`: `jarvise_quick_mode`, `jarvise_quick_guard_mode`, and `jarvise_quick_guard_last_ok_ms`. Each scrape sets every known mode label, 1 for the current mode and 0 for the others. Web `GET /healthz` is unchanged. The watchdog sets `jarvise_quick_watchdog_last_poll_ms` on the web process metrics registry, which the existing web `GET /metrics` already renders. No new route was added.

A whole-VPS outage is silent. The watchdog runs on the same host as the database. An off-box ping is a later option.

Rollback for this PR: `JARVISE_QUICK_GUARD=off` only if the monitor misbehaves, and that still needs a compose line this PR does not add. Switching jobs off leaves the previous heartbeat mode behind. It alerts when that row goes stale and a trade is armed. The missing-row rule is the one in this section above. Sampling off is one CLI call, `setting set quick_spread_sampling_on off --yes`. Nothing in this PR was written on the exchange.

## PR-4b (protective guard, `JARVISE_QUICK_GUARD=on`)

PR-4b2 completes the protective guard code for [L-2 condition (a)](../superpowers/specs/2026-12-18-market-scan-quick-limit.md#l-2-amendment-owner-2026-12-18) once merged. Activation still requires evidence that the guard and the WORKING_LIMIT fast lane are deployed and running. Condition (d) still requires testnet evidence of the full partial-fill and remainder-cancel sequence. Keep limits disabled and leave the production guard in `alert`.

The jobs Compose file forwards `JARVISE_QUICK_GUARD` with the existing read-only `alert` default. In `on` mode the read pass only hands a symbol to a protective task; the task runs on its own thread with its own connection and reader, so a slow write cannot hold the next read pass.

A protective write needs all of: guard mode `on`; `JARVISE_ASSIST_EXECUTE` not `off` (this is checked first, before any adapter is chosen, so `off` selects no write at all, not even the simulated paper one); the row's stamped venue (`demo` needs `JARVISE_ASSIST_EXECUTE=testnet`, `live` needs `live`); `JARVISE_QUICK_EXECUTE` not narrowing it away (`dryrun` never reaches an exchange, `testnet` is demo only, `live` is live only; `JARVISE_QUICK_EXECUTE=off` alone still protects an already armed trade); the venue-window and rate gates inside the adapter; and the guard lease at the current epoch. `dryrun` on the paper venue (with the assist switch not `off`) reaches `PaperAdapter` only, which refuses every signed write. The environment is read again at every write boundary, so a task that outlives its starting route stops writing, and a paper route can never hand an operation to a signed adapter nor an exchange route to a `PaperAdapter`.

What it does, always from a fresh guard-scoped ownership checkpoint (see "Checkpoint reads" below: one symbol, one bounded read, ingested through the ledger's own transaction, nothing pending, contradicted or moved):

- Missing or uncovered stop: after `quick_guard_grace_s`, place `STOP_MARKET` with `quantity` and `reduceOnly`, `workingType=MARK_PRICE`, never `closePosition`, for the bot quantity only (a mixed position gets the bot share). The attempt row is written before the send. The old stop is not cancelled. A valid owner stop is accepted and nothing is sent.
- After `quick_guard_max_replace` failed Quick-owned replacements (a rejected POST including -2022, or a send that could not be verified by `quick_verify_reads` reads), close the bot residual with a reduce-only market order (§3.6) first, then alert. The alert says what was proven: "closed, confirmed from the book" only after a fresh complete checkpoint with zero bot residual, otherwise "close sent, not confirmed". An owner cancel and a refused send never count; a successful verified stop resets the count for that generation. A stop only counts as verified when the book shows our client id, the closing side, `STOP_MARKET`, `reduceOnly`, no `closePosition`, `MARK_PRICE`, the trigger sent and a remaining quantity not below the quantity sent.
- A positive bot residual below the stop minimum or one lot step goes through the existing reduce-only market close. The guard uses the exact residual capped at the proven holding and sends a Thai alert with the symbol and quantity if the close is refused or remains unproven.
- Budgets (§3.5.9). Every checkpoint runs under one deadline, `quick_reread_budget_s`. A write that takes longer than `quick_protect_write_budget_s`, or a stop that lands later than the write budget plus the verify reads after the first write, is not claimed as restored: a `budget_breach` event and the `sla_no_proof` alert are the result, never a silent longer wait. The checkpoint reads (clock, position, order book, algo book, an optional last price) share ONE symbol budget (`quick_guard_symbol_budget_s`, each read also capped by `quick_guard_read_timeout_s`) and the trade pages share their own (`quick_trades_max_pages` × `quick_guard_read_timeout_s`); a spent budget is `read_budget`/`trade_budget`, which is the same `budget_breach` + `sla_no_proof` as a missed `quick_reread_budget_s`. In protective mode, position, open orders, and open algo orders read concurrently with one reader per worker. All user-trades pages read in cursor order after those reads finish. A same-side reduction or a flat position with older trade evidence defers once. A repeat with the same quantities and trade evidence follows the ordinary mismatch path. A budget breach invalidates the finite SLA claim for the affected task. The transport timeout and the dispatch lease horizon are separate settings and are not stretched to hide a breach. Queued restore and close tasks start before queued settle and owner-request tasks.
- `quick_close_backoff_s` is a list of 1 to 9 waits in seconds (default `1,2`, each 0.2 to 30, no spaces). Close attempt 2 waits the first entry, attempt 3 the second, and the last entry repeats. A bad stored value stops the task; it is never replaced by the default.
- Close: bot residual only, each attempt with its own id (`c1`, `c2`, ...), at most `quick_close_attempts`, and one bounded duplicate for an `UNKNOWN_HELD` close (`quick_close_dup_max`) only when owner quantity is zero and the residual and generation did not move. Success is a fresh complete checkpoint with zero bot residual, then SETTLING.
- SETTLING / SETTLE_PENDING cancel only orders that one of the intent's own attempt rows names, query until terminal, and never free risk on a guess. A bot residual above zero is **not** a late fill by itself. It is a late fill only when fresh attributed entry-direction fills (trade ids at or after the ledger watermark recorded when this settle began) or the entry order's final `executedQty` (venue answer above the ledger's entry fills) prove one. Only then does `quick_late_fill_action` apply: `close` closes the bot quantity reduce-only, `protect` covers it, and a late fill after a stop fill is always closed. Any other residual (an owner partial close, a TP1 exit, a position already ingested before the settle began) returns to `OPEN` when a stop covers it, and gets the normal stop restore when it does not; it is never closed for being open. While an entry remainder is still not proven terminal, or the venue's `executedQty` is above the ledger or could not be asked, the intent stays `SETTLE_PENDING` with its stop, reservation and risk. Residual zero cleans up only once the entry is accounted for.
- Release keeps the stop and keeps the reservation. Our own take-profit and entry-remainder orders are cancelled and the intent only becomes `RELEASED_OPEN` once a query shows each of them terminal; until then it stays `OPEN`, the request stays open, `release_pending` is alerted, and every pass retries.
- Detach and quarantine (evidence classes). One signed position never suffices. A task acts only when its own complete checkpoint shows the class and a second checkpoint, `quick_verify_gap_ms` later, shows the same class with the same ledger watermark, generation, bot and exchange quantity and exchange side. Not repeated: `evidence_unconfirmed`, no state change, no write, the stop and reservation stay (a restore or close is blocked and alerted, never sent on that claim). *Flip* (complete checkpoint, bot quantity above zero on one side, a non-zero venue position on the other) and *owner-only* (complete checkpoint, the ledger explains the venue position and holds no bot quantity at all; this class belongs to the evidence task alone, so restore, close and settle are never redirected by it): the intent is `DETACHED`, no stop for the old direction is placed, and no market order is ever sent for either class (a known owner position is not closed). Both use the `detached` alert, which says "flipped or the owner's". Our entry and TP orders are cancelled (only orders our attempt rows name, only through the normal mode, lease and fence path); our stop stays, because a reduce-only stop in the bot's direction cannot add to the owner's opposite position, and is cancelled only when no bot quantity is left and the venue position is on the stop's own closing side (it would close owner quantity). `DETACHED` is set only after every cancel is proven terminal, otherwise `detach_pending` and the next pass retries; with no write route nothing is cancelled and the state does not change. *Ambiguity* (the ledger and the venue contradict each other: `conflict`, bot quantity above the venue position, or `ledger_position_mismatch`, the stored trades do not explain the venue position, seen twice with the same reason): `QUARANTINED`, fresh management stops, the stop and the reservation stay, our own entry and TP orders are cancelled when a route allows it and the open count is recorded in the `quarantine` event. Waits (a pending fill, a failed read, a newer trade, a stale ledger, a budget breach) are not evidence and change nothing. The read pass carries the venue position's side apart from the bot's proved side (`GuardSnapshot.exchange_side`/`bot_side`; `side`, which coverage is judged on, is unchanged). When the bot holds quantity under an intent and the venue shows the other side, the pass hands the protective hook one more, hook-only `side_mismatch` action, even when the position looks covered. It is not recorded or alerted, so alert mode is exactly as before. The evidence task starts for an `OPEN`/`PROTECTED` intent on `side_mismatch`, `no_bot_qty` (venue position, no bot quantity) or `incomplete_checkpoint`; a stop to restore or a position to close still goes first, and restore and close take their own two checkpoints before any write. These reports are only claims: no management write goes out until two consistent fresh checkpoints agree, and a wait, an unconfirmed claim or a closed/held state writes nothing. A held intent (`RELEASED_OPEN`, `DETACHED`, `QUARANTINED`) is never restored, closed or re-judged by it.
- Checkpoint reads (`protect_ingest.py`; `ledger.ingest_fills` is not used by the guard). A checkpoint touches only the `ScopedReader` surface for ONE symbol: the exchange clock, `positionRisk(symbol)`, strict `openOrders(symbol)`, strict `openAlgoOrders(symbol)`, then `userTrades(symbol, fromId)` for at most `quick_trades_max_pages` sequential pages of `quick_trades_page_limit` rows (a full last page is `trades_truncated`, never complete). It never reads an account-wide list, account figures, wallet or income, never queries an attempt or an algo parent, and never gathers other tracked symbols. It starts from the stored trade cursor (or the live generation's first trade id when there is no cursor). Identity resolves from the local attempt and order-ref tables plus the ids visible in the book it just read; an attempt that is not on that book, or an algo child whose id is unknown, leaves its trades pending and the checkpoint incomplete (no new management write, alert path). What it observed is stored through the ledger's own `_run_facts`/`reconcile_symbol_in_tx` (same fold, ownership and conservation check as the regular path) in one transaction that first re-checks the watermark tuple and generation anchor read before the network: if either moved (another writer, a regular ingest) nothing is written and the result is `ledger_watermark`. A position with no `updateTime`, a non-integer or non-positive exchange clock, a hedge-mode row, a malformed trade row or a position that the stored fills do not explain is incomplete (`ledger_snapshot_time`, `read_failed`, `hedge`, `trade`, `ledger_position_mismatch`). The orders and position that were ingested are the ones the checkpoint uses; there is no second read after the ingest. A trade that lands between the position read and the trade page shows up as a position mismatch, so that checkpoint is incomplete and is simply retried by the task's re-read loop. Per-attempt queries still exist elsewhere, by design and scoped to one symbol and our own client ids: stop verification, `sync_attempts` (terminal proof of our cancels) and the late-fill `executedQty` ask.
- Strict reads. Checkpoints and stop verification read open orders and open algo orders with `strict=True`. A transport error, a refusal, a timeout, a malformed body or a non-object row is "not read" (`read_failed`, or `unverified`/`read_error` after a stop write); only a well-formed empty list is an authoritative empty book. A stop write whose verify reads could not be made is not counted as a failed replacement (it would count toward closing a trade that may be covered); the attempt row stays as possibly placed, so no duplicate is sent, and the next checkpoint reads the book.
- Last price. It is asked only when an owner `CONTRACT_PRICE` stop is on the book, and again at every checkpoint (never cached as permanent). If it is unavailable, non-positive or not a number, that owner stop is not counted as cover (no false proof), the checkpoint stays complete, our own `MARK_PRICE` stop may be placed on top (the owner's stop is left alone), and every such checkpoint writes a `last_unavailable` event and the `stale_last` alert (through the usual repeat window).
- Owner entry points record a request and nothing else; the guard task (which holds the lease) does the work from a fresh checkpoint. Telegram: the `qg:` callback namespace, through the existing owner-chat gate in `listen.py`. A release card button carries the generation and ledger watermark it was drawn with; the first tap asks to confirm, the second records `release_requested`; a stale generation or watermark is refused on either tap and again when the task runs. A release is refused while the bot quantity has no covering stop. There is no button that closes owner quantity. Legacy re-arm is the CLI command `jarvise assist quick-account rearm-legacy --venue --symbol --intent-id --confirm rearm:<SYMBOL>:<intent id> [--account-fp] [--db]`: it needs the exact confirm text and a Quick intent whose lifecycle, identity and attempt rows all match the venue, account and symbol, records `rearm_requested`, and sends no order. The guard task then takes a fresh checkpoint (positive bot residual, no flip) and re-places the stop through the normal restore path. Nothing is adopted implicitly.

Limits stay disabled (`quick_entry_types=market`). Exactly what is wired for the WORKING_LIMIT fast lane (§3.5, PR-6): (1) `choose_task` returns no task for a `WORKING_LIMIT` intent whatever the read pass reports, so the protective guard never starts a restore, close, settle or evidence task on one and no guard path sends on it; (2) `ProtectHooks.fast_lane_ids(conn, venue, account_fp)` is the PR-6 seam: database-only, it returns an empty list without a query while its `entry_types` (constructor value, default `market`) holds no `limit`, and otherwise only lists intent ids; nothing in the guard calls it. There is no `quick_entry_types` or `quick_limit_poll_s` setting in this branch and no limit poller, so the lane is idle by construction, with no reader, writer or transport opened for it. With the existing paper route enabled, the monitor verifies the stamped paper trade and its attributed fill in the paper ledger and records simulated protection through the `PaperAdapter` path. That adapter refuses signed writes.

Known limits of this PR (nothing here was exercised on a venue):

- The mismatch claim needs an open intent with bot quantity in the ledger view the read pass loads. With no open intent on the symbol there is nothing to detach, so nothing is handed over (alert path as before). An intent in `WORKING_LIMIT` or a held state is never routed to the evidence task. If a flat venue position with bot quantity still in the ledger is handed to the evidence task, the ledger reports it as `ledger_position_mismatch` and, seen twice, the intent is quarantined (stop kept); it is never closed. Whether the read pass hands such a symbol over depends on its decided actions (a `book_flat` settle goes to the settle task instead).
- An owner-only detach cancels our own entry and TP orders and also our reduce-only stop when it would close owner quantity (no bot quantity, venue position on the stop's closing side), which leaves that owner position without our stop by design; the `detached` alert is the only notice.
- Late-fill proof depends on the entry order being queryable by its client id; an entry with no attempt row is treated as accounted. A fill ingested before the settle began is treated as an ordinary position, which is the safe side but means a fill that raced the settle start is covered or restored, not closed.
- The guard checkpoint does not query algo parents or unresolved attempts over the network, so a stop that fired while the book was not watching (its child order id unknown) keeps the checkpoint incomplete until the regular ledger path or the algo book resolves it. Separately, a checkpoint that finds the stored cursor far behind needs more than `quick_trades_max_pages` pages and stays `trades_truncated` until the regular ledger ingest catches the cursor up; the guard never walks past its cap.
- Settle and evidence tasks append one event per pass while pending; the pending history is read back from those events and is not compacted.
- Detach waits for cancel proof; if the venue never proves a cancel, the intent stays in its old state with `detach_pending` repeating each pass, by design.
- Guard verification uses fake venue responses, `PaperAdapter`, and isolated SQLite.

## PR-5a (take-profit ladder: TP2, TP terminal state, resize)

Runs only inside the PR-4b protective guard (`JARVISE_QUICK_GUARD=on` plus the same route, lease and fence gates). With the guard at `alert` or `off`, or a closed route, the ladder sends nothing. Break-even, the time stop and post-fill trim are PR-5b and are not in this PR.

- Setting `quick_tp2_r` (default `2`): `0` turns TP2 off, otherwise 0.5 to 10 and strictly above `quick_tp1_r`. The rule is checked on every write of either key, including `reset` of `quick_tp1_r` (one key or `all`) and `clear` of `quick_tp2_r`; a write that would break it is refused and writes nothing. A stored pair that breaks it anyway (old data, a direct edit) is not used: that trade gets no TP2 and the owner is told once.
- When it runs: last in task order (after restore, close, settle, evidence and release), only for an `OPEN`/`PROTECTED` intent the read pass found covered, and only when the ledger watermark, the generation or our own attempt rows moved since the ladder's last look, or the read pass saw one of our attempts turn terminal. That check is database-only.
- The plan is frozen on the first look and stored as a `protect_ladder` `plan` event: entry base (attributed entry fill prices, else the confirmed preview entry), the confirmed stop, TP1 distance and share from the confirmed preview `cfg` (the entry sequence's own fallbacks), and `quick_tp2_r` as read at that moment. A later setting change does not move a live trade's TPs.
- TP1 is the TP1 share of the bot residual (`tp1_leg_qty`, same lot and min-notional rules as the entry); TP2 is the rest of the bot residual, floored to the lot step, and is skipped below the minimum. Both are `TAKE_PROFIT_MARKET`, `reduceOnly`, explicit quantity, `MARK_PRICE`, never `closePosition`, with client ids `jv-<id>-t1<n>` / `jv-<id>-t2<n>`, and each is read back on the algo book before it counts. A TP whose trigger is already through the mark is skipped (no market exit is sent instead).
- Terminal state: a TP that filled (attempt `FILLED`, or any attributed fill of that leg) is consumed and never placed again, also after a restart. Owner cancellation ends the leg. A confirmed rejection follows the bounded retry rule below. A TP whose answer was lost (`UNKNOWN_HELD`), or that is accepted but not resting as `NEW`, blocks every ladder write until a query proves it; the owner gets `tp_unknown` and nothing is re-sent.
- Resize of take profits: when a resting TP of ours no longer matches the plan for the bot residual (for example after a partial TP1 fill the remainder moves to TP2, or after an owner reduction), it is cancelled and proven terminal by query before the replacement is placed, so resting TP quantity never exceeds the bot residual. An unproven cancel places nothing.
- Resize of the stop (§3.6, new verified `STOP_MARKET` first, then cancel the old one): when the bot residual is below the size of our resting stop, the ladder places one more `STOP_MARKET` of exactly the residual at the same trigger, reads it back on the book, takes a fresh complete checkpoint in which that stop covers the residual alone, and only then cancels the old stop and proves the cancel terminal. This is not the generic fence (`decide_leg_send` still refuses a second accepted `sl` attempt, spec §8d, and `protect_gate.py` is unchanged). It goes through the same `send_write` / adapter / `record_attempt` / lease path with a narrow `fence.StopSwapProof`. The proof is required: a fresh complete checkpoint; exactly one known accepted resting stop of ours, named by attempt and client id, on the same venue, account, intent, symbol and generation; no `RECORDED`, `SENT` or `UNKNOWN_HELD` attempt and no unresolved cancel, close or trim on the symbol; a reduce-only `STOP_MARKET` at the same or a tighter trigger, `MARK_PRICE`, never `closePosition`, quantity at most the fresh bot residual and no larger than the stop it replaces. It is checked in pure form, again inside the record-attempt transaction (stored prior state, generation, trade watermark, intent state) and again against the request parameters at the payload boundary, so a stale or altered proof signs nothing. At most two stops of ours rest at once; a third is never placed. If the new stop is rejected, unverified or the re-read is not complete, the old stop stays and nothing is re-sent; after a restart, the next look finds the exact stop and retries only the cancel. A residual below the stop minimum or one lot step goes through the PR-4b2 residual close (reduce-only market, bot residual only) with its Thai alert instead. Where a swap cannot be proven the larger stop is kept (it still covers the bot), `stop_oversize` is recorded, and the owner is told when owner quantity shares the position.
- Owner reductions (§3.5.3, `quick_reduction_alloc`): the ledger projection walks the symbol's stored trades in order. A generation starts flat, so owner quantity is exactly the same-direction trades the plan does not own. A bot-origin reducing trade (our stop, TP, close, trim) debits the bot first. An owner or unattributed reducing trade debits owner quantity first (`owner_first`, default) or both holdings in proportion (`pro_rata`); an excess falls on the bot. The bot residual is `entry - own exits - owner reductions taken from the bot`, and the bot's share of such a trade's realised PnL and fee is counted as the bot's loss. The rule is frozen per plan as an `alloc_rule` event at the first ingest that stores a trade against it, so a later setting change never moves a live generation. Anything the walk cannot place stays the old ownership hit (`QUARANTINED` path): a trade that takes the position to zero or through it, a reduction by another Quick plan's order, a reduction while one of our reducing attempts is unresolved or a reference conflict exists, a share larger than what that side holds, and any position the stored trades do not explain.
- `quick_tp_retry` (default `on`): a TP the venue rejected gets a new attempt only while rejections of that leg stay below `quick_guard_max_replace`; `off` never retries. An owner cancel, an unknown outcome and an accepted TP that is not resting never retry.
- FLAT: unchanged settle rules. After TP2 (or any exit) the intent becomes `CLEANED` only with a zero bot residual and every one of our TP and stop attempts proven terminal; an acknowledged cancel the book still shows keeps `SETTLE_PENDING`. Owner orders are never cancelled.

Known limits of this PR (recorded, not worked around):

- Owner reductions that cannot be proven stay quarantined by design (see above). A close of the whole position by an owner order, a sale through zero, or a reduction while one of our reducing attempts has no mapped answer is not allocated; the owner clears it with the existing `clear-external` command once flat.
- A plain owner partial sale is now classified as reducing the bot when the owner holds nothing: the fixtures that treated it as a contradiction (`test_ledger_rf3` H1, `test_ledger_rf5` H1, `test_ledger_matrix_rest` P2, the PR-4b2 owner-partial-close case and the `clear-external` matrix) were revised to the new classification or to a sale through zero.
- The stop swap holds two stops for a short time. If the venue accepts the new stop and the cancel of the old one is never proven, both rest and the owner is told (`stop_swap_unproven`). On a mixed position that window can close owner quantity; see "Mixed positions" below.
- `pro_rata` splits with Decimal division at 28 digits; a dust difference below `quick_ledger_qty_epsilon` is absorbed, not reported.
- After a TP2 fill with owner quantity still open, the existing owner-only evidence path (`DETACHED`) applies, not `FLAT`.
- A TP skipped because its trigger was already through the mark is looked at again only when the ledger or our attempts move.
- Not exercised on a venue: the swap and the allocation are verified on `FakeBinance`, the scripted PR-4b test world and isolated SQLite only.

## PR-5b (break-even, time stop, post-fill risk check)

Same gates as PR-5a: only inside the PR-4b protective guard, the route/lease/fence gates unchanged (`protect_gate.py` untouched), exchange route only. The paper route runs none of it: no sample, no candle read, no write. Every write is reduce-only with an explicit quantity, never `closePosition`, from a fresh complete checkpoint through `send_write` (attempt row first, lease, read-back). Owner orders and owner quantity are never touched. No schema change: state is append-only `assist_quick_event` rows of kind `protect_manage` (plan, post-fill, break-even and time-stop outcomes, waits), `protect_mfe` (mark samples) and `protect_reached` (the sticky threshold fact).

- Task order: a new `manage` task runs after restore, close, settle, evidence and release, and before the ladder. `monitor` turns it on (`ProtectHooks(manage=True)`); a hook built without it behaves as PR-5a. Selection (`manage_due`) is database-only. A look that did not advance records a wait, so the symbol is not picked again for `quick_guard_stretch_mult` x `quick_guard_interval_s` seconds and the ladder is never starved.
- Plan: frozen on the first look as a `protect_manage` `plan` event: actual entry (average of attributed entry fills, else the confirmed preview entry), the confirmed stop, first fill time, planned all-in risk (`planned_risk_u` x `unit_usdt` of the plan row), fee, and the time-stop settings. R is `|entry - stop|`. A later setting change does not move a live trade.
- Post-fill check (§4.4), once per intent, after every entry attempt is terminal. Close conditions first: actual all-in risk of the bot quantity above `quick_postfill_close_pct` of planned, the stop on the wrong side of the mark, the stop within `quick_postfill_atr_mult` x ATR (`quick_postfill_atr_period` bars of `quick_postfill_atr_tf`, fresh closed candles) of the mark. A missing or stale ATR skips only that condition and alerts once (`quick_postfill_atr_missing_action` has the one value `skip_alert`). Otherwise, above `quick_postfill_trim_pct`, a reduce-only market trim of the bot quantity down to the planned risk (fees counted, floored to the lot step; trim and remainder must both pass the minimum quantity and notional, else no trim and an alert). An unresolved trim is queried by `sync_attempts` and never re-sent, and never becomes a close without a fresh close condition. The outcome is stored, so a later ordinary trade or a late fill is not judged again. Closes use the existing close primitive; a stop on the far side of the mark is not "covered" for the guard, so restore and close tasks own that case.
- Time stop (§3.5.11), `quick_time_stop_on` (default on): at first fill + `quick_time_stop_minutes` (default 30) the bot closes when the best favourable excursion in R from the actual entry is still below `quick_time_stop_min_r` (default 0.5) and the evidence is complete. Evidence: mark samples after the fill, the high (long) or low (short) of every later closed `quick_time_stop_tf` bar, and a fresh mark. Complete means no hole above `quick_guard_interval_max_s` in the samples over the fill bar and over any tail between the last closed bar and the deadline, and contiguous fresh candles from the fill bar's end to the deadline. A gap, stale or missing data never closes: one `time_stop_blocked` alert and a wait. Reaching the threshold is stored as `protect_reached` and the maximum never decreases; samples and the deadline evidence survive a restart.
- Mark samples: a separate one-worker lane, one job per symbol, started after the protective choice for that symbol, using an unsigned `premiumIndex` read on the stamped venue transport. A sample counts only if fresh (`quick_last_price_max_age_ms` + `quick_max_clock_skew_ms`) and after the fill; at most one per `quick_mark_sample_s` (default 5). It stops one gap after the deadline, or when the stop is off or decided.
- Break-even: after an attributed TP1 fill (`quick_be_after_tp1`, default on) our stop moves to entry + offset through the PR-5a verified swap (new stop placed and read back, fresh checkpoint, then the old stop cancelled). `fees` mode (default) is the round trip fee, `pct` mode is `quick_be_offset_pct` (visible setting, default 0.10, 0.02 to 0.5; an older stored value is clamped at startup and logged as `pr5-migration`); both are capped at `quick_be_offset_max_r` x R (default 0.25, 0.05 to 0.25) and rounded toward the entry. Tighten only, and never closer to the mark than `quick_stop_mark_buffer_pct` / `quick_stop_mark_buffer_ticks`; too close waits and alerts. A lost stop is re-placed at the break-even level, not the old planned stop. An owner or manual partial is not a TP1 and does not trigger it.
- Settings and invariants: `quick_time_stop_candles` x `quick_time_stop_tf` minutes = `quick_time_stop_minutes`. Writing the minutes or the bar size re-derives the candle count in the same transaction; writing the candle count re-derives the minutes; a write that cannot tile (or leaves the 5 to 720 minute / 2 to 48 candle range) is refused and writes nothing. `quick_postfill_close_pct` must stay above `quick_postfill_trim_pct`, checked both ways. An inconsistent stored grid (direct edit) turns the time stop off for new trades and alerts once (`time_stop_settings`).
- Reserved: `quick_be_after_partial` (default off) is registered and validated but nothing reads it yet, so a manual or owner partial never moves the stop.

On a mixed position, the handover rule below takes priority over break-even and stop resizing. The tests use a scripted venue and isolated SQLite.

## Mixed positions (release on mixed, Chana 2026-12-23)

Owner decision 2026-12-23: no sub-account. When a Quick position becomes mixed, the bot leaves it. This section changes no flag and no setting. Live Quick stays blocked by today's flags.

Operating rule: do not trade manually a coin Quick holds.

**The constraint.** Binance USDⓈ-M keeps one position per symbol (one-way mode; in hedge mode one per side, and an owner add on the same side joins it). A `reduceOnly` stop fills at most the whole position, not the bot's share. The futures API has no linked or OCO orders other than `closePosition`, which closes everything and is never used. A cancel the venue acknowledges can still leave the order resting until a query proves it terminal. So owner quantity is safe only while the bot's resting reduce-only orders, summed along any price path, stay at or below the bot residual. Continuous protection (spec §3.6: verify the new stop before cancelling the old) needs two stops of ours to rest at once for a moment. On a shared position the two rules cannot both be guaranteed.

When the bot and owner both hold quantity on the same side, Quick cancels its orders, proves each terminal and hands the whole position to the owner. **It sends no market close.** A zero bot residual goes through cleanup instead. A flip follows the existing evidence and detach path.

A resting order can still reduce owner quantity between an owner add and proof of cancellation. A DELETE acknowledgement alone cannot end this window. The lost-cancel test in `test_pr5_mixed_stop_swap.py` documents the remaining exposure. Keep limit entry disabled until the outstanding limit-remainder test passes.

## Protective-order contract

The guard records boundaries, order evidence and cleanup obligations in `assist_quick_event`. These rules add no switch or migration.

- **I1.** Each task carries the intent, position generation, lifecycle and last boundary event. The write barrier and dispatch fence reject stale tasks. Read filters first. A placement, trim or close needs a complete checkpoint within budget, with unchanged trade cursor and generation and no intervening venue read. Size stays within the bot residual, including outstanding orders of the same type. A verified stop swap retains its separate proof. Guard and crossed-stop closes need fresh close authority. For close and trim, prepare the clock, exchange information and Redis window mirror before the final checkpoint. Both dispatch gates check the local window and the prepared samples without network reads. A clock step, expired sample or changed cache refuses the send with `sent=False`.
- **I2.** A mixed checkpoint starts handover and opens cleanup atomically. Ordinary release needs bot-only cover and proof that other orders ended. The recorded stop may stay only at the released size and side while owner quantity stays zero. Losing those conditions ends retention for the episode.
- **I3.** Match by kind and exchange id within the intent, symbol, venue and account. Only placement attempts and created, adopted or child references establish ownership. A conflicting client id raises an alert. A prefix or cancel attempt grants nothing. Leave owner and Main orders alone. A live sighting invalidates earlier proof and takes precedence over a client lookup. Require the task symbol, a positive integer exchange ID or an equivalent string of digits, the exact client ID for client lookups, and one known status. If both status fields appear they must agree. Record each positive `actualOrderId` as a separate child as soon as it appears. After `TRIGGERED` or `FINISHED`, a missing child keeps cleanup open and the waiting alert fires once per episode. A parent canceled, expired or rejected without triggering needs no child.
- **I4.** Reconcile each uncertain DELETE against its target. A newer live sighting frees that target for a retry. If an exact query finds it live while the book omits it, recheck that ID and retry on the next pass. Send at most one DELETE per target per pass. Other targets can proceed independently.
- **I5.** Cleanup runs first and keeps the symbol armed, including after loss settlement or generation closure. A failed read, an owner reopen or a refused rearm cannot clear it. Only terminal proof for every owned order and resolution of all attempts allow the final transaction. `WRITTEN_OFF` and `UNKNOWN_HELD` still need proof by exact exchange ID. Query each child separately. An absent order or a malformed reply supplies no proof.
- **I6.** Before immediate or queued delivery, recheck the episode, obligation and order evidence. Suppress stale completion text. Delivery uses the episode key in `assist_quick_alert_state.last_sent_ms`. Alert failures never block cleanup.

| State | Observation or request | Guard action |
|---|---|---|
| S1 OPEN | Bot-only with close authority | Enter S3 EXITING and close at most the fresh bot quantity. |
| S1 OPEN | Owner release with verified cover | Record size, side and retained stop in S4 RELEASED_OPEN. |
| S1 or S3 EXITING / SETTLING | Mixed at execution | Drop the write, supersede an ordinary release request and start S2 cleanup. |
| S2 mixed pending | Any order unproven | Keep cancelling and checking, even if owner quantity disappears. |
| S2 mixed pending | All proven and checkpoint complete | With bot quantity, release to S6. At zero, enter S8 CLEANED. Commit the result, `done` and obligation clear together. |
| S4 ordinary release | Size, side or ownership changes, or a partial read shows zero | Enter S5 cleanup and include the retained stop. A missing position reading changes nothing. |
| S6 released without bot orders, or S8 CLEANED | An owned order reappears | Reopen cleanup as S7. A leftover from before rearm also opens cleanup. |
| S5 or S7 | All proven | Clean a confirmed flat release, otherwise leave the position with its owner. A flat external or contradicted close needs owner acknowledgement. |
| S4 or S6 | Owner rearm | Require a final bot-only checkpoint and proof of all earlier orders except a valid retained stop. Commit OPEN and `rearmed` together. |
| Any pending cleanup | Rearm request | Keep the request pending with `cleanup_pending`. Continue cleanup first. |
| Any state | Stale task or completion alert | Reject the task or suppress the text. |

A `CLEANED` intent alone leaves the feed idle. Protective tasks check their existing order snapshots and checkpoints for earlier Quick orders on the same symbol. After scheduling active work, the guard in `on` mode checks one other eligible symbol per pass, rotating across stamped exchange accounts and symbols. It reads open orders and open algo orders once each. With N idle symbols and successful reads, discovery takes at most N passes. A match by recorded order ID opens a cleanup obligation. The next guard pass schedules cleanup through the normal protection checks. An empty or failed read never proves cancellation.

For an external flatten the scheduled follow-up sends `released_ack_needed` with `jarvise assist quick-account clear-external --venue {venue} --symbol {symbol} --confirm clear-external:{SYMBOL}`. The guard still needs terminal proof after acknowledgement. The guard can still cancel this intent’s orders after the generation closes.

## Rollback

- Stop new dry-run entries with `q bot off`. That is the normal rollback. Open paper trades stay guarded and settle normally.
- Changing `JARVISE_QUICK_EXECUTE` away from `dryrun` removes the paper route and strands open paper trades. Let those trades close first.
- `JARVISE_QUICK_EXECUTE=off` still stops new Quick entries. The guard keeps protecting armed trades. Turning the entry flag off is not a pause that leaves a position naked.
- `JARVISE_QUICK_GUARD=off` is only if the guard misbehaves. Jobs does not write `guard_mode=off`; the previous heartbeat mode is left behind. It alerts when that row goes stale and a trade is armed. The missing-row rule is in the PR-4a-4 section above. Do not use guard-off as the normal rollback.
- Sampling off is one CLI call: `jarvise assist quick-account setting set quick_spread_sampling_on off --yes`. PR-4a-4 writes nothing on the exchange.
- A testnet window that must abort: do not lift `venue_window` until the post-window checklist is signed. Restore the live key only as the owner-only step, then compare fingerprints.
- Only Chana changes a flag or a VPS `.env` value.

## Read-only post-deploy check

After each merge, the existing read-only post-deploy check stays. It does not flip a flag and it does not read `.env` into the shell.

- [ ] Deploy head matches the merge. Confirm with a read-only `git log -1` on the host. Do not print `.env`.
- [ ] `GET /healthz` is ok and `paper_only` is true. `JARVISE_LIVE_TRADING` is still off. `JARVISE_QUICK_EXECUTE` is still off.
- [ ] Before enabling the venue window, and again after deploy, `jarvise assist venue-window show` on jobs and on web reports Redis readable (not `unset`).
- [ ] No Quick trade-write traffic was introduced by the docs deploy. This PR changes no code.
- [ ] Do not edit VPS `.env` unless Chana has just approved that specific change.
