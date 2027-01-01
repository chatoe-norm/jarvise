# Codex Stage B re-review — PR #397 / b8bbd7a

Verdict: **REQUEST CHANGES**. Three P2 findings remain in the integrated recovery/config paths. The original U1/U2/U4 cases are closed; the original U3 callback-crash case is fixed, but another ordinary write boundary remains broken.

- Exact reviewed SHA: `b8bbd7a6a6c378518e36c860981c87489a62e35c`.
- Previous reviewed SHA: `9586a6e0646e8043220637c94cbcb9fe0ed2235f`.
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- [PR #397](https://github.com/chatoe-norm/jarvise/pull/397) verified OPEN at the requested head.
- [CI run 45939565975](https://github.com/chatoe-norm/jarvise/actions/runs/45939565975) verified successful on the exact SHA, all five jobs green.
- Scope: full five-file remediation delta plus integrated admission/reconstruction, persistence, restart recovery, and fallback config validation. This was not a fresh audit of all unchanged vendor/trading internals.
- The checkout is on another branch with pre-existing edits. Validation used an isolated archive of the exact commit, with snapshot `src` first on `PYTHONPATH`. Existing local files and previous reports were preserved.

## V1 — P2: Reconstructing one admission can hide another unresolved admission

Locations: `src/jarvise_intel/app.py:615–625`, `:737–747`; also marker-only post-reconciliation checks at `:756–762`.

When the active index is missing, reconstruction scans all unresolved slot files but indexes only the oldest. If that admission reconciles to terminal, its marker is cleared and the same request proceeds to create current-slot work without reconsidering the remaining durable rows. The second unresolved slot is no longer represented by the marker and is ignored.

Executed request-level reproduction using temporary state and fake research/GET/STOP:

1. Index absent; two valid unknown slot rows A=`2026-11-26T19` and B=`2026-11-27T07`, each with a run ID and different original key.
2. Request current slot C=`2026-11-27T19`.
3. Oldest A is stop/read-verified completed and its no-news artifact is published.
4. The handler invokes create for C (`jarvise-hermes-ingest-2026-11-27T19-a1`). B remains unknown and is never read back. The new current-slot admission replaces the marker.

The fake new research call deliberately raised a synthetic provider error after capturing the key; no paid call occurred. This reproduction assumes an inconsistent/recovered state with multiple unresolved records. It does not claim a clean single-admission lifecycle necessarily generates that state. Reconstruction must nevertheless not treat existing unresolved evidence as permission to spend.

Required fix: before any new admission, account for every unresolved durable record. Re-scan after terminal reconciliation or fail closed immediately on multiple unresolved admissions with an explicit recovery state. Do not infer system-wide clearance from one marker disappearing. Add a zero-create test with A terminal and B still unknown, plus multiple terminal/adopted records preceding an unresolved one. This is a remaining reconstruction gap, not a new defect introduced by status canonicalization.

## V2 — P2: The later running-to-unknown crash boundary still blocks known-run recovery

Locations: `src/jarvise_intel/app.py:312–314`, `:339–450`, `:675–691`.

The U3 repair recognizes only a `create_unconfirmed` marker with a same-attempt/key `running` or `unknown` slot. A normal resume also transitions `running` to `unknown` and persists the slot before updating the marker. A crash between those writes leaves a `running` marker and an `unknown` slot for the same attempt/key/run ID. The status equality check still refuses this state before resuming or stopping the known run.

Executed fault injection at the real persistence seam:

- Start with matching running slot and marker, with the original accepted run ID.
- Resume GET returns running; `_handle_resume` writes unknown slot state.
- Simulate process death when the subsequent active-marker write begins.
- Restart the request path after advancing the injected clock beyond the original 600-second deadline.
- Two retries return 409 `marker_slot_mismatch:status`; no further GET or STOP occurs, although the run ID is durable in both records.

All transport was mocked. Another slot has a different reconciliation path, so this is not described as a permanent block across all future windows. Within the current slot, however, a routine crash can prevent result recovery and deadline enforcement for hours.

Required fix: reconcile all valid forward transitions for the same verified admission/run, including running-to-unknown, while rejecting contradictory identities and blocking new creates. Prefer one authoritative durable admission record or a consistent transition/reconciliation rule over enumerating only the first observed crash boundary. Add fault-injection/restart tests around both writes for every nonterminal transition and retain the original U3 regression.

## V3 — P2: Fallback validator certifies a scalar root as a toolset mapping

Location: `infra/docker/hermes_config_toolsets.py:125–130`, integrated with the child scanner at `:142–217`.

The fallback parser recognizes the root key but does not validate the value after its colon. It then parses indented text as mapping children even when YAML defines that text as a block scalar. Both literal and folded scalar forms are accepted unchanged:

```yaml
platform_toolsets: |
  api_server: [web]
  cli: [web]
```

Executed evidence for both `|` and `>`:

- `_HAS_YAML=False`: `strip_and_validate` returns unchanged input with `changed=False`.
- Independent `yaml.safe_load`: `platform_toolsets` is a string, not a mapping containing validated API/CLI lists.
- The same helper with `_HAS_YAML=True` rejects the same document as `platform_toolsets_not_mapping`.

This confirms false safety certification and inconsistent validation between the production fallback and the YAML-parser path. Actual gateway behavior or dangerous tool exposure for this malformed configuration was not tested or inferred. This is a remaining integrated parser defect, not a regression caused by the new tag rejection.

Required fix: enforce the supported mapping/list value grammar and types, including root-line values and scalar indicators, or use one production YAML parser with duplicate/type validation. Reject block scalars where mappings/lists are required. Add literal/folded root and managed-child scalar cases, and retain the successful tag/explicit-key/quoted-key and rewrite regressions.

## U1–U4 disposition

| Previous ID | Disposition |
| --- | --- |
| U1 | Closed for demonstrated key rotation: scope is persisted and checked. Additional independent same-slot checks confirmed changed key, changed gateway URL and absent scope all refuse before create. Live upstream namespace/durability remains an activation verification gap. |
| U2 | Closed for demonstrated statuses: unknown/non-string status blocks; whitespace-suffixed unknown is consistently canonicalized and remains unresolved. No create in these independent checks. V1 concerns retaining all reconstructed admissions, a separate remaining state-recovery issue. |
| U3 | Original create-callback crash closed: independently injected that exact crash and observed repair plus GET of the original run, with no second create. Later running-to-unknown boundary remains open (V2). |
| U4 | Original standard and verbatim tag cases closed: both refused on the no-PyYAML path. Mapping/list type certification remains incomplete (V3). |

Earlier terminal/adoption cleanup and POST-time budget fixes remain covered by the passing focused suite. No new regression was demonstrated in those closed cases; this is not blanket recertification of unchanged paths.

## Reviewer-executed verification and limits

- Exact-snapshot focused suite: **87 passed in 13.13 seconds** for `test_hermes_intel`, `test_hermes_compose`, `test_hermes_config_toolsets`, and `test_news_reaction`.
- Invocation: `python -m pytest --noconftest ... -q`, with snapshot source first on `PYTHONPATH`. Unrelated global partner conftest fixtures were excluded; this is distinct from the verified full Linux CI result.
- Focused ruff check passed for `src/jarvise_intel`, the config helper, and the two changed test modules.
- `mypy src/jarvise_intel` passed for all eight source files.
- Thirteen additional deterministic checks: nine successful fixed-behavior checks for U1–U4, plus four assertions demonstrating the remaining defects (two scalar styles, one crash boundary and one multi-record rebuild). The latter are observations of broken behavior, not passing regression tests for repaired code.
- Pinned upstream configuration source was read through GitHub only; no Hermes runtime was started. Findings above rely on local adapter/helper reproductions, not an assumed upstream runtime result.
- Not run: full local pytest; live HTTP `/v1/runs` toolset; all-worker UID proof; cross-process publication proof; live namespace/durability/retention measurements; Docker/Hermes startup; VPS checks.

No tracked source/test changes, commits, pushes, merge, deployment, VPS/SSH, Hermes profile, n8n, paid provider call or production-ledger access. Temporary review files were removed; this uncommitted review is the only added artifact. OpenClaw producer configuration was not changed. The explicit STOP remains in force.
