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
| Hermes dashboard | Tailscale only, `${HERMES_DASHBOARD_PORT:-9119}` on `hermes-dashboard-proxy` when the `hermes` profile is up |

## 5. Hermes digest (OpenClaw retired 2026-12-10)

OpenClaw is not in compose. Do not run the archived seed scripts. News digests are `data/hermes/digests`, written by `hermes-ingest`. Owner steps after merge: `docs/ops/hermes-stage-a.md` (Post-merge ops runbook). GitHub Deploy does not start a Hermes service that is not already running. A running stale container is recreated after healthz ([deploy-hermes-rebuild.md](../ops/deploy-hermes-rebuild.md)).

Tactic notes still use `data/openclaw/exports/*.md` → `jarvise rag sync-openclaw`. That directory is not the news digest. Deploy does not delete `data/openclaw`. Nightly `infra/backup/backup.sh` stores `data/openclaw/exports/tactics` as `tactics.tgz` when that directory exists (listed in `SHA256SUMS`). `--all` restores it only when the manifest lists it. `--tactics` restores the files and does not start a container.

### Sync tactic notes into doctrine RAG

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

Import workflows once inside the n8n container. Jobs calls need `X-Jarvise-Token`. The committed files keep `__JARVISE_JOBS_TOKEN__`. Render from the env value, then import the rendered copies. Do not import `jarvise-live-reconcile.json` while live trading is off. The jobs render script skips `jarvise-hermes-ingest.json` and `jarvise-hermes-backfill.json`. Render those with `infra/docker/render-n8n-hermes-ingest.sh`. Deploy does not edit `/opt/jarvise/.env`.

```bash
# set JARVISE_JOBS_TOKEN in /opt/jarvise/.env first (owner only; agents do not edit that file)
cd /opt/jarvise && set -a && . ./.env && set +a
bash infra/docker/render-n8n-jobs-workflows.sh
# the script prints a cat-into-container import, then import, and skips live-reconcile and the Hermes digest workflows
```

Hermes news ingest is separate. See the backfill section and `docs/ops/hermes-stage-a.md`.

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

### Hermes news digest and missed-slot backfill

`jrvsHermesIngest0719` (`jarvise-hermes-ingest.json`) is inactive in git. At 07:00 and 19:00 Asia/Bangkok it POSTs the current Bangkok slot to `http://hermes-ingest:8092/ingest`. `jrvsHermesBackfill0720` (`jarvise-hermes-backfill.json`) at 07:20 and 19:20 asks jobs whether that slot is missing and, only when `fire` is true, POSTs `{slot: slot_label}` to the same adapter. A repeat of a published slot is a replay.

n8n cannot read the digest directory. The check is `POST http://jobs:8090/jobs/digest-slot-check`. Jobs sees the digests on the read-only mount `/digests` (`data/hermes/digests`, `JARVISE_SHADOW_DIGEST_DIR`) and can write one Redis key. The endpoint does not read digest text, does not write a digest file, and does not return a directory path or any secret. It returns `slot_label` (`YYYY-MM-DDTHH`, the label the adapter admits) and `file`.

The slot is the latest 07:00 or 19:00 Asia/Bangkok at or before now. The expected file is that instant in UTC: 07:00 Bangkok is `…-00.md` and 19:00 Bangkok is `…-12.md`. The check fires only when now is 15 to 120 minutes after the slot. Any other time returns `fire: false`, `reason: outside_window`.

Unset `JARVISE_DIGEST_PRODUCER` or `hermes` means Hermes. `openclaw` or any other value is `unknown` (`producer_not_hermes`): the check does not fire, and a missing digest still alerts.

If the expected file exists, including a zero-byte file, the result is `digest_present` and nothing is claimed. A missing file is claimed with Redis `SET jarvise:digest-backfill:<filename> NX EX 21600` (6 hours). Only the call that wins the claim returns `fire: true` (`reason: claimed`). A later call in the same slot is `already_claimed`. If Redis is unset or errors, the check fails closed (`redis_unavailable`) and does not fire. That response is still HTTP 200.

The check also returns `recent_activity` when any `*.md` in the digest directory was modified in the last 10 minutes. The endpoint ignores the kill switch on purpose. It does not ingest, enqueue, or place orders.

`infra/docker/render-n8n-jobs-workflows.sh` skips both Hermes files. Render them with `infra/docker/render-n8n-hermes-ingest.sh`. That script reads both tokens from the environment, writes mode `0600` files in a mode `0700` temp directory, does not print tokens, and prints a `cat` into the n8n container. Do not copy a root `0600` file in with the container cp command.

Owner activation is the post-merge runbook in `docs/ops/hermes-stage-a.md`. CLI import deactivates and does not activate. Turn the two workflows on in the n8n UI after the owner's OK. Do not use "Retry execution" on a failed backfill: it can skip the slot-check. A re-fire of an already-published slot is still a replay in the adapter. Rollback: deactivate both Hermes workflows and stop `hermes-ingest`. Digests stay immutable.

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
