# Hermes Stage A — dormant OpenClaw replacement path

Status: **implementation only**. Production OpenClaw remains the digest producer. No pilot, n8n import, VPS `.env` edit, or container replacement is authorized by this document alone. **Stage C remains blocked** until owner gates below are cleared and Claude Stage B has approved the shipped SHA.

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
| HTTP `/v1/runs` toolsets | `web` only (`skills` removed — `skill_manage` is a persistent write path). MCP may still list `skill_view` / `skills_list`. |

`HERMES_PROVIDER` and `HERMES_MODEL` have no silent default. Empty values make `/ingest` return `503 provider_unconfigured`. `fallback_providers: []` in the template. Do not use `openrouter/openrouter/auto`. Hermes takes its provider credential from the host variable `JARVISE_HERMES_OPENROUTER_KEY`, which compose injects as `OPENROUTER_API_KEY` inside the `hermes` container only. Jobs and OpenClaw keep the shared `OPENROUTER_API_KEY`. The Hermes key does not fall back to that shared key, and it is not `JARVISE_HERMES_API_KEY` (the adapter↔gateway password). The owner caps the Hermes key on the OpenRouter account (intended cap $50). That cap is not a Jarvise runtime constant.

**Config seeding:** a missing `data/hermes/gateway/config.yaml` is copied from `config/hermes/config.yaml.template` by `infra/docker/init-hermes-plugins.sh`, and again by the image `stage2-hook.sh` `seed_one` only when the file is still missing. An existing file is not replaced from the template on deploy or on container start. `infra/docker/hermes_config_toolsets.py` then validates it: strip only an exact list item `skills` under `platform_toolsets.api_server` / `cli`, then require each set to be exactly `{web}`. Prefers `yaml.safe_load` when PyYAML is present (CI); the pinned Hermes image has no PyYAML, so a structural subset parser handles block/flow lists for those two keys only — it does **not** refuse merely because an unrelated nested `skills:` key exists, and it is not the old text-regex check. Unsafe toolsets (`terminal`, `file`, `skill_manage`, …) refuse start without rewriting. When already valid, the file bytes are left unchanged so model/provider/credential keys are stable. The image may still rewrite the file for a schema migration (`_config_version`). That migration is not a template render. The dashboard slot is compose env `HERMES_DASHBOARD`, not a key in this file. See [Hermes Desktop และค่าที่อยู่ถาวร](#hermes-desktop-และค่าที่อยู่ถาวร).

Research MCP is a later boot step. `infra/docker/init-hermes-plugins.sh` runs `infra/docker/hermes_research_mcp.py` as the last config write before each exit after `config.yaml` exists, including after `hermes plugins enable`, and not when the Stage A validator rejects the file. Hermes may rewrite `config.yaml` on that enable and drop the managed-block markers. The helper runs again after that rewrite. `off` removes only an intact marked block and leaves every other layout untouched, so a dropped marker is not deleted automatically. `on` refuses when the layout is not unambiguous. `HERMES_RESEARCH_MCP` is off when that name is unset or whitespace-only in the process environment and in `$HERMES_HOME/.env`. Details: [hermes-research-mcp.md](hermes-research-mcp.md). The helper runs with `HERMES_RESEARCH_MCP_PYTHON` when that path is an executable file, `python -c 'import sys; sys.exit(0 if sys.version_info[0]==3 and sys.version_info>=(3,9) else 1)'` succeeds, and a second `-c` compiles the helper and prints `hermes-py-ok`, otherwise `/opt/hermes/.venv/bin/python` when that probe passes, otherwise `python3` when that probe passes. A missing, non-executable, or unusable override warns and falls back. If the helper file is missing, or no interpreter passes the probe, init warns with a fixed message and continues regardless of the flag. The shell does not read `$HERMES_HOME/.env`. If the image has no usable Python, the feature cannot be applied and startup continues. On a normal image the helper runs and its own exit code decides. After the probe, any non-zero helper exit, including 126 and 127, refuses start. `on` needs `ruamel.yaml` (pinned by the Hermes v0.23.4 pyproject in that venv; not yet verified by booting the image) or PyYAML, and refuses if neither imports. `off` removes the marked block only when one of those libraries is available and a duplicate-key-rejecting parse shows that the original document has top-level `mcp_servers` and the removal drops that key and nothing else. A comment-only marked region stays. With neither library, or when importing either raises (including `SyntaxError`), `off` leaves the block; remove it by hand. The exception text is not logged. A merge key, including `<<` inside a nested flow mapping, a recursive alias, a parser warning, or any other uncertain parse leaves the file untouched (`on` exits 1, `off` exits 0). Parser warnings and exceptions are not logged; the fixed line is `YAML safety check rejected config.yaml`. Stage A validator refuse lines are `[hermes-config] refuse:` plus a fixed reason code (`yaml_parse`, `config_unreadable`, `config_invalid_utf8`, `toolset_invalid`, `io_error`, `internal_error`) and do not include parser text or toolset values. A read-only config or other read/write error makes `off` warn and exit 0. A directory sync failure after the file is replaced warns, exits 0, and the file has already changed. A symlink `config.yaml`, including a dangling link, makes init refuse start before the vendor PIN lookup, the vendor restore, seeding, chown, validation, `hermes plugins enable`, or the research helper. The line is `[hermes-init] refuse: config.yaml is a symlink; replace it with a regular file`. It has no target path and no file contents. Init checks `-L` again immediately before the validator write, immediately before `hermes plugins enable`, immediately before each research-helper invocation, before any return from `apply_research_mcp` (a missing helper and no usable interpreter included), and before each `chown` of `config.yaml`, and every chown uses `chown -h`. Known limits: a lone CR can be dropped across an on/on/off round trip, and init does not run the helper when the vendor PIN is missing or the Stage A validator rejects the config.

## Network shape (R1)

| Network | Internal | Members |
| --- | --- | --- |
| `hermes_net` | yes (IPv6 off) | `hermes`, `hermes-egress` |
| `hermes_api` | yes (IPv6 off) | `hermes`, `hermes-ingest` |
| `hermes_ingress` | yes (IPv6 off) | `hermes-ingest`, `n8n` |
| `hermes_dashboard` | yes (IPv6 off) | `hermes`, `hermes-dashboard-proxy` |
| `hermes_publish` | **no** (masquerade off, IPv6 off) | `hermes-dashboard-proxy` only |
| `hermes_egress` | **no** (sole public Hermes route) | `hermes-egress` only |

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
- CONNECT uses a separate file, `config/hermes/connect-allowlist.json`, so provider endpoints can be allowed without adding them as digest citation sources. The default includes the source-policy suffixes plus `openrouter.ai`. `JARVISE_HERMES_CONNECT_ALLOWLIST` is unset-only in compose (`${JARVISE_HERMES_CONNECT_ALLOWLIST-/config/hermes/connect-allowlist.json}`): an explicitly empty host value is passed through and denies every CONNECT. `hermes-egress` mounts `./config/hermes` read-only so a custom file under that directory can be selected. A host is allowed only when it equals an `allow_suffixes` entry or is a subdomain of one (`www.nvidia.com` matches `nvidia.com`; `notnvidia.com` does not). `deny_hosts` and `deny_suffixes` still deny. Hostname grammar is checked and the allowlist is applied before DNS. Port must stay 443, and private, loopback, link-local, and metadata addresses stay blocked. A missing, empty, unreadable, or non-object file denies every CONNECT (`connect_allowlist_closed`). There is no fail-open default.
- After render, `parse_digest_text` must recover the same item count, title, and URL.

## Runtime identity (R8)

Completed runs without `runtime.provider` and `runtime.model` fail closed (`provider_mismatch` / `model_mismatch`). Exact normalized match only (no `str.endswith`). Differing `runtime.requested` is substitution and rejected. **All** completed paths — including restart resume — go through shared `finalize_completed` (budget-exhausted check then identity). Configured env is never substituted for missing actual runtime. Fixture `tests/fixtures/hermes_v0.23.4_run.json` is **source-derived** (not a captured live response); `route_source` is accepted as an ignored extra.

## Capability matrix

| Capability | Stage A |
| --- | --- |
| Public HTTPS web research via CONNECT proxy | Yes, port 443 and `allow_suffixes` only (Hermes → `hermes-egress`) |
| Digest Markdown write | Adapter only (`hermes-ingest` → `pilot-digests`) |
| Canonical `data/openclaw/workspace-ingest/digests` | Still OpenClaw; Hermes has no mount |
| Messaging / Telegram / Discord | Disabled |
| Approvals / shell / terminal / file / orders | Disabled in template + MCP `--tools-only` |
| Qdrant / jobs / web / Redis / ledger | No network path (internal Hermes nets only) |
| Hermes dashboard (Desktop remote gateway) | `hermes-dashboard-proxy` publishes `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}` only. Basic auth required. `hermes` publishes no host port |
| Host port 8642 | Not published (LearningYard owns `127.0.0.1:8642`) |
| Cursor MCP | Opt-in SSH stdio example only (`scripts/hermes-mcp-stdio.ps1`) |

## Resource bounds

| Service | mem | cpus | pids |
| --- | --- | --- | --- |
| hermes | 3072m | 1.5 | 256 |
| hermes-ingest | 256m | 0.25 | 64 |
| hermes-egress | 128m | 0.25 | 64 |
| hermes-dashboard-proxy | 128m | 0.25 | 64 |
| **sum** | **3584m** | **2.25** | — |

`hermes-dashboard-proxy` uses those three figures as defaults (`HERMES_DASHBOARD_PROXY_MEM_LIMIT`, `HERMES_DASHBOARD_PROXY_CPUS`, `HERMES_DASHBOARD_PROXY_PIDS_LIMIT`). The other rows are fixed compose values. Each accepted dashboard connection uses 2 threads (handler + one pipe thread); `HERMES_DASHBOARD_PROXY_MAX_CONNS` defaults to 16 so the workers fit under the pids default. Raise `HERMES_DASHBOARD_PROXY_PIDS_LIMIT` together with `HERMES_DASHBOARD_PROXY_MAX_CONNS`. `PIDS_LIMIT` must be at least `2 * MAX_CONNS + 8` (accept thread, health probe, and handlers that are still finishing after they release a slot). If the cgroup pids limit is a number below that but at least 5 (init, the accept thread, one handler, one pipe thread, and the health probe), the process lowers effective max conns to `(limit - 8) // 2`, or to 1 when that quotient is below 1, and writes one stderr line. A numeric limit below 5 logs one line and refuses to start, so it does not admit a connection that cannot start the pipe thread. `max` or an unreadable limit leaves max conns unchanged. The proxy healthcheck goes through the proxy, so it needs one free connection slot. While all `MAX_CONNS` slots are busy, the probe may be refused and the container flaps unhealthy. That is not a fault of the dashboard.

OpenClaw remains 4g / 2.0 until Stage C retirement. A concurrent pilot needs free host RAM beside both stacks.

## Local isolation proof

```bash
# From the worktree, Docker Desktop required. Synthetic env only.
bash scripts/hermes-isolation-check.sh
# or: JARVISE_HERMES_ISO=1 pytest tests/test_hermes_isolation.py -q
```

The script cold-starts a throwaway compose project, builds `hermes-egress`, `hermes` (`jarvise-hermes:local`), and `hermes-ingest` before `up`, waits for in-container `http://127.0.0.1:8642/health`, checks `import jarvise_trader` with `/opt/hermes/.venv/bin/python` as uid `10000`, restarts, checks account and gateway-worker UID `10000`, runs `hermes mcp-serve --tools-only` initialize + `tools/list` (fails on forbidden names **or** missing `web_search` / `web_extract`), asserts neither `hermes` nor `hermes-ingest` can open public TCP directly, denies CONNECT to `127.0.0.1` / RFC1918 / link-local metadata and to a public host outside the allowlist (`example.com`), and requires CONNECT to an allowlisted host (`nvidia.com:443`) through the proxy to return HTTP **200** (502 is not success). Config grep for `skills` is not proof of the HTTP `/v1/runs` toolset; that runtime query remains an unrun gap. Remaining nits (documented, not refactored here): egress per-read header timeout is not a total CONNECT ceiling; `printf '%q'` in the `su` fallback is not POSIX.

CI builds `Dockerfile.hermes-ingest` and `Dockerfile.hermes-egress` in addition to worker/web. It does **not** `docker build` `Dockerfile.hermes` on `ubuntu-latest`: the base image is 4.65 GB. Contract tests cover the gateway Dockerfile. Worker/web builds alone are **not** proof of Hermes. Plugin restore compares the **installed** tree hash to the read-only vendor (not a writable stamp).

## Shadow-study continuity gate (unresolved)

Pre-registration: `docs/research/2026-10-17-openclaw-shadow-veto-plan.md` §C.

- Window start: `2026-10-18T06:00:00Z`
- Close: 40 scored entries **or** 60 days (optional 30-day extension needs owner)

Stage A does **not** query production. Canonical cutover stays blocked until a later read-only check on merged tooling reports the window closed, or the owner documents an explicit deviation.

## Activation (Stage C — owner instruction required)

1. `wdpy` until CI/Deploy idle. Confirm Claude Stage B approval on the revised SHA.
2. Refresh runtime SHA, health, free RAM, workflow IDs, universe (`jarvise universe show --json`), and shadow gate.
3. Owner sets `JARVISE_HERMES_API_KEY`, `JARVISE_HERMES_INGEST_TOKEN`, `JARVISE_HERMES_OPENROUTER_KEY`, `HERMES_PROVIDER`, and `HERMES_MODEL` in VPS `.env` (agents report set/EMPTY only). `JARVISE_HERMES_OPENROUTER_KEY` is the separate Hermes OpenRouter key. It does not fall back to `OPENROUTER_API_KEY`.
4. Start the opt-in stack from merged code by service name, with the prod overlay. Do not run a bare `docker compose --profile hermes up -d`. Name `hermes-egress`, then `hermes`, then `hermes-ingest`, then `hermes-dashboard-proxy`.
5. Produce one pilot digest under `data/hermes/pilot-digests` only. Validate auth, timeout, tools, redeploy ownership.
6. Quiesce only `jrvsNewsIngest0719`. Render/import Hermes workflow with `render-n8n-hermes-ingest.sh`; keep inactive until the writer is ready.
7. Single writer: point adapter at the canonical digest directory, activate Hermes schedule, test one new slot without overwriting history.
8. Observe two normal 07:00/19:00 runs plus reaction/RAG. OpenClaw stays running in its current compose service through this step. Retirement waits until every item below is done, and until Chana has given an explicit OK:
   - the shadow study is closed, or the owner has documented a deviation
   - a non-digest OpenClaw function inventory is written
   - parity checks have passed
   - an OpenClaw backup is retained for `JARVISE_HERMES_OPENCLAW_BACKUP_RETENTION_DAYS` (default **30** days; cutover procedure only, not read by the running stack). The nightly job `infra/backup/backup.sh` prunes dated backups under `backups/` after `JARVISE_BACKUP_KEEP` (default **14** days). Archive the pre-cutover OpenClaw backup outside `backups/`. Raising `JARVISE_BACKUP_KEEP` alone does not protect that copy: when `JARVISE_BACKUP_DEST` is set, the job runs `rsync -a --delete` of `backups/` onto the destination and deletes anything there that is not in `backups/`. A cutover or OpenClaw archive stored inside the mirror destination is deleted on the next off-box sync. Archive it outside `backups/` and outside the mirror destination. The 14-day prune still deletes a copy that was left under `backups/`.
   - rollback has been rehearsed
9. Set `JARVISE_DIGEST_PRODUCER=hermes` only after step 8 is complete, including Chana's explicit OK, and a later reviewed change has made Hermes the sole canonical producer. While OpenClaw is still a producer, leave this flag unset.

### Stage C search-backend host

If the owner approves an external web-search backend for Stage C, the owner reviews its hostname and adds it explicitly to `config/hermes/connect-allowlist.json` `allow_suffixes` before the pilot. Add the same host to `config/hermes/source-policy.json` only when it is also a citation source. Until that allowlist entry exists, the proxy denies the host with `connect_not_allowlisted`. No search-backend host is added by this note.

## Gateway image (`jarvise-hermes:local`)

`hermes` is built from `infra/docker/Dockerfile.hermes`. The runtime tag is `jarvise-hermes:local`. `FROM` is the linux/amd64 pin in the table above. The Dockerfile copies only `src/jarvise_trader` into `JARVISE_TRADER_ROOT` (default `/opt/jarvise/src`) and prepends that directory on `PYTHONPATH`. After a rebuild, `import jarvise_trader` is expected from `/opt/hermes/.venv/bin/python`. The copied tree is owned by `HERMES_UID`:`HERMES_GID` (default `10000`) and is world-readable. Compose still sets the entrypoint to `hermes-entrypoint.sh` and `command: ["gateway", "run"]`. The image does not change the process user, so s6 still starts as root and drops to `hermes`.

Baking the library does not wire S4, does not enable trading, and does not require a `.env` change. `mem_limit` stays `3072m`. `hermes-ingest` and `hermes-egress` do not contain `jarvise_trader`. The gateway publishes no host `8642` (LearningYard owns `127.0.0.1:8642`). The Desktop remote gateway is separate: prod compose publishes `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}` on `hermes-dashboard-proxy` and sets `HERMES_DASHBOARD` default `1` on `hermes`. Basic auth values stay in the VPS `.env`. This pin ignores a `dashboard.enabled` key.

### Deploy does not rebuild Hermes images

The automatic GitHub Deploy workflow (`infra/deploy/vps-deploy.sh` on push to `main`) still omits `--profile hermes`. It rebuilds the default-profile images (including `jobs` and `web`) and does not build or recreate `hermes`, `hermes-ingest`, or `hermes-egress`. After this image change is on `main`, Deploy checks out the Dockerfile and leaves the already-running Hermes containers on their previous images.

### Rebuild before Stage C (owner-approved; not Stage C)

Run this only after the image change is checked out on the VPS, and only with an explicit owner OK. Do it outside **:14–:27 Asia/Bangkok**. No `.env` edit is required. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`. Do not set `JARVISE_HERMES_SMOKE=1`. Do not touch LearningYard or host `127.0.0.1:8642`. Do not `compose down -v`, prune volumes, or rewrite `data/hermes/gateway`.

From `/opt/jarvise`, with the prod overlay. Name the three services. Do not run a bare `docker compose --profile hermes up -d`.

Record each running container's image ID before the rebuild. Rollback retags those recorded IDs. Record them with `docker inspect --format '{{.Image}}'` (the command below also prints the container name):

```bash
docker inspect --format '{{.Name}} {{.Image}}' \
  jarvise-hermes-1 jarvise-hermes-egress-1 jarvise-hermes-ingest-1
```

`.Image` is that container's image ID. Confirm the base pin from the checked-out `infra/docker/Dockerfile.hermes` `FROM` line and from the pin table and comments in this document. Image history does not reliably preserve the original `FROM` reference.

Build, then recreate in dependency order (egress, then hermes, then ingest):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  build hermes-egress hermes hermes-ingest
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-egress
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-ingest
```

`up -d hermes` waits until egress is healthy (`depends_on`). Naming the services keeps the paper stack (redis, jobs, n8n, openclaw, web) from being recreated. This restarts the three Hermes containers only. It does not start `hermes-dashboard-proxy`. OpenClaw stays the digest producer. This is not Stage C activation. Stage C step 4 above is unchanged and is still a later owner instruction.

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

The recreate above starts `hermes-egress`, `hermes`, and `hermes-ingest` only. It does not start `hermes-dashboard-proxy`. Run this sequence when those three are already up, the gateway image is already `jarvise-hermes:local`, and the owner has said to publish the Desktop remote gateway. Do it outside **:14–:27 Asia/Bangkok**. Do not `down`. Do not build an image. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`.

#### Fresh install

On a host with no `jarvise-hermes:local` image and no running Hermes services, do not start by inspecting `jarvise-hermes-1`, `jarvise-hermes-egress-1`, or `jarvise-hermes-ingest-1`. Those containers are not there yet. Set the three basic-auth values in `/opt/jarvise/.env` first and run the check in step 1. Each name must print `set`. Credentials are required before the first prod `up` of `hermes`.

Then build and start by service name, using the commands from [Rebuild before Stage C](#rebuild-before-stage-c-owner-approved-not-stage-c). Skip the `docker inspect` in that section. Order is egress, then hermes, then ingest:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  build hermes-egress hermes hermes-ingest
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-egress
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

A read-only VPS check on 2026-12-09 found `jarvise-hermes-dashboard-proxy-1` already running, healthy, and publishing `100.89.171.36:9119`. That container exists only through the out-of-tree override `/root/hermes-dashboard.compose.yml`. Its config files are `/opt/jarvise/docker-compose.yml`, `docker-compose.prod.yml`, and `/root/hermes-dashboard.compose.yml`. The override defines the Hermes env and networks and the `hermes-dashboard-proxy` service, mounts the script from `/root/hermes-dashboard-proxy.py` (an old copy), and uses a literal connect-only healthcheck. `main` has no such service, so GitHub Deploy reports `jarvise-hermes-dashboard-proxy-1` as an orphan container.

Merging this branch puts `hermes-dashboard-proxy` in the repo compose, so that orphan note disappears. The service is under profile `hermes`. Default GitHub Deploy `up` does not pass `--profile hermes`, so it never starts the proxy, never stops it, and never recreates the running container. Cutover is an owner step, outside Deploy.

Run the cutover outside **:14–:27 Asia/Bangkok**, only after this branch is merged and `/opt/jarvise` has the merged files. Work from `/opt/jarvise`. Do not `down`. Do not build an image. Do not set `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER`, or `JARVISE_DIGEST_PRODUCER`. Run any block that contains `exit 1` as a script or with `bash -c`, because pasting it into an interactive root SSH session closes the session.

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
| `data/hermes/gateway/config.yaml` | ไม่ถูก render ใหม่จาก template | มีไฟล์แล้ว: `hermes_config_toolsets.py` ลบรายการ `skills` ใต้ `platform_toolsets.api_server` / `cli` เท่านั้น ถ้าชุดที่เหลือไม่ใช่ `{web}` จะ refuse start และไม่เขียนทับ. Image อาจ migrate schema (`_config_version`) ซึ่งไม่ใช่การ copy template |
| `data/hermes/gateway/.env` | ไม่ถูกเขียนทับทั้งไฟล์ | seed เฉพาะตอนไม่มีไฟล์. ถ้ายังไม่มี `API_SERVER_KEY` ที่ไม่ว่าง image จะสร้างครั้งเดียว. Hermes โหลดไฟล์นี้แบบ override ดังนั้นค่าใน volume `.env` ชนะ env ของ container เมื่อชื่อเดียวกันมีทั้งสองที่ |
| sessions, memories, SOUL.md, skills ที่เพิ่มเอง, cron | อยู่ใน volume | restart และ deploy ไม่ลบ |
| bundled skills | sync จาก image ทุก boot | ของที่มากับ image อาจถูก sync ทับ. ของที่ผู้ใช้เพิ่มใน volume อยู่ต่อ |
| `plugins/mcp-serve` | copy จาก vendor เมื่อ tree hash ไม่ตรง | ไม่ clone จาก GitHub |

`HERMES_DASHBOARD_HOST=0.0.0.0` ทำให้พอร์ต `9119` ถึงได้จากทุก container บน `hermes_net`, `hermes_api`, และ `hermes_dashboard` รวม `hermes-egress` กับ `hermes-ingest`. กำแพงที่เหลือคือ basic auth. เป็นความเสี่ยงที่ยอมรับแล้ว และเจ้าของทราบ. `docker-compose.prod.yml` ตั้ง default `HERMES_DASHBOARD=1`. คำกล่าวว่า image ที่ปักไว้ (v0.23.4) ไม่สตาร์ท dashboard ถ้าไม่มี credential ทั้งสาม มาจากสคริปต์ s6 `dashboard/run` ใน image ที่ reviewer อ่านไว้ และยังไม่ได้ตรวจในเทสของ repo. ก่อนเชื่อคำนี้ ให้ recreate `hermes` ครั้งหนึ่งขณะค่าทั้งสามว่าง ในแล็บเท่านั้น แล้ว dashboard ต้องไม่ตอบ. อย่าทำบน VPS นี้ขณะที่ override proxy ยังเปิดอยู่บน Tailscale IP. ถ้ายังตอบ ให้ตั้ง `HERMES_DASHBOARD=0`. อย่าเปลี่ยน default ของ prod. ตั้ง credential ก่อน recreate `hermes` ครั้งแรกบน prod. จะปิด ให้ตั้ง `HERMES_DASHBOARD=0` ซึ่งเป็นจุดตัดสินใจของเจ้าของ.

สวิตช์ dashboard ของ image นี้คือ env `HERMES_DASHBOARD` (`1` / `true` / `yes`) ในสคริปต์ s6 `dashboard/run`. พอร์ตและ bind ใน container คือ `HERMES_DASHBOARD_PORT` (default `9119`) และ `HERMES_DASHBOARD_HOST` (default `0.0.0.0`). คีย์ `dashboard.enabled` ใน yaml ไม่ถูกอ่าน. Bind `0.0.0.0` อยู่ใน container เพื่อให้ `hermes-dashboard-proxy` บนเครือข่าย internal `hermes_dashboard` ต่อถึง process. Docker ไม่ติดตั้ง host port ให้ container ที่อยู่บน internal network เท่านั้น ดังนั้น `hermes` ไม่ publish พอร์ต. ฝั่งโฮสต์เผยเฉพาะ `${TAILSCALE_IP}:${HERMES_DASHBOARD_PORT:-9119}:${HERMES_DASHBOARD_PORT:-9119}` บนบริการ `hermes-dashboard-proxy` ใน `docker-compose.prod.yml`. Proxy นั้นอยู่บน `hermes_publish` (masquerade ปิด) และ copy bytes ไปที่ `hermes` พอร์ตเดียวกัน. Timeout ของการต่อต้นทางคือ `HERMES_DASHBOARD_PROXY_TIMEOUT_S` (default `10`). จำนวน connection พร้อมกันคือ `HERMES_DASHBOARD_PROXY_MAX_CONNS` (default `16`): แต่ละ connection ใช้ 2 thread (handler + pipe thread) จึงต้องอยู่ใต้ `pids_limit`. ไม่มี byte ทั้งสองทางครบ `HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S` (default `300`) แล้วปิด; WebSocket ที่มี traffic ทางใดทางหนึ่งไม่ถูกปิด. Buffer `HERMES_DASHBOARD_PROXY_BUFFER_BYTES` (default `65536`), backlog `HERMES_DASHBOARD_PROXY_BACKLOG` (default `64`). Healthcheck รันสคริปต์เดิมด้วย `--healthcheck` แล้วยิง `GET /api/status` ผ่าน proxy (host จาก `HERMES_DASHBOARD_PROXY_HOST`; ถ้าว่าง, `0.0.0.0`, หรือ `::` ใช้ `127.0.0.1`) พอร์ตที่ proxy ฟัง. อ่านได้ไม่เกิน 64 KiB บวก 1 byte และปฏิเสธ body ที่ยาวหรือขาดโดยไม่พิมพ์ body. probe ใช้ 1 connection slot: ถ้า `MAX_CONNS` เต็ม probe อาจถูกปฏิเสธและ container สถานะ unhealthy ทั้งที่ dashboard ไม่ได้เสีย. ภายใน `HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S` (default `3`). ผ่านเมื่อ HTTP 200, body เป็น JSON, `auth_required` เป็น true, และ `basic` อยู่ใน `auth_providers`. ทรัพยากรของบริการนี้คือ `HERMES_DASHBOARD_PROXY_MEM_LIMIT` (default `128m`), `HERMES_DASHBOARD_PROXY_CPUS` (default `0.25`), `HERMES_DASHBOARD_PROXY_PIDS_LIMIT` (default `64`), `HERMES_DASHBOARD_PROXY_LOG_MAX_SIZE` (default `10m`), `HERMES_DASHBOARD_PROXY_LOG_MAX_FILE` (default `3`), `HERMES_DASHBOARD_PROXY_HEALTH_INTERVAL` (default `15s`), `HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT` (default `5s`), `HERMES_DASHBOARD_PROXY_HEALTH_RETRIES` (default `5`), `HERMES_DASHBOARD_PROXY_HEALTH_START_PERIOD` (default `10s`). User ของ proxy คือ `HERMES_UID`:`HERMES_GID` (default `10000`:`10000`) ตัวเดียวกับ build args ของ image. ค่าว่าง, ไม่ใช่จำนวนเต็ม, หรือ ≤0 ของตัวแปรที่สคริปต์อ่านตกกลับ default. ตั้งใน VPS `.env` แล้ว recreate เฉพาะ `hermes-dashboard-proxy` นอกช่วง `:14–:27`. ลำดับเปิดและ rollback ของ proxy อยู่ที่ [Dashboard rollout](#dashboard-rollout). Base compose ไม่ publish พอร์ต และ default `HERMES_DASHBOARD` เป็น `0`.

| ค่า | แก้ที่ไหน (template, compose, .env, Desktop) | อยู่ถาวรไหม | ถ้าจะเปลี่ยนถาวรต้องทำอะไร |
| --- | --- | --- | --- |
| เปิด dashboard (`HERMES_DASHBOARD`) | compose | ใช่ หลัง recreate `hermes` | default `0` ใน `docker-compose.yml`, default `1` ใน `docker-compose.prod.yml`. อย่าพึ่งปุ่มใน Desktop |
| พอร์ต (`HERMES_DASHBOARD_PORT`) | compose (default `9119`) | ใช่ | ตั้งใน VPS `.env` ถ้าไม่ใช้ default แล้ว recreate `hermes` และ `hermes-dashboard-proxy` นอกช่วง `:14–:27`. ค่านี้ใช้ทั้งพอร์ตใน gateway, พอร์ตที่ proxy ฟัง, และพอร์ตที่โฮสต์เผย |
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
| model, provider | template ว่างไว้. ค่าจริงคือ `HERMES_MODEL` / `HERMES_PROVIDER` ใน `.env` ผ่าน compose | env อยู่ถาวร. ค่าที่เขียนลง volume `config.yaml` ไม่ถูก template ทับ | อยากให้เครื่องใหม่ได้ค่าเดียวกัน: ใส่ใน `.env` (ไม่ใช่ Desktop) |
| toolsets `web` only | template | ไฟล์ที่มีอยู่แล้วไม่ถูก copy ทับ. helper บังคับ `{web}` ทุก start | แก้ template สำหรับเครื่องใหม่. ไฟล์ที่มีอยู่ถูกตรวจทุก start อยู่แล้ว |
| sessions, memories, skills ที่เพิ่มเอง | Desktop หรือไฟล์ใน volume | อยู่ถาวร | ไม่ต้องใส่ template. restart ไม่ลบ |
| ค่าที่ Desktop เขียนลง `config.yaml` | Desktop เขียน volume | อยู่ถาวรข้าม restart และ deploy เพราะ template ไม่ทับไฟล์ที่มีอยู่ | ถ้าอยากให้ลงเครื่องใหม่ด้วย ให้ย้ายค่าที่ไม่ใช่ความลับเข้า template แล้ว commit. ความลับห้ามย้าย |

Deploy (`vps-deploy.sh`) ไม่ได้ `--profile hermes` จึงไม่ recreate `hermes` เอง. การเปลี่ยน compose มีผลเมื่อมีคน recreate บริการ `hermes` โดยระบุชื่อ. ช่วง recreate ห้ามอยู่ `:14–:27` Asia/Bangkok.

## Rollback

Triggers: missed/duplicate slots, auth/tool exposure, historical-file changes, repeated provider failures, freshness/parse/RAG regressions, resource pressure, LearningYard/safety impact.

Order:

1. Disable only the Hermes ingest workflow; wait/cancel in-flight adapter work.
2. Stop `hermes-ingest` so it cannot publish later.
3. Restore the pinned OpenClaw workflow/publication state. Step 8 leaves OpenClaw running, so a rollback before a later retirement confirms that OpenClaw is still up and restores its publication state. Start OpenClaw only if a later reviewed change had stopped it.
4. Verify OpenClaw is the sole canonical producer; re-enable `jrvsNewsIngest0719`.
5. Keep already-published valid Hermes files immutable; mark the producer boundary in metadata.
6. Keep trading/safety jobs running. Never `compose down -v`, never prune volumes, never restore the trading ledger for this rollback.

## Owner gates before any pilot (still open)

- [ ] Hermes owner secrets set (`JARVISE_HERMES_API_KEY`, `JARVISE_HERMES_INGEST_TOKEN`, `JARVISE_HERMES_OPENROUTER_KEY`) plus `HERMES_PROVIDER` and `HERMES_MODEL`
- [ ] Free RAM confirmed beside still-running 4 GiB OpenClaw
- [ ] Shadow window status decided
- [ ] Claude Stage B approval on the PR
- [ ] Explicit owner cutover / `fdpy` instruction for Stage C
- [ ] If the owner approves an external web-search backend for Stage C, its hostname is reviewed by the owner and added to `config/hermes/connect-allowlist.json` `allow_suffixes` before the pilot (and to `source-policy.json` only if it is also a citation source). Otherwise the proxy denies it with `connect_not_allowlisted`
- [ ] Before Stage C activation, and after the custom gateway image is on `main`, rebuild and recreate `hermes-egress`, `hermes`, and `hermes-ingest` by those service names (not a bare `--profile hermes up -d`). Verify the gateway tag `jarvise-hermes:local`, `import jarvise_trader`, baked `digest.py` and `policy.py` hashes against merged `main`, the egress allowlist mount, flags still off, `JARVISE_DIGEST_PRODUCER` unset or empty, and LearningYard `127.0.0.1:8642` untouched. The Desktop dashboard stays on Tailscale `${HERMES_DASHBOARD_PORT:-9119}` with basic auth; do not publish that port on `0.0.0.0` or on the public IPv4, and do not publish host `8642`. GitHub Deploy omits `--profile hermes` and does not do this. Baking the library does not wire S4 and does not enable trading

## Research MCP (opt-in, off by default)

`HERMES_RESEARCH_MCP` is off when unset or whitespace-only in both the process environment and `$HERMES_HOME/.env`. Remote research servers are applied only when that variable is `on`, by the boot helper above, and only when `config.yaml` has an unambiguous marked block or no column-0 `mcp_servers` key. They are research context only. Enable and rollback recreate hermes by name with `up -d --no-deps --force-recreate hermes` (prod overlay and `--profile hermes`, same command style as the rebuild block above). Setup, what `on` refuses, allow/deny lists, and rollback are in [hermes-research-mcp.md](hermes-research-mcp.md). This does not change `platform_toolsets`, analyzer floors, or `JARVISE_LIVE_TRADING`. Hermes may rewrite `config.yaml` during `plugins enable`; the init script runs the helper again after that. `off` removes an intact marked block only when `ruamel.yaml` or PyYAML can prove the original parse has top-level `mcp_servers` and the removal drops that key and nothing else. A comment-only region stays. With neither library, or when the import raises, `off` leaves the block; remove it by hand. An ambiguous block, a merge key (including a nested flow `<<`), and a recursive alias are left alone. A symlink makes init refuse start (`[hermes-init] refuse: config.yaml is a symlink; replace it with a regular file`). Logs do not include config content. Validator refuse lines are fixed codes (`yaml_parse`, `toolset_invalid`) with no parser text and no toolset values. A missing research helper warns and continues, so an image rollback leaves the block in place. If no interpreter passes the launch probe, init warns and continues when the switch is not `on`, and refuses start when the switch is `on`. After the probe, a helper that exits non-zero, including 126 or 127, refuses start. An explicit empty `HERMES_ARENA_API_KEY` in `$HERMES_HOME/.env` suppresses the Arena header; remove that line instead of leaving it empty.

## MCP manual check (when profile is running)

```powershell
# From an approved SSH session into the hermes container:
# hermes mcp-serve --tools-only → tools/list checks the stdio bridge only.
# That fixed list does not list the remote research tools.
# After deploy, verify remote discovery on the gateway POST /v1/runs tool surface.
# This repo does not run that check. Paid, account, and backtest-run tools stay absent
# (docs/ops/hermes-research-mcp.md).
# Expect absent: messages_send, permissions_*, terminal, file, execution, order tools
# Expect: internal URL (http://127.0.0.1, http://jobs:8090) refused by egress
```

## Deploy ownership note

`vps-deploy.sh` chowns all of `data/` to `JARVISE_UID`, then re-chowns **only** `data/hermes/gateway` to `HERMES_UID` (10000). Adapter and pilot digests stay on `JARVISE_UID`. Canonical Stage C publication must keep the adapter on `JARVISE_UID` against the existing digest directory without rewriting historical file ownership/mtimes.
