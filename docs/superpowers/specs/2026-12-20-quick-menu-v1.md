# Quick Menu v1

Date: 2026-12-20

Status: Draft for owner and Claude review. Docs only. This file changes no behaviour, turns on no flag, and does not merge [PR #536](https://github.com/chatoe-norm/jarvise/pull/536).

This document records the missing Quick Menu v1 spec. Where this request disagrees with [`AGENTS.md`](../../../AGENTS.md), [`2026-12-18-market-scan-quick-limit.md`](2026-12-18-market-scan-quick-limit.md), or [`2026-12-04-quick-live-execution-design.md`](2026-12-04-quick-live-execution-design.md), the [Conflicts](#conflicts) section lists both sides. This draft does not choose.

Companion evidence: unmerged PR #536, head `0d4d17e3`, branch `feat/qm-1-quick-review-preview-service`. `origin/main` at the time of this draft (`deec4990`, #535) does not contain the QM-1 modules.

`JARVISE_LIVE_TRADING` stays false. `JARVISE_QUICK_EXECUTE` stays off. `JARVISE_ASSIST_EXECUTE` stays off. The VPS `.env` stays owner-edited only.

## Scope

Quick Menu v1 is the owner-facing Quick review and preview path. The only step with repo evidence is QM-1: a read-only library that reviews one symbol and recalculates a preview. QM-1 never places an order, never writes SQLite, and never grants execution authority.

In scope for this spec:

- QM-1 as implemented on PR #536: `review_symbol` and `preview_order`.
- The owner decision of 2026-12-20, option B, recorded below as the required QM-1 preview contract after this spec is reviewed. The code on PR #536 is unchanged by this docs PR.
- Flags that stay off, and the trading rules that stay unchanged.
- Conflicts with the winning docs, listed and left unresolved.
- Owner decisions that remain PENDING.

Out of scope for this spec PR:

- Any code change, including the streak and risk-cap fallback correction.
- Telegram menu wiring, order submission, limit activation, or a live-gate change.
- Merge of this PR or of PR #536.
- Invented later QM steps. Those steps stay PENDING until the owner names them.

QM-1 is a library. PR #536 does not add a Telegram handler, a jobs route, or a web page for Quick Menu.

## Winning docs

These three sources stay in force. This spec does not amend them.

| Source | What it already decides |
| --- | --- |
| [`AGENTS.md`](../../../AGENTS.md) | Live off. Floors 0.55/0.70. Analyzer formula. Main 1.5× ATR stop. `flat_exit`. `same_side_hold`. Owner-controlled universe. Main assist advice stays on the seven universe symbols. Bot-Quick PAXG exception does not add PAXG to that universe. Quick `q <SYMBOL>` is an on-demand sizing card with no order. Portfolio risk-at-stop stays at most 2× assist `risk_pct`, ceiling 6%. |
| [`2026-12-04-quick-live-execution-design.md`](2026-12-04-quick-live-execution-design.md) | `quick_max_consec_losses` default **2**, owner-locked 2026-12-04. `quick_entry_types` default `market`. Limit entries stay disabled until the recorded L-1/L-2/L-3 evidence. `JARVISE_QUICK_EXECUTE` stays off until the owner flips it after a reviewed merge. |
| [`2026-12-18-market-scan-quick-limit.md`](2026-12-18-market-scan-quick-limit.md) | Market scan and Quick scan flags default off. `quick_entry_types` stays `market` until the L-2 owner flip. The proposed Quick screen uses `LIMIT` with `GTD` and a stop of 1.5 × 15m ATR14. Main floors, formula, 1.5× ATR, `flat_exit`, and `same_side_hold` stay unchanged. |

## QM-1 — read-only review and preview

QM-1 is the only named Quick Menu step with implementation evidence.

### Files on PR #536

| Path | Role |
| --- | --- |
| `src/jarvise_assist/quick_review_service.py` | `review_symbol`, `preview_order`, review gates, 9-field preview. |
| `src/jarvise_assist/quick_review_ledger.py` | SELECT-only Bot Quick ledger projection. |
| `src/jarvise_assist/quick_streak.py` | Pure consecutive-loss helpers. No `quick_live` import. |
| `src/jarvise_assist/quick_tp.py` | Pure TP ladder maths. No `quick_live` import. |
| `src/jarvise_assist/quick_groups.py` | Pure correlation-group helpers. No `quick_live` import. |
| `tests/test_quick_review_service.py` | Read-only, fail-closed, and preview tests. |
| `tests/quick_live/test_pins.py` | Existing pin: non-`quick_live` `src` must not import `jarvise_assist.quick_live`, with the named allowlist. |

PR #536 also extracts the pure helpers so live modules can re-export them. That extraction is part of the unmerged code PR. This docs PR does not repeat it.

### Behaviour recorded from PR #536

- `review_symbol` and `preview_order` open every database with `mode=ro` and `PRAGMA query_only=ON`.
- They pin one read snapshot for settings and scan reads.
- They do not call `open_db`, `ensure_settings`, `build_trade_client`, or an execution callback.
- Preview returns nine fields: `entry`, `sl`, `tp1`, `tp2`, `size`, `leverage`, `margin`, `margin_mode`, `tif`.
- Missing or stale required inputs fail closed. Preview stays informational.
- Sizing uses the caller `entry` and `stop`. If `entry` is omitted, the service uses the current mark. The caller still supplies `stop`.
- Leverage stays at most 5×. Size is never raised to the exchange minimum (`below_min_notional`).
- Existing Quick admission checks still run: universe, pause, Bot Quick book, same-side cap, non-`jv-` orders, open position, stop side, stop distance, fee, day cap, portfolio cap, group cap, and related fail-closed reads.
- Shadow structure results are warnings. They do not grant execution.

### Current PR #536 review-policy defaults

These values are the current unmerged code. They are not the option B contract.

| Constant | PR #536 value | Where it applies |
| --- | --- | --- |
| `REVIEW_STREAK_DEFAULT` | `3` | Used when `assist_quick_inert_setting` has no `quick_max_consec_losses` row and the caller did not pass `ReviewPolicy.max_consec_losses`. A stored row still wins. |
| `REVIEW_RISK_CAP_PCT` | `3.0` | Used as the `review_risk_cap` fallback when the caller did not pass `ReviewPolicy.risk_cap_pct`. The service does not currently read `quick_risk_cap_pct` for that fallback. |
| `REVIEW_MARGIN_HARD_BLOCK_PCT` | `40.0` | Informational hard block on combined margin after rounding. |
| Preview `tif` | `GTC` | Written on every viable preview. The module docstring calls this the Quick Menu v1 time-in-force. |

The PR #536 body still says review-policy defaults are 3.0% risk cap, 40.0% margin hard block, and streak 3, and that live registry defaults stay unchanged.

Live registry values that option B names:

| Live source | Default |
| --- | --- |
| `quick_max_consec_losses` in `src/jarvise_assist/quick_live/settings_inert.py` | `2` |
| `quick_risk_cap_pct` in `src/jarvise_assist/quick_config.py` | `1.0` (hard max 5.0) |
| `portfolio_risk_cap_pct(risk_pct)` in `src/jarvise_assist/sizing.py` | `min(2 × risk_pct, 6)` |

QM-1 already applies the portfolio cap as its own `portfolio_cap` block. The review-risk fallback of 3.0% is a separate gate.

### Flags for QM-1

QM-1 itself has no new `JARVISE_*` flag. The library can be imported while every execution flag stays off. Preview does not require `JARVISE_QUICK_EXECUTE` or `JARVISE_LIVE_TRADING`.

| Setting | Required state for this spec |
| --- | --- |
| `JARVISE_LIVE_TRADING` | `false` |
| `JARVISE_QUICK_EXECUTE` | `off` |
| `JARVISE_ASSIST_EXECUTE` | `off` |
| `JARVISE_ASSIST_MARKET_SCAN` | `off` |
| `JARVISE_QUICK_SCAN` | `off` |
| `quick_entry_types` | `market` |
| `quick_bot_enabled` | unchanged; this spec does not turn it on |

A later Telegram or jobs entry point, if the owner names one, stays behind flags that default off. This draft does not invent that flag name.

### Unchanged rules

QM-1 and every later Quick Menu step leave these unchanged:

- Analyzer floors 0.55 and 0.70, and the analyzer formula.
- Main 1.5× ATR entry stop, `flat_exit`, and `same_side_hold`.
- Owner-controlled universe. Agents do not add or remove symbols.
- Main assist advice, Main signals, and Main orders stay on the seven universe symbols.
- Live Quick gates, live registry defaults, schema, and order paths, except a later owner-approved QM-1 fallback correction after this spec is reviewed.
- VPS `.env` and secrets.
- `quick_entry_types=market` until a separate owner flip with the recorded L-2 evidence.

## Later QM steps

No later Quick Menu step is named in a spec or in `origin/main`. PR #536 implements QM-1 only.

| Step | Status |
| --- | --- |
| QM-1 | Evidenced on PR #536. Read-only review and preview. |
| Any step after QM-1 | **PENDING**. The owner names the step, files, flags, and unchanged rules before implementation. |

This draft does not invent Telegram screens, confirm taps, scan cards, or order buttons for Quick Menu v1.

## Owner decision 2026-12-20, option B

Recorded here. Not implemented in this docs PR. Approval or amendment of this contract is PENDING in [Owner decisions](#owner-decisions).

- Preview must match the live gates.
- Streak fallback equals the live registry default for `quick_max_consec_losses`: **2**, owner-locked 2026-12-04.
- Risk-cap fallback equals `min(quick_risk_cap_pct, portfolio_risk_cap_pct)`.
- The 40% margin block stays as a stricter, informational rule.
- Loosening live gates, for example 3 losses or 3%, is a separate owner decision and is not part of QM.

Current PR #536 code still uses review-only defaults streak 3 and risk cap 3.0%. After spec review, that mismatch is the required correction. This docs PR does not make that correction.

## Conflicts

Each item records the disagreement. This draft does not choose a winner.

### 1. Streak default source

- An earlier Claude note asked preview to read the default from `settings_inert` and keep the default un-hardcoded.
- [`tests/quick_live/test_pins.py`](../../../tests/quick_live/test_pins.py) `test_existing_src_does_not_import_quick_live` forbids non-allowlisted `src` modules, including `quick_review_service.py` once that file lands, from importing `jarvise_assist.quick_live`.
- [`tests/test_quick_review_service.py`](https://github.com/chatoe-norm/jarvise/blob/feat/qm-1-quick-review-preview-service/tests/test_quick_review_service.py) `test_service_does_not_import_quick_live_or_trade_client` on PR #536 repeats that ban for the review module.
- [`AGENTS.md`](../../../AGENTS.md) does not name that import ban.

Import versus copy of the live default `2` stays PENDING.

### 2. PR #536 body versus option B

- The PR #536 body and module docstring still document review-policy defaults of 3.0% and streak 3.
- Option B requires live-matching fallbacks: streak 2, and risk cap `min(quick_risk_cap_pct, portfolio_risk_cap_pct)`.
- Code on PR #536 stays unchanged until this spec is reviewed.

### 3. Entry type and time-in-force

- PR #536 `quick_review_service.py` documents `tif=GTC` as Quick Menu v1 and writes `GTC` on the preview.
- The 2026-12-18 spec describes a Quick screen that proposes `LIMIT` with `GTD`, and keeps `quick_entry_types=market` until the L-2 owner flip.
- The 2026-12-04 spec keeps `quick_entry_types=market` and, when limits are later enabled, uses one `timeInForce` of `GTD` or `GTX`.
- [`AGENTS.md`](../../../AGENTS.md) and the current owner rule keep `quick_entry_types=market`. Quick `q` remains a sizing card with no order.

This docs PR does not change TIF or entry type.

### 4. Quick stop source

- The 2026-12-18 Quick screen uses stop distance `1.5 × 15m ATR14` from the proposed limit.
- [`AGENTS.md`](../../../AGENTS.md) keeps Main at `1.5 × ATR`.
- QM-1 preview sizes from the caller entry and stop. It does not compute a 15m ATR stop.

If a later QM step adopts the 15m stop, that adoption is a separate recorded decision. This draft does not adopt it.

### 5. Docs-only spec PR versus PR #536

- This request asks for a separate docs-only PR and no merge.
- PR #536 stays open and unmerged.
- This spec PR does not include the fallback code fix.
- Whether the later code fix lands on PR #536 or on a follow-up PR is PENDING.

### 6. Module docstring claim of owner-approved GTC

- The PR #536 module docstring says `GTC` is the owner-approved Quick Menu v1 time-in-force and replaces an earlier #515 GTD note.
- No QM-1 spec existed in the repo before this draft. The winning specs keep `quick_entry_types=market` and describe GTD only for a later limit path.

This draft records the docstring claim as unverified against the winning docs. It does not treat that sentence as an owner decision.

## Owner decisions

All items below are **PENDING**.

1. **PENDING.** Approve or amend option B as the QM-1 preview contract.
2. **PENDING.** Choose how preview reads the streak default without violating the `quick_live` import pin.
3. **PENDING.** Confirm `tif` and `quick_entry_types` for QM-1 while limits remain gated.
4. **PENDING.** Name any QM steps after QM-1.
5. **PENDING.** Decide whether the later fallback code fix lands on PR #536 or on a follow-up PR after this spec is approved.
6. **PENDING.** Confirm whether QM-1 preview may keep writing `tif=GTC` while live Quick entries remain market-only.
7. **PENDING.** Confirm whether a later QM step may adopt the 2026-12-18 `1.5 × 15m ATR` Quick stop, while Main stays `1.5 × ATR`.

## Ship for this draft

- Docs-only branch and PR.
- Do not merge.
- Do not implement the streak or risk-cap code change in this step.
- Owner and Claude review this spec before any QM-1 fallback correction.
