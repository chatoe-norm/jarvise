# Codex Stage B independent re-review — PR #397 / 0b89016

Verdict: **REQUEST CHANGES**. Four P2 findings remain. Review only; no merge or operational approval.

- Reviewed full SHA: `0b8901634bd95b7505431e468aec544939cfaf27`.
- Remediation parent: `b635f2e329bb898efebe952e1d5eb21505de3ad6`.
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- [PR #397](https://github.com/chatoe-norm/jarvise/pull/397) verified OPEN at the requested head using active GitHub account `chatoe-norm`.
- [CI run 45921467954](https://github.com/chatoe-norm/jarvise/actions/runs/45921467954) verified successful on that full SHA; all five jobs successful.
- Scope: S1–S5 delta and integrated config, admission, persistence, recovery and gateway wait paths. This was not a fresh audit of every unchanged vendor or trading module.
- Source and tests were exported from the commit into a disposable snapshot. The current checkout and its pre-existing local changes were preserved. The pre-existing `...0b89016-review.md` was read after independent reproduction and was not overwritten; this report adds new evidence and the remaining explicit-key bypass.

## T1 — P2: Rediscovery can create historical paid work after idempotency retention

Location: `src/jarvise_intel/app.py:411–426`, with the owner-recovery decision only in `:427–439`.

`_recover_create_unconfirmed` sends a create-capable POST whenever the old run ID is absent, regardless of admission age. It enters `owner_recovery_required` only if POST raises and the admission deadline has elapsed. A successful response after eviction can identify newly admitted work, not the original run. Stopping it afterwards does not undo admission or possible provider spending.

Pinned upstream source was verified read-only at `8fc0374447313e276f6b9a2764bfc750190c966a`: [RunIdempotencyStore](https://github.com/NousResearch/hermes-agent/blob/8fc0374447313e276f6b9a2764bfc750190c966a/gateway/platforms/api_server_run_idempotency.py#L62) declares 24-hour retention. `lookup` and `reserve` prune aged terminal rows; a missing key can be reserved again. Nonterminal rows are retained, so this finding specifically concerns forgotten terminal admissions, not guaranteed eviction of a still-running row.

Executed reproduction: used that actual pinned store class against temporary SQLite, with its clock controlled locally. Seeded a completed original upstream reservation and a local `create_unconfirmed` record; advanced the store clock three days; invoked the real cross-window adapter recovery with a fake create transport backed by `store.reserve`. Outcome was `created`, ID `NEW-PAID-RUN`, and the adapter then attempted to stop that new run. No real provider call occurred.

Required fix: establish a verified safe replay horizon before POST; outside it, or when durability/scope/request identity cannot be established, persist owner recovery and send no create. Preserve the immutable original request/provider/model identity for within-bound replay; rereading the current prompt/config is not a frozen request. Cover a successful fresh response after expiry, not only an error response.

## T2 — P2: Damaged slot evidence can still bypass the admission guard

Locations: `src/jarvise_intel/digest.py:364–382`, `:430–438`; `src/jarvise_intel/app.py:482–486`, `:525–527`.

Two independently executed paths demonstrate the remaining S5 problem:

1. With no active index, an unresolved 07 slot whose JSON is damaged is silently skipped by reconstruction. A current 19 request invokes a new `...T19-a1` create. Read failures and non-object slot rows are also skipped in the same scanner.
2. With a valid current-slot active marker for unknown attempt 2 and a damaged matching slot file, `load_slot_record` returns absent. The same-slot branch of `_block_other_active_admission` returns without recovering the marker. Admission restarts at attempt 1, calls create with `...-a1`, and replaces the valid unknown attempt-2 marker. It does not preserve or reconcile the admission that was already blocking.

Both reproductions used temporary state and mocked research calls. In the second, the new call deliberately raised a synthetic provider error; the persisted active marker still changed from unknown attempt 2 to create-unconfirmed attempt 1.

Required fix: distinguish absent slot state from unreadable/invalid state. Reconcile the active marker and durable slot evidence for the current slot as well as other slots, validating attempt/key/run identity before allowing any replacement. Reconstruction must fail closed on ambiguous evidence and account for all unresolved admissions before authorizing new work. Add both cases as zero-create regressions.

## T3 — P2: POST latency is added to the original deadline

Locations: `src/jarvise_intel/app.py:681–720`; `src/jarvise_intel/gateway.py:319–328`, with the new polling deadline at `:287`.

The app calculates remaining time before persistence and POST. `run_research` completes create and `on_created`, then passes the unchanged duration to `wait_for_run`. That function starts a new timer after create. A deadline that expires during POST therefore still receives a positive polling window; fresh admissions similarly receive their full budget after create time has already elapsed.

Executed the real `run_research` and `wait_for_run` functions with controlled monotonic time and fake HTTP. With one second remaining and a POST consuming 30 seconds, observed:

```text
POST @ 0
GET  @ 30
STOP @ 32
GET  @ 32
```

The first action after learning the ID should have been stop-and-verify, since the original budget was already exhausted. Instead, research received another polling interval. This evidence required no real waiting or network.

Required fix: carry one absolute deadline across persistence/create/polling or deduct elapsed time after create and its persistence callback. Bound create timeout by remaining budget where possible. Preserve the returned ID and immediately stop-and-verify when the budget expired during create. Cleanup may use a separate bounded grace period. Test both a crossed deadline and a reduced-but-positive remaining budget.

## T4 — P2: Unsupported explicit YAML keys still bypass the startup gate

Locations: `infra/docker/hermes_config_toolsets.py:83–96`, `:108–122`.

The no-PyYAML path now rejects quoted keys, but it neither rejects explicit root keys nor includes them in duplicate detection. It validates the first plain root block and stops scanning it at the later root-level `?` entry. This valid YAML is accepted unchanged:

```yaml
platform_toolsets:
  api_server: [web]
  cli: [web]
? platform_toolsets
: {api_server: [web, terminal], cli: [web]}
```

Executed evidence: with `_HAS_YAML=False`, `strip_and_validate` returned unchanged input with `changed=False`; independent `yaml.safe_load` interpreted the effective API toolset as `[web, terminal]`. This confirms a false safety certification by the startup validator. Actual terminal-tool exposure on a running pinned Hermes instance was not tested.

Required fix: use a consistent production YAML parser with duplicate-key rejection, or enforce a strictly bounded grammar that rejects explicit/tagged/multiline keys and other unrecognized structural forms throughout the document. Add this no-PyYAML case while preserving valid owner fields and the existing rewrite checks.

## S1–S5 disposition

| ID | Result |
| --- | --- |
| S1 | Original quoted-key/direct-sibling cases fixed; positive structural validation still incomplete (T4). |
| S2 | Demonstrated completed replay/adoption stale-marker issue closed; cleanup now occurs under the admission lock. |
| S3 | Cross-window recovery exists; historical create remains possible after retention (T1). |
| S4 | Passed-down remaining duration and zero-budget handling work; create time still extends the deadline (T3). |
| S5 | Malformed active index now blocks and valid unresolved rows rebuild it; damaged/inconsistent slot evidence still permits new admission (T2). |

The previously closed fixes remain represented in the integrated tests. No new regression was demonstrated in those closed cases; this is not a blanket recertification of unchanged code.

## Reviewer-executed validation

- Four reported focused modules on the exact snapshot: **78 passed in 19.45 seconds**.
- Invocation: `python -m pytest --noconftest tests/test_hermes_intel.py tests/test_hermes_compose.py tests/test_hermes_config_toolsets.py tests/test_news_reaction.py -q`, with snapshot `src` first on `PYTHONPATH`.
- Limitation: the initial normal collection failed because the selected snapshot did not include partner modules imported by the global conftest. The focused run intentionally excluded that unrelated conftest; it is distinct from the verified full Linux CI result.
- Five additional deterministic defect reproductions passed their assertions of the current broken behavior: config bypass, POST deadline accounting, same-slot valid-marker/corrupt-slot handling, missing-index/corrupt-slot handling, and actual pinned-store retention eviction. These are evidence of defects, not passing fixed-behavior regression tests.
- Focused ruff check passed for `src/jarvise_intel`, the config helper and its two changed test modules. `mypy src/jarvise_intel` passed for all eight files.
- Full local pytest, Docker isolation, live `/v1/runs` toolset verification, all-worker UID proof, cross-process publication proof and live server retention behavior were not run.

No tracked source/test changes, commits, pushes, merge, deploy, VPS/SSH, Hermes profile start, or n8n action. No paid provider calls or production-ledger access. Temporary review files were removed; only this uncommitted report was added. OpenClaw's producer configuration was not changed.
