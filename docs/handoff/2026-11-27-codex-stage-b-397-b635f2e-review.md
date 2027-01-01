# Codex Stage B re-review — b635f2e / PR #397

Reviewer: Codex, owner-authorized Main Reviewer. This is an independent Codex review.

- Head: `b635f2e329bb898efebe952e1d5eb21505de3ad6`
- Prior reviewed head: `04489d9648062abf305b27ffcef2674ee0ec05e3`
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`
- Worktree: `D:\Projects\jarvise\.worktrees\feat-hermes-stage-a`
- PR: https://github.com/chatoe-norm/jarvise/pull/397
- Verified as `chatoe-norm`: PR OPEN, not merged, exact head matches; https://github.com/chatoe-norm/jarvise/actions/runs/45918915963 is successful on that head, all five required jobs green.
- Scope: complete seven-file remediation delta, integrated admission/recovery and publication paths, shared parser and downstream wrapper. No fresh audit of unchanged upstream/vendor internals.

## Findings requiring changes

### S1 — P2: Quoted duplicate managed keys still bypass the production config validator

Locations: `infra/docker/hermes_config_toolsets.py:85`, `:144-147`, `:196-197`.

The unsupported-key check only matches quoted keys at column zero. An indented quoted key is ignored by the direct-child scanner, including when it overrides an earlier unquoted managed key:

```yaml
platform_toolsets:
  api_server: [web]
  "api_server": [web, terminal]
  cli: [web]
```

Executed evidence: `_structural_strip_and_validate` returns the input unchanged with `changed=False`; local `yaml.safe_load` interprets the effective `api_server` as `[web, terminal]`. This violates the advertised refusal of quoted/duplicate keys and positive validation of actual managed paths. Actual terminal execution on pinned Hermes was not tested; upstream handling of duplicate YAML keys was not verified by this reviewer. The confirmed defect is that the startup security gate certifies unsupported/ambiguous YAML as safe.

Fix: reject quoted/explicit/duplicate managed keys at their actual indentation, and reject unsupported structural forms rather than silently skipping them. A production YAML parser with duplicate-key checks is preferable to further divergent scanners. Cover both quote types, escaped keys and duplicate aliases of the same semantic key on the no-PyYAML path; retain valid owner fields and closed R3 edits.

### S2 — P2: Completed/adopted artifacts can leave the global active marker permanently blocking later slots

Locations: `src/jarvise_intel/app.py:395-417`, especially `:416-417`; `:358-375`.

The adoption and completed replay paths return without reconciling/clearing the matching global admission. This is reachable after a crash following publication but before slot completion/marker cleanup. After adoption, the slot record is completed but `active_admission.json` can remain running. A later slot loads the completed record, does not enter the running/unknown resume branch, and returns `admission_busy`. Repeating either slot does not repair this state. A crash after writing any terminal slot state but before clearing the index creates the same mismatch.

Executed evidence: published a synthetic no-news artifact and matching provenance, restored the pre-completion running slot/active state, then called the same slot. Adoption returned 200 with `recovered=True`. A normal next-slot request returned 409 `admission_busy`, and the active marker was still running. All state was disposable; no upstream calls occurred.

Fix: under the cross-process lock, reconcile a matching active marker against authoritative validated terminal/adopted state, including all fast-return and restart paths. Do not clear a different admission or clear merely because a row is absent. Add crash-boundary tests for publication/adoption, completed record before cleanup, and terminal failure before cleanup.

### S3 — P2: A lost create crossing the slot boundary has no recovery path

Locations: `src/jarvise_intel/app.py:358-375`; `:389-393`.

The other-slot reconciler only handles running/unknown records that already have a run ID. If the 07 admission is `create_unconfirmed` when the 19 window begins, every 19 request returns `admission_busy` without rediscovering the old admission. Retrying 07 is rejected as `slot_not_current` before recovery. An accepted upstream run with a lost create response therefore cannot be found/stopped automatically, and every later slot remains blocked.

Executed evidence: seeded a 07 create-unconfirmed admission and used the normal 19-window clock. The 19 request returned 409 `admission_busy`; 07 returned 400 `slot_not_current`; create/discovery and GET call counts were both zero.

Fix: allow internal reconciliation of an existing admission independently of new-slot eligibility. Discover/replay only its original key, attempt and frozen request within verified upstream idempotency retention; recover the ID and enforce its original deadline. Never mint a new admission or replace an unknown run. After retention expires, fail closed with an explicit owner recovery state rather than blindly POSTing. New out-of-window admissions must stay forbidden. Cover 18:59 lost response followed by 19:01 restart/recovery.

### S4 — P2: Preserving started_at does not preserve the deadline on create replay

Locations: `src/jarvise_intel/app.py:447-489`; unchanged integrated `src/jarvise_intel/gateway.py:267`.

For a create-unconfirmed replay the code retains the original timestamp but calls `run_research` with the full configured deadline. `wait_for_run` starts a new monotonic deadline. An already-expired admission can receive another full 600 seconds, without the stop-and-verify path used by ordinary running/unknown resume. The pre-POST phase is not included in that new wait deadline either.

Executed evidence: seeded a current-slot create-unconfirmed record started two hours earlier. The real `run_research`/`wait_for_run` path was exercised with mocked create/GET and no-op sleeps: replay returned the original run ID, GET returned running then completed, request returned 200 and published, and stop call count was zero. A separate capture confirmed `deadline_s=600` still reached the wait path.

Fix: enforce an absolute admission deadline across POST, same-key discovery and polling. After discovering an expired run, stop and verify immediately; otherwise poll only for remaining time. Preserve timestamp and original deadline on retries/restart. Do not report verified terminal failure until actually verified, and do not create replacement work on ambiguous stop/readback. Add elapsed/expired replay tests through the real gateway polling path.

### S5 — P2: Unreadable or malformed active state is treated as no admission, permitting overlapping paid work

Locations: `src/jarvise_intel/digest.py:309-317`; `src/jarvise_intel/app.py:342-348`.

`load_active_admission` returns None both for absence and for JSON/read/type failures. Admission then proceeds without scanning existing unresolved slot records. A damaged or unreadable marker therefore disables the global guard even if an old slot still records a live/unknown run. Unrecognized marker status is also cleared without verifying an upstream terminal state.

Executed evidence: seeded an unknown 07 slot and marker, replaced only the marker bytes with malformed JSON, and requested 19. The handler created a new `...2026-11-27T19-a1` admission while the old unresolved slot remained. All runs were mocked.

Fix: distinguish absent from unknown/unreadable state; fail closed on the latter. Reconcile/rebuild the active index from durable unresolved admissions under the lock when appropriate, rather than assuming no active work. Validate marker schema/status/key/attempt before allowing admission or clearing it. Add corrupt/non-object/read-error and inconsistent/missing-index tests, including restart/process coverage. Keep repair separate from authorization to spend on a new run.

## Disposition of previous R1-R5

| Prior ID | Result |
| --- | --- |
| R1 adapter parser packaging | Closed. Shared stdlib module is copied with jarvise_intel, both consumers use it, and isolated layout checks below pass. |
| R2 config structural bypass | Original quoted-root and nested-mask examples now refused; overall positive validation remains incomplete (S1). |
| R3 rewrite corrupts owner config | Closed for the demonstrated key-order bug: edits descend by actual source offsets, output is rechecked and replaced atomically. |
| R4 attempt-2 inherits old run ID | Closed for the demonstrated stale-ID bug: admission is persisted before POST without an old run ID, errors bind only this key/attempt. Recovery timing/rollover remain S3/S4. |
| R5 different slot overlaps unknown run | Normal valid-index path now blocks another slot and can reconcile known run IDs. Restart/terminal/index consistency remains incomplete (S2/S3/S5). |

## Verification and evidence limits

Executed by this reviewer on the exact head:

- `pytest tests/test_hermes_intel.py tests/test_hermes_compose.py tests/test_hermes_config_toolsets.py tests/test_news_reaction.py -q --no-cov -p no:cacheprovider`: **71 passed in 7.91s**. This includes the 59 Hermes-focused cases and downstream parser coverage. Used the root venv, with PYTHONPATH pointing to the reviewed worktree src. An initial invocation used a nonexistent `test_news_sources.py`; it collected no tests, then was corrected to the discovered `test_news_reaction.py`.
- Isolated Dockerfile source-layout check: copied only jarvise_intel to a disposable directory and ran `python -I -S -B`. Results: `nonempty_round_trip_ok`, `nonempty_adopt_ok`, `nonews_adopt_ok`. This independently validates the source dependency closure; it is not a reviewer-run container test.
- Synthetic fallback/standard-YAML comparison for S1.
- Request-level disposable-state reproductions for S2/S3/S5 and real gateway wait flow with mocked transport for S4. No paid API requests, production data or persistent runtime state involved.
- Exact-head CI and all five required jobs verified through GitHub as chatoe-norm.

Not rerun: full pytest, ruff/mypy, image builds, actual container checks, isolation script or HTTP `/v1/runs` capability enumeration. Implementer-reported container successes remain attributed to the implementer. No further runtime claim is inferred from build CI. Root cmdline matching still does not establish every API worker's UID; cross-process publication/crash evidence remains incomplete.

No source edits, commits, pushes, merges, deploys, VPS/SSH, Hermes profile starts or n8n operations. No `.env`, PEM, secret contents, production ledger, or untracked `tmp-hermes-iso/` reads/changes. Only local uncommitted review/handoff artifacts were added. OpenClaw remains the producer; live/trading/study controls were not changed. Scope remains dormant Stage A and explicit STOP remains effective even after a later review approval.

REQUEST CHANGES
