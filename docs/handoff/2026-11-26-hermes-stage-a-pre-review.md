# PR #397 — Hermes Stage A pre-review

Verdict: **REQUEST CHANGES** on `442dcea69bba11305b3dc075934c5d581983f6bb`.

This is a Codex technical pre-review, not the required Claude Stage B approval. Do not merge, deploy, start the production profile, or import n8n workflows. Fix on `feat/hermes-stage-a`, then return the same PR to Claude. The reviewed base is `438e68785e7c3389fa1529be3b88c498c48ce3b4`.

## Verified checks and boundaries

- GitHub CI run `45855380460` is green: lint/types, pytest/coverage, pip-audit, web build, and existing worker/web image builds.
- Ran the committed `tests/test_hermes_intel.py` and `tests/test_hermes_compose.py` from a temporary `git archive` of `442dcea`, independently of the worktree's dirty test file: **23 passed**.
- Ran deterministic DNS, publication-race, slot/schema, and runtime-metadata reproductions against unchanged PR source. DNS requests were mocked; digest writes used disposable temporary directories.
- Inspected the already-present pinned image using disposable **local Docker Desktop** containers, with `--network none`, resource limits, no host mounts, and no credentials. No image was pulled. No production container/profile was started.
- `hermes mcp-serve --help` in that clean pinned image exited 1 and reported that the plugin is not loaded. Image source and OCI metadata were inspected for entrypoint/default-command behavior.
- No PR code was edited. The worktree already had an unrelated formatting-only change in `tests/test_hermes_intel.py`; leave it untouched and do not count it as reviewed committed work.
- No VPS, ledger, secret, workflow publication, or GitHub PR state was changed.

## R1 — P1: the proxy is optional at the network layer

**Files:** `docker-compose.yml:435`, `docker-compose.yml:454-457`, `docker-compose.yml:534-537`.

`hermes`, the proxy, and the adapter share an ordinary non-internal bridge. Hermes therefore has a direct routed egress path. `HTTPS_PROXY` / `ALL_PROXY` are client preferences, not a restriction on sockets or clients that ignore them. Clearing `HTTP_PROXY` does not create an HTTP-deny firewall. The runbook's claim that there is no network path to private services is not established by merely omitting `jarvise_net`: the host/Tailscale/public ingress paths also need enforcement.

**Required:** put Hermes on an internal-only network with no direct external route. Give only the proxy an egress-capable network; keep n8n ingress separate. Enforce the intended destination restrictions on every permitted egress path, including host gateways/IPv6, and cover any proxy-to-agent/adapter local-network exposure. Preserve the gateway path needed by the deterministic adapter without granting arbitrary research-tool access to the adapter. Do not rely on prompts or environment settings as the boundary.

**Acceptance:** from the actual isolated image, a direct public-IP connection that bypasses the proxy and direct internal/host connections fail; a permitted HTTPS request through the proxy works. Test HTTP, redirects, fallback fetchers, and IPv6 where enabled. Use local fixtures/synthetic credentials, not the VPS.

## R2 — P1: DNS is validated, discarded, and resolved again when connecting

**Files:** `src/jarvise_intel/egress.py:43-55`; `src/jarvise_intel/policy.py:86-99`.

The policy resolves and checks a hostname, but `socket.create_connection((host, port))` resolves that hostname a second time. The validated IPs are not used for the connection. The committed test named `test_policy_dns_rebinding_denied` checks mixed addresses in one answer, not the second-resolution race.

**Reproduced:** mocked first lookup returned `8.8.8.8`, second lookup returned `127.0.0.1`; the socket connected to `127.0.0.1:443` and the proxy returned `HTTP/1.1 200 Connection Established`.

**Required:** resolve once, validate every candidate, and connect to a validated numeric sockaddr without a new hostname lookup. Check the connected peer and define safe retry/IPv6 behavior. Keep the original authority for the client's end-to-end TLS use; do not weaken certificate verification. Add a handler-level rebinding regression that fails on the current implementation.

## R3 — P1: the Hermes service has no gateway startup command

**File:** `docker-compose.yml:430-472`.

The service keeps the official entrypoint but supplies no `command`. The pinned image has an empty OCI `Cmd`; `/opt/hermes/docker/main-wrapper.sh:79-80` invokes bare `hermes` when no arguments are supplied. The pinned CLI's `hermes_cli/main.py:3327-3330` routes that to chat, not the intended persistent `gateway run`. Fresh-state gateway readiness cannot be inferred from `API_SERVER_ENABLED=true`. A previously initialized state is not a substitute for a tested cold-start path.

**Required:** explicitly use the pinned image's supported persistent gateway command (normally `command: ["gateway", "run"]`) while retaining its default entrypoint/supervision. Verify actual provider/model configuration and UID behavior, then test clean-state start, readiness, restart, and normal redeploy with synthetic configuration on an isolated local test stack.

**Validation gap:** the current CI image job builds only `Dockerfile.worker` and `Dockerfile.web`; it does not build either new Hermes adapter/proxy image or exercise Hermes startup. Add suitable build/smoke coverage. Do not label the existing image check proof of the new services.

## R4 — P1: the advertised MCP plugin is not installed

**Files:** `scripts/hermes-mcp-stdio.ps1:12-15`; `infra/deploy/vps-deploy.sh:43-48`; `config/hermes/config.yaml.template:5-7`.

The pin appears only in comments/documentation. Initialization copies a config file but neither installs nor verifies the pinned plugin. The clean pinned image has no `mcp-serve` installation. The wrapper therefore invokes an unavailable command on a clean deployment.

**Reproduced in the pinned image, offline:** `hermes mcp-serve --help` exits 1 with: `Hermes as an MCP server moved out of core into the 'mcp-serve' plugin, which is not loaded.`

**Required:** provide a reproducible, idempotent installation/initialization for `mcp-serve` 1.0.1 at `80025332933bf84fb3c7b68f369d9fe59a771e98`, verifying the pin in the actual profile/state used by the wrapper. No floating plugin-main install, embedded credentials, or download-on-every-restart. Prove the plugin remains available after restart/redeploy and preserve non-root execution.

**Acceptance:** clean-state MCP initialization and `tools/list` succeed using `--tools-only`; actual tools exclude messaging, approvals, conversations, shell/file/execution/delegation/order tools and unused paid image/audio/vision tools. Fixture or isolated local tests are appropriate; do not start the VPS profile for this review.

## R5 — P1: publication can overwrite a concurrently created digest

**File:** `src/jarvise_intel/digest.py:181-219`.

The lock is process-local and keyed by the slot label. The code checks `target.exists()` and later uses overwriting `os.replace`. Another process or writer can create the target between these operations. Normal and smoke slot labels can also map to the same output filename while using different locks. A fixed temp filename compounds the multi-writer race.

**Reproduced:** creating an incumbent completed target immediately before the rename resulted in it being replaced by `NEW_OUTPUT`. Atomic visibility is not the same as atomic create-if-absent.

**Required:** use durable cross-process admission keyed by the final output identity and a publication primitive that cannot overwrite an existing target. Use unique temporary names, directory fsync where supported, and a recoverable state transition around publication. Reconcile a crash between file publication and metadata completion without another research run or replacing the file. Preserve all existing content, hashes, and mtimes, including a legacy producer's files. Completed same-output replays must return the original result; conflicting output must fail closed.

**Acceptance:** cross-process writers, smoke/normal filename collisions, and crashes at each file/state boundary leave one immutable output and a recoverable slot record. Add a genuine competing-writer test; the current same-process same-label test does not cover this.

## R6 — P2: any historical or future scheduled date is admitted

**Files:** `src/jarvise_intel/digest.py:53-73`; `src/jarvise_intel/app.py:80-111`.

Only the hour and date syntax are checked. An authenticated request for any date runs paid research and publishes a historical/future-named file with a current mtime. That violates the no-backfill/two-slots contract and can make downstream mtime-based readers treat a fabricated slot as new context. There is no global admission/concurrency bound before the upstream call.

**Reproduced:** `2000-01-01T07` and `2099-01-01T19` are accepted as normal slots.

**Required:** define and enforce a narrow current-slot admission window, with injected clock tests and completed-slot replay semantics. Reject new historical/future slots and excessive simultaneous distinct-slot work before calling the gateway. Keep owner smoke explicitly enabled and confined to pilot output; do not let smoke create a second canonical identity for the same filename. Specify durable in-flight recovery and the gateway's idempotency-retention assumptions.

## R7 — P2: malformed structured output can be published as successful coverage

**File:** `src/jarvise_intel/digest.py:84-113`.

`bool(payload.get("no_news"))` treats a string such as `"false"` as true. Date validation is a regex, not calendar validation. Any public HTTPS hostname is accepted; there is no explicit primary-source policy beyond the model prompt.

**Reproduced:** `{"no_news":"false","items":[]}` is accepted as confirmed no-news, and `2026-99-99` is accepted as an item's date.

**Required:** enforce exact JSON field types and the intended schema; validate real calendar dates/timestamps and freshness; bound field lengths; reject malformed/incomplete results rather than publishing fresh-looking no-news. Implement the planned explicit source policy with documented coverage/unknown-source behavior, or state the capability as unimplemented and keep activation blocked. Preserve compatibility with the existing parser without presenting prompt-only assurances as validation.

## R8 — P2: actual provider/model evidence is optional

**File:** `src/jarvise_intel/gateway.py:185-193`.

Missing provider/model metadata passes validation, and `model.endswith(cfg.model)` accepts arbitrary suffix matches instead of an exact normalized provider-qualified identity. Metadata then records the requested pin without proving what served the run. This weakens the no-silent-substitution/cost boundary.

**Reproduced:** a completed run with `runtime: {}` is accepted.

**Required:** validate the pinned release's actual runtime schema and require a verified provider/model identity. Accept only documented equivalent identifiers through exact normalization; fail closed on missing, mismatched, or ambiguous identity. Use pinned-upstream response fixtures. Disable undesired fallback configuration and reject unexpected substitutions; do not infer success from the requested fields alone.

## Fix and review workflow

1. Cursor/Grok implements R1-R8 on the **same branch and PR #397**, preserving existing owner changes. No unrelated dependency or trading changes.
2. Add regressions for the demonstrated cases, build both new images, and exercise startup/MCP/network policy with fixture services and synthetic credentials on isolated local infrastructure. Do not use the live ledger or production profile.
3. Run repository-required lint/types/tests and current CI on the new head SHA; distinguish passed checks from checks not run. No need to rerun unrelated suites repeatedly without changes/failures.
4. Update the runbook/capability claims to match demonstrated behavior. Return head SHA, focused evidence, CI links, and unresolved gates.
5. Obtain Claude Stage B review on the revised same-branch diff. **Do not merge or deploy** until that review and an explicit owner Stage C instruction. The shadow-study/canonical cutover and owner secret-setup gates remain in force.

Reference: [PR #397](https://github.com/chatoe-norm/jarvise/pull/397), [CI](https://github.com/chatoe-norm/jarvise/actions/runs/45855380460), [pinned image wrapper source](https://github.com/NousResearch/hermes-agent/blob/8fc0374447313e276f6b9a2764bfc750190c966a/docker/main-wrapper.sh), [pinned CLI default dispatch](https://github.com/NousResearch/hermes-agent/blob/8fc0374447313e276f6b9a2764bfc750190c966a/hermes_cli/main.py), [pinned official MCP plugin](https://github.com/NousResearch/hermes-official-plugins/tree/80025332933bf84fb3c7b68f369d9fe59a771e98/mcp-serve).
