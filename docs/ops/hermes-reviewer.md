# Hermes Reviewer MVP spec (dry-run) — 2026-12-14 (rev 4 — FINAL, frozen 02:40 BKK; later findings go to PR review. rev 4: 02:38 BKK: units/edges, stale-by-close, hermes-ingest wiring; rev 3.2: Trader definitions + fixtures; A5–A7 key scoping; network path via hermes-ingest; v0.23.4 /p/{profile} facts)
Approved direction: Chana "Approve" in Jarvise Follow Up room, 2026-12-14 02:23 BKK. Author: Project Architecture.
Base: chatoe-norm/jarvise origin/main 14142fc. Hermes image pinned v0.23.4.

## Goal / done
Reviewer comments on every new Main card as a SEPARATE owner message. Dry-run: never blocks or edits the Main card.
Done = Tester gates A–E pass + 3 consecutive real comments on VPS.

## Hard limits
- No edits to execute.py, watch.py, store.py, quick_execute.py, Main signal rules. No orders, ledger, trade client, Redis.
- JARVISE_LIVE_TRADING stays off. No VPS/.env change without Chana OK. One PR, max 2 Codex rounds.
- Every number is a setting with a default (jarvise_trader catalog).

## Flow (rev 3 — no network or key changes)
jobs is on jarvise_net only; Hermes gateway is reachable only via hermes_api, where only hermes-ingest lives
(hermes-ingest already holds JARVISE_HERMES_API_KEY, the /v1/runs client and the shared admission lock).
n8n reaches both jobs and hermes-ingest, so n8n relays three calls:
 1. n8n -> jobs POST /jobs/hermes-review/prepare (X-Jarvise-Token): pick next sent assist_signal without review,
    atomic claim row, budget reservation, build frozen bundle. Returns {signal_id, claim_id, bundle} or nothing.
 2. n8n -> hermes-ingest POST /review (JARVISE_HERMES_INGEST_TOKEN): runs POST /p/reviewer/v1/runs with the bundle,
    returns raw model output + run_id + model + usage. No DB, no Telegram, no decisions here.
 3. n8n -> jobs POST /jobs/hermes-review/finish: re-validate schema, cross-check vs bundle rules (jobs re-reads the
    bundle it stored, never trusts n8n's copy), settle cost, decide fallback, send via send_owner_message, close claim.
 Fallback = finish returns retry_with=REVIEWER_FALLBACK_MODEL once; n8n repeats step 2 then finish. Max one retry.
 Stale claim (step 2/3 never arrive) expires after REVIEWER_CLAIM_TTL_S (default 600) -> cannot_assess, reservation released, no message.
Rejected: (a) put jobs on hermes_api with the Hermes key — widens jobs' reach to the gateway. New proxy service — more code + compose change.

## Components (all in one PR)
1. Hermes profile `reviewer` (same runtime, served_profiles += reviewer).
   - v0.23.4 serves it via /p/reviewer/... once profiles/reviewer/ exists (multiplex auto-on at >=2 profiles); no upgrade.
   - ZERO tools: platform_toolsets.api_server: [] written explicitly (missing key = 14 toolsets incl. terminal/file).
     A1 checks GET /p/reviewer/v1/toolsets == [].
   - memory.memory_enabled: false, memory.user_profile_enabled: false (store is otherwise injected into prompt).
   - Own profiles/reviewer/.env with API_SERVER_KEY + OPENROUTER_API_KEY (multiplex does not inherit container env).
     Writing that secret on the VPS needs Chana OK.
   - SOUL.md: read bundle, explain, answer JSON only.
   - Model gpt-6.2-sol; fallback_providers stays [] (R8).
2. src/jarvise_review/bundle.py — build_review_bundle(signal_id) -> dict, pure Python, deterministic.
   Fields: symbol, side, entry/stop/target, adx_4h + rising, di_gap, structure, range position (swing 4h),
   local_range flag, opposing_zone distance, stop buffer, reachable R, chase R, btc_check, majors mutex
   (account-snapshot read-only), plus per-rule pass/fail. Missing input -> rule = cannot_assess.
3. Settings (catalog, defaults): adx_min 25, adx_rising_bars 3, adx_rising_min_delta 1.0 (ADX now - ADX 3 bars ago >= +1.0, else flat), di_gap_min 5, local_range_bars 24,
   local_range_atr_mult 3.0, mid_range_pct in PERCENT: fail if 33.0 <= range_pos_pct <= 67.0 (edges inclusive; LOCKED 02:37 BKK, matches Trader gate.py + fixtures), opposing_zone_atr 0.5, stop_buffer_atr 0.25,
   tp_before_edge_atr 0.25, min_r_main 1.5, min_r_quick 1.2, max_chase_r 0.5, btc_check_atr 0.5,
   atr_period 14, range_source swing_4h, majors_group BTC,ETH,BNB,SOL,ADA,DOGE,XRP (1 per side),
   Definitions (Trader, 2026-12-14): swing_fractal_k 2; range = latest 4h swing high/low;
   BTC pressing = a 1h bar within btc_press_atr_1h 0.5 x ATR(1h) of the 4h level in the last btc_press_lookback_1h 3 bars
   with no 1h rejection close (mirror for longs); cannot_assess if 4h bars < min_bars_4h 120, 1h bars < min_bars_1h 40,
   or stale: measured from the bar CLOSE time: as_of - close_time >= max_stale_bars (1) x bar period -> stale. Never from open time.
   REVIEWER_ENABLED default 0, REVIEWER_TIMEOUT_S, REVIEWER_MODEL, REVIEWER_FALLBACK_MODEL gpt-6.1-sol.
4. POST /jobs/hermes-review (jobs.py route) — idempotent on signal_id: atomically INSERT the hermes_review claim row
   (signal_id PK) BEFORE calling Hermes; a second concurrent call sees the claim and exits -> one owner message only.
   - hermes-ingest reuses jarvise_intel/gateway.py; add setting JARVISE_HERMES_REVIEW_PROFILE (default reviewer) -> /p/{profile}/v1/runs.
   - /review route authenticates to Hermes ONLY with JARVISE_HERMES_REVIEW_API_KEY (= reviewer profile's API_SERVER_KEY),
     never the default-profile key. Empty/invalid profile or key -> cannot_assess; NEVER fall back to /v1/runs (A7).
     Test asserts URL path starts with /p/reviewer/. Key scoping to be confirmed on VPS after Chana OK.
   - hermes-ingest wiring (J.A.R.V.I.S.E check, main 14142fc):
     a. New do_POST branch /review in src/jarvise_intel/app.py; separate GatewayConfig base_url=http://hermes:8642/p/reviewer.
     b. Body limit: setting REVIEWER_MAX_BODY_BYTES (default 65536) for /review only; /ingest keeps 4096.
     c. Own lock + own inflight handle for /review; never the ingest shared-admission lock or digest.py _INFLIGHT_HANDLE.
        One review at a time (REVIEWER_MAX_CONCURRENCY default 1).
     d. compose hermes-ingest gets JARVISE_HERMES_REVIEW_API_KEY and a separate inbound JARVISE_HERMES_REVIEW_TOKEN for /review.
     e. Runtime identity check (gateway.py:220-258) compares against the model REQUESTED for that run:
        REVIEWER_MODEL normally, REVIEWER_FALLBACK_MODEL only on the fallback run. Anything else -> cannot_assess.
     f. n8n render: extend infra/.../render-n8n-hermes-ingest.sh file list with the reviewer workflow and make it fill
        both the jobs token (prepare/finish) and JARVISE_HERMES_REVIEW_TOKEN (/review). Test: rendered file has no __PLACEHOLDER__ left.
   - Verdict schema: {verdict: pass|reject|cannot_assess, reasons[], numbers{adx,adx_delta3,di_gap,range_pos,r,btc}}.
     Invalid/timeout/error -> cannot_assess (fail closed). Python cross-checks verdict vs bundle rule results;
     mismatch -> cannot_assess + flag.
   - Fallback: on primary model failure, retry once with REVIEWER_FALLBACK_MODEL and label message "fallback".
   - Sender: thin send_owner_message() wrapper over jarvise_notify.telegram.send_message (the ONLY send path).
5. LLM spend guard (NEW — does not exist today): LLM_BUDGET_CAP_USD_MO / ALERT exist in catalog
   (defaults 80/64) with no caller. Set defaults to 50/40 per D24, record cost per run in hermes_review,
   before each run atomically RESERVE a max-cost estimate (REVIEWER_MAX_COST_PER_RUN_USD setting) inside one DB transaction;
   refuse when month-to-date spent + open reservations + reservation > cap; settle to actual cost after the run; alert at 40.
   Fallback is at most ONE retry; if it also fails -> cannot_assess, no third attempt. Note: #487 caps are Firecrawl search caps, not LLM.
6. Table hermes_review (signal_id PK, run_id, model, fallback_used, verdict, cost_usd, created_at_ms, sent_message_id).
7. n8n workflow infra/n8n/workflows/jarvise-hermes-reviewer.json: prepare -> review -> finish (-> review -> finish on fallback).
8. Deploy: vps-deploy.sh rebuilds/restarts `hermes` profile when config/hermes or Dockerfile.hermes changed.

## Open checks (before coding)
- RESOLVED (J.A.R.V.I.S.E, hermes-agent v0.23.4 8fc0374): second profile works via /p/{profile}; jobs can read assist_signal; n8n auth same as /jobs/assist-signal.
- Confirm n8n -> hermes-ingest call path is the same one jrvsHermesIngest0719 uses (hermes_ingress).
- VPS-only, after Chana OK: multiplex actually on (log / served_profiles).

## Tests (map to Tester A–E)
A: reviewer profile loaded tool list == [] ; adding `terminal` makes test red. Job-side: only send path is send_owner_message.
B: fixtures /workspace/trader/reviewer-fixtures/ (copy into tests/fixtures/reviewer/ in the PR): R1–R4 reject, P1–P2 pass, M1 cannot_assess.
   Assert expected_failing (strict). Single-rule mutation tests (B5/B11) use cards_probes.json (9 one-rule failures,
   e.g. X_adx_min), since R1–R4 fail several rules at once. Message must say "gate pass is not a profit forecast".
C: Main card bytes identical with REVIEWER_ENABLED 0/1; diff denylist for Main files; reviewer timeout/cap -> Main unaffected, nothing sent.
D: cap reached -> no run; primary fail -> fallback labeled; fallback fail -> cannot_assess, no 3rd try (D3);
   two concurrent calls same signal -> 1 message (D6); concurrent runs near cap never exceed $50 total (D7).
B7: Hermes says pass but bundle rules say reject -> cannot_assess.
E (VPS, after Chana OK): image build > merge time, container start > deploy time, served_profiles has reviewer, 3 real comments.

## Out of MVP
Other 6 profiles, Kanban/delegation, Bot Mode roster, Hermes Telegram, Hermes v1.x upgrade, backsearch plugin, two-team chat.
