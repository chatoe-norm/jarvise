# Codex Stage B re-review — PR #397

Reviewer: Codex, acting as Main Reviewer under the owner's explicit instruction in this conversation. This is an independent Codex review, not a new Claude review.

- Exact head: `04489d9648062abf305b27ffcef2674ee0ec05e3`
- Previously reviewed head: `a5967aa4fc29b42323db7a608a4a475ba25b070e`
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`
- PR: https://github.com/chatoe-norm/jarvise/pull/397
- Worktree: `D:\Projects\jarvise\.worktrees\feat-hermes-stage-a`
- Scope: the complete 13-file remediation delta and necessary integrated create/poll/recovery, publication, image, config/startup and isolation paths. This is not a fresh audit of every unchanged vendored plugin line.
- Verified through GitHub as `chatoe-norm`: PR OPEN, unmerged, head matches; CI run https://github.com/chatoe-norm/jarvise/actions/runs/45916047371 completed successfully on this head, all five jobs green.

## Findings requiring changes

### R1 — P1: The ingest image does not contain the parser required to publish a non-empty digest

Locations: `infra/docker/Dockerfile.hermes-ingest:18`; `src/jarvise_intel/digest.py:234` and `:467`; `src/jarvise_intel/app.py:163`.

The Dockerfile copies only `src/jarvise_intel` into a plain Python image. `assert_round_trip` imports `jarvise_context.news_sources`, which is absent. Every valid non-empty result reaches that import before publication, raises `ModuleNotFoundError`, and becomes HTTP 500 on the normal request path. Artifact adoption also imports the absent package, including for no-news artifacts. Repository tests have the other packages on their import path, and image builds/healthchecks do not execute this path.

Executed evidence: copied exactly the Dockerfile's source payload (`jarvise_intel` only) to a disposable directory and imported it in an isolated `python -I -S -B` subprocess. Calling `assert_round_trip` produced `No module named 'jarvise_context'`. This was an image-layout reproduction, not a container run. The committed Dockerfile has no installation or additional copy that supplies the package. Merely copying `news_sources.py` is insufficient: its top-level imports also require `httpx`, `news_reaction` and `jarvise_ingest.db`.

Smallest appropriate direction: share the actual digest parser through a dependency-light module included in the adapter image and consumed by the existing parser API, or explicitly package the complete required dependency closure. Preserve parser equivalence and avoid pulling trading/ledger machinery into the isolated adapter. Add an image-level non-empty validation/publication and adoption check with synthetic input and no paid upstream call.

### R2 — P2: The production config fallback accepts unsafe YAML that it does not structurally understand

Locations: `infra/docker/hermes_config_toolsets.py:77-83`, `:100-107`; related PyYAML-path early return at `:41-42`.

The reported production image has no PyYAML, so the fallback is the production security gate. It recognizes only an unquoted `platform_toolsets` root key and treats managed names at any deeper indentation as direct children. Both of these valid YAML inputs are accepted unchanged:

```yaml
"platform_toolsets":
  api_server: [web, terminal]
  cli: [web]
```

```yaml
platform_toolsets:
  api_server: [web, terminal]
  cli: [web]
  extra:
    api_server: [web]
```

In the second example the nested safe value overwrites the parser's evidence for the actual unsafe `api_server`. Standard YAML parsing retains `[web, terminal]` at the real managed path. Missing `platform_toolsets` is also accepted without proving restricted defaults. This is a validator bypass; this review did not execute a terminal tool inside Hermes.

Executed evidence: called the exact fallback on both strings, then parsed its output with local `yaml.safe_load`; it returned unchanged and the effective direct `api_server` still contained `terminal`.

Fix: use the same real structural parser in production and tests, or strictly reject unsupported/ambiguous syntax and nesting. Require both managed paths positively. Cover quoted/flow/duplicate/root/nested/merge/alias forms as applicable and test the path used without PyYAML. Do not broaden capabilities.

### R3 — P2: Removing skills by key order can delete owner configuration and retain skills

Locations: `infra/docker/hermes_config_toolsets.py:149-165`; write-back at `:198-199`.

The comment says edits are applied bottom-up, but `reversed(MANAGED_KEYS)` orders names, not source offsets. If `cli` appears before `api_server`, deleting its skill line shifts the saved indexes for `api_server`. A later deletion then removes an unrelated line.

Executed input:

```yaml
platform_toolsets:
  cli:
    - web
    - skills
  api_server:
    - web
    - skills
model: {default: keep-me}
```

The fallback returned `changed=True`, removed the entire `model` line, and left `api_server: [web, skills]`. `process_path` writes that output without a second structural check. This violates both preservation of owner settings and removal of the persistent skill-management surface.

Fix: edit by descending actual source offsets, or use a structurally safe transformation; validate the resulting structure before an atomic write. Add both key orders, mixed block/flow forms, and owner-field preservation assertions under the production fallback path.

### R4 — P2: A lost second-create response is attached to the previous attempt's run ID

Locations: `src/jarvise_intel/app.py:394-427`, especially `:396-397`; create boundary at `:368-390`.

After attempt 1 has a verified terminal failure, its slot record still contains its run ID. If attempt 2 is accepted upstream but its create response is lost before `on_created`, the error handler reads that old ID from the existing slot record and saves `unknown` with attempt 2's key and attempt 1's ID. Recovery queries the old failed run and reaches `attempt_budget`, instead of replaying/discovering attempt 2 with the same key. The accepted second run remains untracked and cannot be stopped or recovered by this path.

Executed evidence: seeded `failed_terminal`, attempt 1, ID `old-run-1`; mocked attempt-2 create to lose its response. The saved record was `unknown`, attempt 2, key `...-a2`, ID `old-run-1`. The next request queried only `old-run-1` and returned `409 attempt_budget`. No real upstream request was made.

Fix: durably record the new attempt's admission/key and original start/deadline before POST, without inheriting a previous attempt's run ID. Only attach an ID confirmed for that admission. Ambiguous creates must replay/discover the same admission, preserving its original deadline. Test lost create responses on attempt 2 as well as attempt 1, including restart/crash boundaries.

### R5 — P2: An unresolved paid run blocks its own slot but does not block a different slot

Locations: `src/jarvise_intel/app.py:326-345` and `:499-500`; lock implementation `src/jarvise_intel/digest.py:589-650`.

The cross-process lock covers the HTTP handler's lifetime. It is released after a transport failure returns `unknown_run`, although the upstream run may still be active. The next request loads only its own slot record. A different current slot, or a smoke slot, can create a new run without checking the unresolved prior admission. This breaks the adapter-wide single-paid-run constraint and the rule against replacement while state is unknown.

Executed evidence: normal 07 slot at simulated 18:59 Bangkok created run 1, lost a poll response and returned 409 with persisted `unknown`. Normal 19 slot at simulated 19:01 created run 2 while the first row was still `unknown`. Created keys were `...2026-11-27T07-a1` and `...2026-11-27T19-a1`. Also reproduced with normal/smoke slots within one window. All gateway calls were mocked.

Fix: maintain/reconcile a durable adapter-wide active admission under the process lock. Block admission for every other slot while it is running, unknown or create-unconfirmed; clear it only on verified terminal state. Reconcile prior admissions across slot rollover without treating an out-of-window slot as permission to ignore a still-active run. Add restart and process-level coverage.

## Closure of the previous findings

| Prior item | Disposition at this head |
| --- | --- |
| F1 completed-result recovery gate | Closed for the reviewed identity/budget bypass: both paths use `finalize_completed`, runtime metadata no longer falls back to config, invalid recovered results block replacement. Image packaging remains separately broken (R1). |
| F2 terminal-only retry and recovery | Partially fixed: same-slot polling errors preserve unknown; first lost create reuses its key; upstream unknown is no longer terminal. R4 and R5 remain. |
| F3 URL authority differential | Closed for the demonstrated authority cases: backslash, percent and semicolon rejected before suffix matching; strict DNS-label check present; valid hosts covered. |
| F4 persisted config | Not closed: helper improves the PyYAML path but production fallback has R2/R3. |
| F5 plugin restore/non-root enable | Code closes installed-tree/stamp issue and runs enable through `run_as_hermes`. No new runtime validation was performed here. |
| F6 test evidence | Improved negative adoption and request recovery coverage. Focused suite passes, but misses R1–R5; true cross-process/crash coverage remains incomplete. |
| F7 isolation | Script now checks both tool-host and adapter bypass, private/metadata targets, public CONNECT 200, and required MCP tools. HTTP `/v1/runs` capability evidence remains unrun. UID logic still permits a root API-pattern match as a note, so it does not prove absence of a root API worker. These limits are reported, not inferred activation approval. |
| F8 remaining nits | Exact smoke directory and provenance-length error handling fixed. Running records gain `started_at`; ambiguous admission/replay still needs durable original timing (R4). Per-read proxy header timeout and non-POSIX `printf %q` fallback remain documented. |

## Verification and limits

Executed against the exact worktree head:

- `pytest tests/test_hermes_intel.py tests/test_hermes_compose.py tests/test_hermes_config_toolsets.py -q --no-cov -p no:cacheprovider`: **55 passed in 13.56s**. Used the root venv with `PYTHONPATH` set to this worktree's `src`.
- Synthetic fallback parsing/rewrite reproductions for R2/R3, compared with local standard YAML parsing.
- Mocked request-level reproductions for R4/R5 using disposable temporary directories, automatically cleaned up.
- Isolated Dockerfile source-layout reproduction for R1, automatically cleaned up.
- Exact PR/head and five successful CI jobs verified through GitHub.

Not executed by this reviewer: full pytest, ruff/mypy, Docker image builds, actual container isolation script, actual HTTP agent tool enumeration, paid Hermes research, or production operations. CI and implementer-reported runtime evidence are distinct from reviewer-run checks. No local runtime config, `.env`, PEM, secret values, production ledger, VPS or n8n was read or changed. `tmp-hermes-iso/` was not opened or modified. Source files and the target worktree were not changed by this review; the review/handoff artifacts are local and uncommitted.

Scope remains dormant Stage A. OpenClaw remains the default producer. Even a later approval does not authorize merge, deployment, VPS profile startup, secrets, shadow-study changes, pilot/canonical cutover or n8n operations; the explicit STOP remains in force.

REQUEST CHANGES
