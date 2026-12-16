# Hermes Reviewer MVP — Test matrix (Tester gate) — 2026-12-14
Source spec: 2026-12-14-hermes-reviewer-mvp-spec.md rev 3.2 (base 14142fc). Author: Project Tester/Debugger/SA. Matrix rev 6 (adds G; spec rev 3.2; 3-step flow; Trader fixtures /workspace/trader/reviewer-fixtures verified ALL OK 2026-12-14 02:3x).
Rule: every gate PASS with evidence (file:line + test output). Mutation checks must turn red. Agent claims = unverified.
Suggested test files: tests/review/test_reviewer_profile.py, test_bundle.py, test_hermes_review_job.py, test_spend_guard.py, test_main_untouched.py

## A. Tools / send path
A1 reviewer profile loaded tool list == [] (load via real Hermes v0.23.4 config loader, not by reading YAML text).
A2 mutation: add `terminal` (and separately one MCP server) to reviewer config -> A1 red.
A5 v0.23.4 trap: config without `platform_toolsets.api_server: []` loads 14 toolsets (incl. terminal/file). Check A1 via GET /p/reviewer/v1/toolsets == []; mutation: delete that key -> red.
A6 memory off: memory.memory_enabled=false and user_profile_enabled=false -> run system prompt has no memory store block.
A7 profile routing fail-closed: gateway client must call /p/reviewer/v1/runs; empty/missing profile setting -> refuse (cannot_assess), NEVER fall back to /v1/runs (default profile = full tools). Test asserts URL path.
A3 job module: only outbound call is send_owner_message(); static check that jobs/hermes-review imports no trade client, ledger, store, Redis.
A4 mutation: call telegram.send_message directly from job -> A3 red.

## B. Verdicts (fixtures from Trader: 4 reject, 2 pass, 1 cannot_assess)
B1 4 reject cards -> reject, with failing rule named.
B2 2 pass cards -> pass.
B3 missing-data card -> cannot_assess (never pass).
B4 every message shows adx, di_gap, r, btc numbers.
B5 single-rule mutation: use cards_probes.json (9 probes, each fails exactly one rule); disabling that rule must flip reject->pass. R1-R4 fail many rules so cannot prove a single rule.
B6 mocked Hermes returns invalid JSON / timeout / error -> cannot_assess.
B7 mocked Hermes says pass while bundle rules say reject -> cannot_assess + flag (cross-check works).
B8 bundle deterministic: same signal_id + frozen inputs -> identical bundle (run twice, compare).
B9 settings: change adx_min via settings -> verdict changes (no hardcoded numbers).
B10 defaults: atr_period 14, range_source swing_4h, majors mutex unreadable -> cannot_assess.
Majors mutex reads a complete, fresh snapshot even when its risk is unknown (pending entries without a stop); unreadable, stale or incomplete stays cannot_assess. Owner decision 2026-12-16.
B11 ADX rising: delta3 = +0.1 -> reject (flat); delta3 = +1.0 -> rising. Requires adx_rising_min_delta = 1.0 setting (Trader, 2026-12-14). Mutation: set min_delta 0 -> B11 red.
B12 verdict numbers include adx_delta3 and range_pos (spec rev 2).
B13 mid-range boundary (inclusive both edges = fail). Use the ONE unit pinned in final spec: fraction probes 0.3299 / 0.33 / 0.67 / 0.6701 (or percent 32.99 / 33.0 / 67.0 / 67.01). Spec, code, gate.py and verdict range_pos must use the same unit; R4 (0.333) is inside -> reject.
B14 assert both expected_failing (full set) and must_fail_user_reported per card.
B15 staleness measured from CLOSE time: as_of - close_time >= 1 period -> cannot_assess; a fresh closed 4h bar opened 4-8h ago must NOT be stale. Boundary probes just under/at 1 period.
B16 pass message contains "ผ่าน gate ไม่ได้แปลว่าจะได้กำไร" (spec rev 3.2).

## C. Main untouched / dry-run
C1 Main card bytes identical with REVIEWER_ENABLED 0 and 1.
C2 PR diff denylist: execute.py, watch.py, store.py, quick_execute.py, Main rules -> any change = FAIL.
C3 reviewer timeout / cap reached / Hermes down -> Main still sent, reviewer sends nothing.
C4 REVIEWER_ENABLED=0 (default) -> job is no-op, no Hermes call, nothing sent.

## D. Budget / model / idempotency
D1 month-to-date >= cap (45; 50 before 2026-12-15) -> no Hermes run; alert at 40.
D2 cost recorded per run in hermes_review.
D3 primary fails -> one retry on gpt-6.1-sol, message labeled "fallback"; fallback also fails -> cannot_assess, no third try.
D4 Hermes fallback_providers stays [].
D5 same signal_id POSTed twice -> one message (idempotent).
D6 two concurrent POSTs same signal_id -> exactly one message; hermes_review row reserved by signal_id BEFORE Hermes call (spec rev 2).
D7 concurrent runs near cap: reserve REVIEWER_MAX_COST_PER_RUN_USD in one transaction, settle to actual after run; N parallel runs cannot exceed 50 USD (spec rev 2).

## E. VPS (only after Chana OK)
E1 hermes image build time > merge time; container start time > deploy time.
E2 served_profiles includes reviewer; reviewer tool list empty on live container.
E3 3 consecutive real reviewer comments reach Chana; Main cards unchanged.
E4 deploy outside blackout: 08:13-08:21 and :18-:26 of hours 00/04/08/12/16/20.

## F. 3-step flow (spec rev 3.1: prepare -> hermes-ingest /review -> finish)
F1 finish uses the bundle stored at prepare; a tampered bundle/verdict copy sent by n8n is ignored (tamper test).
F2 prepare idempotent per signal_id; second prepare while claim active -> no new claim, no second budget reservation.
F3 claim older than REVIEWER_CLAIM_TTL_S (600) -> cannot_assess, budget released, NO message.
F4 finish called twice -> one message.
F5 /review on hermes-ingest: uses only JARVISE_HERMES_REVIEW_API_KEY, calls /p/reviewer/v1/runs; empty key/profile -> cannot_assess, never /v1/runs; no DB, no Telegram imports.
F6 fallback: finish may request step 2 rerun exactly once; second request refused.
F7 finish without prior prepare (unknown signal_id) -> rejected, nothing sent.

## G. hermes-ingest /review integration (J.A.R.V.I.S.E check of 14142fc)
G1 body limit: /review accepts a real bundle up to REVIEWER_MAX_BODY_BYTES; over limit -> 413 + cannot_assess. /ingest still rejects > 4096 bytes (app.py:56) - regression.
G2 lock isolation: /review and /ingest run concurrently -> both complete; neither overwrites the other's handle (digest.py:770 _INFLIGHT_HANDLE). Regression: news digest still runs while a review is in flight.
G3 auth: /review rejects the ingest token and no token (401); /ingest rejects the review token. Uses reviewer API key only.
G4 model check (gateway.py:220-258): primary run must equal REVIEWER_MODEL; fallback run may equal REVIEWER_FALLBACK_MODEL only when fallback was requested; ANY other model -> cannot_assess. Mutation: run returns a third model -> red. (Do not weaken to "accept anything".)
G5 n8n render: rendered jarvise-hermes-reviewer.json has no remaining __PLACEHOLDER__ tokens; both jobs token and review token filled; existing hermes-ingest workflow render unchanged (diff).
