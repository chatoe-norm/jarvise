# Quick live execution: design spec

Date: 2026-12-04

Status: Draft for PR-0 (docs only). Based on the final plan v6.1, including the two final text fixes approved by Chana on 2026-12-04 08:59. Round-6 reviews: APPROVE WITH CHANGES (Codex and Claude). Not pushed, not merged. See 'Open items pending v6 / Chana approval' for the Main-touching proposals that need Chana's approval.

This document changes no behaviour. `JARVISE_QUICK_EXECUTE` stays off, and only Chana flips any flag after a future reviewed merge. `JARVISE_LIVE_TRADING` stays off.

Companion runbook (skeleton only): [docs/ops/quick-live.md](../../ops/quick-live.md).

- Base `origin/main` **eed4b95** (schema 45).
- Owner approval to start the plan: Chana 2026-12-04 02:14 BKK. `JARVISE_QUICK_EXECUTE` and `JARVISE_LIVE_TRADING` stay off; only Chana flips a flag, after a future merge.
- Lineage: v1 → v2 (r1) → v3 (Chana's O-1…O-12) → v4 (r2 MUSTs + Trader inputs) → v5 (r3 MUSTs) → v6 (r4 MUSTs) → **v6.1 (final)**.
- **v6 = v5 + the r4 MUSTs** (8 from the Codex round-4 review (REJECT), 6 from the Claude round-4 review (APPROVE WITH CHANGES), merged by topic in §12d), the r4 SHOULDs, and the r3 items that were still PARTIAL. Approved by Chana on 2026-12-04 08:27 ("approve ทำ v6 คู่กับเริ่ม PR-0 docs ยังไม่ push"). This is one extra round past the review cap.
- **v6.1 = v6 + text fixes for the r5 findings** (the Codex round-5 review (REJECT), the Claude round-5 review (APPROVE WITH CHANGES)): cap fee sign and all-in proposed risk (§4.3), SLA formula with pass overrun and reread budget (§3.5.9), old test lines (§8/§8b/§8c), ledger snapshot/trade-prefix binding (§4.5), effective window state (§4.2), plus the r5 regressions restored from v5. Approved by Chana on 2026-12-04 08:43 ("approve แก้ v6.1 + เช็คสั้นรอบ 6"). Text fixes only; no restructure. §13 and §13d are unchanged. Fold map: **§12e**.
- **Decided by Chana on 2026-12-04 (07:57), unchanged:** consecutive-loss stop default **2**; Quick time stop **ON**, 30 min (6 × 5m), +0.5 R. Both adjustable.
- **Anything that changes Main behaviour is a proposal in §13d ("Needs Chana approval (touches Main)"). The default everywhere is: Main unchanged, and limit entries disabled (market-only) until limit safety is proven.**
- Fold maps: r1 §12, r2 §12b, r3 §12c, **r4 §12d**, **r5 §12e**. Decisions §13; changes §13b/§13c; **Main-touching proposals §13d**; Trader inputs §14.

## 0. Bottom line

1. **The entry path exists (Plan A1, PR #401):** `qk:ex` preview → `ey:` (origin=quick) → `claim_exec_intent` → fresh Quick guards (`execute.py:2123+`) → `run_entry_sequence`.
   - The sequence logs `market_attempt` before the send, places a market `jv-…-mkt`, verifies a STOP_MARKET `sl0/sl1`, and emergency-closes if the stop is unverified.
   - TP1 is placed at `quick_tp1_r` for `quick_tp1_close_pct`, recomputed from the fill average.
   - There are 23 bounded runtime settings (`quick_config.py`).
2. **Biggest gap: there is no continuous protection after the entry sequence returns.**
   - Watch skips Quick symbols (`watch.py:1754` `quick_skip`).
   - Recovery checks stop coverage only for in-flight intents (`execute.py:6024`). It runs only when `ASSIST_EXECUTE∈{testnet,live}` (`listen.py:480`, `jobs.py:549`).
3. **Today the flag is one env away from real money.** `quick_execute_enabled()` = `QUICK_EXECUTE=on` ∧ `ASSIST_EXECUTE∈{testnet,live}`, and prod `ASSIST_EXECUTE=live`.
   - The client venue is global (`trade_base_url()`, `execute.py:340`).
   - Quick membership has no venue filter (`quick_tags.py:15`).
4. **Design principles** (v2–v6):
   - (a) Every intent, order and position carries a frozen **execution identity** (venue, account fingerprint of the trade key **and** the read key, key ids, credential era, origin, config version, position generation). All clients are built from that identity, never from the current env.
   - (b) One shared **ownership protocol** (symbol lease + epoch) covers entry, guard, recovery, close, move-stop and cleanup. It is reinforced by **immutable signed dispatch records** (§3.2). v5 **drops the claim that recvWindow expiry makes a remote request dead**: a signed request is dead only on an authoritative outcome.
   - (c) A **durable attempt** row is written before every write; protective identities are **pre-recorded**. UNKNOWN blocks a new generation of the same leg until an authoritative outcome arrives.
   - (d) Rate control, the **account-wide resource ledger** (SQLite `BEGIN IMMEDIATE`, dedup keys, watermarks) and the test substrate (FakeBinance, Paper adapter) land **before** any guard write (§4.5).
   - (e) No naked-position "pause". Chana either keeps protection or explicitly **releases** the trade ("ปล่อยไม้นี้"). A release leaves the protective stop in place.
   - (f) **Ownership is proven from trades, by `orderId`, not from position size** (§3.5.3). Ambiguous ownership is quarantined, never managed.
   - (g) **No exit is "done" until the entry remainder is cancel-confirmed and any late fill has a stop or a close; `FLAT` only when the bot residual is zero** (§3.3).
   - (h) **Limit entries need venue-backed protection for the whole resting window, including a consumed pre-stop and a bot outage** (§3.4). This is **not proven**, so the default is **limits disabled (market-only)**, in both testnet options (a) and (b).
5. **Honest limit:** REST polling cannot make "an SL always exists" literally true, and a delayed request cannot be declared dead by a timer. The contract is a **derived SLA** (§3.5.9) with separate **detection** and **restoration** bounds: the bounds are computed by the formulas in §3.5.9 and depend on the number of symbols; the v6.1 defaults (which count pass overrun and a reread budget equal to a full per-symbol read) put `T_detect` = **40 s**, `T_restore` = **54 s**, `T_crash_detect` = **65 s** at 2 symbols; at 5 symbols they are 62 / 76 / 87 s, which exceeds the thresholds 45 / 60 / 75 s, so the feasibility check **refuses a 5th concurrent symbol** at these defaults (the settings engine computes the largest feasible N; §3.5.9, §5.3). The protection lane is scheduled **fixed-rate**. A crashed jobs **container** is not in any finite automatic bound: the external watchdog alerts and a human acts. An UNKNOWN dispatch is not in any finite bound; it is alerted, and the protection of the open position does not depend on it. Outages (Binance, rate ban, jobs down) raise an alert from an **external watchdog**.
6. **Locked by Chana on 2026-12-04** (full log §13, changes §13b/§13c):
   - Daily Quick cap and a loss-streak stop, both **on**, all numbers adjustable. The cap counts **gross realised losses per segment** (§4.3) and lets `max_concurrent` trades open at full risk. **Streak default 2, decided 07:57.**
   - `quick_max_concurrent` default 2. Unfilled limits count as 1 and reserve their full planned risk until terminal.
   - SL→BE after TP1 is a setting (offset = round-trip fees, capped at 0.25 R). BE after a manual partial stays off.
   - PAXG is its own group (a PR amends the AGENTS.md "seven universe symbols only" rule). One crypto group; default 1 same-direction Quick per group.
   - After N failed SL re-places (default 3) the bot **closes** the trade. Owner STOP_MARKET accepted; STOP-limit not. "ปล่อยไม้นี้" instead of a pause-guard.
   - Limit: **one** `timeInForce` per order. GTD (default 60 min, venue-enforced, floor above 10 min) or GTX post-only (bot-side expiry). **Limit entries are disabled by default in v6** (`quick_entry_types = market`) until L-1/L-2/L-3 hold (§3.4).
   - **Time stop ON, 30 min, +0.5 R, decided 07:57.**
   - No separate demo key; testnet only through the hard-blocked window (a) or an explicit waiver (b) (§4.2). D-1…D-4 required before live, with **affirmative** evidence.
   - The no-overnight rule was cancelled on 2026-11-28; no time-of-day gating exists in this plan.
7. **v6 changes in one paragraph.** The cap formula now uses signed cash flows (fees are costs), counts funding once, and treats a disabled cap leg as infinity (§4.3). Acceptance of an order is separated from its terminality, a bounded duplicate **close** is allowed only under strict conditions, and the DB-failure protective fallback is durable and one-shot (§3.2). Ownership debits the bot's own closing fills from the bot's quantity, and a failed trade read never authorises a new write (§3.5.3). Limit entries stay **disabled by default** (§3.4). The ledger does all network reads **before** the transaction, namespaces dedup keys by venue/account/symbol and defines the snapshot/reservation reconciliation (§4.5). The SLA arithmetic is corrected and the defaults satisfy the invariants (§3.5.9). The testnet window freezes **new exposure first** and keeps protection writes allowed while draining (§4.2). The candle pipeline covers ATR 4h, missing ATR and persisted MFE (§3.5.11, §4.4).

## 1. Goals and non-goals

**Goals**
- G1. One confirm tap; the bot places entry, SL and TPs on Binance USD-M (one-way, single-asset, isolated, ≤5x).
- G2. After any fill, a verified STOP_MARKET (`quantity` + `reduceOnly`, `MARK_PRICE`; **never `closePosition`**, per AGENTS.md) covers the bot's qty.
  - A missing or cancelled stop is re-placed within the bounded detection window.
  - If protection cannot be restored, the bot closes reduce-only with a new verified close primitive, then alerts.
- G3. Market or **limit** entry (GTD expiry), with protection for partial fills. Limit is designed but **disabled by default** in v6 (§3.4).
- G4. **2R primary** (remainder) and **1R secondary** (default 50%), both settings, with `tp2_r > tp1_r` enforced whenever TP2 is on (TP2 = 0 means off and is allowed).
- G5. Chana banks profit by hand or by button. The bot resizes to what is left, never reverses a position, and never manages qty he added by hand.
- G6. Idempotent confirm, close and guard actions with durable attempts. No "ลองใหม่" on any path that may have sent an order (the existing pin is `execute.py:5672`; extend it).
- G7. Every number is a bounded runtime setting with a default. Hard bounds and invariants live in the registry.
- G8. A Quick on PAXG (its own group) can run beside a crypto Main. Groups never relax the absolute portfolio cap. A PR amends the AGENTS.md "seven universe symbols only" rule for PAXG (O-11, decided).
- G9. Restart-safe and mode-switch-safe, through the identity stamps and reconcile.

**Non-goals:**
- Same-symbol add-on to a Main position.
- Hedge, cross or multi-asset modes.
- Auto-signal Quick entries.
- A trailing engine beyond SL→BE.
- WebSocket `quickfeed` or the user-data stream. If either is added later, it gets its own compose service and SQLite, **never the main Redis**.
- The spot live path (`JARVISE_LIVE_TRADING` stays false).
- Any live order for testing.

---

## 2. Current state and gaps (eed4b95; corrected per review)

| Area | Today | Gap |
|---|---|---|
| Parse / card | `q BTC long 67000` / `q BTC short 0.4%` (`quick.py:56`), stepper `qk:*`; fee-aware sizing, caps; card hard-codes 1R/1.5R (`quick_card.py:963-967`) | Limit `@PRICE`; card extra-R line → setting; 2R line |
| Confirm guards | TTL, flag, kill switch, pause, stricter-cfg drift, universe, busy, same-side cap, strict reads, chase, stop buffer, caps. Leftover A1 night/cutoff guards still exist in code (`in_quick_bot_night`, `in_entry_block`) even though the no-overnight rule was cancelled on 2026-11-28 | Day-loss cap / consec-loss **enforcement** (reporting exists, `quick.py:1140`; decided on, §13 O-1), `quick_max_concurrent` default 2, atomic risk reservation (working limits included), skew/RTT check, spread & mark-vs-last, liquidation estimate, unresolved `jv-` cleanup block; **retire leftover night/cutoff/auto-BE-at-night so they cannot refuse or mutate a live Quick** |
| Entry | Market only; pre-cancel `jv-` failure is ignored (`execute.py:2883-2887`) | Limit/GTD; block entry if cleanup unresolved |
| SL | One-shot verify + emergency close; `_STOP_TAGS=("slr","sl0","sl1")` (`execute.py:199`) | Continuous guard; `sl2..slN` everywhere (cleanup/recovery) |
| TP | TP1 only; recomputed from avg (`execute.py:3142`) | TP2 2R; terminal-state tracking (TP1 filled ≠ missing); resize after partials |
| Emergency close | `_emergency_close_verified`: same `-cls` id resent after uncertainty; success if `executedQty ≥ qty` without proving flat (`execute.py:1278-1313`) | New Quick close primitive (§3.6) |
| Recovery | Leased (`renew_exec_recovery_lease`, `_LeasedTrade`, `execute.py:6790-6811`), stale 10 min, max age 2 h, mode-gated | Symbol-scoped shared ownership; identity-built client; runs independent of entry mode |
| Gate / venue | Global env mode → global base URL | Quick own mode + frozen venue on intents |
| Signing | Local `time.time()`; no explicit recvWindow (Binance default 5000 ms applies) | Quick-only offset/RTT; main unchanged unless separately approved |
| Rate | none | Shared weight/order budget, symbol-scoped polling, limits from `exchangeInfo.rateLimits` |

---

## 3. Architecture and lifecycle

### 3.0 Module boundaries (new package `src/jarvise_assist/quick_live/`)
- `identity.py`: the `ExecIdentity` dataclass (venue `demo|live|paper`, account fingerprint, key id, origin, cfg_version, position_gen) and its serialisation onto intents.
- `state.py`: a **pure** lifecycle state machine. No I/O. All transitions are unit-tested.
- `repo.py`: the only writer of Quick lifecycle tables. It owns transitions, attempts, reservations, leases and fencing. It uses short transactions on thread-owned SQLite connections, with busy timeout `quick_db_busy_ms`.
- `client.py`: a narrow `QuickExecClient` protocol with these adapters:
  - `BinanceAdapter` (wraps `BinanceTradeClient` primitives through explicit functions, no private-helper imports)
  - `PaperAdapter` (dry-run; raises on any signed write)
  - tests use `FakeBinance`, a stateful mock
- `guard.py`: one supervised worker thread in `jobs`, with a heartbeat row.
- `reconcile.py`: book vs exchange, both at boot and on every pass.
- `policy.py`: risk limits and reservations.
- `close.py`: the new verified close primitive.
- `execute.py` gets thin call-outs for origin=quick only. No new Quick branches inside main logic, beyond the existing ones.
- Settings stay in `quick_config` (registry plus advice engine). Callbacks dispatch commands to `repo`/`state`.
- `ledger.py` (v4, v5): the account-wide **resource ledger** (risk, margin, concurrent slots, algo slots) and the shared rate state (§4.5). Writers serialise with SQLite `BEGIN IMMEDIATE`.
- `ownership.py` (v4): trade-level **ownership proof** (§3.5.3). It ingests `userTrades`, classifies bot vs owner fills, and computes the bot-managed residual and the position generation.
- `watchdog` (v4): a tiny loop in the **web** service (not jobs) that reads the heartbeat table read-only and pushes a Telegram alert when the guard is stale while an armed trade exists (§3.5.10).
- `candles.py` (v5): the **closed-candle pipeline** for the time stop and the post-fill ATR check (§3.5.11). Public USD-M futures klines on the stamped venue, closed bars only, gap and freshness policy.

### 3.1 Execution identity
- At claim, the intent is stamped with `ExecIdentity`: venue (`demo|live|paper`), account fingerprint, key id, **credential era**, origin, `cfg_version`, position generation.
  - **Account fingerprint:** a stable value derived from the key's account (exact derivation is a PR-1 design item). It must differ between demo and live. A mismatch refuses the action.
  - **Credential era:** an integer bumped every time the owner swaps or restores the trade key (§4.2 (a)). Previews, callbacks and confirms from an older era are refused.
- Every later action builds its client **from the stamp**: the guard, recovery, close, cleanup, reports and callbacks. A mismatch (key id or venue no longer available, fingerprint differs) → refuse, alert, no write.
- Membership queries (`quick_symbols`) filter by venue, so demo and paper rows never reach live reconcile.
- A mode change with open trades: existing trades continue on their stamped venue if that client can be built. Otherwise they are alert-only. Stale confirmations across a mode change are refused (`cfg_version` / venue / era check at confirm).
- Legacy A1 rows have no stamp. They are **not armed** (alert-only reads) until Chana re-arms them through an explicit command (PR-4b).
- **Main path identity (v4, PR-2c):** Main recovery (2 h look-back) and watch cleanup (`watch.py:1535-1538` uses the global `assist_execute_mode()` and `build_trade_client()`) filter by venue and credential era, so rows made in a testnet window can never be acted on against the live account.
- **Read key (v5):** the identity also records the fingerprint of the **read key** (`BINANCE_API_KEY`, separate from the trade key per AGENTS.md). Every Quick read (positions, orders, trades, income) uses a client built from the stamped venue and the stamped read key. A demo read key paired with a live trade key, or the reverse, is a mismatch and refuses the action. `check-key` in the §4.2 (a) checklist covers **both** keys.

### 3.2 Ownership, fencing, attempts
- Lease key: (venue, account fingerprint, symbol). Reuse and generalise the existing recovery lease (`execute.py:6790-6811`) instead of adding a parallel mechanism. **One Quick per symbol**: `symbol_busy_for_bot` counts `WORKING_LIMIT`, `EXITING`, `SETTLING`, `SETTLE_PENDING`, `RELEASED_OPEN`, `DETACHED` and `QUARANTINED` as busy until the position is flat **and no dispatch on the symbol is UNKNOWN_HELD or accepted-not-terminal** (item 4).
- Every holder gets a monotonically increasing **epoch**. `repo` checks in the same transaction that the lease is still held at that epoch and writes the attempt row (`attempt_id`, epoch, clientOrderId, leg, gen, intent, identity).

**Dispatch record and fencing (v5/v6).** The database cannot stop a request that is already on the network, and **a recvWindow only bounds when Binance admits a request; it says nothing about when an admitted request executes, and a delayed response can arrive after expiry.** v6 never treats expiry, timeouts or repeated NOT_FOUND as proof that a request is dead.
1. **Fixed order before every signed write:** build the request → **sign it once** (timestamp fixed) → in one DB transaction, **persist the immutable dispatch record** on the attempt row (signed timestamp, recvWindow, payload hash, clientOrderId, epoch, lease expiry) → **re-check the lease on a monotonic clock** (still held at this epoch with at least `quick_dispatch_valid_ms` left) → send the already-signed bytes. If the persist fails, nothing is sent. A stale attempt is **never re-signed**: a retry is a new attempt with a new id.
2. **Local fence:** the monotonic re-check stops this worker from sending after it lost the lease. It does not stop a request already handed to the socket.
3. **Outcomes, and the difference between acceptance and terminality (v6).**
   - **Accepted-not-terminal:** a query returns the order with status NEW or PARTIALLY_FILLED. This resolves the *acceptance* uncertainty only. It does **not** authorise a replacement, and it does not free the symbol.
   - **Terminal:** FILLED / CANCELED / EXPIRED / REJECTED by query, **or** the send's own response is a deterministic rejection from the allow-list `quick_reject_codes` (§5.3). A timeout, 5xx, −1006/−1007, 503 "execution status unknown", a lost connection or NOT_FOUND is **not** an outcome.
   - A **late successful response** (arriving after expiry) is ingested like any response; it is not turned into UNKNOWN because it was late.
   - ClientOrderIds are unique only among **open** orders, so they are not permanent dedup tokens. Our attempt table is the dedup source of truth.
   - **Replacement rule:** a leg may get a new generation only when its previous attempt is **terminal**. An accepted-not-terminal or UNKNOWN attempt keeps the leg blocked.
4. **UNKNOWN_HELD.** The attempt is queried every `quick_unknown_poll_s`, alerts after `quick_unknown_alert_s`, repeated every `quick_alert_repeat_min`. **The symbol stays busy while any dispatch on it is UNKNOWN_HELD or accepted-not-terminal**, even if the position reads flat, because an outstanding dispatch can still create a later position. Flat alone never retires an UNKNOWN close.
5. **Protective-side exception (stops).** Reduce-only orders on the same symbol and side cannot open or reverse a position, so an **extra protective stop** may be sent under a new `PLANNED` id while an earlier stop attempt is UNKNOWN. Bounded by `quick_protective_dup_max` (default 1).
6. **Close exception (v6, bounded).** The O-5 close is the last resort after protection fails. If its attempt is UNKNOWN_HELD, a **duplicate reduce-only market close** may be sent, at most `quick_close_dup_max` (default 1) extra times, **only if all hold** on fresh reads: the trade checkpoint is complete (§3.5.3), `owner_qty = 0` (not `mixed`), the generation is unchanged, the bot residual is unchanged since the first close attempt, and the position is still open. A reduce-only close cannot open or reverse a position, so a duplicate can at worst be rejected. If the position is `mixed`, or the bound is used up, no duplicate is sent: an **escalating alert** offers `ปิดทั้งหมดรวมของพี่` (its own confirm). Entry and TP legs have **no** duplicate exception.
7. **Late materialisation:** if an UNKNOWN_HELD (or written-off) attempt later appears as an order in open orders, algo orders or `userTrades`, it is **adopted** into its own attempt row (never duplicated), an alert is raised, and SETTLING/§3.6 handles any quantity it created.
8. Takeover by another worker is allowed after lease expiry, but the new worker inherits every UNKNOWN_HELD / accepted-not-terminal attempt on the symbol and may not re-send that leg.
- **Pre-recorded protective identities and the durable one-shot fallback (v6).** In the same transaction as `market_attempt` / `limit_attempt`, `repo` inserts `PLANNED` rows for the deterministic protective ids `sl0`, `sl1` and `c0` (close). **DB-failure rule:** if the attempt row cannot be written, no write is sent, **except** a protective send that uses a `PLANNED` row already committed in the entry transaction. That fallback is **durable and one-shot**: the `PLANNED` row carries a `used` flag that is flipped to `used` with a conditional update (`WHERE used = 0`) **before** the send; if the flip cannot be committed, nothing is sent; a `PLANNED` id is never reused. The intent is flagged `audit_degraded`, and no new generation is issued until the DB is healthy and reconcile has run. The guard never writes without a recorded attempt.
- **Entry → guard handoff.** The entry sequence holds the lease from claim to its last write. On `WORKING_LIMIT`, it **transfers the lease to the guard in the same transaction** (epoch + 1). Market entries hand off after the SL is verified.

### 3.3 Lifecycle (state machine)
```
PREVIEW → CLAIMED(reserved risk, lease) → ENTRY_ATTEMPTED → {FILLED | PARTIAL_FINAL | WORKING_LIMIT | NOT_FILLED | UNKNOWN}
WORKING_LIMIT(guard-owned, fast lane) ⇄ PROTECTED_PARTIAL (SL covers executedQty; remainder still working)
FILLED/PARTIAL_FINAL → SL_ATTEMPTED → PROTECTED(verified) → TP_PLACED → OPEN
OPEN → TP1_FILLED (persisted) → RESIZED (+BE opt) → RUNNER
any open state → EXITING (SL_FILLED | TP2_FILLED | OWNER_CLOSED | BOT_CLOSED | EMERGENCY_CLOSED | TIME_STOP)
EXITING → SETTLING → {FLAT → CLEANED | OPEN (residual still open, armed) | SETTLE_PENDING}
any open state → RELEASED_OPEN (owner chose; bot manages nothing, alerts only)   any → DETACHED (sign flip)   any → QUARANTINED (ambiguous ownership)
any open state → UNPROTECTED → REPLACING → PROTECTED | CLOSING
```
**SETTLING is the only way an exit completes** (v4/v5). It runs in this order, and **nothing is marked done until step 7**:
1. Keep every protective order in place. Mark the intent `EXITING`.
2. If an entry remainder (working limit) exists: send the **cancel** (a recorded attempt, §3.2).
3. Confirm the remainder is **terminal by query** (FILLED / CANCELED / EXPIRED / REJECTED). Cancel errors (−2011/−2013) do not prove it. **If the status is unknown, go to `SETTLE_PENDING` (below). It blocks completion.** If the query shows the order still working, send the cancel again (a new attempt, §3.2).
4. Take the final `executedQty` of the entry. **Any quantity not yet accounted for is a late fill**: it joins the same position generation as bot quantity and gets an immediate verified SL, or is closed through §3.6, according to `quick_late_fill_action` (`close` default, or `protect`). A late fill after an SL already fired is closed (reduce-only) because the plan that justified it is over.
5. Ingest trades (§3.5.3), read a **fresh position**, and compute the **bot residual**.
6. **Book the realised segments** of this exit from `userTrades` (`realizedPnl` + commission) in the **same ledger transaction** that moves exposure (§4.3). There is never a moment where exposure is released and the loss is not yet counted.
7. Branch on the result:
   - **bot residual = 0** (and the position is flat, or is entirely the owner's): cancel our remaining `jv-` TPs and any working remainder (terminal by query), release the reservation, mark `FLAT`, then cleanup `CLEANED`.
   - **bot residual > 0 and protected** (a partial close, a TP1 exit): return the intent to **OPEN (armed)**. The SL stays; exposure becomes the residual's risk-at-stop. Never mark `FLAT` or `CLEANED`, and never cancel the residual's protection.
   - **bot residual > 0 and unprotected**: go to `UNPROTECTED` (re-place) — never `FLAT`.
   - **position read non-zero but the trades do not explain it**: quarantine (§3.5.3).

**`SETTLE_PENDING`** (cancel or query stays UNKNOWN): keep the reservation and exposure (§4.3), keep the symbol busy, **keep all stops in place**, re-query every guard pass. It is **not passive**: on every pass it ingests trades and reads the position, and **any newly proven bot fill is protected (SL) or closed at once** by `quick_late_fill_action`, without waiting for the cancel to be terminal. Alert after `quick_settle_alert_passes` passes and again every `quick_alert_repeat_min`; after `quick_settle_max_min` it **escalates**: a loud alert (`🚨 settle ค้าง`) is sent and repeated every `quick_alert_repeat_min`, the state stays `SETTLE_PENDING`, protection and late-fill handling continue, and no risk is released; only Chana's explicit action (a button on the alert) can change how it is handled. There is no auto-give-up that would release risk.

**Completion rules by case (v5):**
| Case | Completes when | Result state |
|---|---|---|
| Full exit (SL, TP2, bot close, time stop, owner close) | remainder terminal by query, bot residual 0, segments booked | `FLAT → CLEANED` |
| Partial close (`ปิด X%`, TP1) | close attempt has an authoritative outcome, residual protected | `OPEN` (armed) |
| Limit cancel (`ยกเลิก limit`, kill switch, expiry) with no fill | order terminal, executedQty 0 | `NOT_FILLED → CLEANED` |
| Limit cancel with a partial fill that stays open | remainder terminal, filled part protected | `OPEN` (armed) |
| Release ("ปล่อยไม้นี้") | see below | `RELEASED_OPEN` |

**Release ("ปล่อยไม้นี้") (v5):** the bot stops managing the trade but **does not cancel the protective SL**; the existing stop stays on the exchange. The bot's own TPs are cancelled (they would resize wrongly), and an entry remainder is cancel-confirmed. The trade stays in the ledger as exposure (§4.3) and keeps its slot and the symbol-busy state until the position is flat. The reminder `quick_alert_repeat_min` applies. If Chana wants the stop removed too, that is a separate explicit confirm ("ยกเลิก SL ด้วย").

Detach (sign flip) and quarantine: same accounting — they keep exposure, slot and busy state until flat, and cancel only our `jv-` **non-protective** orders (TPs, limit remainder); an existing protective stop stays unless it would close the owner's new opposite position (then it is cancelled, terminal by query, alert).

### 3.4 Entry
- **Market:** as today, plus:
  - an identity stamp and `PLANNED` protective ids; lease/attempt via `repo` (§3.2)
  - an entry block if `jv-` cleanup for the symbol is unresolved
  - the price guards of §4.4 (spread, mark-vs-last, quote age, skew) and a **fresh position and open-order read** on the symbol (any position or any non-`jv-` order refuses)
  - a liquidation estimate at confirm (leverage bracket + isolated margin); refuse if the stop is beyond the estimate minus `quick_liq_buffer_pct`
  - the resource-ledger admission of §4.5
- **Limit (disabled by default in v6).** Setting `quick_entry_types` default **`market`**. Limit entries are enabled only by an explicit setting change **after** all of the conditions below hold, each with recorded evidence.
  - **Why limits are not safe yet.** A REST client cannot guarantee that a stop is placed before the first fill, and "cancel the remainder at once" needs a running bot. A stop can trigger **before the first fill** or after a partial fill and then disappear while the remainder later fills; during a bot outage nothing cancels the remainder. D-2 (a reduce-only STOP_MARKET accepted with no position) shows only acceptance, not protection semantics. Existing Main code also cancels every `jv-` algo order on a symbol once that symbol is flat, without intent scope (`watch.py:190`, `watch.py:1784`, `execute.py:1430` `_orphan_cancel_after_close`, `execute.py:2885` pre-market), so a Quick pre-stop on a flat symbol can be deleted by a Main sweep. Exempting Quick ids from those sweeps changes Main behaviour and is a **proposal in §13d**; the default is Main unchanged.
  - **Conditions to enable limits (all required, for GTD and for GTX):**
    1. **L-1 Venue-backed protection:** affirmative demo evidence that a reduce-only stop exists on the venue **before** the entry limit can fill, i.e. the stop is placed and verified first and only then is the limit sent (the v5 "or immediately after acceptance" alternative is removed).
    2. **L-2 Consumed-stop coverage:** affirmative evidence for the case where the pre-stop triggers (with zero or partial fill) while the entry remainder is still working, including during a bot outage: either the venue itself cancels the remainder (a linked/conditional mechanism verified on demo), or a second venue-resident stop covers later remainder fills. If neither is demonstrated, limits stay disabled.
       Amended for Quick limits by the owner on 2026-12-18: see 2026-12-18-market-scan-quick-limit.md, section L-2 amendment.
    3. **L-3 No Main sweep:** the §13d proposal to exempt Quick-owned ids from the Main `jv-` sweeps is approved by Chana and merged, or Quick uses an id prefix that Main sweeps exclude (also Main-touching, §13d).
    4. D-3 (GTD minimum lead) and D-4 (band codes) recorded.
  - **Position mismatch with a pre-stop:** on a mismatch the remainder is cancelled **and** the pre-placed stop is cancelled if it would close Chana's same-side position; both terminal by query; the owner is alerted with the sizes. A pre-stop that fires on mark with **zero** fill while the limit still works also cancels the remainder.
  - **One `timeInForce` per order.** `quick_limit_tif` = `GTD` (default) or `GTX`. **GTD:** `goodTillDate = now + quick_limit_ttl_min`, strictly more than 600 s ahead, second precision, rounded **up**; `quick_limit_ttl_floor_min` default 11 (11–60). **GTX:** bot-side expiry (`quick_limit_ttl_min`); allowed only with the same L-1/L-2 evidence. A GTX rejection (−5022) is never converted to market.
  - Sizing and R come from the limit price. The limit must be within `quick_limit_max_dev_pct` of mark. A marketable limit is refused or goes through `quick_chase_r`, never silently converted. An **unknown 4xx on a limit is UNKNOWN** and is queried.
  - **Position mismatch rule:** on every fast-lane poll the guard reads the position; expected = signed `executedQty`. If not explained, cancel the remainder (recorded attempt, terminal by query), handle the pre-stop as above, alert, `DETACH` on opposite sign or `QUARANTINED` if unclear.
  - **Residual race (stated):** a fill can land between two polls. Mitigations: refuse a limit if any position or non-`jv-` order exists on the symbol at confirm and again at send; confirm text warns not to open the same symbol by hand while a Quick limit works.
  - TPs are placed when the order is filled, or at terminal with a partial. An owner reduce/close, kill switch, runtime-off, expiry or any exit cancels the remainder **through SETTLING** (§3.3).
- Spec rules for both: `quantity + reduceOnly` on every closing-side order; our stops at `MARK_PRICE`; `priceProtect` off (`quick_sl_price_protect=off`).

### 3.5 Guard (protection loop)
1. **Scope:** armed, identity-stamped, exec-linked Quick trades **including `WORKING_LIMIT`, `EXITING`, `SETTLING` and `SETTLE_PENDING`** intents.
   - Two lanes: a **fast lane** for `WORKING_LIMIT` (every `quick_limit_poll_s`; idle while limits are disabled) and a **protection lane** for open positions (every `quick_guard_interval_s`).
   - Symbol-scoped reads per pass: `positionRisk(symbol)`, `openOrders(symbol)`, `openAlgoOrders(symbol)`, and `userTrades(symbol, fromId)` (§3.5.3). Never account-wide reads on a tight loop. Position, open-order, and open-algo reads run concurrently for each symbol. All trade pages are read in cursor order after those reads finish.
2. **Coverage rule (v5/v6, trigger-source aware):**
   - **Covered** means an active **STOP_MARKET** on the closing side, `reduceOnly` (or an owner `closePosition=true` stop), with a covering quantity ≥ the bot-managed quantity, whose trigger is on the **protective side of the price that triggers it**:
     - our own stops and owner stops with `workingType=MARK_PRICE`: compare the trigger with the **current mark**;
     - owner stops with `workingType=CONTRACT_PRICE`: compare the trigger with the **current last price**; a fresh last price is read with the position (`quick_last_price_max_age_ms`). If last is stale or unavailable, that owner stop is **not** counted and the guard adds its own MARK_PRICE stop.
   - A break-even or profit-locking stop is valid coverage; its price loss at the stop is ≤ 0 (costs remain, §4.3). A trigger already crossed by its reference price is not coverage (−2021) and goes to CLOSING.
   - **priceProtect (v6 clarification).** Two settings: `quick_sl_price_protect` (whether **our** stops are sent with `priceProtect=true`; default off) and `quick_guard_accept_price_protect` (whether a stop with `priceProtect=true` counts as coverage; default off). A price-protected stop can be skipped when mark and last diverge, so it is conditional protection. **Invariant:** our own stops are unconditional, so `quick_sl_price_protect` must be **off** unless `quick_guard_accept_price_protect` is on; with the defaults both are off and the guard never adds a stop because of its own priceProtect flag. Neither setting can silently replace required unconditional coverage.
   - Trigger source acceptance: `quick_guard_accept_owner_trigger` default `mark,last` (values `mark` = MARK_PRICE, `last` = CONTRACT_PRICE). Alerts about an owner stop are deduplicated per stop id.
   - An owner **STOP-limit** (`STOP`) does **not** count. The guard adds its own STOP_MARKET and alerts.
   - An owner STOP_MARKET that covers is accepted (`quick_guard_accept_owner_stop`, default on). Our stop plus the owner's: keep both.
3. **Ownership proof (v6).** Position size alone is not proof. `ownership.py` keeps a per-symbol, per-generation state `(positionAmt, entryPrice, updateTime, last_trade_id, bot_qty, owner_qty)`.
   - **Trade source and identity.** `userTrades(symbol, fromId=last_trade_id)`, **paged** (`quick_trades_page_limit` per page, at most `quick_trades_max_pages` pages per pass) and **deduplicated by (venue, account, symbol, trade id)**. `/fapi/v1/userTrades` returns `orderId` but no `clientOrderId`, so a trade is classified **by `orderId` only**. Before classifying, the code resolves every attempt's `orderId`, and for triggered algo stops/TPs the child `actualOrderId`. A trade whose `orderId` is not mapped while any attempt on that symbol is unresolved is `pending`, not owner.
   - **Allocation of reductions (v6, by the origin of the reducing trade).**
     - An opening trade adds to the class of its own order.
     - A **reducing trade from a bot `orderId`** (our SL, TP, close, trim) is debited from **`bot_qty` first**; only the excess reduces `owner_qty`.
     - A **reducing trade from an owner or unattributed `orderId`** follows `quick_reduction_alloc`, default **`owner_first`** (reduce the owner's quantity first, excess reduces the bot's), or `pro_rata`.
     - Example: bot 1 + owner 1; the bot's stop fires for 1 → bot 0, owner 1. The bot does not re-place a stop on the owner's quantity, and the loss is booked to the bot's segment (§4.3).
     - The rule used is recorded per generation so replays give the same result. Segment `realizedPnl` is booked with the same allocation (a bot-originated reducing fill's PnL is the bot's).
     - Pending trades are not allocated. **A checkpoint that still contains pending trades is incomplete** (v6.1, settling the v5 wording): no new management write is sent; the stop already on the exchange is kept and an alert is raised. The last proven bot quantity is not used to authorise a new write.
   - **Generation** increments when the cumulative position crosses zero, which retires the old generation's quantities. When the generation changes, the previous generation's `jv-` TPs and limit remainder are cancelled (terminal by query); its old SL is not cancelled silently (alert offers `ยกเลิก SL เก่า`).
   - **Consistency check:** the signed sum of all trades since the generation started must equal the position change; otherwise, or if any trade is unmappable and unresolved, the generation is **QUARANTINED**.
   - **Bot-managed quantity** = `bot_qty`, never more than the current same-sign position. Any owner trade in the generation makes the symbol `mixed`.
   - **Accepted mixed window (Chana, 2026-12-23).** On a mixed position, cancel every order owned by this Quick intent and prove each terminal. Release the whole position to the owner without sending a market close. If the bot residual is already zero, finish cleanup instead. Between the owner's add and that cancel proof, a resting bot order can still reduce owner quantity. That window is accepted; `closePosition` is still never used.
   - **Complete fresh checkpoint required (v6).** Before every stop, TP, close and callback action the code re-ingests trades **to the end** (all pages) and re-computes the residual. **If the trade read fails or is incomplete, no new management write is sent**, including re-placing a stop: an owner close-and-reopen at the same sign and size would pass any size/sign consistency test. The guard keeps whatever stop already exists, alerts, and retries; if the position is unprotected and the checkpoint cannot be completed, it escalates the alert and offers `ปิดไม้` / `🔓 ปล่อยไม้นี้` to Chana. Callbacks carry the generation and a trade-version; stale ones are refused.
   - Flip (opposite sign): **DETACH**. Unclear lineage: **QUARANTINE**.
4. **Re-place:** UNPROTECTED → wait `quick_guard_grace_s`, re-read (position + trade checkpoint), then place `sl<gen+1>` at the current planned level, only for the proven bot quantity. The old stop is kept until the new one is verified. −2022 conflicts are re-read up to `quick_reread_max` times.
5. **Failure counting:** `quick_guard_max_replace` counts only **our** failed POSTs or verifies, never owner cancels. When Chana cancels, the guard re-places and alerts with `🔓 ปล่อยไม้นี้` and `ปิดไม้`.
6. **Failure action (O-5):** after `quick_guard_max_replace` failed re-places of our own (default 3) the guard **closes** the trade through §3.6. A failed **upgrade** (BE move rejected by the mark buffer) never flattens.
7. **TP management:** TP terminal state is checked by querying the algo order and its child order and fills before any re-place. A filled TP1 is persisted as consumed. Outstanding TP quantity ≤ remaining bot quantity.
8. **Kill switch / off:** block entries only. Protective actions continue. `JARVISE_QUICK_GUARD=on|alert|off` (default `alert` until PR-4b exit). **A live bot-opened trade can never sit with the guard in `alert` mode.**
9. **SLA (v6.1, counts pass overrun and reread work).** Terms are settings (§5.3). `N` = symbols with armed trades or working limits, `P = quick_guard_parallel`, waves `W = ceil(N / P)`. **Scheduling is fixed-rate:** the protection lane starts a pass every `quick_guard_interval_s` measured from pass start; if a pass overruns, the next starts at once, so the gap between pass starts is `max(interval, pass duration)` ≤ `interval + pass duration`.
   - Per symbol, one pass does: the parallel reads (position, open orders, algo orders) within `quick_guard_symbol_budget_s`, then up to `quick_trades_max_pages` sequential trade pages, then the attempt/child-`orderId` resolution within `quick_id_resolve_budget_s`.
   - **Per-wave and pass cost.** `wave = quick_guard_symbol_budget_s + quick_trades_max_pages × quick_guard_read_timeout_s + quick_id_resolve_budget_s`; a pass costs `pass = W × wave`. `pass` is **reads only**.
   - **Restore is a separate per-symbol task (v6.1 final).** The work in §3.5.4 (grace, reread, write, verify) does **not** run inside the protection-lane pass. When a pass marks a symbol unprotected it starts a restore task for that symbol and continues to the next symbol; the pass **never waits** on a restore. A restore of symbol A therefore cannot delay detection on symbol B. Concurrent restore tasks are capped at `quick_restore_max_parallel` (default **3**, range 1–8) and each counts against the same `quick_guard_parallel` cap as pass waves, but the pass has priority and always keeps `quick_guard_pass_reserve` slots (default **1**, range 1–8). Invariant: `quick_restore_max_parallel + quick_guard_pass_reserve ≤ quick_guard_parallel` (defaults 3 + 1 ≤ 4 ✓). A restore that would break the reserve **queues**; any queue delay is counted only in that symbol's `T_restore`, never in another symbol's `T_detect`.
   - **Detection bound (v6.1, counts pass overrun).** A symbol becomes unprotected just after its reads in a pass; it is next examined in the following pass, which starts `max(quick_guard_interval_s, pass)` later (fixed-rate: an overrun delays the next start) and finishes that symbol within another `pass`. Because restore is off the pass, `W × wave` is unchanged while another symbol is being restored. So
     `T_detect = max(quick_guard_interval_s, W × wave) + W × wave + quick_db_busy_ms/1000 + quick_guard_grace_s + quick_reread_budget_s`.
   - **Budgets must cover the work they bound (v6.1).**
     - `quick_reread_budget_s ≥ quick_guard_symbol_budget_s + quick_trades_max_pages × quick_guard_read_timeout_s` (the §3.5.4 re-read is position + a complete trade checkpoint of up to `quick_trades_max_pages` sequential pages) and therefore also `≥ quick_guard_read_timeout_s`. Default **10** = 4 + 2 × 3.
     - **Identity resolution** uses the local attempt table and the algo-order read already in the symbol's parallel reads; it does no extra network call. If an algo child `actualOrderId` is still unknown, the trade stays `pending` and the checkpoint is **incomplete**: no new management write (§3.5.3), and the finite bound does not apply to that symbol (alert path).
     - **Required retries** (e.g. −2022 re-reads, §3.5.4) and **dispatch persistence** are inside `quick_protect_write_budget_s` and `quick_db_busy_ms`; if either exceeds its budget, the write is not counted as restored and the alert path applies. Budget exhaustion therefore **invalidates** the finite restoration claim for that symbol rather than stretching it silently.
   - **Verification cost:** `T_verify = quick_verify_reads × quick_guard_read_timeout_s + (quick_verify_reads − 1) × quick_verify_gap_ms/1000` (serial reads, each may take the full read timeout).
   - **Restoration bound:** `T_restore = T_detect + quick_protect_write_budget_s + T_verify`.
   - **Crash bound (in-process guard restart):** `T_crash_detect = quick_guard_lease_s + quick_takeover_budget_s + quick_dispatch_horizon_s + T_detect`. A crashed jobs **container** is outside this bound: the external watchdog alerts within `quick_hb_miss_mult × quick_guard_interval_s + quick_watchdog_poll_s` (defaults 3 × 10 + 5 = 35 s) and a human acts.
   - **Defaults and computed bounds (v6.1).** interval 10 s, P = 4, symbol budget 4 s, read timeout 3 s, `quick_trades_max_pages` 2, id-resolve 1 s, db 3 s, grace 5 s, **reread 10 s**, write 3 s, verify reads 3, verify gap 1 s, lease 15 s, takeover 2 s, horizon 8 s. wave = 4 + 6 + 1 = 11 s.

     | Symbols N | W | pass = W × wave | gap = max(interval, pass) | T_detect | T_verify | T_restore | T_crash_detect | Feasible (45 / 60 / 75)? |
     |---|---|---|---|---|---|---|---|---|
     | 2 (default `quick_max_concurrent`) | 1 | 11 | 11 | 11 + 11 + 3 + 5 + 10 = **40 s** | 3×3 + 2×1 = 11 | 40 + 3 + 11 = **54 s** | 15 + 2 + 8 + 40 = **65 s** | ✓ |
     | 4 | 1 | 11 | 11 | **40 s** | 11 | **54 s** | **65 s** | ✓ |
     | 5 | 2 | 22 | 22 | 22 + 22 + 3 + 5 + 10 = **62 s** | 11 | 62 + 3 + 11 = **76 s** | 15 + 2 + 8 + 62 = **87 s** | ✗ refused by feasibility |

     Thresholds: `quick_sla_detect_s` **45**, `quick_sla_restore_s` **60**, `quick_sla_crash_s` **75**. At the defaults the bounds hold for **N ≤ 4**; **N = 5 is infeasible** and is refused by the feasibility check below. The decided default `quick_max_concurrent` = 2 still passes (**40 / 54 / 65**); these figures already used `pass = W × wave` and remain valid when the other symbol is mid-restore, because that restore does not extend the pass. The thresholds are unchanged from v6.
   - **Feasibility is enforced, not advised (v6.1).** The settings engine computes, from the formulas above, the largest N for which all three bounds are ≤ their thresholds (at defaults: 4). A settings change that makes the current N infeasible is rejected. An infeasible *configuration* (for example N = 5 at defaults) is therefore rejected when settings are saved; at runtime, before admitting a new symbol, it computes `T_detect(N+1)`, `T_restore(N+1)`, `T_crash_detect(N+1)`; if any would exceed its threshold the new Quick is refused with a Thai reason.
   - **NOT_FOUND passes are diagnostic only** (§3.2). An `UNKNOWN_HELD` dispatch has no finite bound; it is alerted at `quick_unknown_alert_s`.
   - **Stretching** (`quick_guard_stretch_mult`, default 2) applies to **non-protective work only** (idle spread sampling, candle refresh). The protection and fast lanes are never stretched; under rate pressure entries are refused instead.
   - **Fast-lane feasibility:** cycle = `quick_limit_poll_s + W_fast × quick_fastlane_budget_s`, `quick_fastlane_budget_s` default **3** (≥ read timeout 3, invariant), `quick_limit_poll_s` 2, `quick_fastlane_max_cycle_s` **10**. 5 working limits → W = 2 → 2 + 6 = 8 s ≤ 10. A slow symbol's **reads** are abandoned at its budget; a **write** already handed to the socket is never abandoned (§3.2).
10. **Heartbeat supervision (external).** The guard writes `quick_guard_hb_ms`. A **watchdog in the web service** polls every `quick_watchdog_poll_s` and pushes `🚨 guard หยุดทำงาน` when the heartbeat is silent for `quick_hb_miss_mult × quick_guard_interval_s` (base interval) while an armed trade exists.
11. **Time stop (decided by Chana 2026-12-04: ON, 30 min).** With `quick_time_stop_on` (default **on**) the guard closes a position through §3.6 if, at the **deadline = first-fill time + `quick_time_stop_minutes`** (default **30**), the maximum favourable excursion (MFE) is still below `quick_time_stop_min_r` (0.5 R). The deadline is a wall-clock offset from the first fill, **not** a count of aligned bars, so it cannot drift by up to one bar. `quick_time_stop_tf` (5m) and `quick_time_stop_candles` (6) only choose the candle grid used to measure MFE; invariant `quick_time_stop_candles × tf = quick_time_stop_minutes`.
    - **Candle pipeline (`candles.py`).** Public USD-M futures klines (`GET /fapi/v1/klines`) on the stamped venue, read-only. Supported intervals: `1m/3m/5m/15m/1h/4h` (the existing ingest registry has only 15m/1h/4h/1d and reads spot). Only closed bars count (close time ≤ server now − `quick_candle_close_grace_s`).
    - **Freshness and gaps:** a missing bar, or a newest closed bar older than `quick_candle_max_age_mult` × interval → **stale**: the time stop does not fire, alert once per trade, retry.
    - **Persisted MFE (v6).** The intent stores `mfe_r` (running maximum), updated every guard pass and persisted, so it survives restarts. Direction and units (v5 wording, restored in v6.1): long = highest high, short = mirrored with the lowest low; converted to R with the **frozen per-trade risk**. A mark sample counts only if it is fresh by `quick_last_price_max_age_ms`. It includes (a) the part of the **fill bar after the fill**, taken from mark/last samples recorded since the fill (`quick_mark_sample_s`), and (b) the highs/lows of later closed bars, and (c) the current mark if fresh. If the fill-bar portion cannot be reconstructed (no samples), the stored MFE is a lower bound and the time stop is evaluated only if the data is complete; otherwise alert, no close.

### 3.6 Close primitive (replaces reuse of `_emergency_close_verified` for Quick)
- Each attempt has a **distinct** id (`jv-<id>-c<gen>`) and an attempt row; the previous attempt is **terminal** (§3.2) before the next one, except the bounded close exception in §3.2 item 6.
- Quantity = the fresh **bot residual** (§3.5.3), never more than the position. The default `ปิดหมด` closes the **bot quantity only**. A separate `ปิดทั้งหมดรวมของพี่` shows both sizes and needs its own confirm (`quick_close_all_scope`, default `bot`).
- Success is **only** a fresh positionRisk flat, or bot residual 0, followed by SETTLING.
- Attempts `quick_close_attempts` (default 3), backoffs `quick_close_backoff_s` (1, 2).
- Owner buttons:
  - `ปิด X%` (`quick_partial_close_pct`, default 50)
  - `ปิดหมด` (bot quantity) and `ปิดทั้งหมดรวมของพี่`
  - `SL→BE`, following the `ms:` rules: tighten only; mark buffer max(`quick_stop_mark_buffer_pct`, `quick_stop_mark_buffer_ticks` × tick); new STOP_MARKET first, then cancel the old
  - `ยกเลิก limit` (goes through SETTLING)
  - `🔓 ปล่อยไม้นี้`
- **After TP1 fills:** resize the SL to the remainder. With `quick_be_after_tp1` (default on) move it to **break-even plus offset**: `quick_be_offset_mode` = `fees` (default: the round-trip fee estimate from `quick_fee_bps_per_side`, about 0.12 % (2 × `quick_fee_bps_per_side` 6 bps)) or `pct` (`quick_be_offset_pct`). The offset is **capped at `quick_be_offset_max_r`** (default 0.25 R of that trade; the registry range is 0.05–0.25, so the cap can never exceed 0.25 R); if the computed offset is above the cap it is clamped to the cap. `quick_be_after_partial` stays off by default (manual partial). Both moves tighten only and respect the mark buffer. There is no time-of-day auto-BE.

### 3.7 Reconciliation
- At boot (before the guard starts) and on every pass, for armed trades:
  - book open, exchange flat, **no working order** → SETTLING (full steps, §3.3)
  - book `WORKING_LIMIT`, exchange flat, order still working → **resume monitoring** (do not settle)
  - protected → resume
  - unprotected → immediate re-place (no grace)
  - working order past its expiry → query it; SETTLING only when it is **terminal by query** (expiry alone is not proof)
  - a position on a Quick-registered symbol with no armed row → alert only
  - `SETTLE_PENDING` → re-query (§3.3)
- **No age cutoff on protective reconciliation.** `RECOVER_MAX_AGE_MS`-style limits apply only to entry-intent resolution (`quick_recover_max_age_min`). For Quick, the existing recovery constants become settings: `quick_recover_stale_min` (10), `quick_recover_lease_min` (4), `quick_recover_pass_budget_s` (90).
- Cleanup and recovery match all `sl0..slN`, `tp1/tp2`, `c<gen>`, `lmt` tags (extend `_STOP_TAGS`).
- **v5 additions:** `RELEASED_OPEN`, `DETACHED` and `QUARANTINED` rows are reconciled too (position flat? → SETTLING). An `UNKNOWN_HELD` attempt is queried (§3.2). Working order past its expiry: SETTLING only after it is **terminal by query**; the expiry alone is not proof.

## 4. Safety

### 4.1 Gates
1. `JARVISE_QUICK_EXECUTE` = `off|dryrun|testnet|live`. Legacy `on` = follow `ASSIST_EXECUTE`, deprecated and logged. **Live entry also requires** `ASSIST_EXECUTE=live`, `check-key --assist-trade` ok, `JARVISE_QUICK_GUARD=on`, and the external watchdog enabled.
2. `quick_bot_enabled` runtime toggle (`q bot on/off`), default off.
3. Main kill switch (Redis, fail-closed): entries only. Unknown Redis state → refuse entries; protection continues.
4. Week-loss pause (exists), plus the Quick day cap and loss-streak stop (§4.3).
5. **Venue window gate (v4):** while a testnet window is open (§4.2 (a)), every non-Quick execution claim is refused.

### 4.2 Dry-run / testnet (no separate demo key)

Chana decided **not** to provision a second Binance demo key (O-9). `dryrun` needs no key change. A testnet stage reuses the existing trade-key slots and pauses Main live for that window.

- `dryrun`: `PaperAdapter` simulates fills from read-only mark. It **raises on any signed write** (pin test). Rows are venue=`paper`. Main stays live. This stage does not prove venue semantics.
- `testnet`: `DEMO_FAPI_BASE` using the **same** env slots as today's assist trade key (`BINANCE_TRADE_*`), temporarily pointed at a demo key. Identity stamps (`venue=demo`) keep those rows out of live recovery.
- **D-1…D-4 stay required before live (O-10)**, each with **affirmative evidence** (a recorded demo response for the actual adapter and endpoint). D-5 (v5): a stale-timestamp request is rejected with −1021 on `/fapi/v1/order` and `/fapi/v1/algoOrder` (does not create a fencing guarantee). **L-1/L-2 (v6, §3.4)** are the limit-protection evidence; without them limits stay disabled.

**Chana chooses (a) or (b) at flip time (C-5).**

#### (a) Short testnet window, Main live paused (recommended)
Length `quick_testnet_window_min` (default 90, range 30–180).

**Window states (v6): `closed → freeze_new → blocked → closed`.** Stored in the DB and mirrored in Redis.
**Effective window state (v6.1):** order the states `closed < freeze_new < blocked` and use `effective_state = max(DB state, Redis state)`. If either store is unreadable or holds an unknown value, `effective_state = blocked`.
- effective `closed`: normal operation.
- effective `freeze_new`: **new exposure is refused, but protective and exit writes stay allowed** for stamped live positions (the drain rule below). `freeze_new` is not turned into a blanket block.
- effective `blocked`: only the allow-list below.
- `freeze_new`: **new exposure is refused** (Main entries, Quick entries, auto-assist entries) but **protective and exit writes stay allowed** for stamped live positions: SL placement/replacement, reduce-only closes, TP management, cancels of Main's own orders. This is what lets an entry that was already handed to the socket and then fills still get its stop.
- `blocked`: every signed write is refused except the allow-list below.

**Enforcement point:** the signed-write point in the shared trade client, which also covers the **spot** path (`jarvise_trade.auth.resolve_trade_auth`, `src/jarvise_trade/auth.py:11`, and `execute.py:310`) because both sign with the same `BINANCE_TRADE_*` slots. The spot live path is a non-goal but must be refused during the window too, or the spec must show it cannot sign; v6 requires the gate to cover it.

**Allow-list of signed writes while the window is `blocked` (v6):**
1. `quick-demo-probe` (owner-run CLI, demo-only).
2. **origin = quick, stamped venue = demo, and the demo fingerprint verified** for both the trade key and the read key: Quick entry, guard, TP, close and cancel writes on demo.
3. Nothing else. Any write with a live venue stamp, or with an unverifiable fingerprint, is refused.

**Pre-window sequence (v6, drain-safe):**
1. **Freeze new exposure first.** Set `venue_window=freeze_new`. From this instant no new entry (Main or Quick) can start; protection and exits continue.
2. **Drain in-flight entries.** Wait for in-flight Main and Quick entry writes to reach a terminal outcome (§3.2), bounded by `quick_window_drain_s`. If an entry fills during the drain, its SL/emergency close is still allowed (freeze_new). Anything still UNKNOWN keeps the window from proceeding.
3. **Authoritative checks:** live positions = 0, open orders = 0, open algo orders = 0, non-terminal intents = 0, no `SETTLE_PENDING`, no armed legacy row, no pending preview or held callback. If a Main position is still open, the window does not proceed (protection stays allowed).
4. **Then the complete block.** Set `venue_window=blocked`. Quiesce workers (jobs, listen, recovery, watch, scheduled auto-assist).
5. Record the **live fingerprints of both keys** and key ids, take an `.env` backup (never printed), note the credential era.
6. Bump the credential era, swap the key to the demo key (**owner-only step**), set `ASSIST_EXECUTE=testnet` / `QUICK_EXECUTE=testnet`, restart workers.
7. `check-key` for **both** keys must report the demo fingerprints, different from the live ones. Otherwise abort and restore.

**Run:** D-1…D-5 (and L-1/L-2 only if limits are to be enabled). Time-boxed.

**Post-window verification** (all required before the block lifts):
1. Terminal demo cleanup: demo positions flattened, demo orders and algo orders cancelled, `venue=demo` rows disarmed; verify `positions=0, open orders=0, open algo=0` on demo.
2. Stop workers, restore the live key (owner-only), bump the credential era again, set `ASSIST_EXECUTE=live`, `QUICK_EXECUTE=off`, restart.
3. `check-key` for both keys returns the live fingerprints recorded in step 5.
4. SQL audit (read-only): no exec intent, watch registration or `assist_quick_trade` row created during the window is still non-terminal or armed; a demo callback replay is refused.
5. The owner lifts the block (`venue_window=closed`); logged with the checklist result.

**Preconditions (v6):** PR-1, PR-1b, PR-2a, PR-2b, PR-2c, PR-3, PR-4a, PR-4b, PR-5, PR-7, PR-8 merged (PR-6a/6b only if limits are enabled), and the dry-run soak done. PR-2c touches Main execution (§13d).

#### (b) Skip testnet (fallback defaults)
Main never leaves live. D-1 from the ledger copy is not affirmative evidence. O-10 is met only if Chana waives or defers D-2…D-4 in writing. Compensation:
- **Market-only:** `quick_entry_types = market` (this is also the v6 default independent of (a)/(b)).
- `quick_stage_live_risk_pct` 0.25 for the first `quick_stage_live_trades` 5 live trades; `quick_max_concurrent` forced to `quick_stage_max_concurrent` (1).
- An unknown 4xx is UNKNOWN and is queried.
- Chana reviews the first 5 trades (ramp ends only on Chana's tap).

**Recommendation: (a).** Order: dry-run soak → if (a), the window and restore → first live ramp.

### 4.3 Risk policy (account-wide reservation)
Risk, margin and slots are reserved by the **resource ledger** (§4.5) in the same transaction as the claim, including working-limit risk.

**Unit.** `U = day_start_equity × quick_risk_pct / 100`, equity (wallet balance + unrealised PnL) frozen at the day reset with the `quick_risk_pct` then in force: frozen day record `(day_id, day_start_equity, risk_pct_frozen, U)`. **`U` must be finite and positive**; if not (zero/negative equity, bad data) entries are refused. **Sizing basis (v6):** the sizing equity is `min(live_equity, day_start_equity)`, so a proposed trade's planned risk never exceeds `1 U` because the live balance grew. `proposed_U` is the **all-in** planned budget of the proposal (below). A change of `quick_risk_pct` during the day does not change `U`; it applies from the next reset (v5 rule, restored in v6.1).

**Signed cash flows (v6.1, fee sign matches the helper).** The existing `_fee_usdt_and_other` (`real_trades.py:894`) returns `(fee_signed, other)` where `fee_signed = −abs(fee in USDT)`: **negative means a cost**. v6.1 uses that signed output directly instead of subtracting a "positive fee":
- trade segment: `net = realizedPnl + fee_signed`
- funding segment: `net = signed_funding` (positive when received, negative when paid)

**Worked example:** realizedPnl −10 USDT, commission 1 USDT → helper returns `fee_signed = −1` → `net = −10 + (−1)` = **−11**.
**Incomplete fee:** if `other` is not None (for example a BNB fee with no price), the helper returns fee 0 with an `other` tag. The segment's fee data is then **incomplete**: the segment stays unbooked and new entries are refused until the fee is converted (fail closed).

**Day cap (O-1, on by default), v6 formula.** Admission refuses a new trade when
`gross_loss_U + open_exposure_U + proposed_U > cap_U × (1 + quick_cap_tol_pct/100)`.
- **`cap_U` over enabled legs only.** A leg whose setting is `0` is **disabled and treated as +infinity**, then `cap_U = min(enabled legs)`. Legs: `quick_day_loss_cap_r` (in U) and `quick_day_loss_cap_pct / risk_pct_frozen` (the %-of-`day_start_equity` form in U). Both disabled = cap off. **Invariant:** `cap_U ≥ quick_max_concurrent` over enabled legs.
- **`gross_loss_U` — sum over realised segments, each once.** A **segment** is one realised event: an entry fill's fee, a TP1 partial, TP2, a manual partial, a stop, a bot close, or a **funding payment (its own income segment)**. `loss_seg = max(0, −net_seg) / U`. **Funding is counted only as its own segment**, never inside a trade segment (v5 listed it in both). Each segment is deduplicated by `(venue, account, symbol, trade id)` or income id. Profits never reduce it. There is no trade-level netting: +0.5 U then −0.4 U counts 0.4 U.
- **Day attribution:** a segment belongs to the day (by `quick_day_reset_time`) of its **event time** on the exchange.
- **Booked when realised, atomically.** SETTLING (§3.3 step 6) books a segment in the **same ledger transaction** that lowers the exposure. **Funding data complete** means an income query that succeeded over the interval [position open, position close]; until then entries are refused (fail closed).
- **Exposure of an open Quick (v6, one definition).** `exposure = max(0, loss_if_stop_hit) + remaining_costs`, where `loss_if_stop_hit` is the price loss from the current mark-equivalent entry to the protective stop for the bot residual, and `remaining_costs` = exit fee at the stop + expected funding over `quick_funding_horizon_h` (entry fee is already realised and booked as a segment). A **BE+ stop** has `loss_if_stop_hit = 0`, so its exposure is only the remaining costs (small), not the frozen planned risk. Working limits and in-flight reservations use the **all-in** planned budget (below) until terminal. The v5 rule "larger of frozen planned risk and risk-at-stop" is removed.
- **All-in proposed budget (v6.1).** Quick sizing (`size_signal`, which Quick calls with `quick_fee_bps_per_side`, `quick_execute.py:425-435`) sizes the quantity so that **price risk + round-trip fees ≤ the sizing budget** (`sizing.py:279-297`), and the sizing budget is ≤ 1 U (§4.3 unit). Therefore
  `proposed_U = (price_risk_to_stop + entry_fee_est + exit_fee_est_at_stop + expected_funding) / U`,
  where `entry_fee_est` and `exit_fee_est_at_stop` = notional × `quick_fee_bps_per_side / 10000` each, and `expected_funding` = notional × `quick_funding_est_bps_per_8h / 10000` × `quick_funding_horizon_h / 8`, counting **only funding expected to be paid** (a funding receipt is not a credit to the budget). Because price risk + round-trip fees ≤ 1 U, `proposed_U ≤ 1 + expected_funding / U`. Working limits and in-flight reservations use the same all-in budget until terminal.
- **Cost margin c (v6.1, derived from fees per side).** `c` (in U) is the per-trade allowance for a proposal's costs relative to 1 U. Sizing already keeps price risk + round-trip fees ≤ 1 U, so a `c` that also contains the round-trip fees is **conservative** (it over-states the extra cost). It is computed, not fixed:
  `c = quick_cost_notional_per_u × (2 × quick_fee_bps_per_side + quick_funding_est_bps_per_8h × quick_funding_horizon_h / 8) / 10000`.
  Defaults: `quick_fee_bps_per_side` 6, `quick_funding_est_bps_per_8h` 1 (0.01 % per 8 h, a typical positive funding rate), horizon 8 h, `quick_cost_notional_per_u` **10** (reference: notional = 10 U. For a stop-out, price loss ≈ notional × stop distance, so notional / price-risk ≈ 1 / stop distance: 10 corresponds to a stop about 10 % from entry. A tighter stop gives a larger notional and larger costs; such a proposal is judged on its computed costs at admission).
  `c = 10 × (12 + 1) / 10000` = **0.013 U**.
  `c` is a **settings-time reference allowance**. Admission itself always uses each proposal's and each open Quick's **computed** all-in cost, so a trade whose notional is larger than the reference is judged on its real costs (it fails closed if the cap would be exceeded).
- **Invariant (cap margin):** `cap_U × (1 + quick_cap_tol_pct/100) ≥ quick_max_concurrent × (1 + c)` over enabled legs.
  At defaults: left = 2 × 1.02 = **2.04**; right = 2 × (1 + 0.013) = **2.026**; 2.04 ≥ 2.026 ✓. (v6 wrote "2 × 1.02 = 2.04 ≤ 2 × 1.02 = 2.04" on both sides; corrected.)
- **Two trades at full risk fit** when each proposal's computed all-in `proposed_U ≤ 1 + c`. If one proposal's computed costs exceed `c` (very tight stop → large notional), the ordinary strict-`>` admission test decides and may refuse the second trade; no risk is under-counted.
- **Atomic booking of the entry fee.** When the entry fill arrives, its fee segment is booked to `gross_loss_U` and the entry-fee part of the reservation is removed **in the same ledger transaction** that moves reservation → exposure, so the all-in basis is the same before and after the fill (no gap, no double count). Test in §8e.
- **Released, detached, quarantined trades:** keep exposure = max(planned risk ≤ 1 U, exposure as above, or a **mark-based** figure if no stop exists), keep their slot and symbol-busy state until flat, and their realised loss counts. Releasing a losing trade frees nothing.
- **Slots.** Held by every non-flat Quick (open, working limit, SETTLING, SETTLE_PENDING, released, detached, quarantined). A BE trade still holds its slot.
- **Strict `>` after tolerance:** an exact tie is admitted.
- Missing income, fee or equity data → refuse entries. **Reset and carry:** `gross_loss_U` restarts at the reset; open exposure and slots carry over (recomputed with the new `U`).
- **Reporting consistency (v6):** the existing Quick report (`quick.py:1140`) uses a midnight-BKK day, net R and a streak counting any r < 0. The card's cap line and the enforcement read the **same ledger**; PR-7 makes the report use the ledger's day and gross-loss definition (report-only change). **Status (v6.1):** this report change is proposal §13d M-4; until Chana approves it the existing report is unchanged (display only), while the card's cap line and enforcement always read the ledger.
- **Consecutive losses (decided by Chana 2026-12-04, default 2):** `quick_max_consec_losses` default **2**, 0 = off. A loss is a closed trade with net realised ≤ −`quick_streak_min_r` R (default 0.1 R, so BE-ish trades neither extend nor reset it). A win (net ≥ +`quick_streak_min_r`) resets it. Stops new entries until the next day reset or Chana's explicit re-enable.
- **Concurrent cap (O-2):** `quick_max_concurrent` default 2 (1–5).
- **Groups.** `quick_corr_groups`: crypto = 7 majors, gold = PAXGUSDT. `quick_group_same_dir_cap` default 1. Existing `quick_same_side_cap` (default 2) also applies; the smaller wins. Unmapped explore symbols are refused (`quick_unmapped_symbol_action` = refuse).
- The leverage cap of 5 and isolated margin stay.

### 4.4 Price guards (Trader Specialist inputs; **every number a setting**)
Defaults need validation against **live spread logs** (PR-4a logs spread/mark/last at every Quick confirm and every `quick_spread_sample_interval_s`) **before live**.
- **Spread:** admit when spread ≤ `quick_spread_bps_major` (3) for the 7 majors or `quick_spread_bps_paxg` (5) for PAXG, **and** ≤ `quick_spread_pct_of_stop` (5 %) of the stop distance, with a hard ceiling `quick_spread_hard_bps` (10).
- **Mark-vs-last:** `quick_mark_last_dev_pct` 0.15 (majors), `quick_mark_last_dev_pct_paxg` 0.25.
- **Quote staleness:** `quick_quote_max_age_rest_ms` 3000 (REST, in use). `quick_quote_max_age_ws_ms` 2000 is inert until a WS source exists.
- **Entry slippage bound:** `quick_entry_slip_pct` 0.10 (majors), `quick_entry_slip_pct_paxg` 0.15.
- **Post-fill risk check (market entries, from the avg fill). Precedence: close conditions first, then trim.**
  1. **Close** through §3.6 if any of: actual risk at the stop > `quick_postfill_close_pct` (200 %) of plan; the SL is on the wrong side of mark; the SL is within `quick_postfill_atr_mult` (0.25) × ATR(`quick_postfill_atr_tf` 1h, period `quick_postfill_atr_period` 14) of mark.
  2. Else **trim** with a `reduceOnly` market order if actual risk > `quick_postfill_trim_pct` (125 %) of plan.
  - **ATR availability (v6):** `quick_postfill_atr_tf` allows `15m/1h/4h`, all supported by the candle reader (§3.5.11). If ATR is **missing or stale** (candle gap/freshness policy), the ATR close condition is **skipped**, not treated as a close; the other close conditions still apply; alert once. Setting `quick_postfill_atr_missing_action` default `skip_alert` (only value).
  - **Trim quantity:** `trim_qty = position_qty − plan_qty`, `plan_qty` = quantity whose risk to the stop, including entry and exit fees, equals the planned risk. Rounded **down** to the lot step. Below minimum quantity/notional → no trim, alert.
  - **UNKNOWN trim:** recorded attempt (§3.2); queried, not re-sent, no escalation to close unless a close condition holds on the fresh position.
  - Then re-verify SL and TP quantities against the fresh bot residual.
- Chase `quick_chase_r`, limit deviation `quick_limit_max_dev_pct`, stop-far/buffer, liquidation estimate, `quick_max_clock_skew_ms`.

### 4.5 Rate control and the shared resource ledger (lands before guard writes)
**One account-wide ledger** (`ledger.py`), shared by Main and Quick, in the same SQLite DB.

**Serialisation.** Every ledger transaction runs as **`BEGIN IMMEDIATE`**, busy timeout `quick_db_busy_ms`.

**No network I/O inside a ledger transaction (v6).** All exchange reads (positions, open orders, algo orders, trades, income) are done **before** `BEGIN IMMEDIATE`, each with its own watermark `(server_ts, last_trade_id)`. Inside the transaction the code **re-reads the stored watermarks**; if any changed since the pre-read (another writer applied newer data), it rolls back and retries, at most `quick_ledger_retry_max` (default 3) times, then refuses the entry. Guard attempt rows therefore never wait behind HTTP calls. Test: a protective attempt write completes while an admission is in progress.

**Resources tracked (per account fingerprint):** risk reservations and exposures (U); margin (isolated, by symbol); concurrent slots; algo slots (account-wide cap); **IP request weight** and **account order count** as separate `rate_state` rows.

**Dedup keys and namespaces (v6).** Key = `(venue, account_fp, symbol, resource, source, source_id)`:
- reservation: `source=intent`, `source_id=intent_id`;
- exposure from a fill: `source=trade`, `source_id=trade_id`;
- exchange position snapshot: `source=snapshot`, `source_id=snapshot_server_ts`.
Trade ids are unique per symbol on Binance, so `symbol` is part of the key.

**Snapshot / reservation reconciliation (v6 algorithm).** Per symbol, keep `applied_trade_id` (the last trade id already reflected in the ledger) and the snapshot watermark.

**Binding the snapshot to its trade prefix (v6.1).** `positionRisk` and `userTrades` are separate HTTP calls, so a fill can happen between them; a stored DB watermark only detects local writers. The snapshot's `trade_S` is established by a **sandwich read**, all outside the ledger transaction:
1. Read `userTrades(symbol)` up to the end (all pages) → `trade_before` = highest trade id seen (or the last known id if none).
2. Read `positionRisk(symbol)` → snapshot S (`positionAmt`, `entryPrice`, server time `ts_S`).
3. Read `userTrades(symbol, fromId = trade_before)` up to the end → `trade_after`.
4. **If `trade_after == trade_before`** (no new trade in step 3), no fill happened between the two trade reads, so none happened during the position read: bind `trade_S = trade_before`. S and the trade prefix ending at `trade_S` describe the same moment.
5. **If they differ**, a fill landed between the reads: discard S and repeat from step 1, at most `quick_ledger_snapshot_pair_retries` (default 3) times. If still different, **no snapshot is used** and Quick admission on that symbol is refused (fail closed).
6. Consistency check: the signed sum of trades since the generation start, up to `trade_S`, must equal S's position change (§3.5.3). A mismatch means the prefix is incomplete (page budget exhausted or unmapped trades) → discard, refuse admission.
7. Only a bound `(S, trade_S)` enters the reconciliation below. Test (§8e): a fill injected between each pair of reads (1→2 and 2→3) is either excluded consistently or causes a discard.


1. Take the newest **bound** snapshot S with watermark `(ts_S, trade_S)`. If S is older than the stored snapshot watermark, ignore S.
2. Ledger exposure for the symbol is **rebuilt**, not summed: `exposure = exposure_from_trades_up_to(trade_S) reconciled with S`, i.e. the snapshot's position is the authority for the quantity at `trade_S`; trades with id ≤ `trade_S` are already inside S and are **not** added again; trades with id > `trade_S` are applied on top, once each.
3. A reservation is consumed by the fills of **its own intent**: each fill is mapped to its intent by `orderId` (§3.5.3). The consumed part moves reservation → exposure; the unconsumed part stays reserved until the entry order is terminal by query.
4. Snapshot exposure and trade exposure are therefore never summed twice, and a stale snapshot cannot resurrect a released reservation.
5. If the newest snapshot is older than `quick_ledger_snapshot_max_age_s`, Quick admission is refused (fail closed).

**Reservation → exposure transfer:** in the same `BEGIN IMMEDIATE` transaction (no double count, no gap). Partial fill with remainder: reservation keeps the remainder's risk; exposure gets the filled portion. Terminal (cancel-confirmed): remainder reservation released. Realised segments booked in the same transaction (§4.3). DB failure → entry blocked, alert; ledger repaired from the exchange at boot.

**Main and shared admission (v6).** Main is **observe-only** by default (Main unchanged). Quick admission uses the fresh exchange state read **before** the transaction plus the Main headroom `quick_main_headroom_risk_u` (1 U) and `quick_main_headroom_algo` (5). Because Main can still consume resources after Quick's admission while Main does not take part, **live Quick entries require `quick_ledger_shared_admission = enforced`**: every Main **and** Quick entry admission checks the combined resources and writes its reservation in the same `BEGIN IMMEDIATE` transaction (atomic check-and-reserve for all writers). Making Main take part changes Main behaviour and is a **proposal in §13d (PR-2d)**. Until approved and merged, Quick runs in dry-run/testnet only.
- Protective calls have a reserved share (`quick_protect_reserve_pct` 20 %) that entries cannot use.

**Cooldown enforcement:** 429/−1003 sets `cooldown_until` (account and IP-weight rows); `Retry-After` honoured (the later of it and the computed backoff). 418 sets `ban_until` and stops all dispatch with an alert. Entries refused while any cooldown is active. Quick enforces `quick_weight_budget_pct` (40 %).

### 4.6 Clock
- Offset from `GET /fapi/v1/time` using RTT midpoint. Estimates expire after `quick_time_sync_min`. Uncertainty = RTT/2.
- Refuse entries if |offset| + uncertainty > `quick_max_clock_skew_ms`.
- Deadlines (TTL, leases) use monotonic time.
- On −1021: resync **before** the follow-up query.
- `recvWindow = quick_recv_window_ms` is sent explicitly on Quick calls.
- **Main signing is unchanged** unless Chana separately approves `assist_time_offset=on`. A pin test covers main signing.
- **Fencing linkage (v5):** the write recvWindow `quick_write_recv_window_ms` (§3.2) is separate from the read recvWindow `quick_recv_window_ms`. The dispatch horizon in the crash bound (§3.5.9) includes the clock uncertainty above. recvWindow is not treated as proof that a request is dead (§3.2).

### 4.7 Errors
| Case | Handling |
|---|---|
| Clear 4xx (−1111, −2019, −4164, −4045, −4120, −5022, band codes TBD on demo) | Not sent; Thai reason; no retry button |
| −2021 stop would trigger | CLOSING |
| −2022 reduceOnly rejected | Re-read; closed only if flat |
| −2011/−2013 cancel | Not proof of anything by itself: **terminal-by-query** before "settled" (§3.3) |
| 5xx / timeout / ConnectError after send | UNKNOWN → query by clientOrderId → position; never blind resend. A late **successful** response is ingested normally |
| −1021 | Resync, then query |
| 429/−1003/418 | §4.5 |

### 4.8 Idempotency summary
- Deterministic ids `jv-<intent12>-<leg><gen>` (≤ 36 chars) plus the attempt table as the source of truth.
- Single-use claims; N concurrent taps → one order.
- Replays show the stored result.
- No "ลองใหม่" once any attempt exists.

---

## 5. Settings (new or changed; the other existing keys keep their defaults)

All are DB runtime settings in the `quick_config` registry with hard bounds. **Every number in this plan is a setting** (the few constants left are listed at the end). Cross-field **invariants** are enforced, and **the defaults below satisfy all of them** (checked in the table notes):
- `tp2_r > tp1_r` when TP2 is on; TP2 = 0 means off.
- `quick_guard_lease_s ≥ quick_dispatch_valid_ms/1000 + 2 × quick_lease_renew_s` → 15 ≥ 3 + 10 = 13 ✓
- `quick_write_timeout_s ≤ quick_write_recv_window_ms/1000` → 3 ≤ 3 ✓; `quick_dispatch_valid_ms ≥ quick_write_recv_window_ms` → 3000 ≥ 3000 ✓
- `quick_dispatch_horizon_s ≥ quick_write_recv_window_ms/1000 + 1 + quick_max_clock_skew_ms/1000 + quick_fence_margin_ms/1000` → 8 ≥ 3 + 1 + 1 + 0.5 = 5.5 ✓
- `quick_reread_budget_s ≥ quick_guard_symbol_budget_s + quick_trades_max_pages × quick_guard_read_timeout_s` → 10 ≥ 4 + 6 = 10 ✓
- `quick_guard_symbol_budget_s ≥ quick_guard_read_timeout_s` → 4 ≥ 3 ✓; `quick_fastlane_budget_s ≥ quick_guard_read_timeout_s` → 3 ≥ 3 ✓
- `quick_guard_interval_s ≤ quick_guard_interval_max_s`
- `quick_restore_max_parallel + quick_guard_pass_reserve ≤ quick_guard_parallel` → 3 + 1 ≤ 4 ✓
- SLA: `T_detect ≤ quick_sla_detect_s`, `T_restore ≤ quick_sla_restore_s`, `T_crash_detect ≤ quick_sla_crash_s` for every N ≤ `quick_max_concurrent` (enforced at admission and on settings change, §3.5.9) → at the default N = 2: 40 ≤ 45, 54 ≤ 60, 65 ≤ 75 ✓; N ≤ 4 feasible; **N = 5: 62 / 76 / 87 exceeds, refused by feasibility**
- Fast lane: `quick_limit_poll_s + ceil(quick_max_concurrent / quick_guard_parallel) × quick_fastlane_budget_s ≤ quick_fastlane_max_cycle_s` → 2 + 2 × 3 = 8 ≤ 10 ✓
- `quick_limit_ttl_min ≥ quick_limit_ttl_floor_min ≥ 11`
- `quick_time_stop_candles × tf = quick_time_stop_minutes` → 6 × 5 = 30 ✓
- `quick_be_offset_max_r ≤ 0.25`; BE tighten-only
- `quick_sl_price_protect = on` requires `quick_guard_accept_price_protect = on` (defaults: both off) ✓
- `quick_spread_hard_bps ≥ quick_spread_bps_major, quick_spread_bps_paxg`
- `quick_postfill_close_pct > quick_postfill_trim_pct`
- cap: `cap_U ≥ quick_max_concurrent` over **enabled** legs (a leg set to 0 is +infinity) → 2 ≥ 2 ✓
- cap margin (v6.1): `cap_U × (1 + quick_cap_tol_pct/100) ≥ quick_max_concurrent × (1 + c)`, c = 0.013 U at defaults → 2.04 ≥ 2 × 1.013 = 2.026 ✓
- limits: `limit ∈ quick_entry_types` requires L-1, L-2, L-3 evidence recorded (§3.4) and `quick_limit_requires_prestop = on`

Env holds only the modes (`JARVISE_QUICK_EXECUTE`, `JARVISE_QUICK_GUARD`). Each new key gets a short alias so `q settings` callback_data stays ≤ 64 **bytes**.

### 5.1 Entry, TP, BE, time stop
| Key | Default | Range |
|---|---|---|
| `quick_bot_enabled` | off | on/off |
| `quick_tp1_r` / `quick_tp1_close_pct` | 1.0 / 50 | existing (Trader: 50% at 1R) |
| `quick_tp2_r` | 2.0 | 0 (off) or 0.5–10, > tp1_r when on |
| `quick_card_extra_r` | 1.5 | 0.5–10 |
| `quick_entry_types` | **market** (v6 default; limits disabled until L-1/L-2/L-3) | subset of market,limit |
| `quick_limit_tif` | GTD | GTD/GTX |
| `quick_limit_ttl_min` | 60 | floor…1440 |
| `quick_limit_ttl_floor_min` | 11 | 11–60 |
| `quick_limit_requires_prestop` | on (invariant) | on only |
| `quick_gtx_requires_prestop` | on (invariant) | on only |
| `quick_late_fill_action` | close | close/protect |
| `quick_limit_max_dev_pct` | 2.0 | 0.1–10 |
| `quick_limit_poll_s` | 2 | 1–10 |
| `quick_sl_price_protect` | off | on/off (on requires `quick_guard_accept_price_protect=on`) |
| `quick_stop_mark_buffer_pct` / `_ticks` | 0.1 / 2 | 0.01–1 / 1–20 |
| `quick_be_after_tp1` | on | on/off |
| `quick_be_after_partial` | off | on/off |
| `quick_be_offset_mode` | fees | fees/pct |
| `quick_be_offset_pct` | 0.10 | 0.02–0.5 (code today: default 0.2, range 0.0–1.0; PR-5 migration clamps stored values and logs it) |
| `quick_be_offset_max_r` | 0.25 | 0.05–0.25 |
| `quick_fee_bps_per_side` | 6 (same as code `quick_config.py:293`) | 2–20 |
| `quick_partial_close_pct` | 50 | 5–95 |
| `quick_time_stop_on` | **on (decided by Chana 2026-12-04)** | on/off |
| `quick_time_stop_minutes` | **30 (decided)** | 5–720 |
| `quick_time_stop_tf` | 5m | 1m/3m/5m/15m |
| `quick_time_stop_candles` | 6 | 2–48 |
| `quick_time_stop_min_r` | 0.5 | 0.1–2 |
| `quick_candle_close_grace_s` | 2 | 0–30 |
| `quick_candle_max_age_mult` | 2 | 1–5 |
| `quick_mark_sample_s` | 5 | 1–60 |
| `quick_tp_retry` | on | on/off |
| `quick_close_attempts` / `quick_close_backoff_s` | 3 / 1,2 | 1–10 / list 0.2–30 |
| `quick_close_dup_max` | 1 | 0–2 |
| `quick_close_all_scope` | bot | bot/all |

### 5.2 Price guards
| Key | Default | Range |
|---|---|---|
| `quick_spread_bps_major` / `quick_spread_bps_paxg` | 3 / 5 | 0.5–20 |
| `quick_spread_pct_of_stop` | 5 | 1–25 |
| `quick_spread_hard_bps` | 10 | 2–100 |
| `quick_mark_last_dev_pct` / `_paxg` | 0.15 / 0.25 | 0.05–2 |
| `quick_quote_max_age_rest_ms` / `_ws_ms` (ws inert) | 3000 / 2000 | 300–10000 |
| `quick_last_price_max_age_ms` | 3000 | 300–10000 |
| `quick_entry_slip_pct` / `_paxg` | 0.10 / 0.15 | 0.02–1 |
| `quick_postfill_trim_pct` / `quick_postfill_close_pct` | 125 / 200 | 100–300 |
| `quick_postfill_atr_mult` | 0.25 | 0–2 |
| `quick_postfill_atr_tf` | 1h | 15m/1h/4h (all supported by the reader) |
| `quick_postfill_atr_period` | 14 | 5–100 |
| `quick_postfill_atr_missing_action` | skip_alert | skip_alert (only) |
| `quick_spread_sample_interval_s` | 300 | 30–3600 |
| `quick_liq_buffer_pct` | 1.0 | 0.1–10 |

### 5.3 Guard, fencing, SLA, ownership
| Key | Default | Range |
|---|---|---|
| `quick_guard_interval_s` / `_max_s` | 10 / 60 | 3–60 / 10–300 |
| `quick_guard_stretch_mult` | 2 | 1–4 (non-protective work only) |
| `quick_guard_grace_s` | 5 | 0–30 |
| `quick_reread_budget_s` | **10** (v6.1; ≥ symbol budget + pages × read timeout = 4 + 6) | 1–30 |
| `quick_guard_symbol_budget_s` / `quick_guard_read_timeout_s` | 4 / 3 | 1–15 / 1–10 |
| `quick_id_resolve_budget_s` | 1 | 0–10 |
| `quick_guard_parallel` | 4 | 1–8 |
| `quick_guard_pass_reserve` | **1** | 1–8 |
| `quick_restore_max_parallel` | **3** | 1–8 |
| `quick_fastlane_budget_s` / `quick_fastlane_max_cycle_s` | **3** / 10 | 1–10 / 2–30 |
| `quick_guard_lease_s` / `quick_lease_renew_s` | **15** / 5 | 10–120 / 2–60 |
| `quick_dispatch_valid_ms` | 3000 | 500–10000 |
| `quick_write_recv_window_ms` | 3000 | 500–10000 |
| `quick_write_timeout_s` | 3 | 1–10 |
| `quick_fence_margin_ms` | 500 | 100–5000 |
| `quick_dispatch_horizon_s` | 8 | 2–60 |
| `quick_takeover_budget_s` | 2 | 1–30 |
| `quick_protect_write_budget_s` | 3 | 1–15 |
| `quick_protective_dup_max` | 1 | 0–3 |
| `quick_reject_codes` | −1111,−2019,−4164,−4045,−4120,−5022 (+ band codes after D-4) | list of Binance codes |
| `quick_unknown_poll_s` / `quick_unknown_alert_s` | 5 / 60 | 1–60 / 10–900 |
| `quick_guard_max_replace` | 3 | 1–10 |
| `quick_guard_accept_owner_stop` | on | on/off |
| `quick_guard_accept_owner_trigger` | mark,last | subset of mark,last |
| `quick_guard_accept_price_protect` | off | on/off |
| `quick_reduction_alloc` | owner_first (owner/unattributed reductions only) | owner_first / pro_rata |
| `quick_trades_page_limit` / `quick_trades_max_pages` | 500 / 2 | 50–1000 / 1–10 |
| `quick_reread_max` | 3 | 1–10 |
| `quick_hb_miss_mult` | 3 | 2–10 |
| `quick_watchdog_poll_s` | 5 | 1–60 |
| `quick_sla_detect_s` / `quick_sla_restore_s` / `quick_sla_crash_s` | **45 / 60 / 75** | 10–120 / 10–180 / 20–300 |
| `quick_db_busy_ms` | 3000 | 500–15000 |
| `quick_settle_alert_passes` | 3 | 1–20 |
| `quick_settle_max_min` | 30 | 5–240 |
| `quick_notfound_passes` / `quick_notfound_gap_s` | 3 / 2 | 1–10 / 1–30 (diagnostic only) |
| `quick_verify_reads` / `quick_verify_gap_ms` | 3 / 1000 | 1–10 / 200–5000 |
| `quick_recover_max_age_min` | 120 | 10–1440 |
| `quick_recover_stale_min` / `quick_recover_lease_min` / `quick_recover_pass_budget_s` | 10 / 4 / 90 | 1–120 / 1–30 / 20–600 |
| `quick_alert_repeat_min` / `quick_alert_queue_max` | 5 / 50 | 1–60 / 10–500 |

### 5.4 Risk policy, ledger, rate
| Key | Default | Range |
|---|---|---|
| `quick_day_loss_cap_r` / `_pct` | 2 / 1.0 | 0 (leg off = +infinity)–10 / 0–10 |
| `quick_cap_tol_pct` | 2 | 0–10 |
| `quick_day_reset_time` | 07:30 | HH:MM (C-4) |
| `quick_funding_horizon_h` | 8 | 0–24 |
| `quick_funding_est_bps_per_8h` | 1 (0.01 % per 8 h) | 0–50 |
| `quick_cost_notional_per_u` | 10 | 1–100 |
| `c` (derived, not stored) | `quick_cost_notional_per_u × (2 × quick_fee_bps_per_side + quick_funding_est_bps_per_8h × quick_funding_horizon_h / 8) / 10000` = **0.013 U** at defaults | — |
| `quick_max_consec_losses` | **2 (decided by Chana 2026-12-04)** | 0–20 |
| `quick_streak_min_r` | 0.1 | 0–1 |
| `quick_max_concurrent` | 2 | 1–5 |
| `quick_same_side_cap` (existing) | 2 | existing |
| `quick_corr_groups` | crypto: 7 majors; gold: PAXGUSDT | list |
| `quick_group_same_dir_cap` | 1 | 1–3 |
| `quick_unmapped_symbol_action` | refuse | refuse (only) |
| `quick_ledger_snapshot_max_age_s` | 10 | 1–120 |
| `quick_ledger_retry_max` | 3 | 1–10 |
| `quick_ledger_snapshot_pair_retries` | 3 | 1–10 |
| `quick_ledger_shared_admission` | observe | observe / enforced (enforced required for live Quick; §13d) |
| `quick_main_headroom_risk_u` / `quick_main_headroom_algo` | 1 / 5 | 0–10 / 0–50 |
| `quick_recv_window_ms` | 5000 | 1000–10000 (reads) |
| `quick_time_sync_min` / `quick_max_clock_skew_ms` | 10 / 1000 | 1–60 / 100–5000 |
| `quick_weight_budget_pct` / `quick_protect_reserve_pct` | 40 / 20 | 10–80 / 5–50 |
| `quick_rate_trust_mode` | enforce | observe/enforce |
| `quick_backoff_s` / `_mult` / `_max_s` | 5 / 2 / 60 | 1–60 / 1–4 / 10–600 |
| `quick_ratelimit_refresh_min` | 60 | 5–1440 |
| `quick_algo_cap` / `quick_algo_headroom` | 200 / 5 | 10–1000 / 1–50 |
| `quick_http_timeout_s` | 10 | 3–30 |

### 5.5 Rollout stages
| Key | Default | Range |
|---|---|---|
| `quick_soak_min_days` / `quick_soak_min_trades` | 3 / 10 | 1–30 / 3–200 |
| `quick_testnet_window_min` | 90 | 30–180 |
| `quick_window_drain_s` | 60 | 10–600 |
| `quick_stage_live_risk_pct` / `quick_stage_live_trades` | 0.25 / 5 | 0.05–0.5 / 1–50 |
| `quick_stage_max_concurrent` | 1 | 1–5 |

Existing keys that stay (code bounds apply as in `quick_config.py`): risk 0.5 %, cap 1 %, lev 5, chase 0.3 R, confirm TTL 30 s, counter 0.25 %, warn 5 %.

**Removed keys:** `quick_guard_fail_action`, `quick_max_slippage_bps`, `quick_post_fill_risk_tol_pct`, `quick_post_fill_action`, `quick_max_spread_bps`, `quick_quote_max_age_ms`, `quick_max_open`, `quick_night_start`, `quick_night_end`, `quick_auto_be_time`.

**Constants that are not settings, on purpose:** the `jv-` id format, the 36-char id limit, the 64-byte callback limit, leverage cap 5 and isolated margin, Binance protocol codes, the USD-M GTD minimum lead of 600 s, Binance's 1000 ms future-timestamp allowance.

## 6. Telegram UX
- The mode tag is on every card, confirm and result: `💰 เงินจริง` / `🧪 testnet` / `🧪 DRY-RUN`.
- Confirm (market, long, fixed example):
  ```
  ⚡ Quick LONG BTCUSDT · 💰 เงินจริง · market
  เข้า ~67,120 · SL 66,800 (-0.48%)
  TP1 1R 67,440 ปิด 50% · TP2 2R 67,760
  0.012 BTC · 5x isolated · เสี่ยง 0.50% ≈ 4.10 USDT (รวมค่าธรรมเนียม)
  วันนี้ ขาดทุนรวม 0.5U / เพดาน 2U · เปิดอยู่ 0/2
  [✅ ยืนยัน (30 วิ)] [✖️ ยกเลิก]
  ```
- Confirm (limit, long): `เข้า limit 66,950 · หมดอายุ 03:15 · SL 66,800 …`. The limit is always between the stop and the targets.
- Result statuses are honest: `SL ✅ ยืนยันแล้ว` / `SL ⏳ ยังไม่ยืนยัน` / `SL ❌ ไม่มี`. UNKNOWN shows `ยังไม่ทราบผล — บอทกำลังเช็ค (ไม่ต้องกดซ้ำ)`. A replay shows the stored result plus `กดไปแล้ว`.
- Position card buttons: `ปิด 50%` `ปิดหมด` `SL→BE` `ยกเลิก limit` `🔓 ปล่อยไม้นี้`. Each has its own confirm, owner-authorised, and goes through `process_update` router tests.
- New prefixes must not collide with `xr: xc: xx: ms: ey: ec: qk: qr:`. callback_data ≤ 64 UTF-8 bytes, tested with maximum ids and arguments.
- Alerts: SL re-placed; owner-cancel re-placed (with detach button); protection failed → closed; partial limit protected; day cap hit; skew; rate limit or ban; guard heartbeat lost (from the supervisor); quarantine; detach reminder.
- If Telegram fails after a successful action, the alert is queued (bounded) and the action stands.
- **v4 copy additions:** the cap line shows gross-loss units, e.g. `วันนี้ ขาดทุนรวม 0.4U / เพดาน 2U · เปิดอยู่ 1/2`. Time-stop notice: `⏱ ครบ 6 แท่ง 5m ยังไม่ถึง +0.5R — ปิดไม้`. A late limit fill notice: `limit ถูกเติมหลังออก — ปิด/ใส่ SL แล้ว`. Quarantine and `mixed` notices name the bot-managed quantity. `ปิดหมด` says "ปิดเฉพาะส่วนของบอท"; the all-in button shows both sizes.
- **Window banners:** during the §4.2 (a) window every card says `🧪 testnet` and Main-live buttons answer `ปิดชั่วคราว (หน้าต่าง testnet)`.
- **v5 copy additions:** release confirm says `ปล่อยไม้นี้ — SL เดิมยังอยู่บนกระดาน บอทจะไม่จัดการต่อ`; the limit confirm says `มี SL วางล่วงหน้าบนกระดาน` when the pre-stop is verified; under option (b) the limit option is hidden (`market เท่านั้น`).
- **v6 copy:** the limit option is hidden while `quick_entry_types = market` (the default), with `limit ยังไม่เปิดใช้ (รอหลักฐานความปลอดภัย)`; the time-stop notice uses minutes: `⏱ ครบ 30 นาที ยังไม่ถึง +0.5R — ปิดไม้`; the cap line reads the enforcement ledger.

---

## 7. Observability
- `assist_exec_log` (plus epoch and attempt_id), an append-only `assist_quick_event`, heartbeat rows, and jobs `/healthz` reporting `quick_mode`, `quick_guard_mode` and `quick_guard_last_ok_ms`. The dashboard shows these read-only.
- The morning summary adds: Quick trades, R, re-places, closes, quarantines, max skew, max weight.
- A second line later: the Hermes account-snapshot shadow (now in shadow mode) can flag "position without stop" independently.
- **External watchdog (v4):** runs in the web service, reads heartbeat tables read-only, and sends the Telegram alert itself (§3.5.10). It also reads `rate_state` and `cooldown_until` for the 418 alert.
- Spread logging for the §4.4 defaults (PR-4a): `quick_spread_sample` rows (symbol, bid/ask spread bps, mark-last dev, quote age, ts) at every Quick confirm and every `quick_spread_sample_interval_s` (default 300 s), read-only.
- Measured: detect-to-verify latency (p50/p99), per-symbol read time, `weight_used`, lease takeovers, fenced aborts, UNKNOWN count, SETTLE_PENDING age, ownership `mixed`/quarantine counts.
- Watchdog cadence: `quick_watchdog_poll_s` (default 5 s). Dispatch records (`UNKNOWN_HELD` age), snapshot watermarks and ledger contention are logged.

---

## 8. Test plan (no live orders)
1. **Unit:**
   - state machine transitions
   - limit sizing
   - TP1/TP2 split and dust
   - rounding
   - id length
   - callback bytes
   - setting bounds and invariants
   - error table
   - RTT offset maths
   - rate budget
   - day-cap (gross-loss formula, tolerance, equality, partial segments, BE+ exposure = remaining costs only, §4.3) and consecutive-loss maths across the reset
   - liquidation estimate
2. **FakeBinance integration** (stateful; partial fills; algo trigger and child-fill lag; error injection −2021/−2022/−1021/−1003/418/5xx/timeouts; latency). Cases:
   - Full market and limit lifecycles, long and short.
   - Owner cancels the SL (re-placed, not counted).
   - Owner moves the SL to a STOP_MARKET (accepted) or a STOP-limit (not coverage).
   - Our failures ×3 → verified close.
   - BE upgrade rejected → stop kept.
   - TP1 filled then missing → not re-created.
   - Manual partial close → resize. Manual add → bot covers only its qty. Flip → detach. Close then reopen → quarantine.
   - SL fires while a limit remainder works → remainder cancelled → settled.
   - Cancel-during-fill race. GTD expiry.
   - Lease expiry during dispatch with a delayed HTTP response (fenced).
   - DB failure after send. SQLite locked.
   - Mode switch with an open trade (venue stamp).
   - Guard during an in-flight entry (handoff).
   - Redis or kill-switch state unknown.
   - 418 cooldown. Heartbeat loss detected by the supervisor.
   - Legacy rows not armed at deploy.
   - −4045 algo cap.
   - N concurrent confirms → one order. Concurrent intents on different symbols → reservation holds.
3. **Pins:**
   - Dry-run adapter raises on a signed write.
   - Main signing unchanged.
   - Zero **new exposure** with flags off.
   - Continued **protection** of armed trades with flags off.
   - Zero calls when no armed trades.
   - No "ลองใหม่" on new paths.
   - Main regressions: `ey:` no-origin, watch, sizing, day-loss R.
4. **Mutation checks** on guards, fencing and reservation.
5. **Dry-run soak** (Chana flips `dryrun`): ≥ `quick_soak_min_days` (3) and ≥ `quick_soak_min_trades` (10). Exit: no unprotected window > `quick_sla_detect_s`, measured p99 within the §3.5.9 formula, no duplicate attempts, zero signed writes.
6. **Demo (testnet) checklist** (Chana runs):
   - D-1 algo support
   - D-2 reduce-only stop with no position
   - D-3 GTD minimum
   - D-4 band error codes
   - market and limit entry
   - cancel SL in the UI → re-placed
   - partial close in the UI → resize
   - TP1 → BE
   - restart mid-trade → reconcile
   - −2021 path
   - 418/429 not induced (simulated only)
7. **Gates:** ruff, format, mypy, full pytest, check.sh; Codex + Claude review on every PR.

### 8b. v4 additions to the test plan
**FakeBinance cases (new):**
- **Late limit fill after exit:** SL fires, cancel sent, the order fills during the cancel → late fill gets SL/close; cancel returns −2011/−2013 with unknown status → `SETTLE_PENDING` (not FLAT); boot with flat position + working limit → resumes monitoring; detach on a working limit settles first.
- **One-way netting:** owner position appears under a working long limit; opposite-sign owner position; |position| > executed → remainder cancelled at the next poll; the residual race (fill between polls) is asserted and documented, not hidden.
- **Fencing:** lease lost mid-send, delayed HTTP response arrives after `sent_ts + recvWindow` (a successful or deterministic late response is **ingested**, §3.2; only if no usable outcome arrives does the attempt stay UNKNOWN_HELD; the delay alone never declares it dead); worker pauses > `quick_dispatch_valid_ms` before the socket → aborted; replacement generation refused while UNKNOWN_HELD; NOT_FOUND ×N ≠ dead; DB failure after fill with `PLANNED` protective ids → SL placed, flagged `audit_degraded`.
- **Ownership:** owner closes and reopens between polls (generation++, `userTrades` sum mismatch → QUARANTINED); owner adds → `mixed`, stop covers bot residual; `userTrades` read failure → no new stop from stale ownership (keep the existing stop, alert; v6.1: a failed or incomplete trade read, including pending trades, sends **no new write** at all, §3.5.3); stale callback refused.
- **Coverage:** BE+ stop (trigger above entry for a long) counts as covered; a crossed trigger does not; an owner CONTRACT_PRICE stop is accepted; `closePosition=true` stop accepted; STOP-limit not.
- **SLA:** 1 / 2 / 5 symbols with injected slow reads: each symbol abandoned at its budget; `T_detect` formula matches measured worst case; crash takeover ≤ `T_crash`.
- **Ledger:** concurrent admissions from Main and Quick; shared `rate_state`; reservation→exposure transfer on partial fill and on release failure; algo slots shared; 429 cooldown seen by both; cap matrix (two 1 U all-in trades admitted, third refused; BE+ exposure = remaining costs only; gross loss never reduced by profit; equality admitted, 2.05 U refused).
- **GTD vs GTX:** one `timeInForce` per order; GTX bot-side expiry; GTX −5022 never becomes market; GTX refused without a proven pre-stop.
- **Time stop:** < 0.5 R after 6 bars → close; ≥ 0.5 R → none; setting off → none. **Post-fill:** 125 % trim (reduce-only), 200 % close, wrong-side SL close, SL < 0.25 ATR close. **Groups:** same-direction cap per group, PAXG separate. **Spread:** each bound and the 10 bps ceiling.
- **Window:** Redis down during window → Main refused; credential-era bump kills demo callbacks; Main recovery and watch cleanup ignore other venue/era rows.

**Pins (new):** no live bot trade with guard `alert`; Main claims refused while `venue_window` open; `quick_guard_fail_action` and other removed keys absent; every threshold in §4.4/§5 is read from settings (a grep-style test fails on a new numeric literal in `quick_live/` outside an allow-list).

**PR-1b sweep test:** a surface list (confirm, `ey:`, previews, cards, `q settings`, auto-assist, cron/jobs, watch, summaries, `quick_cutoff.py`, `quick_tags`) is checked at **23:45 BKK** with a frozen clock: nothing refuses or moves a stop by time of day.

---

### 8c. v5 additions to the test plan
- **Cap:** +0.5 U then −0.4 U segments count 0.4 U; released/detached/quarantined trade keeps exposure and slot; BE trade keeps its slot; reset carries exposure; invariant `min(enabled legs) ≥ max_concurrent` (a leg set to 0 is +infinity) and the v6.1 cap-margin invariant with c reject bad settings; segment booked in the same transaction as exposure release (crash between them impossible).
- **Fencing:** sign → persist → lease re-check → send order is enforced (mutation: swap order fails the test); stale attempt is never re-signed; NOT_FOUND ×N leaves UNKNOWN_HELD; late materialisation of an UNKNOWN attempt is adopted; a protective-side duplicate is allowed and bounded; entry duplicates are refused; a **close** duplicate is allowed only within the bounded close exception of §3.2 item 6 (`quick_close_dup_max`).
- **Ownership:** classification by `orderId` only; algo child `actualOrderId` resolved; unmapped order with unresolved attempt → pending; owner reduction under `owner_first` and `pro_rata`; zero crossing retires the generation and cancels old TPs/remainder; trade read failure never places a new stop from stale ownership.
- **SETTLING:** partial close returns to OPEN with SL kept; residual > 0 never FLAT; SETTLE_PENDING protects a newly proven fill while the cancel is unknown; release keeps the SL.
- **Limits:** pre-stop placed and verified before the limit; pre-stop failure cancels the limit; pre-stop consumed by a partial exit cancels the remainder; mismatch cancels remainder and pre-stop; GTD floor 11 min and round-up; (b) hides limits.
- **Ledger:** `BEGIN IMMEDIATE` serialises two writers; stale snapshot (older watermark) ignored; dedup by trade id; Main headroom; live Quick refused unless shared admission enforced; Retry-After honoured; IP weight and order count separate.
- **SLA:** formulas for 1/2/5 symbols with paging and stretched non-protective work; fast-lane cycle bound.
- **Window:** barrier before flat check; Main fill attempted during drain refused; both-key fingerprints; SQL audit.
- **Candles/trim:** missing bar or stale series → no time stop + alert; MFE from closed bars; close precedence over trim; trim rounded down; below min notional → alert, no trim; UNKNOWN trim not re-sent.
- **Coverage:** CONTRACT_PRICE owner stop compared with last; stale last → not counted; `priceProtect=true` not counted.

---

### 8d. v6 additions to the test plan
- **Cap:** commission as a cost (realizedPnl −10, commission 1 → net −11); funding only as its own segment (no double count); disabled leg = +infinity (setting one leg to 0 does not block entries); U ≤ 0 refused; live balance above day-start does not push (price risk + round-trip fees) above 1 U; all-in `proposed_U` may exceed 1 U because of expected funding (and is admitted only if it still passes the cap test; include a positive-funding case); BE+ exposure = remaining costs only; two 1 U proposals admitted; event-day attribution across the reset.
- **Fencing:** NEW/PARTIALLY_FILLED = accepted-not-terminal (no replacement, symbol stays busy); flat position does not retire an UNKNOWN close; bounded duplicate close only when checkpoint complete, owner_qty 0, generation and residual unchanged, bound `quick_close_dup_max`; mixed → escalating alert only; `PLANNED` one-shot fallback (second use refused, flip failure sends nothing); late successful response ingested.
- **Ownership:** bot-originated reducing fill debits `bot_qty` first (bot 1 + owner 1, bot stop fires → bot 0); owner reduction uses `owner_first`/`pro_rata`; failed or incomplete trade read → no new write, existing stop kept, alert; owner close-and-reopen at same sign and size is caught by the complete checkpoint.
- **Limits:** default `quick_entry_types = market`; enabling limits without L-1/L-2/L-3 evidence is refused by the invariant; pre-stop fired with zero fill cancels remainder; Main `jv-` sweep does not touch Quick pre-stop **only if** §13d approved (test both modes).
- **Ledger:** network reads happen before `BEGIN IMMEDIATE` (instrumented: no HTTP inside a transaction); watermark change → rollback and retry ≤ `quick_ledger_retry_max`; protective attempt write completes during admission; dedup key includes symbol; snapshot + later trades applied once.
- **SLA:** table values for N = 2/4/5 reproduced by the v6.1 formula (with `max(interval, pass)`); defaults pass all invariants at N = 2; N = 5 at defaults is refused by feasibility; admission of N+1 refused when a threshold would be exceeded; fixed-rate scheduling.
- **Window:** freeze_new refuses entries but allows SL/close of a Main entry that filled during drain; blocked allows only the allow-list (probe; origin=quick + demo + verified fingerprints); spot path refused; effective state = max(DB, Redis) under `closed < freeze_new < blocked`; DB `freeze_new` + Redis `closed` → `freeze_new` (protection allowed); unreadable store → `blocked`.
- **Candles/time stop:** deadline = first fill + 30 min; persisted MFE survives restart; fill-bar portion from samples; missing ATR → skip ATR close condition + alert; 4h supported.
- **Coverage:** own stops unconditional; `quick_sl_price_protect=on` rejected unless accept flag on.


### 8e. v6.1 additions to the test plan
- **Precedence:** where §8, §8b or §8c conflict with §8d or §8e, the later section wins. The contradicting older lines were edited in v6.1 (BE+ exposure, duplicate close, enabled-leg min, failed trade read, delayed response).
- **Cap:** helper sign — realizedPnl −10 with commission 1 → `fee_signed = −1` → net **−11**; `other != None` → segment unbooked, entries refused; `proposed_U` includes entry fee, exit fee and expected funding; c = 0.013 U at defaults and 2.04 ≥ 2.026; entry-fee booking and removal of its reserved part are one transaction; tight-stop proposal with computed costs > c is judged on computed costs.
- **SLA:** gap between pass starts = `max(interval, pass)`; reread budget ≥ symbol budget + pages × read timeout; settings change to N = 5 at defaults rejected; N = 2 admitted.
- **SLA restore isolation:** two symbols; A is mid-restore (grace / reread / write / verify) when B becomes unprotected; B is detected within `T_detect` (40 s at N = 2); A's restore does not extend the pass or B's `T_detect`.
- **Ledger snapshot binding:** fill injected between trade-read-1 and position read, and between position read and trade-read-2 → discarded or excluded consistently; retries exhausted → admission refused; sum-of-trades vs position mismatch → refused.
- **Window:** all DB/Redis state pairs give `max`; unreadable → blocked; effective `freeze_new` still allows stamped live SL/close.

## 9. Rollout (flag-off, each with migration/restart compatibility, a main regression and an activation gate)

| PR | Content | Exit criteria |
|---|---|---|
| PR-0 | This spec → `docs/superpowers/specs/`; runbook skeleton `docs/ops/quick-live.md` (include the §4.2 (a)/(b) checklist and §13d) | Reviewed; O-1…O-12 decided; C-3/C-4/C-5 may stay open |
| PR-0b | Amend AGENTS.md: PAXG may be a bot-Quick symbol (O-11) | Docs-only |
| PR-1 foundations | `quick_live/` skeleton, `ExecIdentity` (both key fingerprints, credential era), client protocol + `PaperAdapter` + `FakeBinance`, migration 46 (identity, attempts incl. dispatch records and one-shot `PLANNED` rows, events, heartbeat, `rate_state`, ledger tables with namespaced dedup keys and watermarks; additive), mode parsing, inert registry keys (§5) | Main byte-identical; migration idempotent; adapter-raises pin |
| PR-1b | Retire time gating on every surface | Surface sweep test at 23:45 BKK |
| PR-2a ownership | Lease + epoch, immutable signed dispatch records, acceptance vs terminality, attempt-before-write, one-shot `PLANNED` fallback, identity stamping, one Quick per symbol, handoff | Dispatch-order/lease tests + mutations; Main untouched |
| PR-2b resource ledger | Ledger with `BEGIN IMMEDIATE`, **no network I/O inside transactions**, namespaced dedup keys, snapshot/reservation reconciliation, `rate_state`, cooldowns, Main headroom. **Observe-only for Main.** | Concurrency tests; Main behaviour unchanged |
| PR-2c Main window gate (**§13d, touches Main**) | `venue_window` states `freeze_new`/`blocked` at the signed-write point of the shared trade client (futures and spot), allow-list, venue/era filters | Only after Chana approves §13d M-2 |
| PR-2d enforced shared admission (**§13d, touches Main**) | Every Main and Quick entry admission checks combined resources and reserves atomically in the same `BEGIN IMMEDIATE` transaction; sets `quick_ledger_shared_admission=enforced` | Only after Chana approves §13d M-3; Main regressions green |
| PR-2e Main `jv-` sweep exemption for Quick pre-stops (**§13d, touches Main**) | Unscoped `cancel_jv_orders_for_symbol` sweeps (`watch.py:190`, `watch.py:1784`, `execute.py:1430`, `execute.py:2885`) take the symbol lease and skip ids of non-terminal Quick intents, or Quick uses an excluded prefix | Only after Chana approves §13d M-1; needed only to enable limits |
| PR-3 transport | Quick-only offset/RTT, recvWindow, symbol-scoped reads, `exchangeInfo` limits, error table, `quick-demo-probe` CLI | Main signing pin |
| PR-4a guard (read-only) | Ledger-copy check (O-12); guard + reconcile in alert mode; `userTrades` ownership; SLA metrics; spread logging; external watchdog; candle reader (1m–4h) | Zero writes |
| PR-4b guard (protective) | Re-place, close primitive with bounded duplicate close, SETTLING/SETTLE_PENDING, release/detach/quarantine, legacy re-arm | Full protection suite |
| PR-5 TP ladder | TP2, terminal state, resize, BE, time stop (deadline + persisted MFE), post-fill trim/close | Lifecycle tests |
| PR-6a limit core (**disabled by default**) | LIMIT one `timeInForce`, pre-stop before limit, L-1/L-2 evidence hooks, mismatch cancel | Only enabled after §3.4 conditions |
| PR-6b limit UX | `@PRICE` parse, copy | Callback bytes |
| PR-7 risk policy | Signed-cash-flow gross-loss cap, enabled-leg min, streak 2, `max_concurrent` 2, group cap + `quick_same_side_cap`, price guards, report uses ledger (only if §13d M-4 approved) | Cap matrix |
| PR-8 UX | Position card, alerts, summary, `q settings` | Thai copy review |
| PR-9 ops | Runbook: soak, §4.2 checklists, D-1…D-5, L-1/L-2, spread validation | Checklist reviewed |
| Flips (Chana only) | `dryrun` soak → (a) window or (b) waiver → `live` at stage risk, **only with shared admission enforced (§13d M-3)** → defaults. Limits stay disabled unless L-1/L-2/L-3 hold | Evidence per stage |

The read-only post-deploy check after each merge stays.

---

## 10. Open questions

Chana's O-1…O-12 are in §13. Remaining, none of them blocks PR-0:
- ~~C-1 Quick time stop~~ — **decided 2026-12-04 07:57: ON, 30 min (6 × 5m), +0.5 R**, adjustable.
- ~~C-2 Consecutive-loss stop~~ — **decided 2026-12-04 07:57: 2**, adjustable.
- **C-3 Exploring a looser crypto group** (several same-direction majors): default cap 1 per group; unmapped symbols refused.
- **C-4 Day boundary** 07:30 BKK (as in v3) or 00:00.
- **C-5 (a) vs (b)** testnet path: chosen at flip time; (a) recommended.
- **Trader T-1…T-4 are answered by §14 (Trader inputs).** T-2 numbers still need live spread validation.

---

## 11. Corrections to v1 (verified against code)
- Watch skip is at `watch.py:1754`.
- Quick daily R and streak are **reported** (`quick.py:1140`). Only enforcement is missing.
- Recovery already verifies coverage and re-places a stop for **in-flight** intents (`execute.py:6024`). The gap is continuous protection after completion.
- Recovery is mode-gated (`listen.py:480`, `jobs.py:549`), so v1's "guard keeps protecting either way" was false. It is fixed by identity-built clients.
- TP recompute from the average already exists (`execute.py:3142`).
- Isolated margin is **set**, not refused (`execute.py:2890`). `assert_account_modes` refuses hedge and multi-asset only.
- A recovery lease already exists (`execute.py:6790-6811`). Reuse it, don't add a parallel table.
- Binance applies a default recvWindow of 5000 ms even though none is sent.
- The algo cap is account-wide (200 per the changelog), not per symbol.
- −4131 is not the limit-band error.
- `quick_auto_be_time` was missing from v1 §5. v3 retires it from this plan: the no-overnight rule was cancelled on 2026-11-28, so there is no time-of-day auto-BE.
- A1 still contains night/cutoff guards. v1/v2 listed them as current confirm checks; v3 treats them as leftover code to retire (PR-1b), not as live behaviour.
- The v1 sample limit confirm was invalid (long limit below its SL).
- (v4) `_emergency_close_verified` can succeed without proving flat (`execute.py:1278-1313`); v4's close primitive requires fresh flat.
- (v4) The v3 "GTD with optional GTX" implied both on one order; Binance makes them mutually exclusive `timeInForce` values (§3.4).
- (v4) The v3 coverage test "loss side of entry" would reject BE+ stops; corrected to protective side of mark (§3.5.2).

---

## 12. Review fold map (MUST → where)
| Reviewer item | Folded in |
|---|---|
| Codex M1 / Astra M6 / Claude S1–S2 (protection contract, priceProtect off, STOP-limit not coverage, no naked pause, bounded detection) | §0.5, §3.4, §3.5.2, §3.5.5–6 |
| Codex M2 / Astra M4 / Claude M7, S3 (working limit refill, GTD, partial gap) | §3.3 SETTLING, §3.4 |
| Codex M3 / Astra M5 (TP terminal state) | §3.5.7 |
| Codex M4 / Astra M1 / Claude M1, M4 (identity, venue, mode-gated recovery) | §3.1, §3.5.8, §4.2 |
| Codex M5 / Astra M3 / Claude M2 (shared locking, fencing, attempts, DB rule, handoff) | §3.2 |
| Codex M6 / Astra M7 (emergency close reuse; cleanup ignored) | §3.6, §3.4 |
| Codex M7 / Astra M8 / Claude S5–S6 (rate control first, symbol-scoped, limits from exchangeInfo, heartbeat supervision) | §4.5, §3.5.9 |
| Codex M8 / Astra S2 (atomic reservation, daily-R definition, groups don't relax cap) | §4.3 |
| Codex M9 / Astra M9 / Claude S4 (reorder/split PRs; substrate early; split pins) | §9, §8.3 |
| Astra M2 (module boundaries) | §3.0 |
| Claude M3 (flip, add, owner cancels not counted, detach button) | §3.5.3, §3.5.5 |
| Claude M5 (PR-1 changes shared signing) | §4.6, PR-3 main pin |
| Claude M6 (arm safely at deploy) | §3.1 legacy rows, PR-4b, O-12 |
| SHOULDs: settings completeness, invariants, RTT/monotonic, liquidation pre-fill, tp2>tp1 hard, `ms:` rules, PAXG/AGENTS, demo evidence, −1021 resync, callback bytes/aliases/prefix collisions, honest SL labels, GTX never converted | §3.4, §3.6, §4.4–4.7, §5, §6, §10. Time-of-day auto-BE is withdrawn (cancelled no-overnight rule). PAXG/AGENTS is PR-0b (O-11 decided). |

---

## 12b. r2 fold map (MUST / SHOULD → where), attribution corrected in v5
Source numbering: **the Codex round-2 review has 8 MUSTs and 3 SHOULDs; the Claude round-2 review has 4 MUSTs and 8 SHOULDs.** v4 numbered a merged list M1–M9 and mislabelled sources; the table below uses each reviewer's own numbering. Where the merged "9 r2 MUSTs" are meant, they are the union of these (Codex r2 1–8 plus Claude r2's one-way-netting item, which has no separate Codex number).

| r2 item (source numbering) | Folded in |
|---|---|
| Codex r2 MUST 1 — daily-cap arithmetic | §4.3 (gross loss per segment), §5.4 |
| Codex r2 MUST 2 — account-level resource ledger | §4.5, PR-2b |
| Codex r2 MUST 3 — fence unresolved dispatches | §3.2 (v5: immutable signed dispatch records, authoritative outcome) |
| Codex r2 MUST 4 — position lineage | §3.5.3 |
| Codex r2 MUST 5 — working-limit ownership / handoff | §3.2 handoff, §3.3, §3.4 |
| Codex r2 MUST 6 — protection contract / detection bound | §3.5.2, §3.5.9 |
| Codex r2 MUST 7 — GTX vs GTD | §3.4 |
| Codex r2 MUST 8 — swap/restore and evidence gates | §4.2 (a), §3.1 |
| Claude r2 MUST 1 — day-cap arithmetic blocks O-2 | §4.3 |
| Claude r2 MUST 2 — fill after exit unprotected | §3.3 |
| Claude r2 MUST 3 — working limit nets against owner position | §3.4 (position mismatch rule) |
| Claude r2 MUST 4 — option (a) mixes demo and live on the Main path | §4.2 (a), §3.1, PR-2c |
| Codex r2 SHOULD 1 / Claude r2 SHOULD 1 — PR-1b all surfaces | §9 PR-1b, §8b |
| Codex r2 SHOULD 2 / Claude r2 SHOULD 2 — external heartbeat alert | §3.5.10, PR-4a |
| Codex r2 SHOULD 3 — `quick_guard_fail_action`, TP2-off | §3.5.6, §5 |
| Claude r2 SHOULD 3 — option (b) defaults | §4.2 (b) (v5: market-only) |
| Claude r2 SHOULD 4 — one Quick per symbol | §3.2 |
| Claude r2 SHOULD 5 — name `watch.py` call sites | §4.2, §9 PR-2c |
| Claude r2 SHOULD 6 — owner-stop trigger types, `closePosition=true` | §3.5.2 |
| Claude r2 SHOULD 7 — rate budget trusts headers | §4.5 |
| Claude r2 SHOULD 8 — `ปิดหมด` scope | §3.6 |
| Hard-coded numbers → settings (soak, window length, NOT_FOUND gap, recovery budgets, re-read count, SETTLING bound, GTD floor, guard stretch) | §5.3, §5.5 |

---

## 12c. r3 fold map (combined MUSTs → where in v5)
Combined list of the r3 MUSTs (Codex r3 new MUST 1–10, Claude r3 N1–N4), merged by topic:

| # | r3 MUST (sources) | Fixed in v5 |
|---|---|---|
| 1 | **Daily cap**: contradictory "trade finished profitable → 0"; U definition; exposure → realised transfer; released/detached/quarantined; slot wording (Codex r3 1, Claude r3 N3) | §4.3 (one segment rule, frozen day record, atomic booking, released/detached/quarantined keep exposure and slot, slots vs exposure), §3.3 step 6 |
| 2 | **Order fencing**: recvWindow is not a remote-death proof; sign/persist/re-check order; NOT_FOUND not authoritative (Codex r3 3, Claude r3 N1) | §3.2 (dispatch record, fixed order, authoritative outcome, UNKNOWN_HELD, protective-side exception, late materialisation), §0.4(b) |
| 3 | **userTrades ownership**: no clientOrderId; algo child ids; owner reductions; stale ownership (Codex r3 4, Claude r3 N2) | §3.5.3 |
| 4 | **SETTLING**: premature FLAT with residual; SETTLE_PENDING continuous late-fill action; per-case completion (Codex r3 2, Claude r3 S11) | §3.3 |
| 5 | **Limit fill while the guard is down**: mandatory pre-stop; market-only under (b); GTD floor > 10 min; consumed pre-stop (Codex r3 7, Claude r3 N4, Claude r2 S3) | §3.4, §4.2 (b), §5.1 |
| 6 | **SQLite ledger**: `BEGIN IMMEDIATE`; dedup keys; watermarks; Main headroom; IP vs order-count limits; Retry-After (Codex r3 5, Claude r3 S4) | §4.5 |
| 7 | **SLA math**: stretch, paging, crash horizon, detection vs restoration (Codex r3 6, Claude r3 S1) | §3.5.9, §5.3 |
| 8 | **Testnet (a) window**: barrier first, drain, re-check; both keys; SQL audit; affirmative D-1 (Codex r3 8, Claude r3 M4/S5–S7) | §4.2 (a), §3.1 |
| 9 | **Candle pipeline and trim rules**: closed-bar source, freshness/gaps, MFE; close precedence; fee-aware step-rounded trim; explore symbols (Codex r3 9, Claude r3 S12) | §3.5.11, §4.4, §4.3 (explore) |
| 10 | **CONTRACT_PRICE owner stop vs last price**; priceProtect (Codex r3 10, Claude r2 S6) | §3.5.2 |

r3 SHOULDs fixed: BE cap consistency (§3.6, §5 invariants, §5.1), fee bps = code's 6 (§5.1), `quick_same_side_cap` vs group cap (§4.3), ATR tf/period, spread sampling, watchdog cadence settings (§5.2, §5.3), §6 sample card gross-U, §12b attribution, WS staleness key marked inert (§4.4).

---

## 12d. r4 fold map (MUST → where in v6)
Merged by topic. "Codex r4 n" = Codex r4 new MUST n; "Claude r4 n" = Claude r4 new MUST n.

| Topic | r4 MUSTs | Fixed in v6 |
|---|---|---|
| **Cap: signed cash flows, funding once, disabled legs, exposure definition, 1 U planned risk** | Codex r4 1; Claude r4 6 | §4.3 (trade segment net = realizedPnl − fee_usdt; funding segment net = signed_funding, counted once; disabled leg = +infinity; cost allowance c; disabled leg = +infinity; sizing basis min(live, day-start); exposure = loss-if-stop + remaining costs), §8d |
| **Fencing: acceptance vs terminality, busy while outstanding, durable one-shot PLANNED fallback, bounded duplicate close** | Codex r4 2; Claude r4 2 | §3.2 items 3–6 and fallback paragraph, §3.6 |
| **Ownership: bot-originated reductions debit bot first; failed trade read never authorises a write** | Codex r4 3; Claude r4 3 | §3.5.3 |
| **Limit safety: consumed pre-stop during outage; Main sweeps cancel pre-stop; stop before limit** | Codex r4 4; Claude r4 1 | §3.4 (limits disabled by default; L-1/L-2/L-3), §13d M-1 |
| **Ledger: no network in transaction; namespaced dedup; snapshot/reservation reconciliation; atomic Main+Quick admission** | Codex r4 5; Claude r4 4 | §4.5, PR-2b, PR-2d (§13d M-3) |
| **SLA arithmetic, fast-lane default, thresholds, fixed-rate, feasibility** | Codex r4 6; Claude r4 5 | §3.5.9 (table), §5 invariants, §5.3 |
| **Window: freeze new exposure first, protection allowed while draining, allow-list incl. origin=quick demo, spot path** | Codex r4 7; Claude r4 SHOULD 2 | §4.2 (a) |
| **Candles: ATR 4h, missing ATR, persisted MFE, 30-min deadline** | Codex r4 8 | §3.5.11, §4.4 |

r4 SHOULDs: enforced shared-admission PR = **PR-2d** (§9, §13d M-3); window allow-list and spot `resolve_trade_auth` (§4.2); priceProtect (§3.5.2, §5 invariants); crash bound for a container = watchdog + human (§3.5.9); horizon invariant (§5); SETTLE_PENDING escalation = loud alert repeated every `quick_alert_repeat_min`, stays pending (§3.3); report uses ledger (§4.3); funding data complete (§4.3); pre-stop zero-fill (§3.4); `quick_reject_codes` in §5.3; §4.7 cancel wording.

Still-PARTIAL r3 items: r3 #1 cap → §4.3; r3 #2 fencing → §3.2; r3 #3 ownership → §3.5.3; r3 #5 limits → §3.4; r3 #6 ledger → §4.5; r3 #7 SLA → §3.5.9; r3 #8 window → §4.2; r3 #9 candles → §3.5.11/§4.4.

---

## 12e. r5 fold map (r5 items → where in v6.1)
Sources: the Codex round-5 review (REJECT) and the Claude round-5 review (APPROVE WITH CHANGES). Text fixes only; §13 and §13d unchanged.

| r5 item | Raised by | Fixed in v6.1 |
|---|---|---|
| Cap: fee sign contradicts `_fee_usdt_and_other` (−abs(fee)); worked example −11; `other != None` = incomplete | Codex r5 blocking 1; Claude r5 new MUST 1 | §4.3 signed cash flows (`net = realizedPnl + fee_signed`), §8e |
| Cap: costs missing from `proposed_U`; c too small / not fee-based; "2 × 1.02" typo | Codex r5 blocking 1; Claude r5 new MUST 1, SHOULD 1 | §4.3 all-in proposed budget, cost margin c derived from `quick_fee_bps_per_side` + funding estimate (0.013 U), invariant 2.04 ≥ 2.026, atomic entry-fee booking; §5.4 settings; §5 invariants |
| SLA: formula ignores pass overrun; reread budget < read timeout; N = 5 infeasible | Codex r5 blocking 3; Claude r5 new MUST 2 | §3.5.9 (`max(interval, pass)`, reread default 10, budgets cover work, table 40/54/65 at N = 2, 62/76/87 at N = 5 refused), §0 item 5, §5 invariants |
| Old test lines contradict v6 (§8, §8b, §8c) | Codex r5 regressions; Claude r5 new MUST 3, SHOULD (Codex S3) | §8, §8b, §8c edited; §8e precedence note |
| Ledger: snapshot not bound to trade prefix | Codex r5 blocking 2; Claude r5 SHOULD 3 | §4.5 sandwich read, consistency check, fail closed; §5.4 `quick_ledger_snapshot_pair_retries` |
| Window: DB/Redis disagreement wording turns `freeze_new` into blanket block | Codex r5 blocking 4; Codex r5 SHOULD (Claude 2) | §4.2 (a) effective state = max(DB, Redis), `closed < freeze_new < blocked`; §8d window test |
| Regression: v5 qualifications dropped (risk_pct change next reset, BE-ish streak-neutral, ramp ends on owner tap) | Codex r5 regressions | §4.3 unit, §4.3 streak, §4.2 (b) |
| Regression: busy "until flat" vs outstanding dispatch | Claude r5 SHOULD 2 | §3.2 first bullet |
| Regression: pending-trades checkpoint vs last proven quantity | Claude r5 regression | §3.5.3 (pending ⇒ incomplete ⇒ no new write) |
| Regression: MFE long/short mirroring and R conversion | Claude r5 SHOULD 4 | §3.5.11 |
| Regression: PR-7 report vs optional §13d M-4 | Codex r5 regressions; Claude r5 SHOULD (S7) | §4.3 reporting, §9 PR-7 row (no change to §13d) |

**Final fixes (Chana 2026-12-04 08:59, card t530s3448, no review round):** (1) §8d cap test rewritten to the all-in `proposed_U` definition (funding may push it above 1 U; admission checks the cap); (2) §3.5.9 restore runs as a separate per-symbol task (the pass never waits; `quick_restore_max_parallel` default 3, `quick_guard_pass_reserve` default 1), so a restore of A cannot delay detection on B; N = 2 remains 40 / 54 / 65 s; matching test in §8e.

---

## 13. Decisions log (Chana, 2026-12-04)

All answers below are from Chana on 2026-12-04. They replace the open O-questions in v2. Values named here are defaults and stay adjustable settings unless noted.

- **O-1 — Yes, on by default.** Daily loss cap for bot Quick: 2R **or** 1% of balance, whichever first, plus a stop after 3 consecutive losses. All three numbers are settings (`quick_day_loss_cap_r`, `quick_day_loss_cap_pct`, `quick_max_consec_losses`). `0` turns that leg off.
- **O-2 — Several concurrent Quicks allowed.** Setting `quick_max_concurrent` default **2** (range 1–5), still bounded by the daily cap and the portfolio total-risk cap. Unfilled (and partially filled, remainder still working) limits **count as 1 concurrent** and **reserve their full planned risk** until the order is terminal; see §4.3.
- **O-3 — SL→BE after TP1 is a setting.** `quick_be_after_tp1` on/off (default on) plus `quick_be_offset_pct` (default 0.2%). `quick_be_after_partial` (after a manual partial / banked profit) stays **off** by default.
- **O-3b — Withdrawn.** The no-overnight rule was cancelled on 2026-11-28. This plan has no time-of-day auto-BE, so there is no interaction to decide.
- **O-4 — Yes.** PAXG is its own group, separate from crypto. Groups never relax the absolute portfolio cap.
- **O-5 — Close.** After N failed SL re-places of our own (default 3, `quick_guard_max_replace`), close the trade. Owner cancels do not count toward N.
- **O-6 — Yes.** Accept an owner STOP_MARKET as coverage; a STOP-limit does not count (the guard adds its own STOP_MARKET and alerts).
- **O-7 — Yes.** Use "ปล่อยไม้นี้" (release this trade) instead of a pause-guard button. There is no path that leaves a managed Quick naked on purpose.
- **O-8 — GTD 60 min plus optional GTX.** `quick_limit_ttl_min` default 60 (setting). Post-only GTX is an option (`quick_limit_tif`). A GTX rejection is never converted to market. No time-of-day auto-cancel of working limits (that part of the v2 O-8 proposal is withdrawn with the cancelled no-overnight rule).
- **O-9 — No separate demo key.** Do not add `BINANCE_QUICK_DEMO_*`. The testnet stage, if used, reuses the existing trade-key slots. Two options for the flip, with pros/cons and a recommendation, are in §4.2: (a) a short testnet window while Main live is paused, or (b) skip testnet and rely on dry-run + FakeBinance + a tiny-risk first live ramp. Recommendation: **(a)**.
- **O-10 — D-1…D-4 remain required before live.** Reconciled with O-9: path (a) is how those checks are run without a second key. Path (b) meets O-10 only if Chana explicitly waives or defers D-2…D-4 (D-1 may already be partly visible on the approved ledger copy).
- **O-11 — Approved.** A PR (PR-0b) amends the AGENTS.md rule "seven universe symbols only" so PAXG may be a bot-Quick symbol.
- **O-12 — Approved.** A read-only check of a ledger **copy** is allowed before PR-4 (open legacy Quick rows; any historical demo algo evidence for D-1). Not the live ledger, and no writes.
- **No-overnight rule (2026-11-28) — cancelled, and applied here.** Removed from this plan: time-of-day entry blocks, auto-cancel of working limits, auto-BE at a fixed clock time, and O-3b. Leftover A1 code is retired in PR-1b.
- **2026-12-18 — L-2 amended (option ก).**

## 13b. v4 changes against the decisions log
Nothing in §13 is reopened. Where v4 changes a **default** inside a locked decision, it is listed here and needs Chana's confirm:
- **O-1 streak:** default 3 → **2** (matches X4; **confirmed by Chana 2026-12-04 07:57**, see §13c). Day-cap formula is now the gross-loss form of §4.3; the numbers (2 R / 1 %) are unchanged.
- **O-3 BE offset:** `quick_be_offset_pct` 0.2 % → **fees-based offset (≈ 0.08–0.12 %), capped < 0.25 R** (Trader input). `quick_be_after_tp1` on / `quick_be_after_partial` off are unchanged.
- **O-8 limit:** GTD 60 min stays; GTX is now an alternative **one `timeInForce` per order** with a bot-side expiry, not a combination.
- **O-9:** option (a) now has a hard block (PR-2c), which **touches Main execution and needs Chana's approval**.
- **O-12 and the no-overnight cancellation** are unchanged.
- **New:** C-1 time stop ON (confirmed 07:57, §13c); C-3 group explore; C-4 day boundary.

---

## 13c. v5 changes against the decisions log
Nothing in §13 is reopened.
- **Decided by Chana on 2026-12-04 07:57** ("ใช้ default แพ้ติดกัน 2 และ time stop เปิด"): `quick_max_consec_losses` default **2**; `quick_time_stop_on` default **on** with 6 × 5m bars = **30 min** and +0.5 R. Both adjustable. This closes C-1 and C-2.
- **O-3 BE offset:** unchanged in intent (fees-based, cap 0.25 R); the cap is now written "at most 0.25 R" with registry range 0.05–0.25.
- **O-8 limit:** GTD 60 min stays; limits now require the mandatory pre-stop and a floor above 10 min.
- **O-9/O-10:** option (b) is now **market-only**.
- **New gate:** live Quick requires shared ledger admission with Main (`quick_ledger_shared_admission=enforced`), a Main-touching change that needs Chana's approval.

---

## 13d. Needs Chana approval (touches Main) — proposals only
Default for every item: **Main unchanged.** None of these is assumed approved.

| # | Proposal | Why | Safest default if not approved |
|---|---|---|---|
| M-1 | **Exempt Quick-owned ids from the Main `jv-` sweeps** (`watch.py:190`, `watch.py:1784`, `execute.py:1430` `_orphan_cancel_after_close`, `execute.py:2885` pre-market): the sweep takes the symbol lease and skips ids that belong to a non-terminal Quick intent, or Quick uses an id prefix the sweeps exclude. PR-2e. | Otherwise a Main sweep can delete a Quick limit's pre-stop on a flat symbol. | Main unchanged; **limit entries stay disabled** (market-only). |
| M-2 | **Window gate in the shared trade client** (`venue_window` = `freeze_new` / `blocked`), covering futures and the spot `resolve_trade_auth` path. PR-2c. | Option (a) testnet window must not let Main place live orders with a demo key. | Main unchanged; option (a) cannot run; use option (b) or dry-run only. |
| M-3 | **Enforced shared admission**: every Main and Quick entry checks combined resources and reserves atomically in one `BEGIN IMMEDIATE` transaction. PR-2d. | Without it Main can consume risk/margin/algo headroom after Quick's admission. | Main unchanged (observe-only ledger); **live Quick stays disabled**; dry-run/testnet only. |
| M-4 | Report change: existing Quick report (`quick.py:1140`) uses the ledger's day and gross-loss definition. | Card and report would otherwise disagree with enforcement. | Report unchanged (display only). |

---

## 13e. v6 changes against the decisions log
Nothing in §13 is reopened. Streak default 2 and time stop ON 30 min (decided 07:57) are kept.
- **O-8 limit:** the limit option (GTD/GTX) stays in the design, but **limit entries are disabled by default** until L-1/L-2/L-3 are proven (§3.4).
- **O-9/O-10:** unchanged; (a) now uses `freeze_new` before `blocked`.

## 14. Trader Specialist inputs: mapping to settings (all defaults, ranges in §5)
| Trader input | Setting(s) | Default | Where |
|---|---|---|---|
| 50 % at 1 R | `quick_tp1_r`, `quick_tp1_close_pct` | 1.0 / 50 | §3.6, §5.1 |
| BE offset = fees, guarded ≤ 0.25 R | `quick_be_offset_mode`, `_pct`, `_max_r`, `quick_fee_bps_per_side` | fees / 0.10 / 0.25 / 6 | §3.6, §5.1 |
| Time stop: < +0.5 R within 6 × 5m bars (30 min) — **decided by Chana 2026-12-04** | `quick_time_stop_on`, `_tf`, `_candles`, `_min_r` | on / 5m / 6 / 0.5 | §3.5.11 |
| Spread ≤ 3 bps majors, 5 bps PAXG, ≤ 5 % of stop distance, hard 10 bps | `quick_spread_bps_major`, `_paxg`, `quick_spread_pct_of_stop`, `quick_spread_hard_bps` | 3 / 5 / 5 / 10 | §4.4 |
| Mark-last 0.15 % (PAXG 0.25 %) | `quick_mark_last_dev_pct`, `_paxg` | 0.15 / 0.25 | §4.4 |
| Staleness 2 s WS / 3 s REST | `quick_quote_max_age_ws_ms` (inert), `_rest_ms` | 2000 / 3000 | §4.4 |
| Post-fill > 125 % trim (reduce-only); > 200 %, wrong-side SL, SL < 0.25 ATR close; close has precedence | `quick_postfill_trim_pct`, `_close_pct`, `_atr_mult`, `_atr_tf`, `_atr_period` | 125 / 200 / 0.25 / 1h / 14 | §4.4 |
| Entry slippage ~ 0.1 % (PAXG 0.15 %) | `quick_entry_slip_pct`, `_paxg` | 0.10 / 0.15 | §4.4 |
| One crypto group (7 majors), 1 same-direction Quick per group; PAXG separate | `quick_corr_groups`, `quick_group_same_dir_cap` (+ existing `quick_same_side_cap`) | — / 1 | §4.3 |
| Consecutive-loss stop = 2 — **decided by Chana 2026-12-04** | `quick_max_consec_losses`, `quick_streak_min_r` | 2 / 0.1 | §4.3 |
| Validate spread defaults against live spread logs | PR-4a spread logging; gate in Flips | — | §4.4, §7, §9 |

---

## Open items pending v6 / Chana approval

The spec body is the final plan v6.1, including the two final text fixes approved by Chana on 2026-12-04 08:59: (1) the §8d cap test matches the all-in `proposed_U` (price risk + round-trip fees ≤ 1 U; all-in `proposed_U` may exceed 1 U because of expected funding, and the trade is admitted only if it still passes the cap test, including a positive-funding case); (2) restore is a separate per-symbol task (the pass never waits; `quick_restore_max_parallel` default 3, `quick_guard_pass_reserve` default 1). These two round-6 blocking items are therefore **closed in this spec** and are not open.

### Items that touch Main (proposals only; need Chana's explicit approval)

Reproduced from §13d. Default for every item: **Main unchanged.** None is assumed approved. The PR-7 report change applies only if M-4 is approved; until then the existing report is unchanged (display only), while the card's cap line and enforcement always read the ledger (§4.3, §9).

| # | Proposal | Why | Safest default if not approved |
|---|---|---|---|
| M-1 | **Exempt Quick-owned ids from the Main `jv-` sweeps** (`watch.py:190`, `watch.py:1784`, `execute.py:1430` `_orphan_cancel_after_close`, `execute.py:2885` pre-market): the sweep takes the symbol lease and skips ids that belong to a non-terminal Quick intent, or Quick uses an id prefix the sweeps exclude. PR-2e. | Otherwise a Main sweep can delete a Quick limit's pre-stop on a flat symbol. | Main unchanged; **limit entries stay disabled** (market-only). |
| M-2 | **Window gate in the shared trade client** (`venue_window` = `freeze_new` / `blocked`), covering futures and the spot `resolve_trade_auth` path. PR-2c. | Option (a) testnet window must not let Main place live orders with a demo key. | Main unchanged; option (a) cannot run; use option (b) or dry-run only. |
| M-3 | **Enforced shared admission**: every Main and Quick entry checks combined resources and reserves atomically in one `BEGIN IMMEDIATE` transaction. PR-2d. | Without it Main can consume risk/margin/algo headroom after Quick's admission. | Main unchanged (observe-only ledger); **live Quick stays disabled**; dry-run/testnet only. |
| M-4 | Report change: existing Quick report (`quick.py:1140`) uses the ledger's day and gross-loss definition. | Card and report would otherwise disagree with enforcement. | Report unchanged (display only). |

### Non-blocking items carried from round 6

Not blocking. Not applied as wording changes in the body above. No new default.

**Claude round-6 SHOULD:**

1. Cost margin `c` uses reference notional `quick_cost_notional_per_u` = 10 (about a 10 % stop). Tighter Quick stops imply a larger notional per U of risk, so a second full-risk trade may not fit inside the 2 % tolerance. Admission stays fail-closed (§4.3).
2. Sizing prices both fees at the entry (`sizing.py:296`). For a short, the exit fee at the stop is slightly higher (about 1e-4 U).
3. The fast-lane invariant line in §5 writes `2 + 2 × 3 = 8`. At the defaults `ceil(2/4) × 3` is 3, so the arithmetic is `2 + 1 × 3 = 5`. The written 8 s figure is still inside `quick_fastlane_max_cycle_s` 10. Text only.
4. §4.5 numbers the snapshot-binding steps 1–7 and then the reconciliation steps 1–5 with no heading between the two lists.

**Codex round-6 cost-margin clarification (non-blocking):** computed-cost admission stays fail-closed. A later clarification could define `c` as incremental funding above the already fee-inclusive sizing budget, with a stated reference notional, or could give a rationale for the current reference. Same topic as Claude SHOULD 1.

### History

Round-4 MUSTs (Codex 8, Claude 6) were folded in v6 (§12d). Round-5 MUSTs were folded in v6.1 (§12e). No blocking items from these rounds remain except the Main-touching proposals above.

### Open questions

- **C-1 and C-2 are decided** (2026-12-04 07:57): time stop ON, 30 min (6 × 5m), +0.5 R; consecutive-loss stop default 2. Both adjustable. See §10 and §13c.
- **C-3** stays open: exploring a looser crypto group (several same-direction majors). Default cap is 1 per group. Unmapped symbols are refused.
- **C-4** stays open: day boundary 07:30 BKK or 00:00.
- **C-5** stays open until flip time: testnet path (a) or waiver (b). (a) is the recommendation.
