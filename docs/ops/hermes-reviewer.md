# Hermes Reviewer — frozen spec rev 4 + locked decisions

These decisions override any older sentence in the spec below. Where section 4 still names a single `POST /jobs/hermes-review`, the route is prepare then finish. Where the flow still names `JARVISE_HERMES_INGEST_TOKEN` on `POST /review`, the inbound token is `JARVISE_HERMES_REVIEW_TOKEN`.

- Mid-range uses percent: setting `mid_range_pct` low 33.0 / high 67.0. Reject when `33.0 <= range_pos_pct <= 67.0` (both edges inclusive). The bundle, verdict `numbers.range_pos`, and the tests use that same unit. R4 at 33.3% is inside, so it rejects.
- Staleness is measured from bar close time only: `as_of - close_time >= max_stale_bars` (default 1) times the bar period is stale, and the verdict is `cannot_assess`. Never from open time. A fresh closed 4h bar that opened 4–8h before `as_of` is not stale.
- Three steps, via n8n: jobs `POST /jobs/hermes-review/v2/prepare`, hermes-ingest `POST /v2/review`, jobs `POST /jobs/hermes-review/v2/finish`. Finish may return `retry_with` once. n8n then calls `/v2/review` with the fallback ticket and finish again. There is no third try. (Contract 2, round 5: the unversioned paths answer 410.)
- `/review` uses its own inbound token `JARVISE_HERMES_REVIEW_TOKEN`. It calls Hermes only with `JARVISE_HERMES_REVIEW_API_KEY` at `.../p/{JARVISE_HERMES_REVIEW_PROFILE}` (default `reviewer`). An empty profile or key is `cannot_assess` and never calls plain `/v1/runs`.
- Every numeric threshold, limit, timeout, and cap is a setting with a default. Trading and budget settings are in the `jarvise_trader` catalog. hermes-ingest limits are env settings with defaults. n8n cannot read those settings; the fixed workflow timeouts are in the runbook below.
- `REVIEWER_ENABLED` default 0 is a no-op: no Hermes call and nothing sent. The reviewer model default is `gpt-6.2-sol`. `REVIEWER_FALLBACK_MODEL` default is `gpt-6.1-sol`. `LLM_BUDGET_CAP_USD_MO` default is 45 (50 until the owner's 2026-12-15 15:31 ICT decision). `LLM_BUDGET_ALERT_USD_MO` default is 40.
- A passing card's owner message contains the Thai line "ผ่าน gate ไม่ได้แปลว่าจะได้กำไร" and the English line "gate pass is not a profit forecast".
- Dry-run: the Main card is never blocked or edited.
- Majors mutex reads a complete, fresh snapshot even when its risk is unknown (pending entries without a stop); unreadable, stale or incomplete stays cannot_assess. Owner decision 2026-12-16.
- Round 1 cost: price token counts with the catalog USD-per-1M settings for `gpt-6.2-sol` and `gpt-6.1-sol`. No usable usage books the full reservation (round 7: so does an unfinished or partial run without a trusted key delta, see N4). A reported overrun is stored as the actual cost and alerts. An expired claim keeps its open reservation as spent. Nothing a caller relays can refund it; only a signed `429 busy` receipt for the open attempt refunds (see Receipts and attempts below). The old `reason=not_started` release is gone.
- Round 1 fallback: settle the primary attempt, then reserve a fresh `REVIEWER_MAX_COST_PER_RUN_USD` in the same transaction. If that reservation would pass the monthly cap, the fallback is `cannot_assess` and no extra message is sent beyond the normal rule.
- Round 1 ticket: jobs signs `JARVISE_HERMES_REVIEW_TICKET_KEY` at prepare and again when it arms the fallback. hermes-ingest verifies it, ignores the caller's fallback bit, and takes the model from the ticket. Empty or short key, or a bad ticket, is `cannot_assess` and does not call Hermes. hermes-ingest `HERMES_REVIEWER_ENABLED` defaults off. Setting the key is an owner-OK deploy step.
- Round 1 chase: `REVIEWER_MAX_CHASE_R` (default 0.5) is a real check. Fixture cards have chase 0, so their verdicts stay. A chase above the setting fails `max_chase`. Majors per side default to 1.
- Live A1 and A6 evidence is gathered at E2 on the VPS. The local A1 test stays the config mirror.
- The frozen flow's stale-claim line now says "reservation spent" (corrected in round 5): an expired claim may have run, so its reservation is booked (N1). Where it says step 2 returns "raw model output + run_id + model + usage", jobs now reads those only from the signed receipt.
- Contract 2 (round 5): every reviewer path is versioned. Read the spec's jobs paths as `/jobs/hermes-review/v2/...` and its hermes-ingest `/review` as `/v2/review`.

The spec text below is rev 4 FINAL. Only its stale-claim line was edited (round 5).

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
 Stale claim (step 2/3 never arrive) expires after REVIEWER_CLAIM_TTL_S (default 600) -> cannot_assess, reservation spent (booked, N1), no message.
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
     b. Body limit: setting REVIEWER_MAX_BODY_BYTES (default 65536; 32768 since round 8) for /review only; /ingest keeps 4096.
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
   two concurrent calls same signal -> 1 message (D6); concurrent runs near cap never exceed the month cap total (D7; $50 when written, 45 USD default since round 7).
B7: Hermes says pass but bundle rules say reject -> cannot_assess.
E (VPS, after Chana OK): image build > merge time, container start > deploy time, served_profiles has reviewer, 3 real comments.

## Out of MVP
Other 6 profiles, Kanban/delegation, Bot Mode roster, Hermes Telegram, Hermes v1.x upgrade, backsearch plugin, two-team chat.

## N4: booked cost

Booked cost per attempt = max(OpenRouter key-usage delta, Hermes session `estimated_cost_usd`, token estimate). It is never clipped and never refunded.

- Hermes v0.23.4 reports no dollars (`usage.cost` and `actual_cost_usd` are null) and no generation id, and hermes-ingest has no route to OpenRouter and no OpenRouter key. Jobs has the route, so jobs reads the key's usage.
- Prepare reads `GET https://openrouter.ai/api/v1/key` (Bearer `JARVISE_REVIEWER_OPENROUTER_KEY`) and stores `data.usage` (all-time USD for the key) on the claim as `hermes_review.key_usage_before_usd`. Finish reads it again and books after minus before. A fallback attempt starts at the primary attempt's last reading.
- This is valid because `REVIEWER_MAX_CONCURRENCY` is 1. Finish polls the after-read once a second, for at most 6 s in all (3 s per request), until the usage changes, because OpenRouter's usage can trail the run. The n8n finish node allows 30 s, and Telegram can use 15 s of it. A run that reported no tokens is read too and books at least the full reservation (round 5). Round 7: so does any run that did not complete, unless the delta is trusted.
- Use a **dedicated reviewer key**, the same one as the reviewer profile's `OPENROUTER_API_KEY`. If the key also carries other traffic, the delta overcounts. That is the safe direction: the monthly cap is reached early, never late.
- **Fail closed.** The delta is not trusted when the key is missing, the before-read or the after-read fails, the delta is negative, or the usage never moves for a run that reported tokens. Then the attempt books max(Hermes estimate, token estimate, full reservation), with one exception (round 7): a **completed** run (`ok`, `terminal`, no error, output tokens above 0) on a **configured** key books max(Hermes estimate, token estimate). Its tokens are Hermes's final count, and the meter books at the next before-read anything the key shows beyond them. With no key there is no meter, so every run books at least the full reservation. A zero token estimate (a zero price) counts as none. Jobs sets the status fields itself and drops any the caller sends.
- Fixture: `tests/fixtures/reviewer/openrouter_key_response.json` is the example reply from https://openrouter.ai/docs/api/api-reference/api-keys/get-current-key, copied verbatim and labelled with its source. It is the docs' example, not a recorded live call. E-check: one live run must move `data.usage` and book an `openrouter` basis.

## Receipts and attempts (round 4)

- **Signed receipt.** Every `/review` reply to a ticket whose signature verified carries `receipt`: base64url of the canonical JSON reply plus the ticket's `signal_id`, `claim_id`, `attempt`, `attempt_id` and the HTTP status, then an HMAC-SHA256 with `JARVISE_HERMES_REVIEW_TICKET_KEY` under its own domain (a ticket cannot pass as a receipt). n8n relays it as an opaque string, so -0.0 and large integers survive. Code: `src/jarvise_intel/receipt.py`.
- **Finish** reads `raw`, `model`, `usage`, `error` and `terminal` from the receipt only. A finish with no valid receipt, a receipt for another claim, or a non-200 receipt is rejected and changes nothing; the claim then expires with its reservation spent. A receipt for an attempt that is not the open one (for example a late primary `cost_cap` after the fallback was armed) is rejected as `stale_attempt` and cannot close the open attempt.
- **Release** names `attempt` (`primary` or `fallback`; the receipt wins when present). A release for an attempt that is not open is rejected. Only a receipt with status 429 and error `busy` refunds. A relayed 429 busy without a receipt is spent. A busy **fallback** refunds only the fallback reservation, keeps the primary's settled cost, and ends the card `released`: it is never requeued, so the primary cannot run a second time (D3, no third try).
- **Fallback only after a finished, retryable primary.** Finish arms the fallback only when the receipt says `terminal` (Hermes reported the run in a finished state) and the error is one of `incomplete_run`, `provider_mismatch`, `model_mismatch`, `output_too_large`, or there was no error and the output did not parse. `ticket_store`, `ticket_key`, `model`, `disabled`, `profile_or_key`, `token_reuse`, `unknown_run` (stop unverified, may still be running), `transport`, `auth_error`, `provider_error`, `malformed_response` and `cost_cap` end the card with one reservation spent.
- **Failed runs keep their usage.** A refused or unfinished run returns the usage and session estimate Hermes reported with the error, the per-run token cap applies to it, and jobs books max(OpenRouter delta, Hermes estimate, token estimate) as for a success. A missing stored bundle books at least the reservation; it never refunds.
- **Token cap alert.** A run past its signed token cap whose dollars stay under the reservation still sends the owner one `LLM token cap hit` message.
- **Output size.** A completed output longer than 16,384 characters is refused as `output_too_large` with its usage, so the receipt stays under `REVIEWER_JOBS_MAX_BODY_BYTES` (64 KiB).

### Ticket store (N2)

- The ticket is spent right after the signature check, before the bundle check and every other refusal. A ticket that got any reply cannot start a run later.
- The ticket carries `iat_ms`, and its lifetime is capped at `REVIEWER_CLAIM_TTL_S`, so a claim that expired at jobs (reservation spent) cannot still start a run.
- The store under `JARVISE_HERMES_STATE_DIR/review-tickets` records `.epoch` when it begins (hermes-ingest start, or first use). A ticket issued before the epoch is refused with `ticket_store`. A lost or replaced store therefore fails closed for one ticket lifetime instead of re-arming spent tickets. Markers are pruned 60 s after their ticket expired. Jobs and hermes-ingest share the VPS clock.
- After restoring `data/hermes/adapter` from a backup, delete `data/hermes/adapter/review-tickets/.epoch` before starting hermes-ingest (it is recreated at start), or keep the reviewer off for one `REVIEWER_CLAIM_TTL_S`.

## Per-run cap while a run is live (gap B)

- **The profile caps each run (F2).** `config/hermes/profiles/reviewer/config.yaml` sets `model.provider: reviewer-openrouter`, a named provider with `base_url: https://openrouter.ai/api/v1`, `key_env: OPENROUTER_API_KEY` and `extra_body.max_tokens: 11700` (round 9; 12627 in round 8, 16384 through round 7), plus `agent.max_turns: 1`. Hermes v0.23.4 source (`hermes-agent` tag v0.23.4, commit 8fc0374):
  - `/v1/runs` takes no `max_tokens`, and the explicit `provider: openrouter` Jarvise sends resolves no `request_overrides` (`gateway/platforms/api_server.py:268-282`). So the cap cannot ride on the request.
  - A named provider's `extra_body` becomes the profile runtime's `request_overrides` (`hermes_cli/runtime_provider_custom.py:721-742`; `gateway/run.py:2291-2303` passes it to the agent).
  - The explicit-provider override copies only `api_key, base_url, provider, api_mode, command, args, credential_pool` (`api_server.py:243-244`), so `request_overrides` survives, and `agent/transports/chat_completions.py:683-687` merges `extra_body` into the request body.
  - `agent.max_turns` becomes the run's `max_iterations` (`gateway/run.py:1597-1614`, `api_server.py:2222`). That is one turn, not one call (round 6, below).
  - Rest of the chain at the tag: `agent/agent_init.py:2142` stores `request_overrides` on the agent; `agent/chat_completion_helpers.py:1509` reads them through `agent/fast_mode.py:77` and `:1517-1518` hands them to `_build_chat_completions_kwargs` (`:1433`; `build_kwargs(... request_overrides=...)` at `:1460`); `agent/transports/chat_completions.py:583` takes the provider-profile path and `:683-687` merges `extra_body` into `api_kwargs["extra_body"]`. The OpenAI SDK the tag pins (`openai==2.54.0`, `pyproject.toml:40`) merges `extra_body` into the JSON body (`openai/_base_client.py:2104` sets `extra_json`, `:539` merges it), so `max_tokens` is a top-level body field on the wire.
- **Round 6: every paid call, counted on a real gateway.** `scripts/hermes-reviewer-cap-probe.py --hermes-src <v0.23.4 checkout>` lays out `HERMES_HOME` like the container (default profile plus `profiles/reviewer` installed by the real installer), starts `python -m gateway.run` with an allowlisted environment (`PATH`, `LANG`, `LC_ALL`, `TZ`, `PYTHONDONTWRITEBYTECODE`, plus a temp `HOME`/`HERMES_HOME`; no box secret reaches it), posts the exact hermes-ingest body to `/p/reviewer/v1/runs`, and records every request a fake 127.0.0.1 upstream receives. Evidence: `docs/ops/evidence/hermes-cap-probe-v0.23.4.json` (commit 8fc0374, openai 2.54.0). Run it locally only, never on the VPS.

| Scenario | Paid calls (POST) | Each carries `max_tokens: 16384` |
|---|---|---|
| normal stop | 1 | yes |
| `length` every time (continuation) | 2 | yes |
| first call 5xx (stream, then non-stream retry) | 2 | yes |
| every call 5xx | 2 | yes |
| every call 429 | 1 | yes |
| stream dropped once / every time | 2 / 2 | yes |
| empty reply, zero tokens | 1 | yes |

  - So **one run is not always one paid call**: a run makes at most **2** main calls in these single-fault scenarios, each capped, and no other call (round 7: at most **3** with combined faults, below). The round-5 profile also made a paid `openai/gpt-6.2-sol` `session_title` call (`max_tokens: 512`, outside the cap) on every run, and 26 main calls when every call got 5xx (`agent.api_max_retries` 3 plus `auto_recovery_cycles` 5). Evidence: `docs/ops/evidence/hermes-cap-probe-v0.23.4-round5-profile.json`. The profile now sets `agent.api_max_retries: 1` and `agent.auto_recovery_cycles: 0`, sets `auxiliary.free_only: true`, and turns `auxiliary.title_generation` and `auxiliary.background_review` off. `profile_problems` refuses the profile when any of these drift, and hermes-ingest checks the mounted profile before each run (`profile_or_key`).
  - **Gate:** run the probe and see `PASS` before `REVIEWER_ENABLED=1`, and again after any Hermes or profile change.

### Worst case per run

Round 9 status: **probe PASS, 1.7% headroom.** A run makes at most 3 paid calls, each capped at 11,700 output tokens, over a body of at most 32 KiB. Pricing every later call as resending every earlier answer, the worst case is 0.98289 USD, inside the 1 USD reserve (below). Round 8 had 12,627 tokens and 0.99999 USD, which assumed one resent answer; with call 3 resending both it would be 1.0315575 USD.

- **Probed on the production image and with combined faults.** `scripts/hermes-reviewer-cap-probe.py --rootfs <dir>` runs the gateway from `nousresearch/hermes-agent@sha256:3bc37fd8…4ad9` (the `Dockerfile.hermes` FROM digest) with the jarvise layers applied, as the image runs it (`hermes gateway run`, `HERMES_HOME=/opt/data`), in an unprivileged user, mount and pid namespace. `--hermes-src` still runs the v0.23.4 source. Scenarios now include two faults in one run, a call that hangs past the 60 s ingest deadline, reasoning tokens, a reasoning-only length stop, a 32 KiB bundle (64 KiB through round 7) and a 64K context window. `--sweep a,b,... --depth N` runs every fault sequence. Evidence: `docs/ops/evidence/hermes-cap-probe-v0.23.4-image.json` (image), `hermes-cap-probe-v0.23.4.json` (source), `hermes-cap-probe-v0.23.4-image-sweep.json` (all 125 sequences of 5xx, dropped connection, length, 429 and empty, depth 3, on the image), `hermes-cap-probe-v0.23.4-image-round6-profile.json` (the round-6 profile on the image). Round 8 and round 9 reran the image, the source and the sweep on their profiles; every report carries its `profile_sha256`. A sweep shard outside 0..N-1 is refused and a report with no case fails (r8 LOW 5).
- **The round-6 profile made 3 calls** on the image: a 5xx on the streamed call was re-sent once without streaming, then a length stop added a call (`e500_then_length`). The profile now sets `model.streaming: false` (`agent/agent_init.py:1117-1121`), and `profile_problems` refuses streaming on. That fixes the 5xx path: every 5xx, 429, drop and hang sequence now makes 1 call, and length then a fault makes 2.
- **Length, then an empty summary, makes 3 calls (round 7 finding; round 8 bounds it).** With `max_turns: 1` a length stop ends the turn without an answer, so Hermes asks for a summary once the iteration budget is spent (`agent/turn_finalizer.py:131-164`) and retries an empty summary once (`agent/chat_completion_helpers.py:2237-2250`). On the image: `length_then_empty`, `reasoning_cut` (the reasoning used the whole budget, twice), and the 5 sweep sequences `length,empty,{e500,drop,length,e429,empty}`. No sequence made 4: the last answer repeats, and no run asked for a 4th. Every call carried the profile cap (16,384 in round 7, 12,627 in round 8, 11,700 in round 9). Hermes v0.23.4 has no profile setting that turns the summary or its retry off, and `hermes-egress` is a CONNECT proxy that cannot count model calls per run. Round 8 counts 3 calls in the bound (`REVIEWER_MAX_MODEL_CALLS_PER_RUN = 3`), so these scenarios now pass the probe; a 4th call would still fail it.
- **Round 9: a full-cap first answer is resent.** The probe's `full` answer is a length stop with `max_tokens` bytes of text and `max_tokens` output tokens. `full_stop` (a full-cap completed answer) makes 1 call, `full_length` 2 and `full_length_then_empty` 3, all on the 32 KiB bundle. Calls 2 and 3 carry the first answer again: on the image 15,047 and 15,047 message bytes beyond the input against 2,908 for call 1 (source: 15,351 and 15,351 against 3,212), so a later call's input is the body, the overhead and the earlier answers. Call 3 only follows an empty call 2, so it never carried two full answers, but the bound prices that case anyway. The `resend_within_envelope` check fails a call n (from 0) whose messages pass the input plus `O` plus n caps.
- **Round 7 3-call worst case: 1.4336 USD** at a 64 KiB body and 16,384 output tokens, over the 1 USD reserve. Round 7 had no code guard for it (r7 HIGH 1); round 8 prices 3 calls in `worst_case_fits`, so a profile or body whose 3-call worst case is above the reserve claims nothing.
- **Options (owner chose (c) on 2026-12-15 16:41 ICT):** (a) raise the `REVIEWER_MAX_COST_PER_RUN_USD` default to 1.5 USD and the bound to 3 calls (with every run at the worst case, 45 USD then holds 31 runs and 50 USD holds 34); (b) lower `extra_body.max_tokens` to at most 7,712 so 3 calls fit 1 USD at a 64 KiB body (reasoning-heavy reviews may hit length more often); (c) lower `REVIEWER_MAX_BODY_BYTES` and the cap together (for example 32 KiB and 12,627); (d) patch the image so the empty summary is not retried (2 calls), which also changes every other profile the hermes container serves; (e) keep the reviewer off.
- **Reasoning tokens count inside `max_tokens`.** OpenRouter's Chat Completions docs: reasoning tokens count against `max_tokens` on most providers and are billed as output tokens. The probe's `reasoning` run reports 900 output tokens with 800 reasoning tokens inside them, and Jarvise prices every output token at the output price. A provider that bills reasoning outside the cap would show as a key delta above the reservation: the overrun alert fires, and the dedicated key's credit limit is the backstop.
- **A hang is one call.** The ingest stops the run at `REVIEWER_TIMEOUT_S` (60 s); Hermes reports `cancelled` and makes no further call (`hang`, `hang_all`).
- **A 64K context window is the smallest Hermes accepts**, and a 64 KiB bundle (round 7; now 32 KiB) fits it without compression (`big_small_context`: 1 call). The prompt overhead stayed at about 3.5 KB with a 64 KiB bundle, under `O`.

Round 9 bound. Inputs: `C` = 3 paid calls per run (`REVIEWER_MAX_MODEL_CALLS_PER_RUN`); `K` = 11,700 output tokens per call (`extra_body.max_tokens`, `REVIEWER_OUTPUT_TOKEN_CAP`); `B` = `REVIEWER_MAX_BODY_BYTES` = 32,768 (hermes-ingest refuses a larger request); `O` = 16,384 bytes of prompt overhead (the probe saw 3,041 bytes of messages for a 6-byte input, and `O` is five times that). Every byte counts as one token, because a token is at least one byte. Call n may resend all n − 1 earlier answers, so the resent output is C·(C − 1)/2·K (call 2 resends one, call 3 resends two). Prices are the higher of primary and fallback: gpt-6.2-sol at 2.50 USD in and 15.00 USD out per 1M (`REVIEWER_PRICE_GPT62_*`). gpt-6.1-sol is 1.25 / 10.00.

- Input tokens ≤ C·(B + O) + C·(C − 1)/2·K = 3 · (32,768 + 16,384) + 3 · 11,700 = 182,556, which is 0.45639 USD.
- Output tokens ≤ C·K = 3 · 11,700 = 35,100, which is 0.5265 USD.
- **Worst case: 0.98289 USD per run, 0.01711 USD (1.7%) under the 1 USD `REVIEWER_MAX_COST_PER_RUN_USD` reserve** (3 calls). At gpt-6.1-sol prices it is 0.579195 USD. With one resent answer only (the round-8 model) it would be 0.95364 USD. The largest cap that fits 1 USD with both answers resent is 12,025 (52.5e-6 · K ≤ 1 − 0.36864 = 0.63136); 11,700 leaves 325 tokens per call. Round 8 was 0.99999 USD (12,627, one resend); round 6 was 0.94208 USD (2 calls, 64 KiB, 16,384).
- At a 1 USD reserve the largest body is (1 − 0.5265 − 3 · 11,700 · 2.5e-6) / (3 · 2.5e-6) − 16,384 = 35,049 bytes. `REVIEWER_MAX_BODY_BYTES` is bounded to 1,024..32,768; a larger value falls back to the 32,768 default. Real review bundles are under 3 KB (the fixtures' largest is 2,912 bytes).
- `hermes_profile.worst_case_run_usd` computes this. Jobs prepare is a no-op (log `reviewer worst case over reserve`) when the worst case at the configured `REVIEWER_PRICE_*` of both models is above `REVIEWER_MAX_COST_PER_RUN_USD`. So raising a price or lowering the reserve stops new claims instead of under-reserving. Prices stay env-configurable within the catalog bounds, and the defaults are the list prices above. `LLM_BUDGET_CAP_USD_MO` (45 from round 7, was 50) and its alert (40) are unchanged otherwise.
- Jarvise still enforces the signed ticket `max_tokens` after the run: a result past it is dropped as `cost_cap`, the real cost is booked, the owner is alerted, and no fallback is armed. Round 9 (r8 MED 3): the ticket carries the run's token envelope, 182,556 + 35,100 = 217,656 tokens (`spend.run_token_cap`, from `worst_case_run_tokens`), not the 66,666 tokens 1 USD buys at the output price, which dropped valid 2- and 3-call answers as `cost_cap` with a false breach alert. A price whose worst case passes the reserve gets no ticket. An unfinished run past the cap keeps its category in the signed receipt (`unfinished`), so it books at least the reservation (r8 MED 2). `REVIEWER_TIMEOUT_S` (default 60 s) and stop-and-verify bound the wall time.
- **Keep the dedicated reviewer OpenRouter key with a credit limit** as the monthly backstop. That key is the reviewer profile's `OPENROUTER_API_KEY` and jobs' `JARVISE_REVIEWER_OPENROUTER_KEY` (same value; set by the owner and checked to match by J.A.R.V.I.S.E on 2026-12-14). OpenRouter refuses requests on that key once its limit is reached. Keep the limit at or below `LLM_BUDGET_CAP_USD_MO` (default 45 USD).

## Round 5 (owner OK 2026-12-14 23:27 ICT)

### Contract 2 and deploy order (item 5)

- Jobs serves the reviewer only on `/jobs/hermes-review/v2/{prepare,finish,release}` and hermes-ingest only on `/v2/review`. The old paths answer **410 `contract`** and read, spend and settle nothing. A contract-1 build has no `/v2` path and answers 404. So any partial deploy fails closed: the claim expires spent, no extra fallback is armed, nothing is settled from relayed fields. New hermes-ingest also refuses contract-1 tickets (no `iat_ms`) with 401.
- **Deploy order:** (1) deactivate the n8n workflow **Jarvise Hermes reviewer**; (2) set `REVIEWER_ENABLED=0` and clear open claims: wait one `REVIEWER_CLAIM_TTL_S` (default 600 s) so every `claimed` row expires, and check none is left; (3) deploy jobs, hermes-ingest and the n8n workflow together (same commit); (4) set `REVIEWER_ENABLED=1` and activate the workflow last. Superseded by the round 6 deploy order below.
- **Rotate keys only with the reviewer off.** That covers `JARVISE_HERMES_REVIEW_TICKET_KEY` (a rotation makes every open ticket and receipt unreadable, so those claims expire spent), `JARVISE_HERMES_REVIEW_TOKEN` and the reviewer OpenRouter key (a key change mid-run breaks the key-usage delta). Use the same order as a deploy.

### Claims closed without a signed result (item 2, F6, F8)

- A release with no receipt (n8n timeout or reset) no longer closes the claim. hermes-ingest may never have seen the ticket, and the ticket lifetime is at most the claim TTL, so the reservation stays open until the claim expires and any run the ticket starts settles against it.
- A claim closed without the run's signed result (expiry, or a signed non-busy release) records its provisional cost in `delivery` as `provisional:<micro-USD>`. A late signed receipt for that same attempt books the real cost upward once (`delivery` becomes `reconciled`) and sends the overrun alert when it passes the reservation. The cost never goes down. A replay books nothing more.

### Key usage (item 3, F1, F5)

- The key delta is read for every run, including one with no reported tokens (unknown_run, transport, a lost poll). Movement on such a run is marked `no_tokens`: jobs books the larger of the delta and the full reservation.
- `REVIEWER_MAX_CONCURRENCY` is pinned to 1 (any other value falls back to 1), because the delta is one run's cost only when runs do not overlap.
- The key delta is booked but does not drop a valid review: `_over_cap` judges the run by its own reported and token cost. A delta past the reservation still raises the overrun alert.
- **Key-limit reset.** Jobs reads `data.usage` from `GET /api/v1/key`. In OpenRouter's documented reply that is the key's running total, beside separate `usage_daily` / `usage_weekly` / `usage_monthly` and a `limit_reset` interval that refills `limit_remaining`. So a limit reset does not move `usage` backwards, but it does re-open spend up to the limit each interval. Set `limit_reset` to `monthly` (or none) with the limit at or below `LLM_BUDGET_CAP_USD_MO`. This is from the docs example (tests/fixtures/reviewer/openrouter_key_response.json), not a live call.

### Receipt size (item 4)

- The receipt is bounded in bytes. Above 48 KiB hermes-ingest re-signs it as an accounting-only reply (no output; usage, run_id and terminal kept; a completed run becomes `output_too_large`), so the finish body stays under the 64 KiB jobs limit. 16,384 emoji (under the character cap) used to make an 87,978-byte receipt.

### Refusals before Hermes (decision c, item 6)

- A signed 200 receipt with `profile_or_key`, `token_reuse`, `model` or `ticket_store` proves hermes-ingest spent the ticket and never called Hermes. Jobs refunds the reservation, ends the card `released` (no requeue), and sends one owner message per error per UTC month ("LLM reviewer setup alert"). The once-marker is a row in `hermes_review_budget_alert` keyed `refusal:<error>:<YYYY-MM>` (no schema change). No pause after N refusals is implemented; a misconfigured ingest now books 0 USD per card instead of 1 USD. (Round 6: `ticket_store` left this list and stays spent; `bundle_size` joined it.)
- `ticket_bundle` (401) is not on that list. A bundle that does not match its ticket stays spent.

### Small fixes (item 7)

- F9: the token-cap alert also fires when a `cost_cap` result settles an expired claim or a claim whose bundle is missing.
- A receipt signature must be 64 lowercase hex characters before `compare_digest` (a non-ASCII signature raised `TypeError`).

## Round 6 (owner OK 2026-12-15 10:49 ICT)

### Refusals and the ticket store

- `ticket_store` is no longer refunded. hermes-ingest answers it after the ticket's signature check, and a run may already have started, so the card settles spent like any no-result run (the reservation, unless the key delta or tokens prove more) and the owner hears once per error per UTC month ("LLM reviewer setup alert ... kept as spent").
- The refunded pre-Hermes list is now `profile_or_key`, `token_reuse`, `model` and `bundle_size`. `profile_or_key` now also covers a served profile that fails `profile_problems`. `bundle_size` is a re-serialized bundle above `REVIEWER_MAX_BODY_BYTES`.
- A setup alert whose delivery failed (Telegram gave no message id) is retried by the next card with that error. An uncertain delivery is not retried. The alert policy itself is unchanged: once per error per month. The once-per-card option is still the owner's choice.

### Settling a run to its real cost

- When a run ends, jobs books cost = max(Hermes-reported dollars, the token estimate, the trusted key delta) and releases the rest of the reservation. The token estimate prices the run's own returned input and output tokens at `REVIEWER_PRICE_*`, never the reservation. When the key delta cannot be read or trusted (a failed read, a negative or flat delta), the token estimate stands in for a completed run only. Round 7: a run that did not complete (unknown, incomplete, transport, refused, no output tokens), a zero estimate, and any run with no key configured book at least the full reservation.
- Tested: 210 normal runs in a month (6,000 in and 1,700 out tokens, 0.0405 USD each) settle to 8.505 USD. Every run is claimed under a 45 USD cap, with a key whose reads work or all fail (`tests/review/test_r6_monthly_runs.py`). With no key configured each run books 1 USD (round 7).
- **Reserve.** `REVIEWER_MAX_COST_PER_RUN_USD` stays 1 USD. The proven worst case is 0.98289 USD (round 9: 3 calls, answers resent, see "Worst case per run"). It covers the fallback, because the reserve is checked against the higher of the gpt-6.2-sol and gpt-6.1-sol prices. The probe shows up to 3 paid calls in a run, not 1, so the reserve was not lowered toward 0.42 or 0.20. A lower reserve needs a smaller `REVIEWER_MAX_BODY_BYTES` or output cap, and jobs refuses to claim until the worst case fits it.
- **In flight vs the month cap.** Claims are serialized (below), so at most one 1 USD reservation is open at a time, and the cap fills by settled cost. With every run at the worst case, 45 USD holds 45 runs and 50 USD holds 50 (a claim needs the 1 USD reservation to fit under the cap on top of the settled cost: n · 0.98289 + 1 ≤ 45 gives n ≤ 44, so runs 0 to 44; for 50 USD n ≤ 49). With normal runs (about 0.04 USD), 45 USD holds about 1,100. `LLM_BUDGET_CAP_USD_MO` defaults to 45 USD (the owner's round-7 decision; it was 50) and the alert stays 40. Budget-exhausted behaviour is unchanged.

### Late results and late billing

- A provisionally closed attempt (`provisional:<micro-USD>`) is reconciled only by a signed **200** that carries usage (tokens or a dollar cost). A 5xx or empty receipt no longer uses up the one-time reconcile. The late path, through finish or release, now sends the overrun alert, or the token-cap alert for a `cost_cap` result under the reservation.
- **One claim at a time.** Prepare claims nothing while any claim is open, so each OpenRouter key-usage window belongs to one run.
- **Meter.** The row `meter:openrouter_key` in `hermes_review_budget_alert` (no schema change) keeps the key total at the last before-read and the sum of booked reviewer costs at that moment. At each new before-read, any key movement beyond what was booked since is booked on the new claim. That covers billing that landed after a run's after-read, a claim closed without a read, and a late reconcile that read no delta. A provisional reservation above the real cost is neither refunded nor booked twice. The amount can land on the next card rather than on the run that caused it. The month total is right.

### Runbook changes

- **Deploy order (replaces round 5; replaced by round 7, below):**
  1. Set `REVIEWER_ENABLED=0` and `HERMES_REVIEWER_ENABLED=0` and recreate `jobs` and `hermes-ingest`. **Leave the n8n workflow active**: with the reviewer off, each prepare tick expires claims past `REVIEWER_CLAIM_TTL_S` and claims nothing. Wait one TTL (default 600 s) and check that `SELECT COUNT(*) FROM hermes_review WHERE status = 'claimed'` is 0. Then deactivate the workflow.
  2. On a dev machine, never the VPS: run the cap probe on the deploy commit and see `PASS` (**gate**).
  3. Rebuild and recreate `hermes` (its init installs the profile and the gateway reloads it), then `hermes-ingest`, then `jobs`, all from the same commit (step 3 of "Deploy / runbook"). Verify the profile:
     - `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes exec -T hermes-ingest python -c "from pathlib import Path; from jarvise_intel.hermes_profile import load_profile_config, profile_problems; print(profile_problems(load_profile_config(Path('/config/hermes/profiles/reviewer/config.yaml'))))"` prints `[]`.
     - `sha256sum config/hermes/profiles/reviewer/config.yaml` on the checkout equals `docker compose ... --profile hermes exec -T hermes sha256sum /opt/data/profiles/reviewer/config.yaml`.
  4. Smoke check (expect **401**: a contract-2 ingest with no token; **404** means an old ingest, so stop. With an old ingest every card would wait out its TTL and spend 1 USD with no owner message, LOW 9):

     ```bash
     docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes exec -T hermes-ingest python -c "import urllib.request as u, urllib.error as e
     try: u.urlopen(u.Request('http://127.0.0.1:8092/v2/review', data=b'{}', method='POST'))
     except e.HTTPError as x: print(x.code)"
     ```

  5. Re-render and import the n8n workflow, set `REVIEWER_ENABLED=1` and `HERMES_REVIEWER_ENABLED=1`, recreate `jobs` and `hermes-ingest`, and activate the workflow last.
- Rotate keys with the same order.

## Round 7 (owner OK 2026-12-15 13:34 ICT)

### Served profile (HIGH 1)

- hermes-ingest now reads the file Hermes serves, not a copy from the image. Compose bind-mounts `./data/hermes/gateway/profiles/reviewer/config.yaml` (the host path of `/opt/data/profiles/reviewer/config.yaml` in hermes) read-only at `/served/hermes-reviewer/config.yaml`, with `create_host_path: false`, and sets `JARVISE_HERMES_REVIEW_PROFILE_CONFIG` to it. An unset path refuses every run.
- `hermes_profile.served_profile_problems` opens it with `O_NOFOLLOW`, refuses a non-regular file, refuses a stale bind (`st_nlink` 0: the installer `os.replace`s the file at hermes init, and a single-file bind then keeps the old inode), reads at most 1 MiB, and requires the sha256 to equal `REVIEWER_PROFILE_SHA256`, the bytes the cap probe ran, before `profile_problems`. So recreating only hermes-ingest while hermes still serves the round-5 or round-6 profile fails closed (`profile_or_key`, refunded).
- **After every hermes recreate, recreate hermes-ingest too** (the bind follows the old inode until then; the self-check below shows `served_profile_stale_mount`). Round 8 (r7 LOW 6): a hermes restart with unchanged profile bytes no longer replaces the file, so the bind stays live; a changed profile still needs the hermes-ingest recreate.

### Month cap (owner 2026-12-15 15:31 ICT)

- `LLM_BUDGET_CAP_USD_MO` default is now **45 USD** (was 50). The alert stays at 40 USD (policy b, once per month), the reserve stays 1 USD, and an exhausted budget behaves as before: prepare claims nothing and alerts. A VPS `.env` that sets the cap explicitly keeps its own value.

### Admission and settle (MED 2, MED 4, LOW 8, LOW 10, LOW 12)

- Prepare reads the key and books late billing (the meter gap) inside the admission transaction, **before** the month-cap check. Spent 43.84 + 0.40 late + 1 reserve = 45.24 refuses at a 45 USD cap. A refused claim leaves the meter alone, and an idle tick reads nothing.
- A run that did not complete, a zero estimate, and any run with no key configured book at least the reservation.
- Fallback arming checks the worst case again (LOW 8). The ticket dies at the millisecond jobs expires the claim (LOW 10). A worst-case refusal still expires old claims and sends one setup alert per month (LOW 12).

### Runbook (replaces the round-6 deploy order)

Do not enable unless the cap probe passes on the deploy commit (round 8: it passes with 3 calls in the bound, see "Worst case per run").

1. **Jobs first.** Build and recreate `jobs` from the deploy commit (round 9 or later) with `REVIEWER_ENABLED=0`. Check `docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs python -m jarvise_review.selfcheck` prints `"round": 9`. A jobs from round 7 on expires claims while the reviewer is off (a round-5 jobs returns first, so the drain never reaches 0), and only round 9 has the round-8 settle and key-read fixes and the round-9 ticket cap, so any other round is the wrong build.
2. **Drain.** **Leave the n8n workflow active**: each prepare tick expires claims past `REVIEWER_CLAIM_TTL_S` and claims nothing. Wait one TTL (default 600 s), check `SELECT COUNT(*) FROM hermes_review WHERE status = 'claimed'` is 0, then deactivate the workflow.
3. **Gate.** On a dev machine, never the VPS: run the cap probe on the deploy commit against the source and the image (`--rootfs`), see `PASS`, and check its `profile_sha256` equals `REVIEWER_PROFILE_SHA256` (**gate**).
4. Rebuild and recreate `hermes` (its init installs the profile), **then always recreate `hermes-ingest`**, with `HERMES_REVIEWER_ENABLED=0`. Then check the file Hermes itself serves: `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes exec -T hermes sha256sum /opt/data/profiles/reviewer/config.yaml` must print `REVIEWER_PROFILE_SHA256` (r7 LOW 4: the ingest check reads one file and cannot see a swap of the whole `profiles/reviewer` directory, so this is the out-of-band check).
5. **Ingest self-check.** `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes exec -T hermes-ingest python -m jarvise_intel.review_selfcheck` must exit 0 and print `"round": 9` and `"problems": []`. A round-7 or round-8 ingest prints an older round, and a round-5 or round-6 ingest has no such module (exit 1), which is how the smoke tells them apart: both answer 401 on `/v2/review`.
6. Smoke check: `/v2/review` with no token answers **401** (command in the round-6 section).
7. **Enable last.** Re-render and import the n8n workflow, set `REVIEWER_ENABLED=1` and `HERMES_REVIEWER_ENABLED=1`, recreate `jobs` and `hermes-ingest`, run step 5 again, and activate the workflow.

## Round 8 (owner OK 2026-12-15 16:41 ICT)

- **Worst case (HIGH, owner option (c)).** `REVIEWER_MAX_MODEL_CALLS_PER_RUN = 3`, `extra_body.max_tokens: 12627`, `REVIEWER_MAX_BODY_BYTES` at most 32,768: 0.99999 USD per run, inside the 1 USD reserve (arithmetic in "Worst case per run"). `worst_case_fits` prices 3 calls, so a profile or body whose 3-call worst case is above the reserve claims nothing. The cap probe passes on the image, the source and the 125-sequence sweep, `length_then_empty` and `reasoning_cut` included. Reserve 1 USD, cap 45 USD and alert 40 USD are unchanged.
- **Unfinished runs (MED).** An `unknown_run`, `incomplete_run`, `transport` or `timeout` result with a positive key delta books the larger of the reservation, the delta and the token estimate. The delta can trail late billing, so it no longer releases the reservation.
- **Key read race (r7 LOW 3).** Prepare records the meter and the booked totals before it reads the key and claims only if they are unchanged after; otherwise it claims nothing that tick.
- **Directory swap (r7 LOW 4, partial).** The ingest check stays a single-file check: mounting the whole profile directory would show hermes-ingest the reviewer `.env`. Runbook step 4 compares the sha256 of the file Hermes serves with the pin.
- **Restart (r7 LOW 6).** The installer leaves an unchanged profile file in place (same inode), so a hermes restart keeps the hermes-ingest bind live.
- **Probe (r7 LOW 5, LOW 7).** A probe case with no upstream call fails, and every report (sweep included) carries its `profile_sha256`.

## Round 9 (owner OK 2026-12-15 19:36 ICT)

- **Build round (r8 MED 1).** `REVIEWER_ROUND` is 9, and both self-checks print `"round": 9`. Runbook steps 1 and 5 check it, so a round-7 or round-8 build is caught at cutover.
- **Unfinished cost_cap (r8 MED 2).** hermes-ingest keeps an unfinished run's category in the receipt's `unfinished` field when it relabels the run `cost_cap`. Jobs books such a run at least the 1 USD reservation (it was 0.389405 USD in Codex's mock). A finished run past the cap still books its real cost. `cost_cap` alone is not an unfinished category.
- **Ticket token cap (r8 MED 3).** The ticket carries the 3-call envelope (217,656 tokens), so a valid long answer is not dropped. See "Worst case per run".
- **Output cap (r8 LOW 4).** `max_tokens` 11,700, priced with every earlier answer resent: 0.98289 USD per run, 1.7% under the reserve. The probe adds full-cap answers (`full_stop`, `full_length`, `full_length_then_empty`) and checks each call's resend. New pin `REVIEWER_PROFILE_SHA256`.
- **Probe and runbook (r8 LOW 5, LOW 6).** An empty or out-of-range sweep shard fails. The month-cap run counts are 45 and 50.
- Reserve 1 USD, cap 45 USD and alert 40 USD are unchanged.

## Schema 56 → 57 (owner-approved 2026-12-14 22:27 ICT)

Migration 57 (`_migrate_hermes_review` in `src/jarvise_ingest/db.py`) is additive and idempotent: two `CREATE TABLE IF NOT EXISTS` (`hermes_review`, `hermes_review_budget_alert`), no `ALTER`, no data writes. Re-running it changes nothing.

Deploy order:

1. **Backup first.** Stop the reviewer (n8n workflow inactive, `HERMES_REVIEWER_ENABLED` unset or 0). Run `bash infra/backup/backup.sh` and `bash infra/backup/restore.sh --from /opt/jarvise/backups/$(date -u +%F) --verify`. Note the backup directory.
2. Rebuild and recreate together every service that opens `data/analytics/jarvise.db` (jobs and the other DB users in the prod compose), so no v56 build writes beside a v57 build. The first v57 open migrates. Confirm `PRAGMA user_version` is 57 and both tables exist before step 3.
3. Deploy hermes-ingest, jobs and the re-rendered n8n workflow in the same window: jobs rejects a finish without a receipt, and only the new hermes-ingest signs one. Enable the reviewer last.

Rollback:

- **Code only, keep the data (preferred).** Revert to the v56 image and set `PRAGMA user_version = 56` on `jarvise.db` with the services stopped. The two new tables stay and v56 code ignores them. Without that pragma, v56 commands that check `user_version != SCHEMA_VERSION` exit (`src/jarvise/cli.py` strict checks, `admin_partner_api.py`, `partner_reset.py`). A later v57 deploy re-runs migration 57 as a no-op.
- **Full restore.** `bash infra/backup/restore.sh --from <step 1 dir> --sqlite` with the services stopped. This loses every write after the backup, so use it only when the migration itself failed.

## Deploy / runbook (owner OK required)

An agent does not run this section. It writes secrets and restarts services on the VPS. `JARVISE_LIVE_TRADING` stays off. Do not print a token or a key. Report each name as set or empty.

Recreate outside the E4 blackout: 08:13–08:21 Asia/Bangkok, and minutes :18–:26 of hours 00, 04, 08, 12, 16, and 20.

1. Write `/opt/jarvise/data/hermes/gateway/profiles/reviewer/.env` (in the container, `/opt/data/profiles/reviewer/.env`, because `HERMES_HOME` is `/opt/data`). The file holds `API_SERVER_KEY` and `OPENROUTER_API_KEY`. The profile installer copies `config.yaml` and `SOUL.md` only and leaves an existing `.env` byte-for-byte. Mode `0600`. `API_SERVER_KEY` shorter than `REVIEWER_API_KEY_MIN_CHARS` (default 16) makes `/review` return `cannot_assess` and skip Hermes.

2. In `/opt/jarvise/.env`, set `JARVISE_HERMES_REVIEW_API_KEY` to the same value as that profile `API_SERVER_KEY`. Set `JARVISE_HERMES_REVIEW_TOKEN` to a new inbound token, at least 16 characters, and not the same value as `JARVISE_HERMES_INGEST_TOKEN`. Leave `JARVISE_HERMES_REVIEW_PROFILE` unset or set it to `reviewer`. An empty profile fail-closes. Do not send the adapter to plain `/v1/runs`.

3. From `/opt/jarvise`, with the prod overlay, name each service. Do not run a bare `docker compose --profile hermes up -d`. Do not `compose down -v` or prune volumes. GitHub Deploy rebuilds `jobs` and does not start the `hermes` profile, so after this change is on the checkout the owner recreates the named services:

```bash
cd /opt/jarvise
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes build hermes hermes-ingest
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes up -d hermes
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes up -d hermes-ingest
docker compose -f docker-compose.yml -f docker-compose.prod.yml build jobs
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d jobs
```

4. Render with `infra/docker/render-n8n-hermes-ingest.sh`. The environment must contain `JARVISE_HERMES_INGEST_TOKEN`, `JARVISE_JOBS_TOKEN`, and `JARVISE_HERMES_REVIEW_TOKEN`. The script refuses when any of them is unset, still the placeholder, or shorter than 16 characters. It does not print the values. The two digest files render to the same bytes as before this workflow existed. Only `jarvise-hermes-reviewer.json` receives the review token. `render-n8n-jobs-workflows.sh` skips that file, so a jobs-only render cannot import a half-filled copy. Import with the printed `docker exec` lines. Import leaves the workflow inactive.

5. Turn the dry-run on only with owner OK. Set `HERMES_REVIEWER_ENABLED=1` in `/opt/jarvise/.env` (catalog key `REVIEWER_ENABLED` on jobs; hermes-ingest has its own `HERMES_REVIEWER_ENABLED`, and unset, blank, or 0 stays off) and recreate `jobs` and `hermes-ingest`. Then activate `jrvsHermesReviewer1m` in the n8n UI. Until both switches are on, prepare is a no-op or `/review` returns `cannot_assess` without calling Hermes.

6. Owner OK, same deploy: set `JARVISE_HERMES_REVIEW_TICKET_KEY` to a new secret of at least `REVIEWER_TICKET_KEY_MIN_CHARS` (default 16) and put that same value on `jobs` and `hermes-ingest`. Do not print it. An empty or short key makes prepare a no-op and makes `/review` return `cannot_assess` without calling Hermes. The two model env names are `HERMES_REVIEWER_MODEL` and `HERMES_REVIEWER_FALLBACK_MODEL` on both services.

7. Owner OK, same deploy: set `JARVISE_REVIEWER_OPENROUTER_KEY` on `jobs` only, to a dedicated OpenRouter key (see N4 booked cost above). Do not print it. Empty makes every run book at least the full reservation (no meter can correct a token count later), so 45 USD holds about 45 runs a month. Compose has an empty default and no value is committed.

n8n cannot read the catalog or the hermes-ingest env. The cron is fixed at every minute. Prepare, both finish nodes, and both release nodes use 30000 ms, which covers the 15 s Telegram client on finish. Both `/review` nodes use 120000 ms: default `REVIEWER_TIMEOUT_S` of 60 s plus 60 s for gateway stop and readback. Raise those two node timeouts before raising `REVIEWER_TIMEOUT_S`. If n8n cuts the call, finish does not run. Both `/review` nodes use `neverError` and `fullResponse`, so every HTTP reply carries its `statusCode`. A non-200, or a call with no reply (n8n timeout, reset), calls `POST /jobs/hermes-review/v2/release` with `attempt`, `status_code`, `error` and the reply's `receipt`. Jobs refunds only a signed receipt for the open attempt with `429` and `busy`: hermes-ingest spends the ticket before it takes the one slot, so that reply proves no run started and none can start later. A busy primary leaves the card for a later tick until `REVIEWER_MAX_CLAIM_ATTEMPTS` (default 3). A busy fallback ends the card `released` with the primary's cost kept. Any other signed release may have started a run: the reservation is spent, the row is `cannot_assess`, and the card is not requeued (N1). A release with no receipt (no reply) closes nothing: the claim stays open until its TTL and is then spent (round 5, item 2). A claim that expires without that release keeps the reservation as spent and sends no owner message. `retryOnFail` stays off. The second `/review` node is the one fallback, and it uses the ticket finish returns with `retry_with`. Both finish nodes send only `signal_id`, `claim_id` and `receipt`.

### E1–E4

- E1. The hermes image build time is later than the merge time, and the container start time is later than the deploy time. Compare `docker inspect` times with the merge commit. Do not print env values.
- E2. The gateway log lists `reviewer` in `served_profiles`. `GET http://hermes:8642/p/reviewer/v1/toolsets` with the reviewer API key returns the pinned v0.23.4 shape `{"object":"list","platform":"api_server","data":[{"name","label","description","enabled","configured","tools"}]}`. Pass means no `data` entry has `enabled` true. An empty list is not that shape. Do not print the key. This request on the VPS is the live A1 and A6 evidence. The repo test only mirrors the profile config.
- E3. Three consecutive real reviewer comments reach the owner, and the Main cards are unchanged.
- E4. The recreate ran outside 08:13–08:21 Asia/Bangkok and outside minutes :18–:26 of hours 00, 04, 08, 12, 16, and 20.

The reviewer sends a separate owner message. The Main card is never blocked and is never edited.
