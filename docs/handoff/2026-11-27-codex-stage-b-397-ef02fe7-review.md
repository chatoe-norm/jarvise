# Codex Stage B re-review — PR #397 / ef02fe7

Verdict: **REQUEST CHANGES**. Two P2 findings remain, plus one P3 config-compatibility regression. V1 and the demonstrated V2 crash boundary are fixed; V3 remains incomplete for managed-child scalars with explicit indentation indicators.

- Exact SHA: `ef02fe72e202ca7f58b78bfd9f1e81a1584cf655`.
- Previous reviewed SHA: `b8bbd7a6a6c378518e36c860981c87489a62e35c`.
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- [PR #397](https://github.com/chatoe-norm/jarvise/pull/397) verified OPEN at this exact head.
- [CI run 45941405761](https://github.com/chatoe-norm/jarvise/actions/runs/45941405761) verified successful on this exact SHA; all five jobs green.
- Scope: full four-file V1–V3 remediation delta and integrated admission/repair/reconstruction plus fallback config validation. Unchanged vendor/trading code was not comprehensively re-audited.
- Review used an isolated archive of the exact commit. Existing branch, local edits, and previous reports were preserved.

## W1 — P2: Handler uses stale cached state after repairing a newer active marker

Locations: `src/jarvise_intel/app.py:664–669`; initial read at `:865`, reconciliation at `:889`, and dispatch using the old value at `:895–919`.

The repair helper explicitly supports a marker ahead of its slot record: it writes the more advanced marker back to the slot. However, `handle_ingest` loaded `existing` before that repair and never refreshes it afterwards. A slot initially read as create-unconfirmed is still dispatched through create-unconfirmed/create logic even though the repair has recovered an unknown/running admission with a known run ID.

Executed reproduction with temporary state:

1. Current slot record: create-unconfirmed, attempt 1, no ID, valid request/scope hashes, original timestamp 60 seconds earlier.
2. Active marker: same slot/attempt/key, unknown, with a known accepted run ID and matching hashes.
3. The actual helper successfully writes unknown plus the known ID to the slot.
4. The handler continues with its stale cached create-unconfirmed object, overwrites that repaired state, and invokes `run_research` rather than GET/resume.
5. Fake research raises a synthetic provider error. The resulting slot/marker are create-unconfirmed without the previously recovered ID. GET count is zero.

This is the marker-ahead state the new helper deliberately accepts; it is not claimed that the normal slot-first write ordering necessarily creates it during an ordinary crash. The confirmed defect is that successful repair is immediately discarded by the caller. A real second paid admission was not demonstrated: unchanged upstream key/scope may deduplicate the extra POST. Losing the known ID and bypassing the known-run recovery path are demonstrated.

Required fix: reload the authoritative slot record after admission reconciliation/repair and before deciding resume, recovery, retry or create, or return the reconciled record explicitly. Fail closed if reloading fails. A successfully recovered unknown/running ID must be used for GET/STOP, with zero create-capable requests. Cover both marker-ahead and slot-ahead states and a transport failure after repair.

## W2 — P2: Explicit indentation indicators still bypass managed-child scalar rejection

Location: `infra/docker/hermes_config_toolsets.py:119`, `:137–140`, integrated with both structural passes.

The new scalar regex recognizes `|`, `>`, and optional chomping, but not YAML's explicit indentation indicators. The following valid YAML is still certified unchanged as a safe list configuration:

```yaml
platform_toolsets:
  api_server: |2
    - web
  cli: [web]
```

Executed cases: `|2`, `|-2`, `>2`, and `>2-`. For every case:

- The no-PyYAML helper returned unchanged input with `changed=False`.
- Independent `yaml.safe_load` found that `api_server` is a string, not a list.
- The same helper with its YAML-parser path enabled rejected the document as `toolset_not_list:api_server`.

The fallback interprets scalar content beginning with `- web` as a block list because the unsupported value indicator was not rejected. This is the remaining managed-child form of V3. Actual tool exposure or gateway behavior was not tested or inferred.

Required fix: validate the complete supported mapping/list value grammar instead of blacklisting selected scalar spellings. Reject every nonempty managed-child value that is not a supported flow list or an allowed empty/comment-only block-list introducer. Alternatively use one production YAML parser with duplicate/type validation. Cover explicit indentation and both orders of chomping/indentation indicators on API and CLI children, including the second validation pass after a rewrite.

## W3 — P3: New root-value guard rejects safe inline comments

Location: `infra/docker/hermes_config_toolsets.py:122–134`.

The root-rest helper treats an inline comment as a root value. A valid, safe existing owner config such as this is now refused as `platform_toolsets_not_mapping`:

```yaml
platform_toolsets: # research only
  api_server: [web]
  cli: [web]
```

Executed evidence: fallback raises, while the YAML-parser path accepts the same document unchanged. The prior fallback did not reject a comment on this root introducer. This can cause the startup helper to refuse a harmless annotation in an otherwise supported mapping.

Required fix: allow comment-only text after an empty mapping introducer without accepting an actual scalar value. Preserve valid comments/owner fields and test root inline comments on the no-PyYAML path. This P3 is a compatibility issue, separate from the two P2 findings.

## V1–V3 disposition

| Previous ID | Result |
| --- | --- |
| V1 | Closed for demonstrated multi-record loss: independent checks verified GET/reconciliation of A then B, zero creates while B remains running, and one new admission only when both are completed/verified failed. |
| V2 | Original running-to-unknown crash closed: injected an actual interruption between slot and marker writes, resumed after original expiry, observed STOP then GET of the known run with zero creates. The new marker-ahead repair path has the caller-state issue W1. |
| V3 | Original root literal/folded scalars and ordinary managed-child scalars now refused. Explicit indentation variants remain W2. The root guard introduces the comment regression W3. |

Earlier status, request/scope identity, terminal/adoption cleanup and POST-budget fixes remain covered by the passing focused suite. No new regression was demonstrated in their original closed cases; this is not blanket recertification of all unchanged behavior.

## Reviewer-executed checks and limits

- Exact-snapshot focused suite: **92 passed in 24.54 seconds** for `test_hermes_intel`, `test_hermes_compose`, `test_hermes_config_toolsets`, and `test_news_reaction`.
- Invocation: `python -m pytest --noconftest ... -q`, snapshot `src` first on `PYTHONPATH`. Unrelated global partner conftest fixtures were excluded. This local focused result is distinct from the verified full Linux CI result.
- Focused `ruff check` passed for `src/jarvise_intel`, config helper and the two changed test modules.
- `mypy src/jarvise_intel` passed for all eight files.
- Thirteen independent deterministic checks: seven fixed-behavior checks for V1–V3; six assertions demonstrating current defects (four scalar indicators, one comment rejection and one stale-state repair). Assertions of current broken behavior are reproductions, not repaired-behavior regression tests.
- All extra checks used temporary state, synthetic credentials and fake transport. No upstream runtime/provider calls were used.
- Not run: full local pytest, live HTTP `/v1/runs` toolset, all-worker UID proof, cross-process publication proof, live idempotency namespace/durability/retention checks, Docker/Hermes startup or VPS checks.

No tracked source/test edits, commits, pushes, merge, deploy, VPS/SSH, Hermes profile, n8n, paid calls or production-ledger access. Temporary review files were removed; this uncommitted report is the only added artifact. Existing local files and OpenClaw producer configuration were preserved. STOP remains in force.
