# Jarvise on Hostinger VPS (Docker + Tailscale + OpenRouter)

Paper-only stack. No public ports for Redis/Qdrant. Control UIs bind to the Tailscale IP only.

## This VPS

| Item | Value |
|------|--------|
| Provider | Hostinger KVM |
| KVM ID | 1811101 |
| Hostname | `srv1811101` |
| OS | Ubuntu 24.04 LTS |
| CPU / RAM / disk | 4 cores / 16 GB / ~193 GB |
| SSH | `Jarvise-VPS` → `root@76.13.218.48` (key `~/.ssh/id_ed25519_jarvise`) |
| Tailscale | `100.89.171.36` (`jarvise-1811101`) |
| Co-tenant | LearningYard (Traefik / public web) — do not prune its volumes |
| Former host | KVM `1269762` / `72.62.244.54` / Tailscale `100.93.110.48` (T4Trip only; Jarvise fully wiped 2026-10-07) |

16 GB RAM is enough for OpenClaw plus local embeddings alongside LearningYard. Control ports stay on Tailscale. Do not publish them on `76.13.218.48`.

## Requirements

| Item | Minimum |
|------|---------|
| VPS | Hostinger KVM / VPS, Ubuntu 22.04+ |
| RAM | **4 GB** (OpenClaw + embeddings) |
| CPU | 2 vCPU |
| Disk | 40 GB+ |
| Access | Tailscale account; OpenRouter API key |

## 1. Provision VPS

This host is already provisioned (KVM 1811101). SSH in as root, then install Docker Engine + Compose v2:

```bash
curl -fsSL https://get.docker.com | sh
usermod -aG docker "$USER"
# re-login after usermod
docker compose version
```

## 2. Tailscale (private mesh)

```bash
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --ssh
tailscale ip -4   # note this IPv4
```

On your laptop: install Tailscale, same account, enable MagicDNS if desired.

**Do not** open Hostinger firewall ports 5678 / 8080 / 18789 / 6333 / 6379 to the public internet.

## 3. Clone and configure

```bash
git clone git@github.com-chatoe-norm:chatoe-norm/jarvise.git
# or: git clone https://github.com/chatoe-norm/jarvise.git
cd jarvise
cp .env.example .env
```

Edit `.env`:

- `OPENROUTER_API_KEY=sk-or-...`
- `N8N_BASIC_AUTH_PASSWORD=` strong password
- `FIRECRAWL_API_KEY=` if using Firecrawl RAG ingest
- `WEB_BASIC_AUTH_USER` and `WEB_BASIC_AUTH_PASSWORD` are both required for the dashboard and bundled assets. If either is empty the dashboard returns 503 `auth_not_configured`. Dev-only `WEB_BASIC_AUTH_DEV_OPEN` (default off) opens the dashboard only when both credentials are empty. It never opens a half-filled config and never skips a fully configured pair.
- `TAILSCALE_IP=` output of `tailscale ip -4`

## 4. Start the stack

```bash
export TAILSCALE_IP=$(tailscale ip -4)
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
```

From your laptop (on Tailscale):

| Service | URL |
|---------|-----|
| Command Dashboard | `http://$TAILSCALE_IP:8080/` (Home / Paper / Decisions / Exchange / Ops) |
| n8n | `http://$TAILSCALE_IP:5678/` |
| OpenClaw | `http://$TAILSCALE_IP:18789/` |

## 5. OpenClaw + OpenRouter (one-time)

```bash
bash infra/docker/seed-openclaw-config.sh
docker compose exec openclaw openclaw onboard --auth-choice openrouter-api-key
# or set OPENROUTER_API_KEY in .env and edit data/openclaw/openclaw.json
```

Ensure primary model is `openrouter/openrouter/auto`. Keep `OPENCLAW_PAPER_ONLY=true` — research/signal only, **no order placement tools**. Set `OPENCLAW_GATEWAY_TOKEN` in `.env` (compose passes it through).

Deploy does **not** auto-seed or onboard OpenClaw (keeps secrets out of CI).

### Bind layout (state vs Jarvise exports)

Per [OpenClaw docs](https://docs.openclaw.ai/concepts/agent-workspace): agent **workspace** (persona files like `AGENTS.md` / `SOUL.md`) is separate from Gateway **state**.

- Host `data/openclaw/` → container `/home/node/.openclaw` = OpenClaw **state** (`openclaw.json`, credentials, agent DB, managed skills). Not the agent workspace.
- Skills pack: compose mounts `plugins/jarvise-openclaw` → `/plugins/jarvise-openclaw`, loaded via `skills.load.extraDirs` in the seeded config (do not add undocumented root keys like `_jarvise`).
- Jarvise paper drop-folder (convention, not an OpenClaw core path): `data/openclaw/exports/*.md` → container `/home/node/.openclaw/exports/` → `jarvise rag sync-openclaw`.

### Post-seed checks

1. Open Control UI at `http://$TAILSCALE_IP:18789/` and paste the gateway token from `.env` (`OPENCLAW_GATEWAY_TOKEN`) into Settings.
2. Confirm skills inside the container:

```bash
docker compose exec openclaw openclaw skills list    # expect jarvise-paper-research, jarvise-doctrine-rag
```
3. Sync paper notes into doctrine RAG:

```bash
docker compose --profile tools run --rm worker jarvise rag sync-openclaw
# or wait for jarvise rag refresh (includes openclaw → index)
```

Then `jarvise rag index` / `refresh` tags those files as `kind=openclaw` in Qdrant `jarvise_doctrine`.

## 6. NotebookLM credentials (RAG sync)

Worker image includes `notebooklm-mcp-cli` (`nlm`). Credentials live under `data/nlm` (mounted at `/root/.nlm` via `NOTEBOOKLM_MCP_CLI_PATH`).

Prefer refreshing auth on a laptop (browser login), then syncing to the VPS:

```bash
# On laptop (after nlm login --profile chatoe is valid):
nlm login --check --profile chatoe
rsync -az --exclude chrome-profiles ~/.notebooklm-mcp-cli/profiles/chatoe/ jarvise-vps-ts:/opt/jarvise/data/nlm/profiles/chatoe/
# Ensure config default_profile = chatoe under data/nlm/config.toml
```

Or login on the VPS if a browser/CDP path is available:

```bash
mkdir -p data/nlm
# Host or one-off worker with nlm:
nlm login --profile chatoe   # stores under NOTEBOOKLM_MCP_CLI_PATH / data/nlm
```

Smoke:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tools run --rm worker \
  nlm login --check --profile chatoe
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tools run --rm worker \
  jarvise rag sync-notebook --output json
```

Then ingest/index as needed:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tools run --rm worker jarvise rag ingest-sources
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tools run --rm worker jarvise rag index
```

## 7. Schedules

n8n workflow `jarvise-ingest-schedule` posts to `http://jobs:8090/jobs/ingest` every 15 minutes. The jobs service writes `jarvise:ingest:last` and refreshes **`1h` plus `JARVISE_PAPER_TIMEFRAME`** (default `4h`) so paper enqueue has candles.

Paper enqueue / expire (after Deploy that includes `feat/paper-jobs-24h`):

1. **n8n** `Jarvise paper run` — every 4h → `POST http://jobs:8090/jobs/paper-run` (enqueue only; no `--auto-fill`). Redis: `jarvise:paper:last`.
2. **n8n** `Jarvise paper expire` — every 1h → `POST http://jobs:8090/jobs/paper-expire`. Redis: `jarvise:paper:expire:last`.

Optional env (compose defaults): `JARVISE_PAPER_UNIVERSE=paper_core`, `JARVISE_PAPER_TIMEFRAME=4h`, `JARVISE_INGEST_SYMBOLS=BTCUSDT,ETHUSDT`, `JARVISE_APPROVAL_TIMEOUT_MIN=60`. Ingest uses `JARVISE_INGEST_SYMBOLS` plus the active universe (union), so Ops additions are ingested without env changes; env symbols are always ingested even if removed on Ops. See product-usage. Approve still happens on Command Dashboard Home (`:8080/`).

After NotebookLM auth works, enable **both**:

1. **n8n** workflow `Jarvise RAG refresh` (every 6h → `POST http://jobs:8090/jobs/rag-refresh`)
2. **Host cron** calling [`infra/n8n/jarvise-rag-index.sh`](../../infra/n8n/jarvise-rag-index.sh) (wrapper → `run-rag-refresh.sh`) as a fallback if n8n is down — pick one primary to avoid double-refresh; prefer n8n, keep cron commented unless needed.

Import workflows once inside the n8n container. Jobs calls need `X-Jarvise-Token`. The committed files keep `__JARVISE_JOBS_TOKEN__`. Render from the env value, then import the rendered copies. Do not import `jarvise-live-reconcile.json` while live trading is off. That render script also skips `jarvise-news-backfill.json`; render that file only with `infra/docker/render-n8n-news-backfill.sh`. Deploy does not edit `/opt/jarvise/.env` and does not remove `mcp.servers.jarvise-redis` from the VPS `data/openclaw/openclaw.json`; that removal is an owner step after the container is recreated with both compose files.

```bash
# set JARVISE_JOBS_TOKEN in /opt/jarvise/.env first (owner only; agents do not edit that file)
cd /opt/jarvise && set -a && . ./.env && set +a
bash infra/docker/render-n8n-jobs-workflows.sh
# the script prints docker cp / import / publish lines and skips live-reconcile and the news backfill
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d openclaw
```

News ingest is separate: `infra/docker/seed-openclaw-ingest-agent.sh` renders `__OPENCLAW_HOOK_TOKEN__`. A missed 07:00 or 19:00 slot is covered by the inactive backfill workflow below.

A bulk import of `/workflows` loads the unrendered placeholders. Use the render script above.

Activate ingest + RAG + **paper run** + **paper expire** in the n8n UI (`http://$TAILSCALE_IP:5678/`), or:

```bash
# Example: list then activate by id after import
docker exec jarvise-n8n-1 n8n list:workflow
# activate via UI is simplest for first enable
```

Cron fallback (optional):

```bash
# root crontab — every 6 hours
0 */6 * * * cd /opt/jarvise && bash infra/n8n/jarvise-rag-index.sh >>/var/log/jarvise-rag.log 2>&1
```

### Missed news-digest backfill

`infra/n8n/workflows/jarvise-news-backfill.json` (`jrvsNewsBackfill0720`, "Jarvise news ingest backfill") is inactive in git and is not imported by deploy. At 07:20 and 19:20 Asia/Bangkok it asks jobs whether that slot's OpenClaw digest is missing and, only then, POSTs `http://openclaw:18789/hooks/agent` once.

n8n cannot read the digest directory. Its container mounts `/workflows` and `~/.n8n` only. The check is `POST http://jobs:8090/jobs/digest-slot-check`. Jobs sees the digests on the read-only mount `/digests` (`JARVISE_SHADOW_DIGEST_DIR`, helper `digest_dir()`) and can write one Redis key. The endpoint does not read digest text, does not write or create a digest file, and does not return a directory path or any secret.

The slot is the latest 07:00 or 19:00 Asia/Bangkok at or before now. The expected file is that instant in UTC, `YYYY-MM-DD-HH.md`: 07:00 Bangkok is `…-00.md` and 19:00 Bangkok is `…-12.md`, on the same calendar date. The check fires only when now is 15 to 120 minutes after the slot. Any other time returns `fire: false`, `reason: outside_window`, so a manual run does not backfill an old slot.

`JARVISE_DIGEST_PRODUCER` empty or `openclaw` means OpenClaw is the producer. `hermes`, or any other value, makes this check a no-op (`producer_not_openclaw`). Hermes already has its own idempotent slot path. A Hermes backfill is out of scope.

If the expected file exists, including a zero-byte file, the result is `digest_present` and nothing is claimed. A missing file is claimed with Redis `SET jarvise:digest-backfill:<filename> NX EX 21600` (6 hours). Only the call that wins the claim returns `fire: true` (`reason: claimed`). A later call in the same slot is `already_claimed`. If Redis is unset or errors, the check fails closed (`redis_unavailable`; the log records the exception type only) and does not fire. That response is still HTTP 200 so the workflow can read `fire` instead of treating fail-closed as a transport error.

A hook run still in progress is not directly visible: the digest file is written at the end. Two guards cover that. The workflow runs at :20, after the 600 second hook timeout, so a run that started on time has finished or timed out. The check also returns `recent_activity` when any `*.md` in the digest directory was modified in the last 10 minutes (existence and mtime only). A run that has not touched the directory yet is not detected.

The endpoint ignores the kill switch on purpose. It is read-only apart from the claim key, same posture as `POST /jobs/ingest-health`: it does not ingest, enqueue, or place orders, and a missed digest should still be reported while the switch is engaged.

`infra/docker/render-n8n-jobs-workflows.sh` skips this file because it also contains the OpenClaw hook placeholder, and that script renders every other workflow that calls `jobs:8090`. Render it only with `infra/docker/render-n8n-news-backfill.sh`. That script reads `JARVISE_JOBS_TOKEN` from the environment and the hook token from `data/openclaw/hook-token`, writes a mode `0600` file in a mode `0700` temp directory, refuses if a placeholder remains, does not print tokens, and prints docker commands without running them.

Owner activation, from `/opt/jarvise`, after the owner has loaded `.env` (agents do not edit that file):

1. `bash infra/docker/render-n8n-news-backfill.sh`
2. Run the printed `docker cp` and `n8n import:workflow` for this file only.
3. Turn it on with `n8n publish:workflow --id=jrvsNewsBackfill0720` and an n8n restart, or activate `jrvsNewsBackfill0720` in the n8n UI.

Caveats:

- (a) Default is off. The committed workflow has `"active": false`. Nothing in deploy, compose, or the jobs render script imports or activates it.
- (b) On n8n 2.40.0, `n8n import:workflow` deactivates an already-active workflow it overwrites, and `--activeState=fromJson` is refused. Importing this new id `jrvsNewsBackfill0720` does not overwrite the other workflows. Do not re-import `jrvsNewsIngest0719` that way unless you publish it again afterwards. `publish:workflow` takes effect only after an n8n restart. Restart outside :14–:27 Asia/Bangkok and away from 07:00, 19:00, and :20. Activating in the n8n UI needs no restart.
- (c) n8n caps `waitBetweenTries` at 5000 ms (`Math.min(5000, …)`) and clamps `maxTries` to 2..5, so an n8n retry cannot bridge a ~75 s gateway freeze. The hook node sets no `retryOnFail`. One check at :20 is the fallback, and it runs the hook once.
- (d) Do not use "Retry execution" on a failed backfill run in the n8n UI. It resumes at the hook node with the saved input and skips the digest and Redis checks, so it can fire a second time for the same slot. Let the next scheduled run decide.
- (d) `POST /jobs/digest-slot-check` only reads file existence and mtime under `/digests` (read-only mount) and writes one Redis claim key.
- (e) Rollback: unpublish or delete workflow `jrvsNewsBackfill0720` in the n8n UI. The claim key expires after 6 hours. No digest file is removed.

Follow-up: the live workflow `jrvsNewsIngest0719` carries the hook token in the HTTP header after `infra/docker/seed-openclaw-ingest-agent.sh` renders it. Move that header to an n8n credential or an environment expression. The git copy keeps the placeholder. Do not commit a token.

## 8. Updates

Pushing to `main` runs CI on a GitHub-hosted runner. After CI succeeds, the self-hosted runner on this VPS (`ghrunner`, label `jarvise`) runs [infra/deploy/vps-deploy.sh](../../infra/deploy/vps-deploy.sh). The runner only makes outbound connections to GitHub. Pull requests never run on it.

That script checks out `origin/main` and recreates containers. The paper ledger stays on the `./data` bind-mount (`jarvise.db` is not in git). A local clone that looks “reset” at $10,000 is a different file — see [product-usage.md](../product-usage.md) §2. Do not add `reset_paper_ledger` or `compose down -v` to deploy.

Manual fallback, from the VPS:

```bash
sudo /opt/jarvise/infra/deploy/vps-deploy.sh
```

## 9. Backups

Install the nightly cron once (root):

```bash
# /etc/cron.d/jarvise-backup
15 3 * * * root cd /opt/jarvise && bash infra/backup/backup.sh >> /var/log/jarvise-backup.log 2>&1
45 3 * * 0 root cd /opt/jarvise && docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise db prune --older-than 180d --json >> /var/log/jarvise-prune.log 2>&1
```

Set `JARVISE_BACKUP_DEST` in `/opt/jarvise/.env` for the off-box rsync copy. Details and restore: [ops.md](ops.md), [disaster-recovery.md](../ops/disaster-recovery.md).

## Hard rules

- Paper mode only until live is explicitly gated elsewhere.
- Tailscale is the perimeter. `WEB_BASIC_AUTH_USER` and `WEB_BASIC_AUTH_PASSWORD` are both required for the dashboard and bundled assets. If either is empty the dashboard returns 503 `auth_not_configured`. Dev-only `WEB_BASIC_AUTH_DEV_OPEN` (default off) opens the dashboard only when both credentials are empty. It never opens a half-filled config and never skips a fully configured pair.
- Never publish Redis or Qdrant on `0.0.0.0`.
