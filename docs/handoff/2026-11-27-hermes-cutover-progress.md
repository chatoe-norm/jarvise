# Hermes cutover progress — steps 1–4

Updated: 2026-11-27 15:50 Asia/Bangkok

| Step | Status |
| --- | --- |
| 1 Pilot digest | blocked — real run executed, publication refused |
| 2 Single writer | not started |
| 3 Two scheduled runs | not started |
| 4 Stop OpenClaw | not started |

## Runtime

- VPS SHA: `dc645f3470cfdbd08fa08d2682ccce663f13d45c` (merge of reviewed `16afead`)
- Hermes, jobs, web, n8n, OpenClaw, Redis, Qdrant: healthy at the pilot attempt
- OpenClaw is still the canonical producer. Live trading is off. No `.env` edit.
- Canonical digest manifest: 56 files hashed to `/tmp/canon-digest-manifest.json` on the VPS before the pilot. No canonical file was written by this attempt.
- Shadow-veto score (read-only `jarvise paper shadow-veto score --json`): `window_closed=true`, `n_scored=64`, `elapsed_days=39.8`, `passed=false`. The open-window producer gate is closed by the pre-registered count. This does not by itself authorize cutover.

## Step 1 evidence

- Slot: `smoke-2026-11-27T19`
- Run: `run_2265bfacb8ae41d791814006124c04bd`
- Admission: `invalid_result` / `provider_mismatch` / attempt 1
- Idempotency key: `jarvise-hermes-ingest-smoke-2026-11-27T19-a1`
- Started: `2026-11-27T08:37:01Z`
- GET status: `completed`
- Output length: 1455. No pilot Markdown file was published.
- Usage: input 52529, output 3284, total 55813. Dollar cost unknown.
- Executed model field: `google/gemini-3.8-flash` (top-level `model`)
- `runtime.provider` and `runtime.model` were empty. `route_source=raw_request`. `requested` matched the pin (`openrouter`, `google/gemini-3.8-flash`).
- No second create was sent.

The pinned adapter refuses to publish when actual runtime identity is blank. That refusal is still in production. A parser fix is open and unmerged:

- PR: https://github.com/chatoe-norm/jarvise/pull/399
- SHA: `0f973508cfa1f609c877cd5c8772963894e9b938`
- CI: https://github.com/chatoe-norm/jarvise/actions/runs/45967998695
- Claude Sonnet review could not start (usage limit). This change is not a UI/docs review, so it was not merged under the Sonnet-unavailable fallback.
- After a reviewed deploy, the same run id must be re-read. Do not create another paid pilot.

## Not done

No n8n import, producer switch, OpenClaw stop, or second paid research call.
