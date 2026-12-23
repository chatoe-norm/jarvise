# Quick Menu v1

Date: 2026-12-20

Status: Owner-approved 2026-12-20 (Claude + Codex merged). Owner decision 2026-12-21 moves QM-5 from PWA `/quick` to Telegram read-only Quick review + Option B 9-field preview. PWA `/quick` and QM-8 are deferred. Docs only. This file changes no behaviour, turns on no flag, and does not merge [PR #536](https://github.com/chatoe-norm/jarvise/pull/536) or [PR #537](https://github.com/chatoe-norm/jarvise/pull/537).

This document is the Quick Menu v1 spec. Owner decisions of 2026-12-20 resolve the earlier conflicts with [`AGENTS.md`](../../../AGENTS.md), [`2026-12-18-market-scan-quick-limit.md`](2026-12-18-market-scan-quick-limit.md), and [`2026-12-04-quick-live-execution-design.md`](2026-12-04-quick-live-execution-design.md). Those winning docs stay in force.

Companion evidence: unmerged PR #536, branch `feat/qm-1-quick-review-preview-service`. Head `0d4d17e3` still used review-only defaults streak 3, risk cap 3.0%, and `tif=GTC`. The approved fallback and invariant fixes land on PR #536 before merge. `origin/main` (`deec4990`, #535) does not contain the QM-1 modules.

`JARVISE_LIVE_TRADING` stays false. `JARVISE_QUICK_EXECUTE` stays off. `quick_entry_types` stays `market`. The VPS `.env` stays owner-edited only.

## Scope

Quick Menu v1 is the owner-facing Quick review and preview path. The only step with repo evidence is QM-1: a read-only library that reviews one symbol and recalculates a preview. QM-1 never places an order, never writes SQLite, and never grants execution authority.

In scope for this spec:

- QM-1 as implemented on PR #536: `review_symbol` and `preview_order`.
- Owner-approved option B, including the non-relaxing override invariant.
- Flags QM-1 leaves unchanged, and the trading rules that stay unchanged.
- Resolved conflicts. Later QM steps are named QM-2 through QM-8. Each named step still needs its own spec (files, flags, unchanged rules) before implementation.

Out of scope for this spec PR:

- Telegram menu wiring, order submission, limit activation, or a live-gate change.
- Merge of this PR or of PR #536.
- Implementation of QM-2 through QM-8. Those steps are named below and stay unimplemented until each has its own spec (files, flags, unchanged rules).

QM-1 is a library. PR #536 does not add a Telegram handler, a jobs route, or a web page for Quick Menu.

## Winning docs

These three sources stay in force. This spec does not amend them.

| Source | What it already decides |
| --- | --- |
| [`AGENTS.md`](../../../AGENTS.md) | Live off. Floors 0.55/0.70. Analyzer formula. Main 1.5× ATR stop. `flat_exit`. `same_side_hold`. Owner-controlled universe. Main assist advice stays on the seven universe symbols. Bot-Quick PAXG exception does not add PAXG to that universe. Quick `q <SYMBOL>` is an on-demand sizing card with no order. Portfolio risk-at-stop stays at most 2× assist `risk_pct`, ceiling 6%. |
| [`2026-12-04-quick-live-execution-design.md`](2026-12-04-quick-live-execution-design.md) | `quick_max_consec_losses` default **2**, owner-locked 2026-12-04. `quick_entry_types` default `market`. Limit entries stay disabled until the recorded L-1/L-2/L-3 evidence. `JARVISE_QUICK_EXECUTE` stays off until the owner flips it after a reviewed merge. |
| [`2026-12-18-market-scan-quick-limit.md`](2026-12-18-market-scan-quick-limit.md) | Market scan and Quick scan flags default off in config. `quick_entry_types` stays `market` until the L-2 owner flip. Approved L-2(b) requires venue-enforced `GTD` with `quick_limit_ttl_min` 11–60 for future Quick limits. The proposed Quick screen uses a stop of 1.5 × 15m ATR14. Main floors, formula, 1.5× ATR, `flat_exit`, and `same_side_hold` stay unchanged. Decision 3 already approved those Quick screen defaults. |

## QM-1 — read-only review and preview

QM-1 is the only named Quick Menu step with implementation evidence.

### Files on PR #536

| Path | Role |
| --- | --- |
| `src/jarvise_assist/quick_review_service.py` | `review_symbol`, `preview_order`, review gates, 9-field preview. |
| `src/jarvise_assist/quick_review_ledger.py` | SELECT-only Bot Quick ledger. Reads canonical admission through the allowlist below. |
| `src/jarvise_assist/quick_streak.py` | Pure consecutive-loss helpers and `QUICK_MAX_CONSEC_LOSSES_DEFAULT = 2`. No `quick_live` import. |
| `src/jarvise_assist/quick_tp.py` | Pure TP ladder maths. No `quick_live` import. |
| `src/jarvise_assist/quick_groups.py` | Pure correlation-group helpers. No `quick_live` import. |
| `src/jarvise_assist/quick_live/settings_inert.py` | Live registry. Imports the streak default from `quick_streak.py`. Value stays 2. |
| `tests/test_quick_review_service.py` | Read-only, fail-closed, and preview tests. |
| `tests/quick_live/test_pins.py` | Pin: non-`quick_live` `src` must not import `jarvise_assist.quick_live`, except the named review allowlist. |

PR #536 also extracts the pure helpers so live modules can re-export them. That extraction is part of the unmerged code PR. This docs PR does not repeat it.

### Behaviour

- `review_symbol` and `preview_order` open every database with `mode=ro` and `PRAGMA query_only=ON`.
- Each connection pins its own read snapshot: Main, Scan, and Explore. The snapshots are independent. This spec does not claim cross-DB atomicity.
- They do not call `open_db`, `ensure_settings`, `build_trade_client`, or an execution callback.
- Review is market-only. Preview is informational and returns nine fields: `entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`. Extra metadata may include `entry_type`, `can_submit`, and refusal codes.
- Missing or stale required inputs fail closed. Preview stays informational.
- Sizing uses the caller `entry` and `stop`. If `entry` is omitted, the service uses the current mark. The caller still supplies `stop`. Preview does not compute a 15m ATR stop.
- Leverage stays at most 5×. Size is never raised to the exchange minimum (`below_min_notional`).
- Existing Quick admission checks still run: universe, pause, Bot Quick book, same-side cap, non-`jv-` orders, open position, stop side, stop distance, fee, day cap, portfolio cap, group cap, and related fail-closed reads.
- Universe refusal keeps `can_submit=false` until `quick_exec_universe=any`. Other gates still apply after that flip.
- The default Bot Quick cap is 2 positions across directions, including working entries. That cap is separate from the same-side cap and the group cap.
- Shadow structure results are warnings. They do not grant execution.
- Preview TIF never propagates into execution.

### Option B preview contract

Owner-approved 2026-12-20. Preview must match the live gates.

| Gate | Effective live value | Preview fallback when no stored row |
| --- | --- | --- |
| Streak | Stored `quick_max_consec_losses`, else `QUICK_MAX_CONSEC_LOSSES_DEFAULT` | `2` |
| Review risk cap | `min(quick_risk_cap_pct, portfolio_risk_cap_pct(assist risk_pct))` | Same formula, read from the pinned Main snapshot |
| Portfolio cap | `portfolio_risk_cap_pct(assist risk_pct)` | Independent `portfolio_cap` block |
| Margin hard block | 40% combined margin after rounding | Stricter than live; informational |

`QUICK_MAX_CONSEC_LOSSES_DEFAULT = 2` lives in `quick_streak.py`. `settings_inert.py` and `quick_review_service.py` import that constant. A parity test pins the live registry default to 2.

### Canonical admission allowlist

Owner decision 2026-12-20: QM-1 preview reads canonical admission through an explicit allowlist. Only `quick_review_service.py` and `quick_review_ledger.py` may import `quick_live`, and only these symbols. Every other `src` import of `quick_live` still fails. Preview stays read-only, informational, and uncalled. `quick_live` production code is unchanged.

`quick_review_service.py`:

- `policy.load_policy_settings`, `policy.validate_invariants`, `policy.cap_u`, `policy.cost_margin_c`
- `policy.day_cap_blocks_usdt`, `policy.group_blocks`, `policy.concurrency_blocks`
- `settings_inert.inert_by_name`, `settings_inert.inert_default`

`quick_review_ledger.py`:

- `ledger.project`, `ledger.load_ledger_settings`, `ledger.build_ledger_settings`, `ledger.day_gross_loss_usdt`
- `ledger.fee_signed`, `ledger.net_trade_amount`
- `ledger._episodes`, `ledger._settling`, `ledger._plan_rows`, `ledger._fills`, `ledger._funding_settles`, `ledger._funding_attributions`
- `day_record.policy_slot`, `day_record._closed_rows`
- `policy.day_window`
- `identity.key_fingerprint`

A missing inert table uses `build_ledger_settings(None)`. When the table exists, review calls `load_ledger_settings(conn)`. A bad stored value, or a stored key outside the inert registry, fails closed as `ledger_unreadable`.

Review-only gates stay in the service: the 40% margin block, the 2-position cap, and tighten-only `ReviewPolicy`. `assess_policy`, `_day_record`, and `evaluate` are not called. The day record and streak lock stay SELECT-only reads.

Stored streak `0` stays off. Loosening live gates, for example 3 losses or 3%, is a separate owner decision and is not part of QM.

Caller `ReviewPolicy` overrides cannot relax live admission gates. An override may tighten the effective live gate. It may not raise the streak allowance above the live value, turn a live lock off, or raise the review risk cap above the live cap. Preview corrections do not alter live gates or schema.

On head `0d4d17e3`, PR #536 still used review-only defaults streak 3 and risk cap 3.0%, and wrote `tif=GTC`. Those values are not the approved contract. The required correction lands on PR #536 before merge.

### TIF and entry type

Approved L-2(b) requires venue-enforced `GTD` with TTL 11–60 minutes for future Quick limits. Quick Menu preview does not use `GTC`.

Preview follows `quick_entry_types`:

| `quick_entry_types` | Preview `entry_type` | Preview `tif` |
| --- | --- | --- |
| `market` (current required state) | `MARKET` | `null` |
| `limit` (only after a later owner flip with recorded L-2 evidence) | `LIMIT` | `GTD`, with `quick_limit_ttl_min` |

On this branch, `quick_entry_types` and `quick_limit_ttl_min` are not live registry keys. A missing stored value defaults to `market` and `60`. This spec does not add those keys.

### Flags for QM-1

QM-1 needs no flag state. The library can be imported without turning any flag on.

| Setting | State for this spec |
| --- | --- |
| `JARVISE_LIVE_TRADING` | Unchanged: `false` |
| `JARVISE_QUICK_EXECUTE` | Unchanged: `off` |
| `quick_entry_types` | Unchanged: `market` |
| `JARVISE_ASSIST_EXECUTE` | Default off in config, owner-controlled at runtime; not touched by QM-1 |
| `JARVISE_ASSIST_MARKET_SCAN` | Default off in config, owner-controlled at runtime; not touched by QM-1 |
| `JARVISE_QUICK_SCAN` | Default off in config, owner-controlled at runtime; not touched by QM-1 |
| `quick_bot_enabled` | Unchanged; this spec does not turn it on |

A later Telegram or jobs entry point, if the owner names one, stays behind flags that default off. This spec does not invent that flag name.

### Unchanged rules

QM-1 and every later Quick Menu step leave these unchanged:

- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe. Agents do not add or remove symbols.
- Main assist advice, Main signals, and Main orders stay on the seven universe symbols.
- Live Quick gates, live registry defaults, schema, and order paths. The QM-1 fallback correction matches those live gates. It does not change them.
- VPS `.env` and secrets.
- `quick_entry_types=market` until a separate owner flip with the recorded L-2 evidence.

## Later QM steps

Owner decision 2026-12-20 named QM-2 through QM-8. QM-1 is evidenced on `origin/main` (`d05ca689`, PR #536). Naming a later step does not implement it.

| Step | Name | Status |
| --- | --- | --- |
| QM-1 | Read-only review and preview | Evidenced. `review_symbol` and `preview_order`. |
| QM-2 | On-demand 1h klines loader (reuse `quick_scan.py`) | Named. Needs its own spec before implementation. |
| QM-3 | Read-only `/api/quick/market`, `/review`, `/preview` endpoints | Named. Needs its own spec before implementation. |
| QM-4 | API contract and integration tests | Named. Needs its own spec before implementation. |
| QM-5 | Telegram read-only Quick review + Option B 9-field preview. No order submission. | Owner decision 2026-12-21. Spec: [`2026-12-21-qm-5-telegram-quick-preview.md`](2026-12-21-qm-5-telegram-quick-preview.md). |
| QM-6 | v1.1 execution plumbing | Named. **OWNER APPROVAL REQUIRED.** Touches `quick_live`. Gated on the venue-isolation PR (TBD). Needs its own spec before implementation. |
| QM-7 | Testnet E2E 5-point gate | Named. Needs its own spec before implementation. |
| QM-8 | Telegram ⚡ deep-link to PWA `/quick` | Deferred 2026-12-21 with PWA `/quick`. |

Each named step still needs its own spec (files, flags, unchanged rules) before implementation. Agents do not implement a named step from the name alone. This naming does not add Telegram screens, confirm taps, scan cards, or order buttons.

## Owner decision 2026-12-20, option B

Approved, including the non-relaxing override invariant.

- Preview must match the live gates.
- Streak fallback equals the live registry default for `quick_max_consec_losses`: **2**, owner-locked 2026-12-04.
- Risk-cap fallback equals `min(quick_risk_cap_pct, portfolio_risk_cap_pct)`.
- The 40% margin block stays as a stricter, informational rule.
- Caller `ReviewPolicy` overrides may tighten, never relax, the effective live gate.
- Loosening live gates, for example 3 losses or 3%, is a separate owner decision and is not part of QM.

## Conflicts

Each item records the earlier disagreement and the decision that resolved it.

### 1. Streak default source — resolved

- An earlier Claude note asked preview to read the default from `settings_inert` and keep the default un-hardcoded.
- [`tests/quick_live/test_pins.py`](../../../tests/quick_live/test_pins.py) `test_existing_src_does_not_import_quick_live` forbids non-allowlisted `src` modules, including `quick_review_service.py`, from importing `jarvise_assist.quick_live`.
- [`tests/test_quick_review_service.py`](https://github.com/chatoe-norm/jarvise/blob/feat/qm-1-quick-review-preview-service/tests/test_quick_review_service.py) `test_service_does_not_import_quick_live_or_trade_client` on PR #536 repeats that ban for the review module.
- [`AGENTS.md`](../../../AGENTS.md) does not name that import ban.

Resolved by owner decision 2: `QUICK_MAX_CONSEC_LOSSES_DEFAULT = 2` lives in `quick_streak.py`. `settings_inert.py` and `quick_review_service.py` import it. That is a single source, plus a parity test.

A later owner decision on 2026-12-20 replaces the blanket import ban for the two review modules. They may import only the symbols in the canonical admission allowlist.

### 2. PR #536 body versus option B — resolved

- Head `0d4d17e3` and the earlier PR #536 body documented review-policy defaults of 3.0% and streak 3.
- Option B requires live-matching fallbacks: streak 2, and risk cap `min(quick_risk_cap_pct, portfolio_risk_cap_pct)`.

Resolved by owner decisions 1 and 5: option B is the QM-1 preview contract, and the fallback and invariant fixes land on PR #536 before merge.

### 3. Entry type and time-in-force — resolved

- Head `0d4d17e3` documented `tif=GTC` as Quick Menu v1 and wrote `GTC` on the preview.
- The 2026-12-18 spec describes a Quick screen that proposes `LIMIT` with `GTD`, and keeps `quick_entry_types=market` until the L-2 owner flip.
- The 2026-12-04 spec keeps `quick_entry_types=market` and, when limits are later enabled, uses one `timeInForce` of `GTD` or `GTX`.
- [`AGENTS.md`](../../../AGENTS.md) and the current owner rule keep `quick_entry_types=market`. Quick `q` remains a sizing card with no order.

Resolved by owner decisions 3 and 6: no `GTC`. Preview follows `quick_entry_types` (`market` → `tif` null / `MARKET`; `limit` → `tif=GTD` / `quick_limit_ttl_min`). Approved L-2(b) still requires venue-enforced `GTD` for future Quick limits.

### 4. Quick stop source — resolved

- The 2026-12-18 Quick screen uses stop distance `1.5 × 15m ATR14` from the proposed limit.
- [`AGENTS.md`](../../../AGENTS.md) keeps Main at `1.5 × ATR`.
- QM-1 preview sizes from the caller entry and stop. It does not compute a 15m ATR stop.

Resolved by 2026-12-18 decision 3: the `1.5 × 15m ATR14` stop applies to scan-originated Quick cards. Preview uses the caller stop. Main stays `1.5 × ATR`.

### 5. Docs-only spec PR versus PR #536 — resolved

- The spec landed as a separate docs-only PR. PR #536 stayed open and unmerged.
- The fallback code fix did not belong in the first spec commit.

Resolved by owner decision 5: fallback and invariant fixes land on PR #536 before merge. Neither PR is merged by this update.

### 6. Module docstring claim of owner-approved GTC — resolved

- Head `0d4d17e3` said `GTC` was the owner-approved Quick Menu v1 time-in-force and replaced an earlier #515 GTD note.
- The winning specs keep `quick_entry_types=market` and describe `GTD` for a later limit path.

Resolved by owner decisions 3 and 6: no `GTC`. The PR #536 docstring and body drop the owner-approved GTC claim.

## Owner decisions

1. **Approved.** Option B, including the non-relaxing override invariant, is the QM-1 preview contract.
2. **Approved.** `QUICK_MAX_CONSEC_LOSSES_DEFAULT = 2` lives in `quick_streak.py`. `settings_inert.py` and `quick_review_service.py` import it. Single source, plus a parity test.
3. **Approved.** No `GTC`. Preview follows `quick_entry_types`: `market` → `tif` null / `MARKET`; `limit` → `tif=GTD` / `quick_limit_ttl_min`.
4. **Approved 2026-12-20.** Owner named QM-2 through QM-8. Each named step still needs its own spec (files, flags, unchanged rules) before implementation.
5. **Approved.** Fallback and invariant fixes land on PR #536 before merge.
6. **Approved.** Same TIF contract as decision 3. Preview does not keep `tif=GTC` while live Quick entries remain market-only.
7. **Already approved 2026-12-18.** The `1.5 × 15m ATR14` stop applies to scan-originated Quick cards. Preview uses the caller stop. Main stays `1.5 × ATR`.
8. **Approved 2026-12-20.** QM-1 preview reads canonical admission through the allowlist in this spec. The duplicated projection is removed. Preview stays read-only and uncalled.
9. **Approved 2026-12-21.** QM-5 is Telegram read-only Quick review plus the Option B 9-field preview. PWA `/quick` and QM-8 are deferred. Safety invariants and Option B rules stay unchanged.

## Ship

- Docs-only update on PR #537.
- Code correction on PR #536.
- Do not merge either PR.
- Claude, Codex, and Engineering Lead re-check both PRs.
