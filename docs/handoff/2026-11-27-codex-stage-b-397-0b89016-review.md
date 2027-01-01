# Codex Stage B re-review — 0b89016 / PR #397

Reviewer: Codex, owner-authorized Main Reviewer.

- Exact head: `0b8901634bd95b7505431e468aec544939cfaf27`
- Prior reviewed: `b635f2e329bb898efebe952e1d5eb21505de3ad6`
- Base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`
- PR: https://github.com/chatoe-norm/jarvise/pull/397
- Worktree: `D:\Projects\jarvise\.worktrees\feat-hermes-stage-a`
- Verified as `chatoe-norm`: PR OPEN/unmerged at this head; https://github.com/chatoe-norm/jarvise/actions/runs/45921467954 succeeded on this exact SHA, all five required jobs green.
- Scope: complete six-file remediation delta plus integrated admission, recovery, persistence, deadline and config paths.
- The worktree has an existing uncommitted formatting/import-order diff in `tests/test_hermes_intel.py`. It was inspected but not changed. Tests below ran from a disposable archive of the exact commit, excluding that diff and `tmp-hermes-iso/`.

## Findings requiring changes

### T1 — P2: Recovery POSTs an arbitrarily old key before checking whether rediscovery can still be idempotent

Location: `src/jarvise_intel/app.py:411-426`, owner-recovery decision at `:427-439`.

`_recover_create_unconfirmed` computes the remaining deadline, but always calls create when no run ID is known. Its docstring promises owner recovery past retention, yet there is no retention/age check before POST. Owner recovery is entered only if that POST errors and the deadline has passed. A successful response after upstream has forgotten the key can therefore be a newly created paid run, which is immediately stopped only after it was admitted. Reusing a string key does not guarantee rediscovery beyond the server's retention.

The repository runbook (`docs/ops/hermes-stage-a.md:41`) states retention is approximately 24 hours. This reviewer did not remeasure pinned-server retention or eviction behavior. The confirmed code defect is the complete absence of an age/retention guard before a create-capable request; the duplicate-work consequence applies when the server no longer retains that admission.

Executed synthetic evidence: seeded a create-unconfirmed slot from 2026-11-24, with current time 2026-11-27 22:00 Bangkok (87 hours after its start). A mocked create-capable upstream returned a fresh run ID as it would after eviction. The handler POSTed the old key and then stopped that new run; it did not refuse before POST. No real paid work occurred.

Fix: before any POST rediscovery, require an original admission time and a verified safe idempotency-retention bound. If safety cannot be established, persist `owner_recovery_required` and block without POST. A conservative no-ID expired-admission policy is acceptable; do not synthesize historical paid work. Keep same-key within-bound recovery and original deadline enforcement. Persist or verify the immutable original request/provider/model as needed for the server's request-identity contract; currently recovery rereads the current prompt/config rather than a stored admission request. Add a successful fresh-response-after-expiry mock, not only the current error-response test.

### T2 — P2: Index reconstruction still treats unreadable/corrupt slot evidence as no paid work

Location: `src/jarvise_intel/digest.py:364-382`; admission proceeds at `src/jarvise_intel/app.py:484-486`.

When the active index is absent, `list_unresolved_slot_records` silently skips JSON/read errors, non-object rows and rows lacking a slot label. If an unresolved paid admission is represented by one of those damaged/unreadable files, the rebuild can return an empty list and admit a new run. S5 now fails closed for the index itself, but the reconstruction source still fails open. A directory that exists with an invalid slot file is not evidence that all earlier paid work is terminal.

Executed synthetic evidence: seeded an unknown 07 slot, left the index absent, then replaced that slot file with malformed JSON. Requesting the current 19 slot invoked a new `...2026-11-27T19-a1` create. The same exception-skipping path applies to read failures. All calls were mocked and all state was disposable.

Fix: return a distinct invalid/unknown state for unreadable, malformed or ambiguous slot evidence and block admission until reconciled. Validate unresolved rows and their identity against the file/slot before rebuilding the index. Reconcile all remaining unresolved admissions before considering the system free; choosing one record must not hide another. Add absent-index plus corrupt/non-object/read-error/missing-identity tests asserting zero new paid work, and meaningful process/restart coverage.

### T3 — P2: Create time is not deducted from the absolute polling budget

Locations: `src/jarvise_intel/app.py:681-720`; `src/jarvise_intel/gateway.py:319-328` and `:287`.

The app computes remaining seconds before admission persistence/POST. `run_research` completes create and `on_created` before passing that unchanged number to `wait_for_run`, which then starts a new monotonic timer. A positive remaining budget can expire during POST while polling still receives the original positive value. The zero-budget stop path is implemented correctly, but this path never recalculates to zero. The defect also extends a new admission's budget by create/persistence duration.

Executed controlled-clock evidence: seeded a create-unconfirmed admission with one second remaining. Mock create advanced the monotonic clock by ten seconds and returned the existing run ID. The real wait path still received `deadline_s=1.0`, GET returned completed, and the request published with HTTP 200 and zero stop calls. No wall-clock delay or real network was used.

Fix: carry one absolute deadline through persistence, POST and polling, or deduct elapsed monotonic time after create/on_created before waiting. Bound create timeout to the remaining admission budget where possible. If it expires during create, persist the returned ID and stop-and-verify immediately; keep ambiguous responses blocked. Add controlled-clock tests for POST crossing expiry, reduced positive remaining time, and new-admission POST accounting. Stop/readback cleanup may have a separate bounded grace period, but research must not get a renewed budget.

## Previous S1-S5 closure

| ID | Disposition |
| --- | --- |
| S1 quoted duplicate config key | Closed for the reported cases. Quoted keys at any indentation and unsupported direct siblings are refused; no-PyYAML regressions cover both quote types. |
| S2 terminal/adopt marker cleanup | Closed for the reported completion/adoption mismatch. Cleanup now occurs under the lock, and other-slot terminal state is reconciled. |
| S3 cross-window lost create | Partial: other-slot rediscovery now exists, errors after expiry can enter owner recovery. Successful create-capable requests outside guaranteed retention remain unsafe (T1). |
| S4 absolute deadline | Partial: elapsed replay budget is passed down, and zero remaining stops immediately. Time spent in create/persistence is still excluded from the final wait calculation (T3). |
| S5 invalid state / missing-index rebuild | Partial: invalid index JSON/read/schema now raises and blocks; valid unresolved slot rows can rebuild it. Damaged reconstruction evidence is silently ignored (T2). |

The previously closed shared-parser packaging, descending config edits, actual runtime validation, URL authority checks, stale-attempt-ID binding and normal cross-slot reservation fixes remain in place in the reviewed paths.

## Verification and limits

Reviewer-executed checks:

- Exported `git archive` of the exact full SHA to a task-created temporary directory and ran the four focused test files there with the snapshot's `src` first on PYTHONPATH. Result: **78 passed in 19.84s** for `test_hermes_intel.py`, `test_hermes_compose.py`, `test_hermes_config_toolsets.py`, `test_news_reaction.py` (`--no-cov -p no:cacheprovider`). The temporary snapshot was automatically removed.
- Executed request-level synthetic reproductions for T1/T2 and the real gateway wait path with controlled clock/mocked create and GET for T3. Source modules matched the committed worktree; the dirty test file was not used.
- Verified exact-head CI, all five jobs, current PR head and unmerged state through GitHub.

Not rerun by this reviewer: full pytest, ruff/mypy, Docker/image checks, actual Hermes HTTP toolset behavior, all-worker UID proof, live idempotency-retention behavior or cross-process publication. These remain distinct from CI and implementer-reported evidence. No paid upstream calls were made.

No source/test changes, commits, pushes, merge, deploy, VPS/SSH, Hermes profile start or n8n operation. No secret files/values, production data, or `tmp-hermes-iso/` contents were read or changed. Only local uncommitted review/handoff artifacts were added. OpenClaw remains producer, and all trading/study controls remain untouched. Approval scope, when earned, remains dormant Stage A; explicit STOP continues to require separate owner instructions for any later operational stage.

REQUEST CHANGES
