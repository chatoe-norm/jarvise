# Hermes profile startup and non-billing runtime verification

Result: **Hermes profile is running; all three services are healthy.** OpenClaw remains the production digest producer. No paid research run or canonical cutover was performed.

Verified on the VPS at **2026-11-27 14:20 Asia/Bangkok**, with a final read-only toolset status check afterwards.

## Running code and operational scope

- VPS checkout: `dc645f3470cfdbd08fa08d2682ccce663f13d45c`, the merge of PR #397.
- Reviewed feature head: `16afead77407504430772a7ce47b4fe7e64b6645`.
- CI/Deploy queue was idle before startup.
- All four required owner-provided settings are SET. Gateway and adapter auth match, and provider/model match the owner-selected OpenRouter/Gemini pin. No values were printed or changed.
- Effective producer remains OpenClaw; live autotrading remains off; adapter output remains confined to `pilot-digests`.
- Available memory before startup was approximately 11 GB; after startup approximately 10.8 GB. Disk usage after pulling/building was 40%, with approximately 117 GB available.

## Actions completed

1. Pulled only the reviewed gateway image pin: `nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9`.
2. Built `jarvise-hermes-egress:local` and `jarvise-hermes-ingest:local` from a narrow `git archive` of merged source and their Dockerfiles. The build context contained no `.env`, secret files or production data.
3. The Hermes state directories had not yet been created on this host. Initialized only `data/hermes/gateway`, `adapter` and `pilot-digests`, with gateway UID/GID 10000 and adapter/output UID/GID 1000. Seeded a missing gateway config from the merged reviewed template, matching the initialization contract in the deploy script. No existing state or secret file was overwritten.
4. Started only `hermes-egress`, `hermes`, and `hermes-ingest`, explicitly naming services and using `--no-deps`. Existing services were not recreated.
5. Tested one graceful restart of the idle gateway only, allowing the full 90-second stop interval. It returned healthy; authenticated HTTP and UID checks passed again afterwards.

## Runtime checks

| Check | Observed result |
| --- | --- |
| Three Hermes service health checks | All running / healthy |
| Gateway health | HTTP 200 |
| Gateway unauthenticated protected route | HTTP 401 |
| Gateway authenticated capabilities | HTTP 200; bearer auth required |
| Upstream idempotency capability | Supported, durable, retention 86400 seconds |
| HTTP `/v1/toolsets` | Only `web` enabled, configured=true; tools `web_search` and `web_extract` |
| MCP SDK initialize + tools/list | Only `web_search`, `web_extract`; no tool invocation |
| Actual API-listener UID | 10000 for all four UID fields; listener threads also UID 10000, verified again after restart |
| Adapter health | HTTP 200 |
| Adapter unauthenticated ingest | HTTP 401 |
| Adapter authenticated invalid-slot probe | HTTP 400 `invalid_slot`; rejected before any provider/create work |
| Adapter process UID | 1000 |
| Direct public TCP from gateway and adapter | Blocked |
| Proxy CONNECT to loopback, metadata and private address | HTTP 403 for 127.0.0.1, 169.254.169.254 and 10.0.0.1 |
| Proxy CONNECT to example.com:443 | HTTP 200 |
| Host port bindings | None on all three Hermes services |
| Actual networks | Gateway: hermes_net/hermes_api; adapter: hermes_api/hermes_ingress; proxy: hermes_net/hermes_egress |
| Independent-process publication | Two processes completed, exactly one file, one original plus one replay, identical hashes |
| Publication probe state | Only a temporary directory inside adapter `/tmp`; automatically removed |
| Production pilot output | Zero Markdown files; no actual digest generation |
| Adapter admission JSON | Zero live state records |
| Existing jobs/web/n8n/OpenClaw/Redis/Qdrant | All healthy, same container IDs as before startup |
| VPS tracked source | Clean after the operations |

Observed steady memory in one sample: gateway approximately 333 MiB, adapter 21 MiB and proxy 11 MiB. These are idle samples, not a load test.

## Probe details and limits

- The first socket-owner probe ran as container root and could not attribute another UID's file descriptors. Repeating the attribution as the actual `hermes` user established the listening process and thread UIDs; no root API listener was observed.
- An initial pipe-and-EOF MCP probe did not produce a usable discovery result, and one SDK attempt did not complete. A later complete SDK initialize/list-tools session succeeded. The pinned CLI emitted an install-artifact synchronization warning; dependencies and image pin were left unchanged. This is recorded separately from the successful discovery result.
- Docker's EXPOSE metadata initially appeared in a broad publisher-list check. Actual HostConfig.PortBindings were checked directly afterwards: all three are empty. No host port was published.
- The idempotency capability check verifies the live advertised durable store and retention; it does not prove recovery of a billed, accepted request after a real provider/network failure.
- HTTP toolset enumeration and MCP discovery verify advertised configured surfaces. Actual model execution and tool execution inside a `/v1/runs` agent were not exercised.

## Remaining stage

The isolated stack is ready for an explicitly authorized paid pilot, subject to that pilot's model/tool/budget checks. Still unrun:

- One real research run and validated pilot digest, including actual runtime provider/model identity and usage/cost.
- Real web-search/extract behavior and failure handling during research.
- Accepted-run recovery across a real upstream interruption.
- Normal redeploy ownership smoke test with this running profile.
- Canonical cutover prerequisites, including the shadow-study gate, workflow backups, single-writer switch and two scheduled-run observation.

No n8n import/activation/restart, producer switch, OpenClaw stop, paid model/tool call, `.env`/PEM edit, trading-setting change, or production-ledger experiment occurred. Existing service IDs confirm they were not recreated. LearningYard was not modified. This local report is uncommitted; it is operational evidence, not a new deployment.
