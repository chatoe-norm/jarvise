# Codex Stage B re-review — PR #397 / 16afead

Verdict: **APPROVE for the reviewed dormant Stage A code/remediation scope.** W1–W3 are closed. No additional actionable findings were identified in this review.

This records Codex's code-review result. It is not evidence that a merge/deploy occurred or that a running Hermes pilot has passed runtime checks. The latest owner message explicitly says STOP for merge, deploy, VPS, Hermes profile, n8n and paid calls; none was performed.

## Exact identity and scope

- Reviewed SHA: `16afead77407504430772a7ce47b4fe7e64b6645`.
- Previous reviewed SHA: `ef02fe72e202ca7f58b78bfd9f1e81a1584cf655`.
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- [PR #397](https://github.com/chatoe-norm/jarvise/pull/397) verified OPEN at the reviewed SHA.
- [CI run 45946683896](https://github.com/chatoe-norm/jarvise/actions/runs/45946683896) verified successful on that full SHA, with all five jobs successful.
- Read-only GitHub inspection used active account `chatoe-norm`.
- Scope: complete four-file W1–W3 delta, integrated admission dispatch after repair/reconstruction, known-run recovery and deadline behavior, and both fallback config-validation passes.
- Tests ran from a disposable archive of the exact commit with its `src` first on `PYTHONPATH`. The existing checkout, edits, and prior reports were preserved. This was not a fresh audit of all unchanged vendor/trading code.

## W1–W3 closure

| ID | Evidence and disposition |
| --- | --- |
| W1 | Closed. Handler reloads durable slot state after `_block_until_no_other_unresolved` before dispatch. Marker-ahead running/unknown records resume the recovered ID instead of entering create. Independently checked both marker statuses, GET success/error, and expired/unexpired original deadlines: eight combinations, zero create/POST calls, original ID retained. Expired cases STOP then GET the known run. |
| W2 | Closed. Managed-child values are now whitelisted as supported flow lists or empty/comment-only block-list introducers; other scalar values are refused. Independently checked eight explicit indentation/chomping indicators on each managed key: `|2`, `|-2`, `|2-`, `>2`, `>2-`, `>-2`, `|9+`, `>+9`, sixteen refusals. Both structural passes use the shared value check. |
| W3 | Closed. Comment-only root text is accepted, while real scalar values remain rejected. Independently checked root comments with flow and dash lists, owner-model preservation, and a mixed flow/dash skills-removal rewrite that revalidates and is idempotent. |

The prior V1 multi-record and V2 crash-boundary fixes remain covered in the passing committed suite. An extra independent reconstruction case also started with a current known run plus two other unresolved rows; the handler completed the other two, resumed the original current run, restored its active marker and sent no create.

No previously closed issue was demonstrated to regress in these checks. The approval applies to the reviewed code scope and exact SHA, not all possible runtime behavior.

## Reviewer-executed validation

- Reported focused modules on the exact snapshot: **94 passed in 24.51 seconds**.
- Invocation: `python -m pytest --noconftest tests/test_hermes_intel.py tests/test_hermes_compose.py tests/test_hermes_config_toolsets.py tests/test_news_reaction.py -q`, with snapshot source first on `PYTHONPATH`.
- Local limitation: unrelated global partner conftest fixtures were excluded, consistent with prior reviews. This focused Windows result is distinct from the separately verified full Linux CI result.
- Focused ruff check passed for `src/jarvise_intel`, config helper and its two changed test modules.
- `mypy src/jarvise_intel` passed for all eight files.
- **28 additional independent closure checks passed in 0.43 seconds**: sixteen scalar refusals, eight repaired-run recovery combinations, two commented-root/list combinations, one rewrite/idempotency check and one multi-record/current-run preservation check.
- Extra checks used only temporary local state, synthetic credentials and fake transport. No real provider calls were made.

## Runtime verification still outstanding

These are separate from the code-remediation approval and must be assessed at the appropriate pilot/activation stage:

- Actual HTTP `/v1/runs` toolset on pinned Hermes.
- All-worker UID proof.
- Cross-process publication proof.
- Live upstream idempotency namespace/durability/retention behavior and restart behavior.
- VPS health/resources/ownership and the existing owner-managed configuration prerequisites.

No full local pytest, Docker/Hermes startup, VPS/SSH, n8n or paid pilot was run. OpenClaw's producer configuration was not changed. This report does not authorize a canonical producer/workflow switch or live trading.

## Resulting state

Codex Stage B code remediation is approved at `16afead77407504430772a7ce47b4fe7e64b6645`; there is no outstanding W1–W3 code blocker from this review. The PR remains open/unmerged. Any subsequent changed head needs its delta assessed before using this approval.

No tracked source/test edits, commits, pushes, merge, deploy, VPS access, Hermes profile, n8n, paid calls or production-ledger access occurred. Temporary review files were removed; this uncommitted review is the only added artifact. The latest explicit STOP was preserved.
