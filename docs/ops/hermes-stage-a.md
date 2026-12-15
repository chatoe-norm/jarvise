# Hermes Stage A — dormant OpenClaw replacement path

Status (2026-12-10): **OpenClaw is retired.** Hermes is the canonical digest producer via this change. The production `openclaw` container is already stopped, and compose no longer has an `openclaw` service or `openclaw_net`. Rollback cannot restore OpenClaw from compose: deactivate the Hermes n8n workflows, stop `hermes-ingest`, and leave published digests immutable. Stage A isolation rules in this file still bind the Hermes containers. Smoke (`JARVISE_HERMES_SMOKE=1`) still refuses unless the digest directory's final name is `pilot-digests`. The post-merge ops runbook below is the owner procedure after this branch merges. Agents report VPS `.env` keys as set or EMPTY and do not print values.

## Pins (resolved 2026-11-26)

| Item | Value |
| --- | --- |
| Runtime image | `jarvise-hermes:local`, built from `infra/docker/Dockerfile.hermes` |
| Base `FROM` (linux/amd64) | `nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9` |
| Image tag (human, base only) | `nousresearch/hermes-agent:v0.23.4` |
| Manifest list digest | `sha256:ef0650d523ee1b5ab32c779acabc446d9936869a9932591553688a62bcf0c42f` |
| Library in the gateway image | `src/jarvise_trader` only, at `JARVISE_TRADER_ROOT` default `/opt/jarvise/src`. `PYTHONPATH` prepends that root so `/opt/hermes/.venv/bin/python` can `import jarvise_trader`. `HERMES_UID` / `HERMES_GID` default `10000`. |
| Source revision | `8fc0374447313e276f6b9a2764bfc750190c966a` |
| Runtime user | `hermes` UID/GID `10000` |
| Entrypoint | `/opt/jarvise/hermes-entrypoint.sh` → image `/opt/hermes/docker/entrypoint-dispatch.sh` (s6; do not drop dispatch) |
| Gateway command | `gateway run` (empty image `Cmd` would fall through to chat) |
| Plugin | Vendored `config/hermes/plugins/mcp-serve/` = official-plugins commit `80025332933bf84fb3c7b68f369d9fe59a771e98` (`mcp-serve` 1.0.1). Init restores from the read-only vendor when the **tree hash** differs; probes run as uid `hermes`; no install from floating `main`. |
| MCP mode | `hermes mcp-serve --tools-only` (no conversation bridge, no `messages_send`, no `permissions_*`) |
| HTTP `/v1/runs` toolsets | `web` and `mcp-jarvise-context` (`skills` removed — `skill_manage` is a persistent write path). CLI stays `web` plus `no_mcp`. MCP may still list `skill_view` / `skills_list`. |

`HERMES_PROVIDER` and `HERMES_MODEL` have no silent default. Empty values make `/ingest` return `503 provider_unconfigured`. `fallback_providers: []` in the template. Do not use `openrouter/openrouter/auto`. Hermes takes its provider credential from the host variable `JARVISE_HERMES_OPENROUTER_KEY`, which compose injects as `OPENROUTER_API_KEY` inside the `hermes` container only. Jobs keeps the shared `OPENROUTER_API_KEY` for auto-decide and shadow veto. The Hermes key does not fall back to that shared key, and it is not `JARVISE_HERMES_API_KEY` (the adapter↔gateway password). The owner caps the Hermes key on the OpenRouter account (intended cap $50). That cap is not a Jarvise runtime constant.

**Config seeding:** a missing `data/hermes/gateway/config.yaml` is copied from `config/hermes/config.yaml.template` by `infra/docker/init-hermes-plugins.sh`, and again by the image `stage2-hook.sh` `seed_one` only when the file is still missing. An existing file is not copied over from the template. On container start, `infra/docker/hermes_config_toolsets.py` migrates only marker-bounded regions when `HERMES_CONTEXT_MCP` is exactly `1`, and removes those regions for any other value (including unset). The markers are `# >>> jarvise-context-mcp (managed) <slot> >>>` and `# <<< jarvise-context-mcp (managed) <slot> <<<` for slots `api_server`, `cli`, and `mcp_servers`. The bytes inside them come from this template. Markers and the root `mcp_servers:` key are exact column-zero lines. Indented copies, including examples inside block scalars and notes, are not markers. Flag `1` exits nonzero on a file it will not migrate, so the container does not start. Flag off follows [Flag-off precedence](#flag-off-precedence): it removes paired column-zero marker regions only and does not parse or validate owner YAML. Owner YAML safety in that mode is the owner's responsibility. A symlink, a non-regular file, or an open error refuses startup in every mode, including flag-off and --check: the open uses O_NOFOLLOW and the fstat of that descriptor is the unchanged-check baseline. With `HERMES_CONTEXT_MCP` exactly `1`, `infra/docker/hermes_config_toolsets.py` then validates the file: strip only an exact list item `skills` under `platform_toolsets.api_server` / `cli`, then require `web` in each set. `api_server` may be `{web}` or `{web, mcp-jarvise-context}`. `cli` may be `{web}` or `{web, no_mcp}`. An already-seeded `{web}` file still starts. Prefers `yaml.safe_load` when PyYAML is present (CI); the pinned Hermes image has no PyYAML, so a structural subset parser handles block/flow lists for those two keys only — it does **not** refuse merely because an unrelated nested `skills:` key exists, and it is not the old text-regex check. Unsafe toolsets (`terminal`, `file`, `skill_manage`, …) refuse start without rewriting. When already valid, the file bytes are left unchanged so model/provider/credential keys are stable. The image may still rewrite the file for a schema migration (`_config_version`). That migration is not a template render. The dashboard slot is compose env `HERMES_DASHBOARD`, not a key in this file. See [Hermes Desktop และค่าที่อยู่ถาวร](#hermes-desktop-และค่าที่อยู่ถาวร).

## Network shape (R1)

| Network | Internal | Members |
| --- | --- | --- |
| `hermes_net` | yes (IPv6 off) | `hermes`, `hermes-egress` |
| `hermes_api` | yes (IPv6 off) | `hermes`, `hermes-ingest` |
| `hermes_ingress` | yes (IPv6 off) | `hermes-ingest`, `n8n` |
| `hermes_dashboard` | yes (IPv6 off) | `hermes`, `hermes-dashboard-proxy` |
| `hermes_publish` | **no** (masquerade off, IPv6 off) | `hermes-dashboard-proxy` only |
| `hermes_egress` | **no** (sole public Hermes route) | `hermes-egress` only |
| `hermes_tools` | yes (IPv6 off) | `hermes`, `jarvise-context-mcp` |
| `hermes_firecrawl` | yes (IPv6 off) | `hermes`, `hermes-firecrawl-proxy` |
| `hermes_firecrawl_out` | **no** (proxy route to `api.firecrawl.dev`; masquerade on, IPv6 off) | `hermes-firecrawl-proxy` only |

`qdrant` stays on `jarvise_net` only. There is no `openclaw_net` and no `rag_ro` network. `hermes` joins `hermes_tools` and `hermes_firecrawl`. `jarvise-context-mcp` is only on `hermes_tools`. It is not on `hermes_net`, `hermes_egress`, `hermes_firecrawl`, or `jarvise_net`, so it has no path to the egress proxy, the Firecrawl proxy, Qdrant, Redis, jobs, web, or the live ledger. No host port is published for it. `doctrine_search` is off, so the context server does not need a path to Qdrant. Re-adding `rag_ro` is part of the checklist in [Qdrant read key](#qdrant-read-key-v1191) and must not happen before that checklist.

`hermes-firecrawl-proxy` is on `hermes_firecrawl` and `hermes_firecrawl_out` only. `jobs` stays on `jarvise_net`. The jobs container is not attached to a Hermes network.

`HTTPS_PROXY` / `ALL_PROXY` point at `hermes-egress:8899` as a convenience. The control is the internal networks: gateway has no default route; only `hermes-egress` attaches to `hermes_egress`. Docker does not install a host port for an internal-only container, so the dashboard host bind is on `hermes-dashboard-proxy`, not on `hermes`.

## Publication and slots (R5/R6)

- Create-if-absent: cross-process file lock, fully written + fsynced temp (`0644`), then `os.link`. Linux fails closed if hard links are unavailable (no partial final `*.md`). Matching hash replays; differing bytes → `filename_conflict`.
- Provenance sidecar (slot, filename, sha256, length) is written before the link. A crash after link and before the slot record is recovered by adopting the file when the sidecar matches — without another Hermes call. Empty/truncated/untrusted files fail closed.
- Smoke slots use distinct `smoke-YYYY-MM-DD-HH.md` names, require `JARVISE_HERMES_SMOKE=1`, and are refused unless the digest directory’s **final** name is `pilot-digests`.
- Normal slots are admitted only for the **current** Asia/Bangkok window (`07` from 07:00–19:00, `19` from 19:00–next 07:00). Historical/future labels return `400`.
- One adapter-wide **cross-process** in-flight lock: a second distinct slot gets `429`. Idempotency keys are `{slot}-a{n}` with `n` capped at 2. A new attempt is minted only after a **verified** terminal failure (`failed` / `cancelled` / …). Transport/`provider_error` mid-poll stores `unknown` with the same `run_id` and does not mint `-a{n+1}`. A lost create response (no `run_id`) stores `create_unconfirmed` and the next call reuses the **same** Idempotency-Key. Gateway status `unknown` is non-terminal. On deadline the adapter calls `POST /v1/runs/{id}/stop`; still-running/unknown blocks a replacement run. `started_at` is persisted with the running record so resume past the deadline stops before accept. Hermes `Idempotency-Key` retention (~24h) is not the publication lock.

## Digest schema and sources (R7)

- `no_news` must be a real boolean (`"false"` is invalid).
- Titles/comments/URLs reject control characters and line separators; URLs must be printable ASCII `[\x21-\x7e]+` and pass the allowlist on the exact rendered string. Titles may not contain `**`. Comments may not start with `http(s)://` or the research footer.
- Adapter source validation is **syntax + allowlist only** (no DNS). Authority may not contain `\`, `%`, or `;`; hostname must match a strict DNS-label grammar before suffix matching (blocks `evil.com\.nvidia.com`-style parser differentials). DNS/IP checks stay on the CONNECT proxy. Experiment (2026-11-27): `getaddrinfo` from an adapter container on an `internal: true` network failed with `gaierror` for `federalreserve.gov`.
- `config/hermes/source-policy.json` denies shorteners and IP-literal hosts. The allowlist includes watchlist publishers **and** secondary outlets (`reuters.com`, `cnbc.com`, …) plus `google.com` (includes user-content subdomains) by owner policy. Other hosts → `unknown_source` and the **whole slot** is rejected (dropping unknown items is a later owner decision, not Stage A default).
- CONNECT uses a separate file, `config/hermes/connect-allowlist.json`, so provider endpoints can be allowed without adding them as digest citation sources. The default includes the source-policy suffixes plus `openrouter.ai`. `api.firecrawl.dev` is not on that list: Hermes calls `hermes-firecrawl-proxy` on `hermes_firecrawl`, and only that proxy opens `api.firecrawl.dev`. `JARVISE_HERMES_CONNECT_ALLOWLIST` is unset-only in compose (`${JARVISE_HERMES_CONNECT_ALLOWLIST-/config/hermes/connect-allowlist.json}`): an explicitly empty host value is passed through and denies every CONNECT. `hermes-egress` mounts `./config/hermes` read-only so a custom file under that directory can be selected. A host is allowed only when it equals an `allow_suffixes` entry or is a subdomain of one (`www.nvidia.com` matches `nvidia.com`; `notnvidia.com` does not). `deny_hosts` and `deny_suffixes` still deny. Hostname grammar is checked and the allowlist is applied before DNS. Port must stay 443, and private, loopback, link-local, and metadata addresses stay blocked. A missing, empty, unreadable, or non-object file denies every CONNECT (`connect_allowlist_closed`). There is no fail-open default.
- After render, `parse_digest_text` must recover the same item count, title, and URL.

## Runtime identity (R8)

Completed runs without `runtime.provider` and `runtime.model` fail closed (`provider_mismatch` / `model_mismatch`). Exact normalized match only (no `str.endswith`). Differing `runtime.requested` is substitution and rejected. **All** completed paths — including restart resume — go through shared `finalize_completed` (budget-exhausted check then identity). Configured env is never substituted for missing actual runtime. Fixture `tests/fixtures/hermes_v0.23.4_run.json` is **source-derived** (not a captured live response); `route_source` is accepted as an ignored extra.

## Capability matrix

| Capability | Stage A |
| --- | --- |
| Public HTTPS web research via CONNECT proxy | Yes, port 443 and `allow_suffixes` only (Hermes → `hermes-egress`) |
| Digest Markdown write | Adapter only. Canonical dir `data/hermes/digests`. Compose sets `JARVISE_HERMES_DIGEST_DIR` from `HERMES_INGEST_DIGEST_DIR` (default `/data/hermes/digests`). Smoke still requires the final name `pilot-digests` |
| Canonical digest directory | `data/hermes/digests`. Jobs mounts it read-only at `/digests` and again at `/app/data/hermes/digests`. `JARVISE_NEWS_DIGEST_DIR` and `JARVISE_SHADOW_DIGEST_DIR` are both `/digests`. `jarvise-context-mcp` mounts the same host directory read-only at `/data/hermes/digests` (`JARVISE_CONTEXT_DIGEST_DIR`). Code does not copy historical OpenClaw digests |
| Messaging / Telegram / Discord | Disabled |
| Approvals / shell / terminal / file / orders | Disabled in template + MCP `--tools-only` |
| Qdrant / jobs / web / Redis / ledger | Hermes still has no path to jobs, web, Redis, Qdrant, or the ledger. `jarvise-context-mcp` reads the snapshot and digest files only. `doctrine_search` is disabled pending Qdrant JWT |
| Hermes dashboard (Desktop remote gateway) | `hermes-dashboard-proxy` publishes `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}` only. Basic auth required. `hermes` publishes no host port |
| Host port 8642 | Not published (LearningYard owns `127.0.0.1:8642`) |
| Cursor MCP | Opt-in SSH stdio example only (`scripts/hermes-mcp-stdio.ps1`) |

## Smoke-only digest directory

`hermes-ingest` does not hardcode the digest directory. Compose sets `JARVISE_HERMES_DIGEST_DIR` from `HERMES_INGEST_DIGEST_DIR`, and the default is `/data/hermes/digests`. Setting `JARVISE_HERMES_DIGEST_DIR` in the host environment does not change the container: the compose file reads `HERMES_INGEST_DIGEST_DIR`.

A smoke run (`JARVISE_HERMES_SMOKE=1`) is refused unless that directory's final name is `pilot-digests`. For one smoke, point the adapter at the pilot tree and recreate only `hermes-ingest`:

```bash
cd /opt/jarvise
HERMES_INGEST_DIGEST_DIR=/data/hermes/pilot-digests \
JARVISE_HERMES_SMOKE=1 \
  docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes-ingest
```

The host directory `data/hermes/pilot-digests` is already mounted at `/data/hermes/pilot-digests`. After the smoke, unset `HERMES_INGEST_DIGEST_DIR` (or set it back to `/data/hermes/digests`), set `JARVISE_HERMES_SMOKE=0`, and recreate `hermes-ingest` again before the next real slot. Do not point smoke at `data/hermes/digests`. Image pins in the table above are unchanged by this override.

Smoke mode writes admission state to its own directory. Compose sets `JARVISE_HERMES_SMOKE_STATE_DIR=/data/hermes/adapter-smoke` and mounts `./data/hermes/adapter-smoke` there. That path is separate from `JARVISE_HERMES_STATE_DIR` (`/data/hermes/adapter`). A smoke request for a slot without the `smoke-` prefix is refused with HTTP 400. A normal adapter (`JARVISE_HERMES_SMOKE` unset or `0`) still refuses a `smoke-` slot. The digest directory rule is unchanged: smoke still refuses unless that directory's final name is `pilot-digests`.

Smoke and production share one gateway. Before a new paid run, the adapter checks both admission directories for an unresolved admission (`running`, `unknown`, `create_unconfirmed`, or `owner_recovery_required`). Either directory blocks the new run with HTTP 429. The check holds one cross-process lock, `JARVISE_HERMES_SHARED_LOCK=/data/hermes/adapter/locks/shared-admission.lock`. That file is on the existing read-write mount `./data/hermes/adapter:/data/hermes/adapter` (smoke opens the same path; it does not lock a file under `adapter-smoke`). Slot records stay in the mode's own directory. This adds no network and no host mount.

## Resource bounds

| Service | mem | cpus | pids |
| --- | --- | --- | --- |
| hermes | 3072m | 1.5 | 256 |
| hermes-ingest | 256m | 0.25 | 64 |
| hermes-egress | 128m | 0.25 | 64 |
| hermes-dashboard-proxy | 128m | 0.25 | 64 |
| jarvise-context-mcp | 768m | 0.5 | 128 |
| hermes-firecrawl-proxy | 256m | 0.25 | 64 |
| **sum** | **4608m** | **3.00** | — |

`hermes-firecrawl-proxy` uses 256m / 0.25 / 64 as defaults (`HERMES_FIRECRAWL_PROXY_MEM_LIMIT`, `HERMES_FIRECRAWL_PROXY_CPUS`, `HERMES_FIRECRAWL_PROXY_PIDS_LIMIT`). Logging defaults are json-file `max-size` 10m and `max-file` 3 (`HERMES_FIRECRAWL_PROXY_LOG_MAX_SIZE`, `HERMES_FIRECRAWL_PROXY_LOG_MAX_FILE`). The process admits at most `JARVISE_HERMES_FIRECRAWL_MAX_CONNS` connections (default 16) and keeps `JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS` (default 1) for `GET /healthz`, so a full worker pool still answers the healthcheck. Both sit under the pids default of 64. The root filesystem is read-only. The writable mount is `./data/hermes-external` only.

`jarvise-context-mcp` keeps 768m / 0.5 / 128. Its compose logging, and the `hermes` service logging, is the json-file driver with `max-size` 10m and `max-file` 3. There is no writable file log. `doctrine_search` is off, so the process does not load the MiniLM encoder. This change did not re-measure that ceiling. The process binds `0.0.0.0` because the healthcheck dials `127.0.0.1:8095` and the `hermes_tools` address is assigned at container start. `hermes_tools` is the only attached network and it is internal, so no other compose network can route to the port.

`hermes-dashboard-proxy` uses those three figures as defaults (`HERMES_DASHBOARD_PROXY_MEM_LIMIT`, `HERMES_DASHBOARD_PROXY_CPUS`, `HERMES_DASHBOARD_PROXY_PIDS_LIMIT`). The other rows are fixed compose values. Each accepted dashboard connection uses 2 threads (handler + one pipe thread); `HERMES_DASHBOARD_PROXY_MAX_CONNS` defaults to 16 so the workers fit under the pids default. Raise `HERMES_DASHBOARD_PROXY_PIDS_LIMIT` together with `HERMES_DASHBOARD_PROXY_MAX_CONNS`. `PIDS_LIMIT` must be at least `2 * MAX_CONNS + 8` (accept thread, health probe, and handlers that are still finishing after they release a slot). If the cgroup pids limit is a number below that but at least 5 (init, the accept thread, one handler, one pipe thread, and the health probe), the process lowers effective max conns to `(limit - 8) // 2`, or to 1 when that quotient is below 1, and writes one stderr line. A numeric limit below 5 logs one line and refuses to start, so it does not admit a connection that cannot start the pipe thread. `max` or an unreadable limit leaves max conns unchanged. The proxy healthcheck goes through the proxy, so it needs one free connection slot. While all `MAX_CONNS` slots are busy, the probe may be refused and the container flaps unhealthy. That is not a fault of the dashboard.

OpenClaw remains 4g / 2.0 until Stage C retirement. A concurrent pilot needs free host RAM beside both stacks.

## Local isolation proof

```bash
# From the worktree, Docker Desktop required. Synthetic env only.
bash scripts/hermes-isolation-check.sh
# or: JARVISE_HERMES_ISO=1 pytest tests/test_hermes_isolation.py -q
```

The script cold-starts a throwaway compose project, builds `hermes-egress`, `hermes` (`jarvise-hermes:local`), `hermes-ingest`, and `hermes-firecrawl-proxy` before `up`, waits for in-container `http://127.0.0.1:8642/health`, checks `import jarvise_trader` with `/opt/hermes/.venv/bin/python` as uid `10000`, restarts, checks account and gateway-worker UID `10000`, runs `hermes mcp-serve --tools-only` initialize + `tools/list` (fails on forbidden names **or** missing `web_search` / `web_extract`), asserts neither `hermes` nor `hermes-ingest` can open public TCP directly, denies CONNECT to `127.0.0.1` / RFC1918 / link-local metadata and to a public host outside the allowlist (`example.com`), and requires CONNECT to an allowlisted host (`nvidia.com:443`) through the proxy to return HTTP **200** (502 is not success). Config grep for `skills` is not proof of the HTTP `/v1/runs` toolset; that runtime query remains an unrun gap. Remaining nits (documented, not refactored here): egress per-read header timeout is not a total CONNECT ceiling; `printf '%q'` in the `su` fallback is not POSIX.

CI builds `Dockerfile.hermes-ingest` and `Dockerfile.hermes-egress` in addition to worker/web. It does **not** `docker build` `Dockerfile.hermes` on `ubuntu-latest`: the base image is 4.65 GB. Contract tests cover the gateway Dockerfile. Worker/web builds alone are **not** proof of Hermes. Plugin restore compares the **installed** tree hash to the read-only vendor (not a writable stamp).

## Shadow-study continuity gate (unresolved)

Pre-registration: `docs/research/2026-10-17-openclaw-shadow-veto-plan.md` §C.

- Window start: `2026-10-18T06:00:00Z`
- Close: 40 scored entries **or** 60 days (optional 30-day extension needs owner)

Stage A does **not** query production. Canonical cutover stays blocked until a later read-only check on merged tooling reports the window closed, or the owner documents an explicit deviation.

## Activation (Stage C)

This branch is the Stage C repo change. OpenClaw is already stopped on the VPS and is no longer in compose. Chana's cutover OK is the owner's order for this retirement. Follow [Post-merge ops runbook](#post-merge-ops-runbook-2026-12-10) after merge. Do not run a bare `docker compose --profile hermes up -d`.

An OpenClaw backup taken before retirement is retained for `JARVISE_HERMES_OPENCLAW_BACKUP_RETENTION_DAYS` (default **30** days; cutover procedure only, not read by the running stack). The nightly job `infra/backup/backup.sh` prunes dated backups under `backups/` after `JARVISE_BACKUP_KEEP` (default **14** days) and now writes `hermes-digests.tgz` and, when `data/openclaw/exports/tactics` exists, `tactics.tgz`. It does not write `openclaw.tgz`. Archive the pre-cutover OpenClaw backup outside `backups/`. Raising `JARVISE_BACKUP_KEEP` alone does not protect that copy: when `JARVISE_BACKUP_DEST` is set, the job runs `rsync -a --delete` of `backups/` onto the destination and deletes anything there that is not in `backups/`. A cutover or OpenClaw archive stored inside the mirror destination is deleted on the next off-box sync. Archive it outside `backups/` and outside the mirror destination. The 14-day prune still deletes a copy that was left under `backups/`.

### Stage C search backend

Hermes calls Firecrawl through `hermes-firecrawl-proxy`. The `hermes` container sets `FIRECRAWL_API_URL` to `http://hermes-firecrawl-proxy:${JARVISE_HERMES_FIRECRAWL_PROXY_PORT:-8096}` and `FIRECRAWL_API_KEY` to `JARVISE_FIRECRAWL_PROXY_TOKEN`. That value is the proxy bearer. The Firecrawl key stays on the proxy. `NO_PROXY` and `no_proxy` are `jarvise-context-mcp,hermes-firecrawl-proxy`, so those names stay off `hermes-egress`. `api.firecrawl.dev` is not in `config/hermes/connect-allowlist.json` and not in `config/hermes/source-policy.json`.

The proxy is its own compose service on the `hermes` profile, built from `infra/docker/Dockerfile.worker` (`jarvise-worker:local`). It is a different container from `jobs`. `jobs` keeps the exchange keys and the token-gated jobs API, and `jobs` stays on `jarvise_net`. The proxy joins `hermes_firecrawl` (internal, shared with `hermes`) and `hermes_firecrawl_out` (the proxy only; masquerade stays on, so that network is the route to `api.firecrawl.dev`). It is not on `hermes_tools`. The process user is `JARVISE_UID` (default 1000). The root filesystem is read-only, capabilities are dropped, and the only writable mount is `./data/hermes-external`. Proxy env is the bearer, `JARVISE_FIRECRAWL_API_KEYS` (fallback `JARVISE_FIRECRAWL_API_KEY`), the usage database, and the numeric caps. The RAG name `FIRECRAWL_API_KEY` stays on `worker` and `jobs` and is not set on the proxy.

firecrawl-py in the Hermes image reads `FIRECRAWL_API_URL` and `FIRECRAWL_API_KEY` and posts `{api_url}/v2/search` (`web_search`) and `{api_url}/v2/scrape` (`web_extract`). The proxy allowlist is those two `POST` paths. `web_extract` is in the exposed toolset, so scrape is forwarded. Any other path is refused and is not sent upstream. The baked wheel is firecrawl-py 4.53.2, copied by `infra/docker/Dockerfile.hermes` into `/opt/hermes/.venv`. The pinned image alone does not contain that wheel.

Offline check on 2026-12-11: the Docker daemon at `unix:///Users/gizmo-macbook/.docker/run/docker.sock` was not running, so `docker image inspect` of `nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9` did not run. The daemon was not started, the image was not pulled, and no network was used. A search of the local uv cache and this worktree's virtualenv found no firecrawl-py 4.53.2 wheel. The gateway contract test is therefore static: compose `FIRECRAWL_API_URL`, `FIRECRAWL_API_KEY`, and the two `POST` paths.

#### Owner post-deploy smoke

After `jarvise-hermes:local` is built FROM that digest, run both web tools from that image against the proxy. Use compose network `hermes_firecrawl` only (not `hermes_firecrawl_out`). `FIRECRAWL_API_URL` is `http://hermes-firecrawl-proxy:${JARVISE_HERMES_FIRECRAWL_PROXY_PORT:-8096}` and `FIRECRAWL_API_KEY` is the proxy bearer. Do not print the bearer.

Pass when `web_search` produces `POST /v2/search` and `web_extract` produces `POST /v2/scrape`, both with that bearer, and the usage sqlite shows both calls billed. A `POST` to any other path returns `404` `{"ok":false,"error":"not_found"}` and is not forwarded. The proxy writes no access log, so the pass is the tool result plus the usage row.

The proxy compares the bearer in constant time and returns 401 when the token is missing or wrong. An unset `JARVISE_FIRECRAWL_PROXY_TOKEN` fails closed. It drops the caller's `Authorization` header and sends the upstream key itself. Logs and response bodies do not contain the key, the bearer, or the key fingerprint. Request and response sizes, the upstream timeout, and the key cooldown are settings. Before each upstream call the proxy parses the JSON body, rejects a non-object, a body past `JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH`, a value that is not a positive integer where an integer is required, or a cost-changing option that is not on the allowlist with `400` `bad_request` (the body is not echoed and a parse failure is not a traceback), and reserves the conservative cost of the validated options in one `BEGIN IMMEDIATE` transaction for the UTC month of that same clock. A 2xx that reports `creditsUsed` (or `credits_used` / `creditUsed`) is reconciled to that figure. A report above the reservation is charged and logged as `reported_over_reserved` with the two integers only. A cap refusal is JSON (`402` for the monthly cap or a hard stop, `429` for a per-run cap) and does not call Firecrawl. A network error, a timeout, an HTTP 5xx, or a quota error voids the reservation so a retry is not counted twice. A 2xx response is billed, including when the body exceeds the response cap; the client then gets `response_too_large`.

`JARVISE_FIRECRAWL_API_KEYS` is comma-separated. The proxy trims, drops empty items, and dedupes. An empty pool uses `JARVISE_FIRECRAWL_API_KEY`. On HTTP 402 or 429, or a Firecrawl quota body, that key cools down under a fingerprint (the first 16 hex characters of SHA-256) and the same request is tried once on each remaining key. The cooldown row stores the fingerprint, not the key. When every key is cooling or quota-failed, the client gets `keys_exhausted`.

The per-run cap applies only when the caller sends `X-Jarvise-Run-Key`. Hermes does not send it, so Hermes traffic is under the monthly cap. An empty run key is not stored as a shared counter. A non-numeric cap, credit, timeout, or size setting fails closed. `0` on the monthly cap or on credits per call is a hard stop and does not fall back to 1000. That per-call stop is applied before extras, so `JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH=0` refuses search even with `scrapeOptions`, and `JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE=0` refuses scrape and search that embeds `scrapeOptions`. `0` on the warning threshold is a real threshold. Empty values keep the defaults: monthly 1000, per run 2, warn 100, `JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH` 2 (one block of 10 results; Firecrawl bills search per 10 results), `JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE` 1 per page, `JARVISE_HERMES_FIRECRAWL_SEARCH_BLOCK_SIZE` 10, `JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT` 10, `JARVISE_HERMES_FIRECRAWL_MAX_SEARCH_LIMIT` 100, `JARVISE_HERMES_FIRECRAWL_CREDITS_JSON` 4, `JARVISE_HERMES_FIRECRAWL_CREDITS_SCREENSHOT` 1, `JARVISE_HERMES_FIRECRAWL_CREDITS_STEALTH` 4, `JARVISE_HERMES_FIRECRAWL_CREDITS_PER_ACTION` 1, `JARVISE_HERMES_FIRECRAWL_CREDITS_CHANGE_TRACKING` 1, `JARVISE_HERMES_FIRECRAWL_MAX_REPORTED_CREDITS` 1000000, `JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S` 5, `JARVISE_HERMES_FIRECRAWL_MAX_CONNS` 16, `JARVISE_HERMES_FIRECRAWL_HEALTH_RESERVED_CONNS` 1, `JARVISE_HERMES_FIRECRAWL_REQUEST_LINE_TIMEOUT_S` 10, `JARVISE_HERMES_FIRECRAWL_HEADER_TIMEOUT_S` 10, `JARVISE_HERMES_FIRECRAWL_BODY_TIMEOUT_S` 30, `JARVISE_HERMES_FIRECRAWL_KEEPALIVE_IDLE_S` 15, `JARVISE_HERMES_FIRECRAWL_QUOTA_SCAN_BYTES` 500, `JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S` 20, `JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S` 30, `JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH` 32, cooldown 3600 seconds, upstream timeout 60 seconds, max request 1000000 bytes, max response 2000000 bytes, listen port 8096. Compose healthcheck defaults are `HERMES_FIRECRAWL_PROXY_HEALTH_INTERVAL` 15s, `HERMES_FIRECRAWL_PROXY_HEALTH_TIMEOUT` 5s, `HERMES_FIRECRAWL_PROXY_HEALTH_RETRIES` 5, `HERMES_FIRECRAWL_PROXY_HEALTH_START_PERIOD` 20s. `0` on a per-option extra means that option is free. Search cost is the result-block price plus, when `scrapeOptions` is present (including `{}`), the page price times `limit`. Scrape cost is the page price plus each priced format, stealth proxy, and action once. An omitted search `limit` is written into the forwarded body as `JARVISE_HERMES_FIRECRAWL_SEARCH_DEFAULT_LIMIT`, and the reservation prices those forwarded bytes.

`/healthz` on the proxy stays open so the compose probe does not send the bearer. The reserved health connection accepts only a loopback client (`127.0.0.1` or `::1`), which is the address the in-container healthcheck uses. Request line and headers share absolute `JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S`, and the body has absolute `JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S`, in addition to the per-read idle timeouts, so a trickle cannot hold the slot. An empty token or an empty key pool still lets the process listen; search and scrape fail closed. Putting the token and the pool in the VPS `.env` is an owner edit. The library bake itself does not require a `.env` change.

The credit monitor is `POST /jobs/hermes-firecrawl-monitor`. The schedule file is `infra/n8n/workflows/jarvise-hermes-firecrawl-monitor.json` (`jrvsHermesFirecrawlMonitor`, `active: false`). Import stays manual after `infra/docker/render-n8n-jobs-workflows.sh` replaces `__JARVISE_JOBS_TOKEN__`. The cron is `47 1,7,13,19 * * *` Asia/Bangkok. That is not the paper scan at minute 25 and not the 08:20 assist batch. `jobs` receives the Hermes key pool so the monitor can tell a configured pool from no key. The proxy bearer is not on `jobs`. The monitor reads the usage database and sends the credit Telegram. It does not call Firecrawl. The low or recovery row is written only after Telegram returns success. A usage read error returns a failing job status and leaves the previous alert row in place.

## Post-merge ops runbook (2026-12-10)

Owner steps after this branch is on `main`. Agents do not edit VPS `.env` and do not print token values. Report each secret as set or EMPTY.

1. In `/opt/jarvise/.env`, set `JARVISE_DIGEST_PRODUCER=hermes`. Confirm `JARVISE_HERMES_API_KEY`, `JARVISE_HERMES_INGEST_TOKEN`, `JARVISE_HERMES_OPENROUTER_KEY`, `HERMES_PROVIDER`, and `HERMES_MODEL` are set. `JARVISE_HERMES_OPENROUTER_KEY` does not fall back to `OPENROUTER_API_KEY`. Unset `JARVISE_DIGEST_PRODUCER` also means Hermes. A leftover value `openclaw` is treated as unknown: staleness still alerts, and the backfill slot-check does not fire.
2. `mkdir -p /opt/jarvise/data/hermes/digests`. Owner is `JARVISE_UID` (the adapter uid, default 1000), not `HERMES_UID`. Deploy's chown does this on the next run; creating it first lets the adapter write before that. Do not delete `data/openclaw`.
3. Optional: copy historical digest files from `data/openclaw/workspace-ingest/digests/` into `data/hermes/digests/`. Code does not copy them. Copy only regular files whose names are exactly `YYYY-MM-DD-00.md` or `YYYY-MM-DD-12.md`. Do not copy `data/hermes/gateway/.env` or gateway secrets. `-type f` selects regular files, so a symlink is not copied. `cp -p` keeps the source mtime and `cp -n` leaves a destination file that already exists untouched. Freshness alerts and shadow-veto selection both read those mtimes, so a reset makes an old digest look newly written. `chown` runs only on files this copy created. A digest already in the destination keeps its owner. `chown` does not change mtimes. Because `cp -p` keeps the source mtime, the copy does not use a newer-than test to choose what to chown; it compares the destination names from before and after the copy.

```bash
cd /opt/jarvise
SRC=data/openclaw/workspace-ingest/digests
DST=data/hermes/digests
mkdir -p "$DST"
before="$(mktemp)"
after="$(mktemp)"
find "$DST" -maxdepth 1 -type f -exec basename {} \; | sort > "$before"
find "$SRC" -maxdepth 1 -type f \
  \( -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-00.md' \
     -o -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-12.md' \) \
  -exec cp -p -n {} "$DST"/ \;
find "$DST" -maxdepth 1 -type f \
  \( -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-00.md' \
     -o -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]-12.md' \) \
  -exec basename {} \; | sort > "$after"
comm -13 "$before" "$after" | while IFS= read -r name; do
  [ -n "$name" ] || continue
  chown "${JARVISE_UID:-1000}:${JARVISE_GID:-1000}" "$DST/$name"
done
rm -f "$before" "$after"
```
4. From `/opt/jarvise`, with the prod overlay, rebuild and recreate by name: `hermes-egress`, then `hermes`, then `hermes-ingest`, then `hermes-dashboard-proxy` if that proxy is already in use. Then recreate `jobs` so it picks up the read-only mounts `./data/hermes/digests:/digests:ro` and `./data/hermes/digests:/app/data/hermes/digests:ro`. GitHub Deploy does not start a Hermes service that is not already running. A running stale container is recreated after healthz; see [deploy-hermes-rebuild.md](deploy-hermes-rebuild.md). This named rebuild is still how a stopped service is started.
5. In the n8n UI, deactivate `jrvsNewsIngest0719` and `jrvsNewsBackfill0720`. Those workflow files are deleted from git.
6. Render both Hermes workflows with `infra/docker/render-n8n-hermes-ingest.sh` (needs `JARVISE_HERMES_INGEST_TOKEN` and `JARVISE_JOBS_TOKEN` in the environment). Import with the printed `docker exec -i jarvise-n8n-1 sh -c 'umask 077; d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; ...'` lines. The trap removes the container temp directory when the command exits, and the exit status is the import's status. Activate in the n8n UI only after that command exits 0. Do not `docker cp` a root `0600` file. CLI import deactivates and does not activate. Delete the host render directory.
7. After the owner's OK, activate `jrvsHermesIngest0719` (07:00 and 19:00 Asia/Bangkok) and `jrvsHermesBackfill0720` (07:20 and 19:20) in the n8n UI. Do not `publish:workflow` from the render script.
8. Verify the first slot: `hermes-ingest` logs show one admitted slot, `data/hermes/digests` has the UTC filename (`-00.md` for 07:00, `-12.md` for 19:00), and a second call for the same slot is a replay. `POST /jobs/digest-slot-check` returns `slot_label` (`YYYY-MM-DDTHH`) and `file`. A missing digest directory is stale, not a 500.

## Gateway image (`jarvise-hermes:local`)

`hermes` is built from `infra/docker/Dockerfile.hermes`. The runtime tag is `jarvise-hermes:local`. `FROM` is the linux/amd64 pin in the table above. The Dockerfile copies only `src/jarvise_trader` into `JARVISE_TRADER_ROOT` (default `/opt/jarvise/src`) and prepends that directory on `PYTHONPATH`. After a rebuild, `import jarvise_trader` is expected from `/opt/hermes/.venv/bin/python`. The copied tree is owned by `HERMES_UID`:`HERMES_GID` (default `10000`) and is world-readable. Compose still sets the entrypoint to `hermes-entrypoint.sh` and `command: ["gateway", "run"]`. The image does not change the process user, so s6 still starts as root and drops to `hermes`.

Baking the library does not wire S4, does not enable trading, and does not require a `.env` change. `mem_limit` stays `3072m`. `hermes-ingest` and `hermes-egress` do not contain `jarvise_trader`. The gateway publishes no host `8642` (LearningYard owns `127.0.0.1:8642`). The Desktop remote gateway is separate: prod compose publishes `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}` on `hermes-dashboard-proxy` and sets `HERMES_DASHBOARD` default `1` on `hermes`. Basic auth values stay in the VPS `.env`. This pin ignores a `dashboard.enabled` key.

### Deploy rebuilds a running Hermes image when it is stale

Paper-stack `up` in `infra/deploy/vps-deploy.sh` still does not select the hermes profile, so it does not start a Hermes service by itself (its services are named explicitly) and it does not stop one that is. After jobs and web settle, the Hermes step (`infra/deploy/deploy-run.sh` → `hermes_deploy.py`) rebuilds and force-recreates the running Hermes targets (`hermes-firecrawl-proxy`, `jarvise-context-mcp` while `HERMES_CONTEXT_MCP=1`, `hermes`, and `hermes-dashboard-proxy` when running) and creates one that has no container yet. A stopped service stays stopped, and a stopped `hermes` skips the step. `hermes-ingest` and `hermes-egress` are not touched. The runner starts the copy of `vps-deploy.sh` already on disk, then checks out the new commit, so this step first runs on the deploy after the merge that introduces it. A manual run of that script, with owner OK, applies it immediately. Until that following deploy, and whenever a service is stopped, recreate it by name with the commands below. Details: [deploy-hermes-rebuild.md](deploy-hermes-rebuild.md).

### Rebuild before Stage C (owner-approved; not Stage C)

Run this only after the image change is checked out on the VPS, and only with an explicit owner OK. Do it outside **the no-deploy windows (08:13–08:21, and :18–:26 of hours 00, 04, 08, 12, 16, and 20 Asia/Bangkok)**. No `.env` edit is required. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`. Do not set `JARVISE_HERMES_SMOKE=1`. Do not touch LearningYard or host `127.0.0.1:8642`. Do not `compose down -v`, prune volumes, or rewrite `data/hermes/gateway`.

From `/opt/jarvise`, with the prod overlay. Name each service. Do not run a bare `docker compose --profile hermes up -d`.

Record each running container's image ID before the rebuild. Rollback retags those recorded IDs. Record them with `docker inspect --format '{{.Image}}'` (the command below also prints the container name):

```bash
docker inspect --format '{{.Name}} {{.Image}}' \
  jarvise-hermes-1 jarvise-hermes-egress-1 jarvise-hermes-ingest-1
```

`.Image` is that container's image ID. Confirm the base pin from the checked-out `infra/docker/Dockerfile.hermes` `FROM` line and from the pin table and comments in this document. Image history does not reliably preserve the original `FROM` reference.

Build, then recreate in dependency order (egress, then the Firecrawl proxy, then hermes, then ingest):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  build hermes-egress hermes hermes-ingest hermes-firecrawl-proxy
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-egress
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-firecrawl-proxy
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-ingest
```

`up -d hermes` waits until egress and `hermes-firecrawl-proxy` are healthy (`depends_on`). Naming the services keeps the paper stack (redis, jobs, n8n, openclaw, web) from being recreated. This restarts `hermes-egress`, `hermes-firecrawl-proxy`, `hermes`, and `hermes-ingest`. It does not start `hermes-dashboard-proxy`. OpenClaw stays the digest producer. This is not Stage C activation. Stage C step 4 above is unchanged and is still a later owner instruction.

Verify:

- The running gateway image is `jarvise-hermes:local`. Confirm the base pin from the checked-out `infra/docker/Dockerfile.hermes` `FROM` line and from the pin table and Dockerfile comments.
- `docker exec jarvise-hermes-1 /opt/hermes/.venv/bin/python -c 'import jarvise_trader'` succeeds.
- Baked `/app/src/jarvise_intel/digest.py` and `policy.py` inside `hermes-ingest` and `hermes-egress` match merged `main`.
- Egress has the allowlist mount: `/config/hermes/connect-allowlist.json` is present.
- Containers are healthy and RestartCount is not looping. Optionally run `scripts/hermes-isolation-check.sh` on a local throwaway project, never against the VPS project.
- `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, and `JARVISE_ASSIST_CANCEL_OWNER` are still off. `JARVISE_DIGEST_PRODUCER` is unset or empty.
- The Desktop publish check is not part of this three-service recreate. Follow [Dashboard rollout](#dashboard-rollout) to start `hermes-dashboard-proxy`, set the owner basic-auth variables, and verify `/api/status` through the Tailscale address.
- LearningYard `127.0.0.1:8642` is untouched. Jarvise publishes no host `8642`.
- `http://100.89.171.36:8080/healthz` is still 200 with `paper_only` true.

Rollback: retag the image IDs recorded with `docker inspect --format '{{.Image}}'` for `jarvise-hermes-1`, `jarvise-hermes-egress-1`, and `jarvise-hermes-ingest-1` onto `jarvise-hermes:local`, `jarvise-hermes-egress:local`, and `jarvise-hermes-ingest:local`, then `up -d` the same three service names. Do not `down -v`.

### Dashboard rollout

The recreate above starts `hermes-egress`, `hermes-firecrawl-proxy`, `hermes`, and `hermes-ingest`. It does not start `hermes-dashboard-proxy`. Run this sequence when those services are already up, the gateway image is already `jarvise-hermes:local`, and the owner has said to publish the Desktop remote gateway. Do it outside **the no-deploy windows (08:13–08:21, and :18–:26 of hours 00, 04, 08, 12, 16, and 20 Asia/Bangkok)**. Do not `down`. Do not build an image. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`.

#### Fresh install

On a host with no `jarvise-hermes:local` image and no running Hermes services, do not start by inspecting `jarvise-hermes-1`, `jarvise-hermes-egress-1`, or `jarvise-hermes-ingest-1`. Those containers are not there yet. Set the three basic-auth values in `/opt/jarvise/.env` first and run the check in step 1. Each name must print `set`. Credentials are required before the first prod `up` of `hermes`.

Then build and start by service name, using the commands from [Rebuild before Stage C](#rebuild-before-stage-c-owner-approved-not-stage-c). Skip the `docker inspect` in that section. Order is egress, then the Firecrawl proxy, then hermes, then ingest:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  build hermes-egress hermes hermes-ingest hermes-firecrawl-proxy
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-egress
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-firecrawl-proxy
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-ingest
```

Verify `jarvise-hermes-egress-1`, `jarvise-hermes-1`, and `jarvise-hermes-ingest-1` are healthy. Then run steps 3–5 below. Do not run step 2 again: `hermes` is already up with the credentials from step 1.

#### Exposure and the prod switch

`HERMES_DASHBOARD_HOST=0.0.0.0` makes the dashboard reachable on port 9119 from every container on `hermes_net`, `hermes_api`, and `hermes_dashboard`, including `hermes-egress` and `hermes-ingest`. Basic auth is the only barrier. That exposure is an accepted risk, and the owner is aware.

`docker-compose.prod.yml` defaults `HERMES_DASHBOARD` to `1`. The claim that the pinned image refuses to start the dashboard without all three basic-auth credentials comes from the pinned v0.23.4 image's s6 `dashboard/run` script, read by the reviewer, not verified in repo tests. Before relying on it, recreate `hermes` once with those three values empty, in a lab only: the dashboard must not answer. Never do that on this VPS while the override proxy is live on the Tailscale IP. If it answers, set `HERMES_DASHBOARD=0`. Leave the prod default unchanged. Set the three credentials before the first prod recreate of `hermes`. To disable the dashboard, set `HERMES_DASHBOARD=0`. That disable is an explicit owner decision.

1. The owner writes the three basic-auth variables into the host `.env` only. Generate the values on the host. This document has no values, and they do not go in git:

   - `HERMES_DASHBOARD_BASIC_AUTH_USERNAME`
   - `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD`
   - `HERMES_DASHBOARD_BASIC_AUTH_SECRET`

   Check the rendered environment of the `hermes` service before the recreate below. Run the block from `/opt/jarvise` as a script or with `bash -c`, because it contains `exit 1`. It first checks `TAILSCALE_IP` the same way as step 3: the last non-comment assignment in `/opt/jarvise/.env`, one layer of quotes stripped, compared with `tailscale ip -4`. A shell export that differs from that address fails the check. It prints `TAILSCALE_IP ok` or `TAILSCALE_IP MISMATCH` and does not print addresses. It then runs `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes config --format json` and prints each credential name followed by `set` or `empty`. It does not print values. Do not proceed if any name is empty. A value of only whitespace counts as empty. If compose fails or the JSON cannot be parsed, it prints `credential check failed: compose config or json` and exits non-zero.

```bash
# Rendered hermes environment. Check TAILSCALE_IP before compose config.
# Same rules as the Tailscale address check: last non-comment assignment in
# /opt/jarvise/.env, one layer of quotes stripped, and a shell export that
# differs from `tailscale ip -4` fails. Prints TAILSCALE_IP ok or
# TAILSCALE_IP MISMATCH and does not print addresses. Then
# `docker compose config --format json`. python3 prints only "NAME set" or
# "NAME empty". Do not proceed if any name is empty. A value of only
# whitespace is empty. If compose fails or the JSON cannot be parsed, print
# "credential check failed: compose config or json" and exit non-zero.
# stderr from compose is discarded so a compose error cannot print values.
# Run this block as a script or with bash -c, because it contains exit 1.
set -o pipefail
ts=$(tailscale ip -4 | head -n1)
file_ip=$(awk '
  function unquote(v, q) {
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    q = substr(v, 1, 1)
    if ((q == "\"" || q == "\047") && substr(v, length(v), 1) == q && length(v) >= 2)
      v = substr(v, 2, length(v) - 2)
    return v
  }
  /^[[:space:]]*#/ { next }
  {
    line = $0
    sub(/^[[:space:]]+/, "", line)
    sub(/^export[[:space:]]+/, "", line)
  }
  line ~ /^TAILSCALE_IP=/ {
    last = unquote(substr(line, index(line, "=") + 1))
  }
  END { printf "%s", last }
' /opt/jarvise/.env)
if [ -n "$file_ip" ] && [ "$file_ip" = "$ts" ] \
  && { [ -z "${TAILSCALE_IP+x}" ] || [ "$TAILSCALE_IP" = "$ts" ]; }; then
  echo "TAILSCALE_IP ok"
else
  echo "TAILSCALE_IP MISMATCH"
  exit 1
fi
py=$(cat <<'PY'
import json
import sys

NAMES = (
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
)

def classify(value):
    if str(value).strip() == "":
        return "empty"
    return "set"

def from_rendered(payload):
    services = payload.get("services")
    if not isinstance(services, dict):
        return None
    hermes = services.get("hermes")
    if not isinstance(hermes, dict):
        return None
    env = hermes.get("environment")
    values = {name: "" for name in NAMES}
    if isinstance(env, dict):
        for name in NAMES:
            item = env.get(name)
            if item is None:
                continue
            values[name] = str(item)
        return values
    if isinstance(env, list):
        for item in env:
            if not isinstance(item, str) or "=" not in item:
                continue
            key, raw = item.split("=", 1)
            if key in values:
                values[key] = raw
        return values
    return None

def report(values):
    fail = 0
    for name in NAMES:
        state = classify(values.get(name, ""))
        print(name + " " + state)
        if state != "set":
            fail = 1
    return fail

def main(argv):
    if len(argv) < 2 or argv[1] != "--rendered":
        return 2
    raw = sys.stdin.read()
    if not raw.strip():
        return 2
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 2
    if not isinstance(payload, dict):
        return 2
    values = from_rendered(payload)
    if values is None:
        return 2
    return report(values)

sys.exit(main(sys.argv))
PY
)
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  config --format json 2>/dev/null \
  | python3 -c "$py" --rendered
statuses=("${PIPESTATUS[@]}")
compose_rc=${statuses[0]}
py_rc=${statuses[1]}
if [ "$compose_rc" -eq 0 ] && [ "$py_rc" -eq 0 ]; then
  exit 0
fi
if [ "$compose_rc" -eq 0 ] && [ "$py_rc" -eq 1 ]; then
  exit 1
fi
echo "credential check failed: compose config or json"
exit 1
```

2. Recreate `hermes` so the dashboard process reads the host `.env`. Use the image already on the host. Do this only after step 1 prints `set` for all three names:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-build --pull never hermes
```

3. Before starting the proxy, confirm the Tailscale address. Take the last non-comment `TAILSCALE_IP=` assignment in `/opt/jarvise/.env`, strip one layer of quotes, and compare it to `tailscale ip -4`. If `TAILSCALE_IP` is exported in this shell and differs from that address, the check fails. Compose only checks that the value is non-empty, and a shell export overrides `.env`. The command prints `TAILSCALE_IP ok` or `TAILSCALE_IP MISMATCH` and exits non-zero on mismatch. It does not print the addresses. Run any block that contains `exit 1` as a script or with `bash -c`, because pasting it into an interactive root SSH session closes the session.

```bash
ts=$(tailscale ip -4 | head -n1)
file_ip=$(awk '
  function unquote(v, q) {
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    q = substr(v, 1, 1)
    if ((q == "\"" || q == "\047") && substr(v, length(v), 1) == q && length(v) >= 2)
      v = substr(v, 2, length(v) - 2)
    return v
  }
  /^[[:space:]]*#/ { next }
  {
    line = $0
    sub(/^[[:space:]]+/, "", line)
    sub(/^export[[:space:]]+/, "", line)
  }
  line ~ /^TAILSCALE_IP=/ {
    last = unquote(substr(line, index(line, "=") + 1))
  }
  END { printf "%s", last }
' /opt/jarvise/.env)
if [ -n "$file_ip" ] && [ "$file_ip" = "$ts" ] \
  && { [ -z "${TAILSCALE_IP+x}" ] || [ "$TAILSCALE_IP" = "$ts" ]; }; then
  echo "TAILSCALE_IP ok"
else
  echo "TAILSCALE_IP MISMATCH"
  exit 1
fi
```

4. Start `hermes-dashboard-proxy` by name. `--no-deps` so this command does not recreate `hermes` again. Pass the verified address on the command itself so a stale `.env` line or a shell export cannot widen the bind:

```bash
TAILSCALE_IP="$(tailscale ip -4 | head -n1)" \
  docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-build --pull never --no-deps hermes-dashboard-proxy
```

5. Verify through the proxy: `GET http://${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}/api/status` returns `auth_required` true and `basic` in `auth_providers`. The public IPv4 and host `127.0.0.1` on that port do not connect.

Proxy rollback stops and removes only `hermes-dashboard-proxy`:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  stop hermes-dashboard-proxy
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  rm -f hermes-dashboard-proxy
```

The owner then removes the three basic-auth variables from the host `.env` and sets `HERMES_DASHBOARD=0`. The prod overlay defaults the switch to `1`, so deleting the name leaves the dashboard on. Recreate only `hermes`:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-build --pull never --no-deps hermes
```

Do not `down`. Do not stop `hermes-egress` or `hermes-ingest` for this rollback.

#### Cutover from the out-of-tree override (`/root/hermes-dashboard.compose.yml`)

While this container exists, `infra/deploy/hermes-redeploy.sh` stops with "owner cutover required" (it checks the `com.docker.compose.project.config_files` label) instead of replacing it from the repo compose. Finish the steps below first.

A read-only VPS check on 2026-12-09 found `jarvise-hermes-dashboard-proxy-1` already running, healthy, and publishing `100.89.171.36:9119`. That container exists only through the out-of-tree override `/root/hermes-dashboard.compose.yml`. Its config files are `/opt/jarvise/docker-compose.yml`, `docker-compose.prod.yml`, and `/root/hermes-dashboard.compose.yml`. The override defines the Hermes env and networks and the `hermes-dashboard-proxy` service, mounts the script from `/root/hermes-dashboard-proxy.py` (an old copy), and uses a literal connect-only healthcheck. `main` has no such service, so GitHub Deploy reports `jarvise-hermes-dashboard-proxy-1` as an orphan container.

Merging this branch puts `hermes-dashboard-proxy` in the repo compose, so that orphan note disappears. The service is under profile `hermes`. Paper-stack `up` still does not pass `--profile hermes`, so it never starts the proxy and never stops it. After healthz, `hermes-redeploy.sh` recreates the proxy only when it is already running and stale. Cutover of a proxy that is not yet the repo service stays an owner step. See [deploy-hermes-rebuild.md](deploy-hermes-rebuild.md).

Run the cutover outside **the no-deploy windows (08:13–08:21, and :18–:26 of hours 00, 04, 08, 12, 16, and 20 Asia/Bangkok)**, only after this branch is merged and `/opt/jarvise` has the merged files. Work from `/opt/jarvise`. Do not `down`. Do not build an image. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`. Run any block that contains `exit 1` as a script or with `bash -c`, because pasting it into an interactive root SSH session closes the session.

0. Before recreating anything, archive the compose pair from the `main` commit before this PR. After Deploy, `/opt/jarvise` is already on the merge, so `git rev-parse HEAD` is that merge and must not be archived. The source is `PRE_CUTOVER_SHA=$(git -C /opt/jarvise rev-parse <merge-commit>^1)`. Substitute `<merge-commit>` with the merge commit of this branch's PR. `^1` is required: it is the first parent of that merge, the `main` commit before this PR. In the block below the placeholder is quoted so the shell does not treat `<` as a redirect. Abort if `git show` of that SHA's `docker-compose.yml` contains `hermes-dashboard-proxy:` — the archived files would already include the repo service. The archive is read-only, outside the git tree, under `/root/hermes-cutover/`.

```bash
# Replace <merge-commit> with the merge commit of this branch's PR.
PRE_CUTOVER_SHA=$(git -C /opt/jarvise rev-parse "<merge-commit>^1") || exit 1
git -C /opt/jarvise cat-file -e "${PRE_CUTOVER_SHA}:docker-compose.yml" || exit 1
if git -C /opt/jarvise show "$PRE_CUTOVER_SHA:docker-compose.yml" | grep -q 'hermes-dashboard-proxy:'; then
  echo "abort: pre-cutover compose already contains hermes-dashboard-proxy"
  exit 1
fi
mkdir -p /root/hermes-cutover
git -C /opt/jarvise show "${PRE_CUTOVER_SHA}:docker-compose.yml" > /root/hermes-cutover/docker-compose.yml
git -C /opt/jarvise show "${PRE_CUTOVER_SHA}:docker-compose.prod.yml" > /root/hermes-cutover/docker-compose.prod.yml
cp /root/hermes-dashboard.compose.yml /root/hermes-cutover/hermes-dashboard.compose.yml
cp /root/hermes-dashboard-proxy.py /root/hermes-cutover/hermes-dashboard-proxy.py
```

Inspect `jarvise_hermes_dashboard` and `jarvise_hermes_publish`. Compare `Internal`, `IPAM`, and `Options` with the repo network blocks `hermes_dashboard` and `hermes_publish` in `docker-compose.yml`. `hermes_dashboard` is internal, with IPv6 off and no masquerade option. `hermes_publish` is not internal, IPv6 is off, and `Options` set `com.docker.network.bridge.enable_ip_masquerade` to `false`. Stop and ask the owner if they differ. Do not recreate over a mismatch.

```bash
docker network inspect jarvise_hermes_dashboard jarvise_hermes_publish
```

Check the rendered environment of the `hermes` service before the first prod recreate of `hermes` (step 3). Run the block from `/opt/jarvise` as a script or with `bash -c`, because it contains `exit 1`. It first checks `TAILSCALE_IP` the same way as the Tailscale check below: the last non-comment assignment in `/opt/jarvise/.env`, one layer of quotes stripped, compared with `tailscale ip -4`. A shell export that differs from that address fails the check. It prints `TAILSCALE_IP ok` or `TAILSCALE_IP MISMATCH` and does not print addresses. It then runs `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes config --format json` and prints each credential name followed by `set` or `empty`. It does not print values. Do not proceed if any name is empty. A value of only whitespace counts as empty. If compose fails or the JSON cannot be parsed, it prints `credential check failed: compose config or json` and exits non-zero. This is the same check as step 1 of [Dashboard rollout](#dashboard-rollout).

```bash
# Rendered hermes environment. Check TAILSCALE_IP before compose config.
# Same rules as the Tailscale address check: last non-comment assignment in
# /opt/jarvise/.env, one layer of quotes stripped, and a shell export that
# differs from `tailscale ip -4` fails. Prints TAILSCALE_IP ok or
# TAILSCALE_IP MISMATCH and does not print addresses. Then
# `docker compose config --format json`. python3 prints only "NAME set" or
# "NAME empty". Do not proceed if any name is empty. A value of only
# whitespace is empty. If compose fails or the JSON cannot be parsed, print
# "credential check failed: compose config or json" and exit non-zero.
# stderr from compose is discarded so a compose error cannot print values.
# Run this block as a script or with bash -c, because it contains exit 1.
set -o pipefail
ts=$(tailscale ip -4 | head -n1)
file_ip=$(awk '
  function unquote(v, q) {
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    q = substr(v, 1, 1)
    if ((q == "\"" || q == "\047") && substr(v, length(v), 1) == q && length(v) >= 2)
      v = substr(v, 2, length(v) - 2)
    return v
  }
  /^[[:space:]]*#/ { next }
  {
    line = $0
    sub(/^[[:space:]]+/, "", line)
    sub(/^export[[:space:]]+/, "", line)
  }
  line ~ /^TAILSCALE_IP=/ {
    last = unquote(substr(line, index(line, "=") + 1))
  }
  END { printf "%s", last }
' /opt/jarvise/.env)
if [ -n "$file_ip" ] && [ "$file_ip" = "$ts" ] \
  && { [ -z "${TAILSCALE_IP+x}" ] || [ "$TAILSCALE_IP" = "$ts" ]; }; then
  echo "TAILSCALE_IP ok"
else
  echo "TAILSCALE_IP MISMATCH"
  exit 1
fi
py=$(cat <<'PY'
import json
import sys

NAMES = (
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
)

def classify(value):
    if str(value).strip() == "":
        return "empty"
    return "set"

def from_rendered(payload):
    services = payload.get("services")
    if not isinstance(services, dict):
        return None
    hermes = services.get("hermes")
    if not isinstance(hermes, dict):
        return None
    env = hermes.get("environment")
    values = {name: "" for name in NAMES}
    if isinstance(env, dict):
        for name in NAMES:
            item = env.get(name)
            if item is None:
                continue
            values[name] = str(item)
        return values
    if isinstance(env, list):
        for item in env:
            if not isinstance(item, str) or "=" not in item:
                continue
            key, raw = item.split("=", 1)
            if key in values:
                values[key] = raw
        return values
    return None

def report(values):
    fail = 0
    for name in NAMES:
        state = classify(values.get(name, ""))
        print(name + " " + state)
        if state != "set":
            fail = 1
    return fail

def main(argv):
    if len(argv) < 2 or argv[1] != "--rendered":
        return 2
    raw = sys.stdin.read()
    if not raw.strip():
        return 2
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 2
    if not isinstance(payload, dict):
        return 2
    values = from_rendered(payload)
    if values is None:
        return 2
    return report(values)

sys.exit(main(sys.argv))
PY
)
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  config --format json 2>/dev/null \
  | python3 -c "$py" --rendered
statuses=("${PIPESTATUS[@]}")
compose_rc=${statuses[0]}
py_rc=${statuses[1]}
if [ "$compose_rc" -eq 0 ] && [ "$py_rc" -eq 0 ]; then
  exit 0
fi
if [ "$compose_rc" -eq 0 ] && [ "$py_rc" -eq 1 ]; then
  exit 1
fi
echo "credential check failed: compose config or json"
exit 1
```

Confirm `TAILSCALE_IP` before starting the proxy. Take the last non-comment `TAILSCALE_IP=` assignment in `/opt/jarvise/.env`, strip one layer of quotes, and compare it to `tailscale ip -4`. If `TAILSCALE_IP` is exported in this shell and differs from that address, the check fails. Compose only checks that the value is non-empty, and a shell export overrides `.env`. The command prints `TAILSCALE_IP ok` or `TAILSCALE_IP MISMATCH` and exits non-zero on mismatch. It does not print the addresses. Run any block that contains `exit 1` as a script or with `bash -c`, because pasting it into an interactive root SSH session closes the session. This is the same check as step 3 of [Dashboard rollout](#dashboard-rollout).

```bash
ts=$(tailscale ip -4 | head -n1)
file_ip=$(awk '
  function unquote(v, q) {
    gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
    q = substr(v, 1, 1)
    if ((q == "\"" || q == "\047") && substr(v, length(v), 1) == q && length(v) >= 2)
      v = substr(v, 2, length(v) - 2)
    return v
  }
  /^[[:space:]]*#/ { next }
  {
    line = $0
    sub(/^[[:space:]]+/, "", line)
    sub(/^export[[:space:]]+/, "", line)
  }
  line ~ /^TAILSCALE_IP=/ {
    last = unquote(substr(line, index(line, "=") + 1))
  }
  END { printf "%s", last }
' /opt/jarvise/.env)
if [ -n "$file_ip" ] && [ "$file_ip" = "$ts" ] \
  && { [ -z "${TAILSCALE_IP+x}" ] || [ "$TAILSCALE_IP" = "$ts" ]; }; then
  echo "TAILSCALE_IP ok"
else
  echo "TAILSCALE_IP MISMATCH"
  exit 1
fi
```

1. Keep `/root/hermes-dashboard.compose.yml` and `/root/hermes-dashboard-proxy.py` in place. The archived override mounts `/root/hermes-dashboard-proxy.py`, so that path stays even after the copy under `/root/hermes-cutover/`. They are the rollback until the owner retires it.

2. Confirm the merged script is on the host:

```bash
test -f /opt/jarvise/infra/docker/hermes-dashboard-proxy.py
```

3. Recreate by name with the repo files only. The compose prefix is `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes` and omits `-f /root/hermes-dashboard.compose.yml`. Recreate `hermes` first, only after the credential check above printed `set` for all three names: its networks and dashboard env now come from the repo, and the proxy joins those networks. Then start the proxy with `--no-deps` so that command does not recreate `hermes` again. Pass the verified address on that command so a stale `.env` line or a shell export cannot widen the bind. Never `down`.

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-build --pull never hermes
TAILSCALE_IP="$(tailscale ip -4 | head -n1)" \
  docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-build --pull never --no-deps hermes-dashboard-proxy
```

4. Verify before deleting the override:

   - `jarvise-hermes-dashboard-proxy-1` is healthy.
   - The config-files label (`com.docker.compose.project.config_files`) lists `/opt/jarvise/docker-compose.yml` and `/opt/jarvise/docker-compose.prod.yml` and no longer lists `/root/hermes-dashboard.compose.yml`.
   - `GET http://100.89.171.36:${HERMES_DASHBOARD_PORT:-9119}/api/status` on the Tailscale address shows `auth_required` true and `basic` in `auth_providers`.
   - The published port is the Tailscale IP only (`100.89.171.36:9119`).
   - Compose prints an orphan-containers warning on `up`/`ps`. After this cutover those commands should not name `jarvise-hermes-dashboard-proxy-1`. The same repo-file prefix with `--profile hermes` and `ps` shows none either.

5. Only after step 4 passes, remove the override compose file from the path that was in use before the archive. Leave `/root/hermes-dashboard-proxy.py` and `/root/hermes-cutover/` until the owner retires rollback. The archived override mounts `/root/hermes-dashboard-proxy.py`.

```bash
rm /root/hermes-dashboard.compose.yml
```

Cutover rollback uses the archived compose pair plus the archived override, with the same project name and directory. Stop and remove only the proxy, then recreate `hermes` and the proxy. That returns `hermes` to the pre-cutover networks and env. Do not `down`. Do not remove `/root/hermes-dashboard-proxy.py` or `/root/hermes-cutover/` on this path.

```bash
docker compose -p jarvise --project-directory /opt/jarvise \
  -f /root/hermes-cutover/docker-compose.yml \
  -f /root/hermes-cutover/docker-compose.prod.yml \
  -f /root/hermes-cutover/hermes-dashboard.compose.yml --profile hermes \
  stop hermes-dashboard-proxy
docker compose -p jarvise --project-directory /opt/jarvise \
  -f /root/hermes-cutover/docker-compose.yml \
  -f /root/hermes-cutover/docker-compose.prod.yml \
  -f /root/hermes-cutover/hermes-dashboard.compose.yml --profile hermes \
  rm -f hermes-dashboard-proxy
docker compose -p jarvise --project-directory /opt/jarvise \
  -f /root/hermes-cutover/docker-compose.yml \
  -f /root/hermes-cutover/docker-compose.prod.yml \
  -f /root/hermes-cutover/hermes-dashboard.compose.yml --profile hermes \
  up -d --no-build --pull never hermes
TAILSCALE_IP="$(tailscale ip -4 | head -n1)" \
  docker compose -p jarvise --project-directory /opt/jarvise \
  -f /root/hermes-cutover/docker-compose.yml \
  -f /root/hermes-cutover/docker-compose.prod.yml \
  -f /root/hermes-cutover/hermes-dashboard.compose.yml --profile hermes \
  up -d --no-build --pull never --no-deps hermes-dashboard-proxy
```

After cutover the running proxy is the repo service:

- The script is `/opt/jarvise/infra/docker/hermes-dashboard-proxy.py`. It reads the new limits: `HERMES_DASHBOARD_PROXY_MAX_CONNS` (default `16`), `HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S` (default `300`), `HERMES_DASHBOARD_PROXY_BUFFER_BYTES` (default `65536`), `HERMES_DASHBOARD_PROXY_BACKLOG` (default `64`), and `HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S` (default `3`). Raise `HERMES_DASHBOARD_PROXY_PIDS_LIMIT` together with `MAX_CONNS` (`PIDS_LIMIT` >= `2 * MAX_CONNS + 8`). A numeric cgroup pids limit below `2 * MAX_CONNS + 8` but at least 5 lowers effective max conns and writes one stderr line. A numeric limit below 5 (init, accept thread, handler, pipe thread, health probe) refuses to start. The service sets `init: true` so PID 1 forwards SIGTERM. The old mount was `/root/hermes-dashboard-proxy.py`.
- The healthcheck runs that script with `--healthcheck`. It checks `GET /api/status` through the proxy and passes only when `auth_required` is true and `basic` is in `auth_providers`. The probe dials `HERMES_DASHBOARD_PROXY_HOST`, and uses `127.0.0.1` when that value is empty, `0.0.0.0`, or `::`. It reads at most 64 KiB plus one byte and rejects an oversized or truncated body without printing it. The probe needs one free connection slot. While all `HERMES_DASHBOARD_PROXY_MAX_CONNS` slots are busy, the probe may be refused and the container flaps unhealthy. That is not a fault of the dashboard. Missing dashboard credentials make the container unhealthy. The override healthcheck was a literal connect-only check.
- `user` follows `HERMES_UID`:`HERMES_GID` (default `10000`:`10000`), the same pair as the Hermes image build args.

## Hermes Desktop และค่าที่อยู่ถาวร

Hermes Desktop ต่อ remote gateway ที่ `http://<TAILSCALE_IP>:<HERMES_DASHBOARD_PORT>` (default พอร์ต `9119`). ลงชื่อเข้าใช้ด้วย basic auth. ค่านี้ไม่เปิด live, ไม่เปลี่ยน allowlist, และไม่แตะ LearningYard (`127.0.0.1:8642`).

ไฟล์ไหนถูกเขียนตอน start:

| ไฟล์ | ทุกครั้งที่ start | หมายเหตุ |
| --- | --- | --- |
| `config/hermes/config.yaml.template` | ไม่ถูก copy ทับของเดิม | `init-hermes-plugins.sh` และ image `seed_one` copy เข้า `data/hermes/gateway/config.yaml` เฉพาะตอนที่ไฟล์นั้นยังไม่มี |
| `data/hermes/gateway/config.yaml` | ไม่ถูก copy ทั้งไฟล์จาก template | มีไฟล์แล้ว: `HERMES_CONTEXT_MCP=1` เติมหรือแทนที่เฉพาะบล็อกใน marker จาก template และตรวจ toolset. ค่าอื่นลบเฉพาะบล็อก marker ที่จับคู่ได้ที่คอลัมน์ศูนย์. นอกบล็อกนั้นไบต์เดิมอยู่ครบ และไม่ parse YAML ของเจ้าของ. ความปลอดภัยของ YAML นั้นเมื่อค่าไม่ใช่ `1` เป็นความรับผิดชอบของเจ้าของ. ค่า 1 ที่ migrate ไม่ได้ทำให้ container ไม่ start. ไม่มี marker ที่คอลัมน์ศูนย์ หรือ marker จับคู่ไม่ได้: ออก 0 โดยไม่เขียน (`config_parse_skipped`). มี marker แล้วบันทึกการลบไม่ได้ก่อน replace: ออกไม่เป็น 0 (`rollback_uncommitted`). หลัง replace สำเร็จแล้ว fsync ของไดเรกทอรีล้มเหลว: บันทึก `config_dir_fsync_failed`, ออก 0, เก็บ backup. ค่า 1 ยังลบรายการ `skills` ใต้ `api_server` / `cli` และชุดที่เหลือต้องมี `web`. Image อาจ migrate schema (`_config_version`) ซึ่งไม่ใช่การ copy template |
| `data/hermes/gateway/.env` | ไม่ถูกเขียนทับทั้งไฟล์ | seed เฉพาะตอนไม่มีไฟล์. ถ้ายังไม่มี `API_SERVER_KEY` ที่ไม่ว่าง image จะสร้างครั้งเดียว. Hermes โหลดไฟล์นี้แบบ override ดังนั้นค่าใน volume `.env` ชนะ env ของ container เมื่อชื่อเดียวกันมีทั้งสองที่ |
| sessions, memories, SOUL.md, skills ที่เพิ่มเอง, cron | อยู่ใน volume | restart และ deploy ไม่ลบ |
| bundled skills | sync จาก image ทุก boot | ของที่มากับ image อาจถูก sync ทับ. ของที่ผู้ใช้เพิ่มใน volume อยู่ต่อ |
| `plugins/mcp-serve` | copy จาก vendor เมื่อ tree hash ไม่ตรง | ไม่ clone จาก GitHub |

`HERMES_DASHBOARD_HOST=0.0.0.0` ทำให้พอร์ต `9119` ถึงได้จากทุก container บน `hermes_net`, `hermes_api`, และ `hermes_dashboard` รวม `hermes-egress` กับ `hermes-ingest`. กำแพงที่เหลือคือ basic auth. เป็นความเสี่ยงที่ยอมรับแล้ว และเจ้าของทราบ. `docker-compose.prod.yml` ตั้ง default `HERMES_DASHBOARD=1`. คำกล่าวว่า image ที่ปักไว้ (v0.23.4) ไม่สตาร์ท dashboard ถ้าไม่มี credential ทั้งสาม มาจากสคริปต์ s6 `dashboard/run` ใน image ที่ reviewer อ่านไว้ และยังไม่ได้ตรวจในเทสของ repo. ก่อนเชื่อคำนี้ ให้ recreate `hermes` ครั้งหนึ่งขณะค่าทั้งสามว่าง ในแล็บเท่านั้น แล้ว dashboard ต้องไม่ตอบ. อย่าทำบน VPS นี้ขณะที่ override proxy ยังเปิดอยู่บน Tailscale IP. ถ้ายังตอบ ให้ตั้ง `HERMES_DASHBOARD=0`. อย่าเปลี่ยน default ของ prod. ตั้ง credential ก่อน recreate `hermes` ครั้งแรกบน prod. จะปิด ให้ตั้ง `HERMES_DASHBOARD=0` ซึ่งเป็นจุดตัดสินใจของเจ้าของ.

สวิตช์ dashboard ของ image นี้คือ env `HERMES_DASHBOARD` (`1` / `true` / `yes`) ในสคริปต์ s6 `dashboard/run`. พอร์ตและ bind ใน container คือ `HERMES_DASHBOARD_PORT` (default `9119`) และ `HERMES_DASHBOARD_HOST` (default `0.0.0.0`). คีย์ `dashboard.enabled` ใน yaml ไม่ถูกอ่าน. Bind `0.0.0.0` อยู่ใน container เพื่อให้ `hermes-dashboard-proxy` บนเครือข่าย internal `hermes_dashboard` ต่อถึง process. Docker ไม่ติดตั้ง host port ให้ container ที่อยู่บน internal network เท่านั้น ดังนั้น `hermes` ไม่ publish พอร์ต. ฝั่งโฮสต์เผยเฉพาะ `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}:${HERMES_DASHBOARD_PORT:-9119}` บนบริการ `hermes-dashboard-proxy` ใน `docker-compose.prod.yml`. Proxy นั้นอยู่บน `hermes_publish` (masquerade ปิด) และ copy bytes ไปที่ `hermes` พอร์ตเดียวกัน. Timeout ของการต่อต้นทางคือ `HERMES_DASHBOARD_PROXY_TIMEOUT_S` (default `10`). จำนวน connection พร้อมกันคือ `HERMES_DASHBOARD_PROXY_MAX_CONNS` (default `16`): แต่ละ connection ใช้ 2 thread (handler + pipe thread) จึงต้องอยู่ใต้ `pids_limit`. ไม่มี byte ทั้งสองทางครบ `HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S` (default `300`) แล้วปิด; WebSocket ที่มี traffic ทางใดทางหนึ่งไม่ถูกปิด. Buffer `HERMES_DASHBOARD_PROXY_BUFFER_BYTES` (default `65536`), backlog `HERMES_DASHBOARD_PROXY_BACKLOG` (default `64`). Healthcheck รันสคริปต์เดิมด้วย `--healthcheck` แล้วยิง `GET /api/status` ผ่าน proxy (host จาก `HERMES_DASHBOARD_PROXY_HOST`; ถ้าว่าง, `0.0.0.0`, หรือ `::` ใช้ `127.0.0.1`) พอร์ตที่ proxy ฟัง. อ่านได้ไม่เกิน 64 KiB บวก 1 byte และปฏิเสธ body ที่ยาวหรือขาดโดยไม่พิมพ์ body. probe ใช้ 1 connection slot: ถ้า `MAX_CONNS` เต็ม probe อาจถูกปฏิเสธและ container สถานะ unhealthy ทั้งที่ dashboard ไม่ได้เสีย. ภายใน `HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S` (default `3`). ผ่านเมื่อ HTTP 200, body เป็น JSON, `auth_required` เป็น true, และ `basic` อยู่ใน `auth_providers`. ทรัพยากรของบริการนี้คือ `HERMES_DASHBOARD_PROXY_MEM_LIMIT` (default `128m`), `HERMES_DASHBOARD_PROXY_CPUS` (default `0.25`), `HERMES_DASHBOARD_PROXY_PIDS_LIMIT` (default `64`), `HERMES_DASHBOARD_PROXY_LOG_MAX_SIZE` (default `10m`), `HERMES_DASHBOARD_PROXY_LOG_MAX_FILE` (default `3`), `HERMES_DASHBOARD_PROXY_HEALTH_INTERVAL` (default `15s`), `HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT` (default `5s`), `HERMES_DASHBOARD_PROXY_HEALTH_RETRIES` (default `5`), `HERMES_DASHBOARD_PROXY_HEALTH_START_PERIOD` (default `10s`). User ของ proxy คือ `HERMES_UID`:`HERMES_GID` (default `10000`:`10000`) ตัวเดียวกับ build args ของ image. ค่าว่าง, ไม่ใช่จำนวนเต็ม, หรือ ≤0 ของตัวแปรที่สคริปต์อ่านตกกลับ default. ตั้งใน VPS `.env` แล้ว recreate เฉพาะ `hermes-dashboard-proxy` นอกช่วง 08:13–08:21 และนาที :18–:26 ของชั่วโมง 00, 04, 08, 12, 16, 20 Asia/Bangkok. ลำดับเปิดและ rollback ของ proxy อยู่ที่ [Dashboard rollout](#dashboard-rollout). Base compose ไม่ publish พอร์ต และ default `HERMES_DASHBOARD` เป็น `0`.

| ค่า | แก้ที่ไหน (template, compose, .env, Desktop) | อยู่ถาวรไหม | ถ้าจะเปลี่ยนถาวรต้องทำอะไร |
| --- | --- | --- | --- |
| เปิด dashboard (`HERMES_DASHBOARD`) | compose | ใช่ หลัง recreate `hermes` | default `0` ใน `docker-compose.yml`, default `1` ใน `docker-compose.prod.yml`. อย่าพึ่งปุ่มใน Desktop |
| พอร์ต (`HERMES_DASHBOARD_PORT`) | compose (default `9119`) | ใช่ | ตั้งใน VPS `.env` ถ้าไม่ใช้ default แล้ว recreate `hermes` และ `hermes-dashboard-proxy` นอกช่วง 08:13–08:21 และนาที :18–:26 ของชั่วโมง 00, 04, 08, 12, 16, 20 Asia/Bangkok. ค่านี้ใช้ทั้งพอร์ตใน gateway, พอร์ตที่ proxy ฟัง, และพอร์ตที่โฮสต์เผย |
| bind ใน container (`HERMES_DASHBOARD_HOST`) | compose (default `0.0.0.0`) | ใช่ | อย่าตั้งเป็น Tailscale IP ภายใน container เพราะ interface นั้นไม่อยู่ใน netns. Proxy เป็นคน publish |
| publish ฝั่งโฮสต์ | compose prod บน `hermes-dashboard-proxy` | ใช่ | เฉพาะ Tailscale IP. ห้าม `0.0.0.0` และห้าม public IPv4. ห้าม publish `8642`. อย่าใส่ ports ที่บริการ `hermes` |
| timeout ของ proxy (`HERMES_DASHBOARD_PROXY_TIMEOUT_S`) | compose (default `10`) | ใช่ | ตั้งใน VPS `.env` แล้ว recreate เฉพาะ `hermes-dashboard-proxy` |
| admission (`HERMES_DASHBOARD_PROXY_MAX_CONNS`) | compose (default `16`) | ใช่ | 2 thread ต่อ connection (handler + pipe). เกินแล้วปิด client ใหม่ทันที ไม่บล็อก accept. ต้องเหลือที่ใต้ `HERMES_DASHBOARD_PROXY_PIDS_LIMIT`. ถ้าเพิ่ม MAX_CONNS ต้องยก PIDS_LIMIT พร้อมกัน ให้ได้อย่างน้อย `2 * MAX_CONNS + 8` |
| idle (`HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S`) | compose (default `300`) | ใช่ | ไม่มี byte ทั้งสองทางครบเวลานี้แล้วปิด. traffic ทางใดทางหนึ่งคง WebSocket ไว้ |
| buffer (`HERMES_DASHBOARD_PROXY_BUFFER_BYTES`) | compose (default `65536`) | ใช่ | recreate เฉพาะ `hermes-dashboard-proxy` |
| backlog (`HERMES_DASHBOARD_PROXY_BACKLOG`) | compose (default `64`) | ใช่ | recreate เฉพาะ `hermes-dashboard-proxy` |
| health ของสคริปต์ (`HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S`) | compose (default `3`) | ใช่ | `GET /api/status` ผ่าน proxy. ต้อง HTTP 200, JSON, `auth_required` true, `basic` ใน `auth_providers`. สั้นกว่า compose health timeout |
| mem / cpu / pids | `HERMES_DASHBOARD_PROXY_MEM_LIMIT` `128m`, `_CPUS` `0.25`, `_PIDS_LIMIT` `64` | ใช่ | recreate เฉพาะ `hermes-dashboard-proxy` |
| log | `_LOG_MAX_SIZE` `10m`, `_LOG_MAX_FILE` `3` | ใช่ | recreate เฉพาะ `hermes-dashboard-proxy` |
| จังหวะ healthcheck | `_HEALTH_INTERVAL` `15s`, `_HEALTH_TIMEOUT` `5s`, `_HEALTH_RETRIES` `5`, `_HEALTH_START_PERIOD` `10s` | ใช่ | probe คือ `hermes-dashboard-proxy.py --healthcheck` |
| user ของ proxy | `HERMES_UID` / `HERMES_GID` (default `10000`) | ใช่ | ตัวเดียวกับ build args ของ `hermes`. ไม่ใช่ uid คนละตัว |
| อายุ session (`HERMES_DASHBOARD_BASIC_AUTH_TTL_SECONDS`) | compose (default `43200`) | ใช่ | ตั้งใน VPS `.env` แล้ว recreate `hermes` |
| username, password, secret | VPS `.env` เท่านั้น | ใช่ จนกว่าจะแก้ `.env` | backup `.env` ก่อนแก้. compose อ้างชื่อตัวแปร. ห้ามใส่ค่าใน template หรือ git. ไฟล์ root-only นอก git tree เก็บสำเนาให้เจ้าของกรอกใน Desktop |
| model, provider | template ว่างไว้. ค่าจริงคือ `HERMES_MODEL` / `HERMES_PROVIDER` ใน `.env` ผ่าน compose | env อยู่ถาวร. ค่า model/provider ใน volume อยู่นอก marker จึงไม่ถูก template ทับ | อยากให้เครื่องใหม่ได้ค่าเดียวกัน: ใส่ใน `.env` (ไม่ใช่ Desktop) |
| toolsets | template มี marker ของ context MCP | `HERMES_CONTEXT_MCP=1` ใส่บล็อกนั้น บังคับให้มี `web` และปฏิเสธ toolset อันตราย. ค่า 0 ลบเฉพาะบล็อก marker. นอกบล็อกนั้นไบต์เดิมอยู่ครบ. ความปลอดภัยของ YAML ที่เจ้าของเขียนเองเมื่อค่าเป็น 0 เป็นความรับผิดชอบของเจ้าของ | ดู [Staging the context MCP](#staging-the-context-mcp) |
| sessions, memories, skills ที่เพิ่มเอง | Desktop หรือไฟล์ใน volume | อยู่ถาวร | ไม่ต้องใส่ template. restart ไม่ลบ |
| ค่าที่ Desktop เขียนลง `config.yaml` | Desktop เขียน volume | อยู่ถาวรข้าม restart และ deploy เพราะ template ไม่ทับไฟล์ที่มีอยู่ | ถ้าอยากให้ลงเครื่องใหม่ด้วย ให้ย้ายค่าที่ไม่ใช่ความลับเข้า template แล้ว commit. ความลับห้ามย้าย |

ขั้น Hermes (`deploy-run.sh` → `hermes_deploy.py`) build image ก่อน paper span (ไม่หยุดอะไร) แล้วหลัง jobs/web settle จึง force-recreate `hermes-firecrawl-proxy`, `jarvise-context-mcp` (เมื่อ `HERMES_CONTEXT_MCP=1`), `hermes` และ `hermes-dashboard-proxy` (เฉพาะเมื่อรันอยู่) ทุกครั้งที่ deploy; service ที่หยุดอยู่ยังคงหยุด. การ up ของ paper stack ยังไม่เลือกโปรไฟล์ hermes. `hermes-egress` และ `hermes-ingest` ไม่ถูก rebuild หรือ recreate ต้องทำเองโดยระบุชื่อ. ช่วง recreate ห้ามอยู่ 08:13–08:21 และนาที :18–:26 ของชั่วโมง 00, 04, 08, 12, 16, 20 Asia/Bangkok. สคริปต์บนดิสก์ก่อน checkout คือของเดิม ดังนั้น deploy แรกหลัง merge ยังไม่ทำขั้นนี้.

## Rollback

Triggers: missed/duplicate slots, auth/tool exposure, historical-file changes, repeated provider failures, freshness/parse/RAG regressions, resource pressure, LearningYard/safety impact.

Compose cannot start OpenClaw. Rollback is:

1. Deactivate `jrvsHermesIngest0719` and `jrvsHermesBackfill0720` in the n8n UI. Wait or cancel in-flight adapter work.
2. Stop `hermes-ingest` so it cannot publish later.
3. Leave already-published digest files immutable. Do not delete `data/hermes/digests` or `data/openclaw`.
4. Keep trading and safety jobs running. Never `compose down -v`, never prune volumes, never restore the trading ledger for this rollback.

## Owner gates before any pilot (still open)

- [ ] Hermes owner secrets set (`JARVISE_HERMES_API_KEY`, `JARVISE_HERMES_INGEST_TOKEN`, `JARVISE_HERMES_OPENROUTER_KEY`) plus `HERMES_PROVIDER` and `HERMES_MODEL`
- [ ] Free RAM confirmed. OpenClaw is stopped and is not in compose
- [ ] Shadow window status decided
- [ ] Claude Stage B approval on the PR
- [ ] Explicit owner cutover / `fdpy` instruction for Stage C
- [ ] Hermes web search uses `hermes-firecrawl-proxy` (`FIRECRAWL_API_URL` on `hermes`, bearer `JARVISE_FIRECRAWL_PROXY_TOKEN`). `api.firecrawl.dev` stays off `config/hermes/connect-allowlist.json` and off `source-policy.json`. Set `JARVISE_FIRECRAWL_PROXY_TOKEN` and `JARVISE_FIRECRAWL_API_KEYS` (or `JARVISE_FIRECRAWL_API_KEY`) in the VPS `.env` before the first search. Import `infra/n8n/workflows/jarvise-hermes-firecrawl-monitor.json` only after rendering `__JARVISE_JOBS_TOKEN__`, and leave it inactive until the owner turns it on.
- [ ] Owner post-deploy smoke: from `jarvise-hermes:local` (built FROM the pinned digest; the pin alone has no firecrawl-py wheel) on `hermes_firecrawl` only, run `web_search` and `web_extract` against the proxy. Pass when the proxy accepted `POST /v2/search` and `POST /v2/scrape` with the proxy bearer and the usage sqlite billed both. A different path is `404` `{"ok":false,"error":"not_found"}` and is not forwarded. Do not print the bearer.
- [ ] Before Stage C activation, and after the custom gateway image is on `main`, rebuild and recreate `hermes-egress`, `hermes-firecrawl-proxy`, `hermes`, and `hermes-ingest` by those service names (not a bare `--profile hermes up -d`). Verify the gateway tag `jarvise-hermes:local`, `import jarvise_trader`, baked `digest.py` and `policy.py` hashes against merged `main`, the egress allowlist mount, flags still off, `JARVISE_DIGEST_PRODUCER=hermes` (unset also means Hermes), and LearningYard `127.0.0.1:8642` untouched. The Desktop dashboard stays on Tailscale `${HERMES_DASHBOARD_PORT:-9119}` with basic auth; do not publish that port on `0.0.0.0` or on the public IPv4, and do not publish host `8642`. GitHub Deploy does not start a Hermes service that is not already running. After healthz it recreates a running stale one, and it does not replace this verification. Baking the library does not wire S4 and does not enable trading

## MCP manual check (when profile is running)

```powershell
# From an approved SSH session into the hermes container:
# hermes mcp-serve --tools-only → tools/list
# Expect: web_search / web_extract / skill_* only among research tools
# Expect absent: messages_send, permissions_*, terminal, file, execution, order tools
# Expect: internal URL (http://127.0.0.1, http://jobs:8090) refused by egress
```

## Deploy ownership note

The deploy (`infra/deploy/fix-ownership.sh`, ids from the frozen compose build args) chowns all of `data/` except `data/hermes` to `JARVISE_UID`, then chowns `data/hermes/adapter`, `data/hermes/adapter-smoke`, `data/hermes/pilot-digests`, and `data/hermes/digests` to `JARVISE_UID`. It chowns **only** `data/hermes/gateway` to `HERMES_UID` (10000). `chown` does not change mtimes. It does not delete `data/openclaw`. `data/hermes-context`, `data/hermes-external`, and `data/hermes-external-context` are created by deploy and chowned to `JARVISE_UID` (the `find` skips only the directory named `hermes`). `data/hermes-external-context` is mode `0750`. Jobs writes `context.db` as that uid. `jarvise-context-mcp` runs as `JARVISE_UID` (default 1000), not `HERMES_UID`, and mounts `data/hermes-context`, `data/hermes/digests`, and `data/hermes-external-context` read-only. `hermes-firecrawl-proxy` runs as the same uid and mounts `data/hermes-external` read-write for its usage sqlite. Jobs writes `external_context.db` in `data/hermes-external-context` through the writable `./data` mount. Paper-stack up still does not pass `--profile hermes` and does not start a Hermes service that is not already running. The Hermes step (`deploy-run.sh` → `hermes_deploy.py`) force-recreates the running firecrawl proxy, context server (when `HERMES_CONTEXT_MCP=1`), gateway and dashboard proxy (and creates one that has no container yet) after the paper writers settle; a stopped service stays stopped. It first runs on the deploy after the merge that introduces it. Canonical publication keeps the adapter on `JARVISE_UID` against `data/hermes/digests` without rewriting historical file ownership or mtimes.

## Context MCP (schema v1)

`jarvise-context-mcp` is a read-only FastMCP streamable-HTTP server on `http://jarvise-context-mcp:8095/mcp`. Every result is schema version `v1` and carries `schema_version`, `as_of`, `snapshot_ts`, `source`, and `stale`. `stale` is true when `snapshot_ts` is older than 45 minutes, or when the row's own `as_of` is older than its source threshold: 2× the timeframe for market rows, 16 hours for derivatives (2× the 8h funding interval), 48 hours for macro (2× a daily print), and 36 hours for digests measured from UTC midnight of the row date. `snapshot_ts` stays the snapshot clock. `session_clock_info` and `external_macro_snapshot` do not use that 45-minute clock. Their `snapshot_ts` is when `external_context.db` was published, and `stale` follows the provider `as_of` against that feed's own threshold. `session_clock_info` computes the Bangkok clock at read time. `recent_digests` reads at most 8 regular files, newest by mtime, and at most 256 KiB of each. Symlinks and other non-regular files are skipped. Those files are `data/hermes/digests`, the directory `hermes-ingest` publishes (`JARVISE_HERMES_DIGEST_DIR`, default `/data/hermes/digests`). The context server mounts that host directory read-only at `/data/hermes/digests`. Tools: `universe_active`, `market_snapshot`, `market_safety_state`, `derivatives_context`, `macro_context`, `session_clock_info`, `external_macro_snapshot`, `recent_digests`. `doctrine_search` is disabled pending Qdrant JWT and is not registered. Each result is capped at 25 rows and 6000 compact-JSON characters. Lists page with `next_cursor`. Digest text is untrusted and each chunk includes `source` and `date`. `market_safety_state` returns flags and levels (`spread_bps`, `book_age_min`) only. The server logs one stdout JSON line per call (`tool`, `args`, `latency_ms`, `rows`, `auth`) and does not log the bearer or the `Authorization` header. A missing or wrong bearer is HTTP 401. `/healthz` stays open so the probe does not carry the token. The in-process rate limit is 60 calls per tool per minute. The server binds `0.0.0.0` (see resource bounds): the healthcheck uses loopback, and `hermes_tools` is the only attached network.

`POST /jobs/context-snapshot` (n8n file `infra/n8n/workflows/jarvise-context-snapshot.json`, every 15 minutes, not imported) opens the live ledger read-only and holds one read transaction. For each allowlisted table it creates that table on `data/hermes-context/context.db.tmp` with only the columns the tools read (keys and timestamps included; size, stop, and order-id columns are not copied). Rows stream with `fetchmany`. Each table keeps the latest 8 rows per natural key. Universe and derivatives rows are also limited to those at or before the snapshot clock. The writer does not load the ledger into a memory database and does not call `Connection.backup`. The temp file is fsynced and renamed onto `context.db`, then the directory is fsynced. A non-blocking exclusive lock on `context.db.lock` beside that file covers the whole publish. If the lock is already held, the job returns `snapshot_busy` and does not touch the other run's temp file. The server opens `context.db` with `mode=ro&immutable=1` and does not open the lock file.

### Threat model / out of scope

Another process with write access to `data/hermes-context` or `data/hermes/gateway` can swap the snapshot temp file or the config temp file before the rename, or race the final replace. That is out of scope. Such a writer can already edit `config.yaml` and `context.db` directly. This does not add another lock or another staging step for that.

### Flag-off precedence

`HERMES_CONTEXT_MCP` unset or `0` removes paired managed marker regions and leaves every other byte as it was. The same steps run with PyYAML installed and without it. This path does not parse owner YAML and does not validate `platform_toolsets`, toolset names, or `mcp_servers`. Owner YAML safety on flag-off is the owner's responsibility.

A managed region is the open marker line, the lines between it and the close marker, and the close marker line. The slots are `api_server`, `cli`, and `mcp_servers`. A marker is recognised only as an exact column-zero line for one of those three slots. Pairing walks those lines in order and matches an open to the close of the same slot. An indented copy of the marker text stays. A column-zero copy of one of those three slots inside an owner scalar cannot be told apart without parsing, and this path does not parse, so that line counts as a marker. When that line makes the pairing malformed, the whole file stays as it was. Flag-off splits records only on CR, LF, and CRLF, counts a marker only for `api_server`, `cli`, and `mcp_servers`, and reads and writes the raw bytes, including a leading UTF-8 BOM and bytes that are not UTF-8. After the replace has succeeded, a directory fsync failure is logged as `config_dir_fsync_failed` and exits 0 with the backup kept; it is not `rollback_uncommitted`.

When the marker lines pair, the process removes those regions and exits 0 after the write commits. Bytes outside the regions stay byte-identical, including a leading BOM and each surviving line's own ending (`CR`, `LF`, `CRLF`, and mixed endings). The unchanged check and the backup use the raw file bytes. There is no YAML load and no rewrite of owner lines. The log is `context_mcp_off` when the file changed, and it does not include config text.

When there is no column-zero managed marker, or the marker lines are malformed or unpaired (an open without a close, a close without an open, nested markers, a close whose slot is not the open slot, or a duplicate open): log the fixed code `config_parse_skipped` and exit 0. The file is unchanged. The log is that code and does not include config text. A slot name other than the three managed slots is not a marker.

A failed commit before the replace (the file changed between read and replace, or the write, temp file, or replace fails) exits non-zero with `rollback_uncommitted`. The original file is not replaced. That result is a failed write. It is not `config_parse_skipped`.

`--check` with the flag off does not parse or validate owner content. It exits 0 and does not write. `--seed` is unchanged. A missing file still exits 0. A symlink, a non-regular file, or an open error still refuses startup. That check is the open, and it runs before the marker scan.

With `HERMES_CONTEXT_MCP=1`, any column-zero `mcp_servers` key that is not the managed block refuses startup. That path still validates the file, including `platform_toolsets` and unsafe toolsets. The log is a fixed reason code and does not print the value. With the flag off and no managed markers, the skip above applies: `config_parse_skipped`, exit 0, and the file is unchanged.

### Staging the context MCP

The deploy never starts a Hermes service that is stopped (it only creates one that has no container yet). Do these steps by hand, outside **the no-deploy windows (08:13–08:21, and :18–:26 of hours 00, 04, 08, 12, 16, and 20 Asia/Bangkok)**, after this branch is on the VPS. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, `JARVISE_DIGEST_PRODUCER`, or `JARVISE_CONTEXT_MCP_DOCTRINE`.

1. In the VPS `.env`, set `JARVISE_CONTEXT_MCP_TOKEN` and set `HERMES_CONTEXT_MCP=1`.
2. `data/hermes-context` is created by deploy and owned by `JARVISE_UID`. See [Deploy ownership note](#deploy-ownership-note).
3. Import `infra/n8n/workflows/jarvise-context-snapshot.json` after rendering it with the jobs workflow script. Run the snapshot once (`POST /jobs/context-snapshot`) so `data/hermes-context/context.db` exists.
4. `docker compose --profile hermes up -d jarvise-context-mcp`
5. Recreate `hermes` by name, still outside **the no-deploy windows (08:13–08:21, and :18–:26 of hours 00, 04, 08, 12, 16, and 20 Asia/Bangkok)**. Init copies the marked regions into `data/hermes/gateway/config.yaml` because the flag is `1`.
6. From a container on `hermes_tools`, send MCP `tools/list` to `http://jarvise-context-mcp:8095/mcp`. Set `Authorization` from `JARVISE_CONTEXT_MCP_TOKEN`. Do not print the token. The list is exactly `universe_active`, `market_snapshot`, `market_safety_state`, `derivatives_context`, `macro_context`, `session_clock_info`, `external_macro_snapshot`, and `recent_digests`. Then, inside `hermes`, `POST http://127.0.0.1:8642/v1/runs` with `Authorization` set from `API_SERVER_KEY` and instructions that call `universe_active`. Do not print that key. The run result includes that tool's `schema_version` `v1` envelope.

Rollback: set `HERMES_CONTEXT_MCP=0`, recreate `hermes` by name outside that window, then `docker compose --profile hermes stop jarvise-context-mcp`. Init removes only the managed regions. The rest of `config.yaml` stays, including its original line endings, and is not validated. If that removal cannot be committed before the replace, init exits non-zero with `rollback_uncommitted` and the container does not start. A directory fsync failure after the replace is logged as `config_dir_fsync_failed`; the managed regions are already gone, the backup is kept, and init exits 0.

### Hermes MCP client keys

Verified by reading hermes-agent commit `8fc0374447313e276f6b9a2764bfc750190c966a` (the pin in `infra/docker/Dockerfile.hermes`, tag `v0.23.4`). Source: `https://github.com/NousResearch/hermes-agent/commit/8fc0374447313e276f6b9a2764bfc750190c966a`.

`hermes_cli/config_defaults.py` `DEFAULT_CONFIG` at that commit does **not** contain `mcp_servers` or `platform_toolsets`. The loader still reads user config keys that are absent from `DEFAULT_CONFIG`:

| Key | Role | Source in that commit |
| --- | --- | --- |
| `mcp_servers.<name>.url` | HTTP endpoint | `cli-config.yaml.example`, `tools/mcp_tool_config.py` |
| `mcp_servers.<name>.headers` | Request headers. Value `Bearer ${JARVISE_CONTEXT_MCP_TOKEN}` | same example; `_ENV_VAR_PATTERN` and `_interpolate_env_vars` in `tools/mcp_tool_config.py` |
| `mcp_servers.<name>.tools.include` | Tool whitelist. An empty list registers nothing | `tools/mcp_tool_registration.py` `_make_tool_filter` |
| `mcp_servers.<name>.enabled` | Absent or null means on | `tools/mcp_tool_common.py` `mcp_server_enabled` |
| `mcp_servers.<name>.sampling.enabled` | `false` stops the server from asking Hermes to sample | `cli-config.yaml.example` |
| toolset name `mcp-<server name>` | `jarvise-context` registers as `mcp-jarvise-context` | `tools/mcp_tool_registration.py` |
| `no_mcp` | Sentinel so a platform that does not name an MCP server does not inherit every enabled server | `hermes_cli/tools_config.py` `_merge_mcp_servers` |

`${VAR}` is filled from the container environment (`agent.secret_scope.get_secret` reads `os.environ` for a single profile). An unset reference stays literal, and the remote loader then refuses the server. Compose therefore forwards `JARVISE_CONTEXT_MCP_TOKEN` into `hermes`. The template never contains a literal token.

### Qdrant read key (v1.19.1)

`doctrine_search` is off. It is not registered, it is not in the Hermes `tools.include` list, and the context server is not on a network with Qdrant. `rag_ro` is not defined. Compose does not forward `QDRANT_READ_ONLY_API_KEY` or `JARVISE_CONTEXT_MCP_DOCTRINE`. The name `QDRANT_READ_ONLY_API_KEY` stays in `.env.example`, empty, reserved for the day doctrine returns.

Qdrant has no API key and no JWT in this compose file. A static read-only key would not be collection-scoped, and jobs and web connect with no key. Until JWT is on, registering `doctrine_search` could let the context process write `jarvise_doctrine`. The method stays in `ContextTools.doctrine_search` and is registered only when `JARVISE_CONTEXT_MCP_DOCTRINE` is exactly `1`. No other value, including `true` or a padded `1`, turns it on. Compose does not forward that name, so the container cannot enable it without a compose edit.

Turning it back on requires every item below in one deliberate change. Do not set the flag first.

1. Enable Qdrant JWT RBAC on image `qdrant/qdrant:v1.19.1` so jobs and web still connect, and a collection-scoped token cannot write. Set `QDRANT__SERVICE__API_KEY` and `QDRANT__SERVICE__JWT_RBAC=true`. The owner signs HS256 with that admin key. The token payload is `{"access":[{"collection":"jarvise_doctrine","access":"r"}]}`. Do not generate or commit a key. Evidence: `https://github.com/qdrant/qdrant/blob/v1.19.1/src/settings.rs` (`read_only_api_key` is global read, not one collection), `https://github.com/qdrant/qdrant/blob/v1.19.1/tests/consensus_tests/auth_tests/test_jwt_access.py`, and `https://qdrant.tech/documentation/security/` (fetched 2026-12-09).
2. Re-add internal network `rag_ro` (`internal: true`, `enable_ipv6: false`) and attach only `qdrant` and `jarvise-context-mcp`. Do not attach `hermes`.
3. Forward `QDRANT_READ_ONLY_API_KEY` into `jarvise-context-mcp` only, and `depends_on` qdrant healthy. The server sends that value as `api-key`. An empty key makes the tool fail closed.
4. Set `JARVISE_CONTEXT_MCP_DOCTRINE=1` on that service. That is a compose edit. An `.env` assignment alone does nothing while compose does not forward the name.
5. Add `doctrine_search` to `mcp_servers.jarvise-context.tools.include` in `config/hermes/config.yaml.template`. With `HERMES_CONTEXT_MCP=1`, hermes start copies that marked region into an existing gateway `config.yaml`. The migration does not add `doctrine_search` until this checklist edits the template. With the flag unset or `0`, the managed regions are removed and bytes outside them stay, including owner toolsets.
6. The MiniLM encoder still loads with `local_files_only=True`. This container has no egress and no Hugging Face cache mount, so a missing local model returns `encoder_unavailable`. `k` stays capped at 5.

This repo has one Qdrant collection, `jarvise_doctrine` (`src/jarvise/rag.py`). Digests are files, not a collection. `recent_digests` reads `data/hermes/digests` on the context server mount, not `data/openclaw`.
