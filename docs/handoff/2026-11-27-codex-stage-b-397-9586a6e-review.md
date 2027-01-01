# Codex Stage B re-review — PR #397 / 9586a6e

Verdict: **REQUEST CHANGES**. Four P2 findings remain. This review grants no merge, deploy or operational approval.

- Exact head: `9586a6e0646e8043220637c94cbcb9fe0ed2235f`.
- Previous reviewed head: `0b8901634bd95b7505431e468aec544939cfaf27`.
- PR base: `438e68785e7c3389fa1529be3b88c498c48ce3b4`.
- [PR #397](https://github.com/chatoe-norm/jarvise/pull/397) was verified OPEN at this exact head.
- [CI run 45937022072](https://github.com/chatoe-norm/jarvise/actions/runs/45937022072) was verified successful on this exact SHA, all five jobs green.
- Scope: complete six-file T1–T4 remediation delta and integrated admission, slot persistence, restart recovery, deadline and startup-config paths. Unchanged upstream/vendor/trading internals were not comprehensively re-audited.
- The checkout is on another branch with pre-existing local changes. Tests and reproductions used a disposable archive of the requested commit with its `src` first on `PYTHONPATH`; no checkout or source changes were made.

## U1 — P2: Request-body identity does not protect the upstream replay namespace

Locations: `src/jarvise_intel/app.py:234–252`, `:481–505`, and `:824–885`.

The frozen hash covers instructions, input, provider and model. It does not bind replay to the original gateway/auth namespace. Rotating the gateway API key while a create response is unconfirmed leaves the request hash unchanged, so the adapter resends the key under the new credentials.

Pinned Hermes explicitly namespaces idempotency by profile and expected API key. Its [scope function at source pin 8fc0374](https://github.com/NousResearch/hermes-agent/blob/8fc0374447313e276f6b9a2764bfc750190c966a/gateway/platforms/api_server_runs.py#L420) hashes those two values. The same request and idempotency-key string in a different scope is a new admission, including while the original scope still contains a running reservation. The 23-hour age check does not prevent this.

Executed reproduction: loaded the actual pinned `RunIdempotencyStore` and the actual scope function extracted from pinned source. Used temporary SQLite and synthetic keys. Seeded an original running reservation plus the local create-unconfirmed slot/marker, with 60 seconds elapsed. Changed only the synthetic API key and invoked the real adapter handler with a fake research transport backed by the store. The request hash still matched, upstream reservation returned `created` for `SECOND-PAID-RUN`, the handler returned 200, and the original reservation remained running. No real HTTP/provider call or real credential access occurred.

Required fix: bind each admission to a non-secret representation of the original replay namespace, including gateway/profile/auth identity as applicable. Refuse create-capable replay when that identity changed or cannot be established; retain owner recovery. Require durable replay guarantees rather than assuming the age/body hash alone is sufficient. Add a key-rotation regression asserting zero creates while the old admission is unresolved.

## U2 — P2: Unknown or noncanonical slot statuses are still treated as no unresolved admission

Locations: `src/jarvise_intel/digest.py:364–385`, `:409–412`.

The slot validator only rejects a missing/empty status. A non-empty unrecognized status is accepted, then skipped by the unresolved scanner. There is also an inconsistent-normalization path: validation strips whitespace for its local checks, but returns the original record; reconstruction compares the unstripped value. A record with `status: "unknown "` therefore passes the blocking-row field checks and is then skipped.

Executed two request-level reproductions with no active index: seeded an old unresolved slot with a run ID, then changed its status to `unkn0wn` or `unknown `. In both cases the real handler ignored the existing evidence and invoked a new current-slot `...T19-a1` research admission. The fake research call raised a synthetic provider error after capturing the key; the handler returned 502 rather than blocking before create.

Required fix: validate an explicit supported status set, including any intentionally supported legacy terminal statuses. Unknown statuses must represent ambiguous state, not terminal evidence. Reject noncanonical values or normalize once in the returned record and use that canonical result consistently. Add missing-index plus unknown/whitespace/non-string status tests with zero new creates. Retain the new unreadable/malformed/non-object protections.

## U3 — P2: A normal crash between the two admission writes prevents known-run recovery

Locations: `src/jarvise_intel/app.py:287–289`, `:625–631`.

The admission writer persists the slot before the active marker. After create succeeds, a crash between those writes leaves a durable `running` slot with the accepted run ID and the previous `create_unconfirmed` marker for the same attempt/key. The new same-slot equality check treats this expected forward transition as invalid and returns before `_handle_resume` can read or stop the known run.

Executed fault injection at the real write boundary: the first pre-create slot/marker write succeeded; the fake create invoked the real `on_created` callback; active-marker persistence raised a simulated process crash after the running slot had been written. After restarting the request path, two same-slot retries each returned 409 `marker_slot_mismatch:status`. The accepted run ID remained durable, but GET/STOP call counts were zero. The mismatch persists for requests to that slot; another slot has a different reconciliation path, so this is not claimed to block every future window permanently.

This can prevent a completed run from being recovered in its intended window or leave a running admission without deadline enforcement until a later reconciliation.

Required fix: recognize allowed forward transitions for the same verified slot/attempt/key, repairing the stale index from authoritative evidence and reconciling the persisted run ID while keeping new creates blocked. Alternatively make one durable admission record authoritative so an index update cannot invalidate it. Preserve fail-closed behavior for contradictory identities. Add a crash/restart test at each slot/index write boundary; damaged JSON alone does not exercise this case.

## U4 — P2: Standard YAML tag forms still bypass the fallback config gate

Location: `infra/docker/hermes_config_toolsets.py:106–107`, integrated with root-block scanning at `:119–133`.

The new tag check matches only `!` immediately followed by an ASCII letter. It misses standard `!!str` and verbatim `!<tag:yaml.org,2002:str>` tags. Either can spell another semantic `platform_toolsets` root after the safe plain block without entering the explicit-key or quoted-key checks.

Executed no-PyYAML reproduction:

```yaml
platform_toolsets:
  api_server: [web]
  cli: [web]
!!str platform_toolsets:
  api_server: [web, terminal]
  cli: [web]
```

`strip_and_validate` accepted this unchanged with `changed=False`. Independent `yaml.safe_load` resolved the effective `api_server` to `[web, terminal]`. Replacing `!!str` with `!<tag:yaml.org,2002:str>` produced the same result. This is confirmed false certification by the startup gate; actual terminal-tool exposure on a running pinned Hermes gateway was not tested.

Required fix: use one production YAML parser with duplicate-key rejection, or enforce a genuinely bounded grammar that refuses every unsupported tag/key form, including standard and verbatim tags. Add both no-PyYAML cases and retain owner-field preservation/rewrite tests.

## T1–T4 disposition

| Previous ID | Result |
| --- | --- |
| T1 | Original age/hash cases fixed: independently verified age exactly 23h, absent hash and changed prompt all return owner recovery with zero POSTs. Scope identity remains incomplete (U1). |
| T2 | Original malformed-slot/index and attempt-2 overwrite cases fixed. Unknown-status reconstruction remains open (U2); the new same-slot comparison introduces the crash-recovery problem U3. |
| T3 | Closed for the demonstrated POST/on-created latency defect: one monotonic budget deducts elapsed create/callback time and the expired-during-create path stop-verifies immediately. The new full and partial create-budget regressions pass. |
| T4 | Original explicit `? platform_toolsets` case fixed. Standard tag spellings still evade the claimed tag refusal (U4). |

The demonstrated S2 terminal/adoption cleanup remains represented in the passing focused tests. U3 concerns a different, nonterminal crash boundary. No new regression was demonstrated in the other earlier closed cases; this is not a blanket certification of all unchanged paths.

## Reviewer-executed checks and limits

- Exact-snapshot focused suite: **83 passed in 13.66 seconds** for `test_hermes_intel`, `test_hermes_compose`, `test_hermes_config_toolsets`, and `test_news_reaction`.
- Invocation used `python -m pytest --noconftest ... -q`, with snapshot `src` first on `PYTHONPATH`. Global unrelated partner fixtures were excluded, consistent with the previous review. This focused local result is separate from the verified full Linux CI result.
- Focused `ruff check` passed for `src/jarvise_intel`, `infra/docker/hermes_config_toolsets.py`, `tests/test_hermes_intel.py` and `tests/test_hermes_config_toolsets.py`.
- `mypy src/jarvise_intel` passed for all eight source files.
- Nine additional deterministic checks: six assertions demonstrating the four defects above, plus three passing fixed-behavior checks for T1 age/hash/prompt refusal. Reproductions asserting current broken behavior are evidence of defects, not passing regression tests for a repaired implementation.
- Pinned upstream scope/store source read through GitHub only. The temporary store used actual pinned namespace/reservation logic; import shims supplied unrelated module dependencies and bypassed WAL setup, not scope/reservation behavior.
- Not run: full local pytest; live HTTP `/v1/runs` toolset; all-worker UID proof; cross-process publication proof; live retention/durability measurements; Docker/Hermes profile startup.

No tracked source/test edits, commits, pushes, merge, deployment, VPS/SSH, Hermes profile, n8n, paid provider call or production-ledger access. Temporary snapshot/reproduction files were removed; this uncommitted review is the only added artifact. Existing local files were preserved. OpenClaw producer configuration was not changed.
