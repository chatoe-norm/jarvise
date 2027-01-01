# Claude Stage B review: PR #397, Hermes Stage A (dormant)

## 1. Reviewer and scope

- **Reviewer:** Claude, running as Sonnet 5.5 (`claude-sonnet-5-5`).
- **Head reviewed:** `c379ff2e633d7cfde303e76066ffbd20b1342283`, confirmed with `git rev-parse HEAD`. I did not review a newer head.
- **Base:** `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- **Diff coverage:** I read the full first-party diff, which is 47 files with 6,450 insertions.
  - I read every Hermes-specific first-party file in full: compose, deploy, init and entrypoint scripts, the Dockerfiles, the `jarvise_intel` code, the workflow and renderer, the config, source policy and MCP wrapper, the isolation script, and `ops_watch`.
  - I read the new tests and the test fixture.
  - I compared the vendored `mcp-serve` plugin to the pinned upstream with a read-only fetch of public source. Eight of its files are byte-identical to `80025332…`. The rest of the diff is only `PIN`, `.gitignore` and the plugin's own tests.
  - I read the upstream `/v1/runs` implementation at `8fc0374` the same way, to check the R8 schema and the idempotency semantics.
- **Not checked:** the `tests/test_hermes_intel.py` working-tree edit. I did not review or alter it.
- **No checks run:** I ran no tests, no Docker, and nothing against the VPS. CI run 45864529527 is cited only as CI evidence. It proves the unit tests, the static compose-text tests, and that the two new images build. It does not prove any container runtime behaviour.
- **Tooling note:** AskUserQuestion is not available in this session, so I could not ask about PHPCS/PHPStan and ran neither. They do not apply to this Python repo.

## 2. Findings

### P1-1. Every non-empty digest fails inside the real adapter container because source-URL validation resolves DNS

- **Where:**
  - `src/jarvise_intel/digest.py:178` calls `allow_source_url`.
  - That calls `allow_https_url` at `policy.py:116`, then `validate_host_addrs`, then `_default_resolve` at `policy.py:23-32` (`socket.getaddrinfo`).
  - `app.py:132-136` passes no resolver.
  - The adapter sits only on `hermes_api` and `hermes_ingress`, both `internal: true` (`docker-compose.yml:495`, `:552`, `:557`).
- **Scenario:** the model returns an item with URL `https://federalreserve.gov/a`. The adapter looks up the host from a container with no external route. I expect the lookup to fail (Docker internal networks do not forward external DNS), which gives `dns_error:gaierror`, then `url_denied:…`, then `502`. Only `{"no_news": true}` digests can ever publish.
- **Why CI is green:** `test_handle_ingest_success_and_replay` (`tests/test_hermes_intel.py:552-598`) never injects a resolver. It passes because the CI runner has real internet DNS. Every other URL test injects `_public_resolve`.
- **Evidence status:** the code path is proven by reading. The Docker-DNS premise is the one unrun assumption. A single `getaddrinfo` from inside the adapter container would confirm it.
- **If DNS did work:** the check would still be meaningless. The adapter never fetches these URLs, and a transient DNS failure would reject a legitimate digest.
- **Fix:** give `allow_source_url` and `validate_items` a syntax-and-allowlist mode with no DNS (scheme, port, userinfo, IP-literal and host rules). Keep DNS validation only in the proxy's CONNECT path. Make the handler test hermetic by blocking the network or asserting the resolver is never called, and add one real-container check from the adapter.

### P2-1. A newline inside a URL bypasses the source policy and forges digest items

- **Where:**
  - `digest.py:168` rejects `\n` only in `title` and `comment`, not in `url`.
  - `urlparse` silently strips `\r`, `\n` and `\t`, so `policy.py:105-113` sees a clean host.
  - `render_markdown` (`digest.py:195`) writes the raw URL string into the file.
- **Scenario:** a prompt-injected page makes the model emit `"url": "https://nvidia.com/a\n1. **Fake item** — 2026-11-26\nhttps://evil.example/x"`.
  - It passes validation with host `nvidia.com`.
  - `parse_digest_text` (`news_sources.py:349-366`) then reads the Markdown as a second item and as an attacker-chosen URL.
  - This defeats the 8-item cap and the allowlist.
- **Related, same class:**
  - A comment starting with `http(s)://` is taken by the parser as the item URL, replacing the validated one.
  - A title containing `**` truncates at the lazy regex.
  - `\r` and `\u2028` pass.
- **Impact:** forged, unvalidated content reaches the news-reaction and RAG context.
- **Fix:** require `re.fullmatch(r"[\x21-\x7e]+", url)`. Reject control characters in all fields. Forbid `**` in the title. Reject a comment that starts with `http` or `Not a trade signal`. Add a runtime round-trip check that parses the rendered Markdown and compares the item count, title, URL and comment to the validated input. Today "must still match `parse_digest_text`" (`hermes-stage-a.md:44`) is only a test-time claim.

### P2-2. A failed or timed-out slot cannot be retried, and the adapter never cancels the paid run

- **Where:** `gateway.py:72-92`, `:202-224`, `app.py:124-131`.
- **Scenario:**
  - The adapter sends a fixed `Idempotency-Key` per slot. At the pinned upstream, a reservation persists after a terminal `failed` or `cancelled` run for about 24 h and replays the same run (`api_server_run_idempotency.py` reserve/lookup).
  - After one transient provider failure, a timeout, or a source-policy rejection (P1-1, P2-1), every retry of that slot replays the failed run and returns 502 immediately. The 12 h slot cannot recover without manual action.
  - Once the policy is fixed, one unknown host such as `intel.com` makes `validate_items` raise and loses the whole slot. The doc's "unknown_source (not published)" describes this, but it is severe given the point above.
- **Timeouts:** on a 504 the adapter never calls `POST /v1/runs/{id}/stop`, which the pinned upstream provides (`api_server_runs.py:293`). The paid run keeps going for up to `max_turns: 24`. The in-memory `_INFLIGHT` lock is released, so a second distinct run can overlap. That weakens the "single in-flight" cost bound.
- **Fix:**
  - Keep a durable per-slot attempt counter in adapter state and put the attempt number in the key (for example `…-a2`, capped at 2). Mint a new key only after a terminal-failed replay.
  - Call `/stop` on deadline.
  - Consider dropping unknown-source items and failing only if none remain, with the drop count recorded in metadata.

### P2-3. The `skills` toolset exposes `skill_manage` to the research agent, which is a persistent injection path

- **Where:** `config/hermes/config.yaml.template:47-52` (`platform_toolsets.api_server` and `cli` list `skills`).
- **Scenario:**
  - At the pinned `8fc0374`, `skills` expands to `skills_list`, `skill_view` and `skill_manage` (`toolsets.py:99-103`).
  - The agent reads untrusted web pages. A hostile page can steer it to create or edit a skill document under `/opt/data`, which persists across runs and restarts. That conflicts with the plan's "web research and skill-reading only".
  - The MCP `--tools-only` surface is read-only (`skill_view`, `skills_list`). Only the `/v1/runs` agent path is exposed.
- **Fix:** drop `skills` from `api_server`, since the prompt arrives as `instructions`. If skills are needed, expose a read-only subset. Add `skill_manage` and `cronjob` to the isolation script's forbidden names, and add a positive allowlist assertion.
- **Operational note:** `config.yaml` is only copied when absent (`vps-deploy.sh:45-47`, `init-hermes-plugins.sh`). Template fixes will not reach an existing state directory, so say so in the runbook.

### P2-4. The O_EXCL fallback in `_link_create_if_absent` exposes partial Markdown, and it is reachable on Linux

- **Where:** `digest.py:290-315`.
- **Scenario:**
  - `except OSError` catches any `os.link` failure, such as `EPERM` or `EOPNOTSUPP` on a filesystem without hard links.
  - It then creates the final `target` with `O_EXCL`, empty and visible, before the bytes are written. A reader scanning `*.md` (mtime-based `newest_digest`, ops-watch) can pick up a 0-byte or truncated digest.
  - A crash mid-copy leaves a truncated incumbent at the final name. Every later attempt then fails with `filename_conflict`, and the file is never repaired.
- **Fix:** fail closed on Linux (raise on `link` failure). Restrict the fallback to `win32`/tests. Better, use `renameat2(RENAME_NOREPLACE)` or a link-based design. The main `os.link` path is correct: the file is fully written and fsynced before it becomes visible.

### P2-5. Crash between file publication and the slot record triggers a paid research run and can leave a permanent conflict

- **Where:** `digest.py:344-359` and `:372-401`, `app.py:95-130`.
- **Scenario:**
  - A crash or `ENOSPC` after the link but before `write_slot_record` leaves a valid file with no record.
  - The retry never checks the target before research, so it spends a new run.
  - If Hermes still holds the idempotent run (within 24 h), the hash matches and the record is adopted. Otherwise the output differs and the result is a permanent 409 `filename_conflict` on a valid file.
- **Requirement:** R5 asked for reconciliation without another research run.
- **Fix:** in `handle_ingest`, before `run_research`, if the target exists and the record is absent, adopt it by writing the record from the file's hash and mtime. Add a competing-writer test with real processes and crash-boundary tests.

### P3 findings

1. **Hardcoded fixes and gaps in the egress proxy (`egress.py`):**
   - `:136`: `select` has a 60 s idle timeout, which can cut a long silent provider response mid-run. Make it much longer than the 600 s deadline.
   - `:58` and `:86`: the handler has no read timeout and no header-count limit. A stalled connection holds a thread, and `pids_limit: 64` makes that exhaustible.
   - `policy.py:35-51`: IPv4-mapped, 6to4 and NAT64 addresses are not unwrapped, and it does not use `not is_global`. This is unreachable today because the networks are IPv4-only, but use `is_global` after unwrapping.
2. **Network proof is structural only:**
   - R1 is fixed on paper (internal networks, the proxy as the only route to `hermes_egress`).
   - `scripts/hermes-isolation-check.sh:131-145` asserts network names only. It tests no direct-bypass connection, no proxy-to-private denial, no permitted proxy fetch, no IPv6, and no reachability of the host bridge gateway (host services bound to `0.0.0.0` are still reachable on an internal bridge unless firewalled).
   - The script is opt-in (`JARVISE_HERMES_ISO=1`) and not in CI. Its `id hermes` check proves the account, not the gateway process UID or the ownership of state files.
3. **Mode of published files:** `tempfile.mkstemp` creates the temp file as `0600`, and the hard link keeps that mode (`digest.py:361-373`). The legacy files are presumably `0644`, and the fallback uses `0644`. Add `fchmod(0o644)` before linking so rollback and OpenClaw readers match.
4. **Plugin trust at startup:**
   - The pin check is a text compare of `PIN` only (`init-hermes-plugins.sh:21`). The copied plugin tree is `hermes`-owned and writable.
   - The root init runs `hermes mcp-serve --help` (`:51`, `:62`), which imports that tree as root on each restart. A compromised `hermes` process could persist code that runs as root at the next start.
   - Fix: re-copy from the read-only vendor on every start, or verify a tree hash, and run the init probes as `hermes`.
5. **Deploy ownership race on redeploy:** `vps-deploy.sh:39` recursively chowns all of `data/` (including a running gateway's state) to the Jarvise UID before `:48` re-chowns it to 10000. Writes during that window can fail. Exclude `data/hermes/gateway` from the first chown, or stop `hermes` for the redeploy.
6. **Renderer printed commands contradict its own warning:** `render-n8n-hermes-ingest.sh:49-52` prints `n8n publish:workflow`, which activates the workflow, right next to "keep inactive". Print import-only commands, and publish only in the Stage C step. The raw `replace` at `:37` also does not JSON-escape the token. Use `json.dumps` escaping or restrict the token charset.
7. **Status label is never forwarded:** `JARVISE_DIGEST_PRODUCER` is read in `ops_watch.py:34` and listed in `.env.example`, but the `jobs` service environment never forwards it (`docker-compose.yml` has no reference). It will always report `openclaw`, even after Stage C. Forward it, or derive the label from provenance.
8. **Smoke is not confined to the pilot directory:** with `JARVISE_HERMES_SMOKE=1` and a canonical `DIGEST_DIR`, `smoke-*.md` files with fresh mtimes would go where `newest_digest` reads. Refuse smoke unless the directory is the pilot one. Smoke also skips the window and has no rate bound beyond the owner flag.
9. **MCP wrapper may not find the service:** `hermes-mcp-stdio.ps1:16-19` omits `--profile hermes`. Whether `docker compose exec` resolves a profile-gated service without it is unverified. Test it or add the flag.
10. **Prompt-supplied allowlist and policy content:**
    - `source-policy.json` allows secondary outlets (`reuters.com`, `cnbc.com`, …) and `google.com`, which includes user-content subdomains. That is not "primary-source". This is an owner policy choice, but it should be stated.
    - Hermes also reuses the shared `OPENROUTER_API_KEY` (budget shared with jobs).
    - `HERMES_IMAGE` in `.env.example` is unused by compose.
11. **Fixture provenance:**
    - `tests/fixtures/hermes_v0.23.4_run.json` has the right `runtime{provider,model,requested}` shape per upstream `_sanitize_runtime_metadata`. It lacks `route_source` and contains `finish_reason`, which upstream does not emit.
    - Upstream maps iteration-budget exhaustion to `failed`, so the `iteration_budget_exhausted` branch (`gateway.py:215-218`) is dead but harmless. Replace the fixture with a captured response when one exists.

## 3. R1–R8 disposition

- **R1 (egress):** structurally resolved.
  - `hermes_net`, `hermes_api` and `hermes_ingress` are all internal and IPv6-off.
  - Only the proxy has `hermes_egress`.
  - Hermes has no route to `jarvise_net`, `openclaw_net`, jobs, web, Redis or Qdrant.
  - The adapter has no proxy and no external route.
  - Behavioural proof is missing: no bypass or negative tests, host-gateway reachability is unproven, and the proxy idle cut (P3-1) is a runtime risk.
- **R2 (DNS rebinding):** resolved in code.
  - Resolve once, validate every answer, then `connect_validated` to numeric sockaddrs, with a peer check and alternate-address retries.
  - The proxy never re-resolves. Numeric and alternate-notation hosts go through the resolver and are blocked.
  - The only gaps are unwrap hardening (P3-1) and a test that is function-level rather than handler-level.
- **R3 (gateway run, supervision, UID):** resolved by design.
  - There is an explicit `gateway run`, the image dispatcher is kept via a wrapper that `exec`s it, and health and restart settings are present.
  - CI builds only the two small images. It does not pull or start Hermes, so no restart, redeploy or UID behaviour is proven by CI. That evidence is the local, opt-in script and the reported smoke runs.
  - There is no clean-state smoke committed to CI.
- **R4 (MCP plugin):** resolved.
  - The vendored plugin is byte-identical to the pin, and init copies and enables it without any clone.
  - `--tools-only` exposes only `web_search`, `web_extract`, `skill_view` and `skills_list`, given the disabled toolsets. It runs as `--user hermes`.
  - Weak points: the content is not verified (P3-4), the state `config.yaml` is never refreshed (P2-3), and I did not run tools/list, so I rely on the reported result.
- **R5 (publication):** partially resolved.
  - The main path is correct: per-filename `flock`, a fully written and fsynced temp file, `os.link` create-if-absent, directory fsync, and no overwrite. Smoke and normal filenames are disjoint. A matching hash replays and a different hash conflicts.
  - It is not fully resolved because of P2-4 and P2-5, the file mode (P3-3), and the lack of a multi-process or crash test.
- **R6 (slot admission):** mostly resolved.
  - Current-Bangkok-window admission works. Historical and future labels are rejected, there is a single in-flight `429`, and completed slots replay.
  - Remaining: no cancel on timeout and no durable in-flight or attempt record (P2-2), and smoke is unconfined (P3-8).
- **R7 (schema and source policy):** partially resolved.
  - Strict JSON types, a real boolean `no_news`, calendar and freshness windows, and length caps are in place.
  - It is not resolved because of P1-1 (DNS in policy) and P2-1 (newline and parser injection), and because unknown-source handling discards the whole slot.
- **R8 (runtime identity):** resolved against the pinned schema.
  - It fails closed on missing runtime, provider or model, and it compares exactly, with no suffix match. It rejects a differing `requested` pair and sets `fallback_providers: []`.
  - Upstream returns `runtime{provider,model,requested,route_source}` and honours body `provider` and `model`.
  - The fixture is not a captured response (P3-11).

**Checks not covered in this review:**

- **Not run by me:** tests, linters, Docker, or any check against the VPS.
- **Not covered by CI:** the isolation script, a real adapter-to-gateway call, a source-policy test with no DNS, a multi-process publication test, or any crash-boundary test.
- **Frozen-research and trading boundary:** the diff touches nothing under the frozen H3, replay, stop, profit-lock or engine modules. The only trading-adjacent change is the additive `digest_producer` field in `ops_watch`.
- **Production and cutover:** the deploy effects with the profile off are benign. The one exception is that `n8n` gets a new network attachment (`docker-compose.yml:57`), so the first deploy will recreate the n8n container. Plan that around the 07:00 and 19:00 schedules.

## 4. Verdict scope

This review covers the dormant Stage A implementation at `c379ff2` only. It is not authorization for Stage C, the shadow-window decision, owner secrets, free-RAM checks, or the canonical cutover. Those gates stay separate and open.

I did not find the Hermes stack unsafe to leave dormant, because production defaults to OpenClaw and Hermes is opt-in. P1-1 means the implementation cannot yet publish any non-empty digest in its real container. P2-1 through P2-5 are correctness and boundary defects on the exact behaviours R5 to R7 asked to be closed.

REQUEST CHANGES
