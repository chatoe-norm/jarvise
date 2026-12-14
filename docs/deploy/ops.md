# Jarvise VPS ops (Docker + Tailscale)

Paper-only. Companion to [hostinger-vps.md](hostinger-vps.md).

## Health

```bash
export TAILSCALE_IP=$(tailscale ip -4)
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
curl -fsS "http://${TAILSCALE_IP}:8080/healthz"
curl -fsS -u "$N8N_BASIC_AUTH_USER:$N8N_BASIC_AUTH_PASSWORD" "http://${TAILSCALE_IP}:5678/healthz" || true
```

All long-running services use `restart: unless-stopped`.

## Logs

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f --tail=200 web openclaw n8n
```

Configure Docker log rotation on the VPS (`/etc/docker/daemon.json`):

```json
{
  "log-driver": "json-file",
  "log-opts": { "max-size": "20m", "max-file": "5" }
}
```

Then `systemctl restart docker`.

## Backups

Volumes (compose project `jarvise` prefixes them on disk): `jarvise_jarvise_redis`, `jarvise_jarvise_qdrant`, `jarvise_jarvise_n8n`, plus bind mounts `data/analytics/`, `data/hermes/digests`. Host `data/openclaw/` is not deleted by deploy. The scripts resolve the real names by label — never pass `jarvise_qdrant` to `docker run -v` by hand; that creates an empty look-alike volume (two such leftovers from 2026-09-22 exist: `jarvise_qdrant`, `jarvise_redis`; safe to `docker volume rm` after confirming they are empty).

Scripted (preferred): [`infra/backup/backup.sh`](../../infra/backup/backup.sh) nightly via root cron → `/opt/jarvise/backups/YYYY-MM-DD/` (SQLite online `.backup` + integrity check, Qdrant/Redis volume tars, checksums, 14-day retention, optional `rsync` to `JARVISE_BACKUP_DEST`). Restore and verify with [`infra/backup/restore.sh`](../../infra/backup/restore.sh). Full procedure, RPO/RTO, and the post-restore smoke list: [disaster-recovery.md](../ops/disaster-recovery.md).

```bash
cd /opt/jarvise
bash infra/backup/backup.sh                                   # take one now
bash infra/backup/restore.sh --from backups/$(date -u +%F) --verify
```

## Update path

A push to `main` deploys after CI. The self-hosted runner lives at `/opt/actions-runner` and calls `/opt/jarvise/infra/deploy/vps-deploy.sh`. It does not listen on a public port.

### Tested-commit pin

Deploy runs one at a time (job-level `concurrency` group `deploy-main`; a newer run waits and never cancels a running deploy, and a run skipped because its CI failed never takes the queue slot). It passes the CI run's `head_sha` to `vps-deploy.sh`. The script fetches `origin/main` and then:

- **Tip equals the tested SHA:** it deploys that SHA.
- **Main has moved past it:** it exits 0 without changing anything and logs a `::notice::`. The newer commit's own CI run deploys it, and an untested tip is never deployed. If that newer CI run fails, nothing is deployed until the next green push.
- **The tested SHA is not on `main`, or is malformed:** it refuses with exit 2 before the build, and the running stack is untouched.

The manual call without an argument deploys the current `origin/main`, as before.

The workflow first asks `sudo -n -l` whether the runner's sudo rule allows an argument. A rule that names the script path with no argument list allows any arguments. If the rule refuses one (or the probe fails for any other reason, or the SHA is empty), the workflow prints a warning and uses the previous unpinned call, so deploys keep working until the rule is widened.

Like any `vps-deploy.sh` edit, the pin takes effect from the deploy after the one that ships it, because the running script is the previous revision. That first deploy ignores the argument.

A failed health check still leaves the new release running. Automatic rollback and immutable image tags are not part of this change.

Manual fallback:

```bash
sudo /opt/jarvise/infra/deploy/vps-deploy.sh
```

### Deploy health check

After `docker compose up -d`, `vps-deploy.sh` runs `infra/deploy/healthz-wait.sh` against `http://${TAILSCALE_IP}:8080/healthz`. Web may not be listening for a few seconds. The helper polls until the response is HTTP 200 and the body is a JSON object whose top-level `paper_only` is boolean `true`, or until the attempt budget or the overall deadline runs out. A nested `paper_only`, `false`, a missing key, the string `"true"`, the number `1`, a top-level array, and malformed JSON are not healthy. Parsing uses `python3 -I`. If `python3` is missing, the check fails closed.

With `JARVISE_LIVE_TRADING=true` (or paper-only disabled) `/healthz` returns `paper_only:false`, so Deploy ends red at this step after the stack is already up; this is by design.

The overall deadline caps each request (`curl --max-time` and `--connect-timeout`) and each sleep to the time still remaining. A healthy body that arrives after the deadline is rejected. The deadline is counted in whole seconds, so it can land about ±1 s from `DEPLOY_HEALTHZ_TIMEOUT_S`.

`vps-deploy.sh` replaces itself via `git checkout` while it is running. The first deploy after this change merges still runs the old single curl. The helper takes effect from the next deploy. If that first deploy fails at healthz with curl exit 7, check with `sudo bash /opt/jarvise/infra/deploy/healthz-wait.sh http://<tailscale-ip>:8080/healthz` instead of re-running Deploy. Re-running Deploy rebuilds and restarts the stack.

`vps-deploy.sh` runs `bash infra/deploy/healthz-wait.sh --check-settings` after `git checkout` and before `build`. An invalid setting exits 3 and names the variable, so the rebuild does not start. Like any `vps-deploy.sh` edit, that early check takes effect from the following deploy.

GitHub Deploy calls the script with `sudo`. sudo's `env_reset` drops `DEPLOY_HEALTHZ_*`, so on that path the defaults in `healthz-wait.sh` apply and are changed by PR. They take effect in the same deploy, because the helper is run by path after checkout. A manual `sudo VAR=... vps-deploy.sh` override needs root, or a sudo rule that allows it (`ALL` or `SETENV`):

```bash
sudo DEPLOY_HEALTHZ_ATTEMPTS=60 /opt/jarvise/infra/deploy/vps-deploy.sh
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEPLOY_HEALTHZ_ATTEMPTS` | 30 | Maximum curl attempts. Must be at or below `DEPLOY_HEALTHZ_ATTEMPTS_MAX` |
| `DEPLOY_HEALTHZ_ATTEMPTS_MAX` | 1000 | Upper bound for `DEPLOY_HEALTHZ_ATTEMPTS` |
| `DEPLOY_HEALTHZ_INTERVAL_S` | 2 | Seconds to sleep between attempts. Must be at or below `DEPLOY_HEALTHZ_INTERVAL_S_MAX` |
| `DEPLOY_HEALTHZ_INTERVAL_S_MAX` | 300 | Upper bound for `DEPLOY_HEALTHZ_INTERVAL_S` |
| `DEPLOY_HEALTHZ_TIMEOUT_S` | 90 | Overall deadline in seconds (±1 s). Each curl and each sleep is capped to the time left. Stop when the attempts or this deadline is exhausted. Must be at or below `DEPLOY_HEALTHZ_TIMEOUT_S_MAX` |
| `DEPLOY_HEALTHZ_TIMEOUT_S_MAX` | 3600 | Upper bound for `DEPLOY_HEALTHZ_TIMEOUT_S` |
| `DEPLOY_HEALTHZ_CURL_MAX_TIME_S` | 5 | Per-request `curl --max-time`. Must be at or below `DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX` |
| `DEPLOY_HEALTHZ_CURL_MAX_TIME_S_MAX` | 300 | Upper bound for `DEPLOY_HEALTHZ_CURL_MAX_TIME_S` |

Each value must be a positive integer of at most 18 digits, and not above its bound. An invalid value fails with exit 3 and names the variable.

### No-deploy windows

Before `stop jobs web`, and again before each Hermes recreate, `vps-deploy.sh` runs `infra/deploy/deploy-window.sh`. The windows are Asia/Bangkok (UTC+7). There is no off switch. The helper does not call `date -d`.

- Morning batch: 08:13:00 through 08:21:59, clear at 08:22:00.
- Scan slots: hours 00, 04, 08, 12, 16, and 20, minutes :18 through :26, clear at :27:00 of that hour.
- Hour 08 chains. A wait that starts at 08:13 runs until 08:27, because 08:22 is still inside the scan slot.

Outside every window the helper exits 0 at once. Inside a window it prints `::notice::` and sleeps, re-checking after each poll, because one window can end inside the next. If the wait until clear would exceed `DEPLOY_WINDOW_MAX_WAIT_S`, it prints `::error::` and exits 1 without sleeping, and the deploy does not continue. A wait equal to the maximum is allowed.

Unset uses the default. An invalid value, including an empty one, exits 3 and names the variable. `vps-deploy.sh` runs `--check-settings` after checkout and before `build`. sudo's `env_reset` drops `DEPLOY_WINDOW_*` on GitHub Deploy, so the defaults apply on that path and are changed by PR. The helper is run by path after checkout, so a new default takes effect in the same deploy once the `vps-deploy.sh` on disk already calls it. The runner starts the copy of `vps-deploy.sh` already under `/opt/jarvise`, then the script checks out the new commit, so this wait first runs on the deploy after the merge. A manual run, with owner OK, applies it immediately.

| Variable | Default | Bound | Meaning |
| --- | --- | --- | --- |
| `DEPLOY_WINDOW_UTC_OFFSET_S` | 25200 | 50400 | Seconds added to a UTC epoch. 25200 is Asia/Bangkok |
| `DEPLOY_WINDOW_MORNING_START_MIN` | 493 | 1439 | Minute of day when the morning window starts (08:13) |
| `DEPLOY_WINDOW_MORNING_END_MIN` | 501 | 1439 | Last minute of the morning window (08:21). Must be at least the start |
| `DEPLOY_WINDOW_SCAN_HOUR_STEP` | 4 | 24 | An hour is a scan hour when hour % step is 0 |
| `DEPLOY_WINDOW_SCAN_START_MIN` | 18 | 59 | First blocked minute of a scan hour |
| `DEPLOY_WINDOW_SCAN_END_MIN` | 26 | 59 | Last blocked minute of a scan hour. Must be at least the start |
| `DEPLOY_WINDOW_MAX_WAIT_S` | 1500 | 3600 | Longest total sleep, 25 minutes. A longer gap exits 1 |
| `DEPLOY_WINDOW_POLL_S` | 15 | 600 | Sleep chunk. The windows are evaluated again after each chunk |

`DEPLOY_WINDOW_NOW_EPOCH` is test-only. Do not set it on the VPS.

### Hermes recreate

After the healthz URL check, `vps-deploy.sh` runs `infra/deploy/hermes-redeploy.sh` with the deployed SHA and the epoch recorded before `git fetch`. Paper-stack `up` still does not select the hermes profile, so a stopped Hermes service stays stopped. The helper builds `jarvise-worker:local` and `jarvise-hermes:local`, then force-recreates `hermes-firecrawl-proxy`, `jarvise-context-mcp` (only when `HERMES_CONTEXT_MCP=1`), `hermes`, and `hermes-dashboard-proxy` (only when already running) on every deploy, one named service at a time, and requires each to settle fresh, healthy and on the built image; a failed check fails the deploy. `hermes-egress` and `hermes-ingest` are not touched (known stale-code gap). It does not `down`, pass `-v`, or use `--no-cache`. See [deploy-hermes-rebuild.md](../ops/deploy-hermes-rebuild.md).

The same on-disk rule as the window applies: the recreate first runs on the deploy after the merge. A manual run of the checked-out `vps-deploy.sh`, with owner OK, applies it immediately. Settings, the stale test, verification, and rollback by retagging the pre-recreate image id: [deploy-hermes-rebuild.md](../ops/deploy-hermes-rebuild.md).

### Dependency / image upgrades

Before the first pull that bumps **Qdrant** (e.g. `v1.13.x` → `v1.19.x`) or **Redis** patch pins, take a volume backup (see [Backups](#backups)). Also snapshot Redis:

```bash
cd /opt/jarvise && bash infra/backup/backup.sh --no-offbox   # SQLite + Qdrant + Redis + Hermes digests, checksummed
```

OpenClaw is retired (2026-12-10). Do not set `OPENCLAW_IMAGE`. Hermes stays on the opt-in `hermes` profile. A deploy recreates an already-running Hermes container when it is stale and does not start one that is stopped. The `pull` / `up -d` lines below are the paper stack; they do not select that profile. See [deploy-hermes-rebuild.md](../ops/deploy-hermes-rebuild.md).

Then pull and recreate:

```bash
cd /opt/jarvise
docker compose -f docker-compose.yml -f docker-compose.prod.yml pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

### Rollback tags

If a bump misbehaves, restore the previous image tags in `docker-compose.yml` / `.env` and `up -d` again (restore volumes from backup if storage migrated badly):

| Service | Previous pin (pre-2026-09-22 upgrade) |
|---------|----------------------------------------|
| Redis | `redis:7-alpine` |
| Qdrant | `qdrant/qdrant:v1.13.4` |
| n8n | `n8nio/n8n:2.39.10` |
| OpenClaw | `ghcr.io/openclaw/openclaw:2026.9.8` (match `.env` / compose pin; never leave `:latest`; previous `2026.9.5`) |
| Python base | `python:3.12-slim-bookworm` |

## Kill switch

Control UI → Ops → Engage Kill-Switch or Clear & Resume. The page asks twice.
Engaging asks for the confirm word (default `KILL`, `JARVISE_KILL_CONFIRM_WORD`,
2–16 characters A–Z and 0–9; anything else stays `KILL`). Clearing still needs a
written reason of at least 10 characters, then a second confirm that shows the
current state and that reason.

The browser calls `POST /kill-switch/prepare`, then `POST /kill-switch` with
`confirm_token`. The token is random, stored as a sha256 only, single-use, and
bound to the signed-in user, the action, and the switch state at prepare time.
It lives for `JARVISE_KILL_CONFIRM_TTL_SEC` seconds (default 60, allowed 10–600;
a bad value stays 60). A missing, expired, reused, or mismatched token leaves
the switch unchanged. Start again from the button.

Emergency only. This command bypasses the web two-step confirm:

```bash
docker compose exec redis redis-cli set jarvise:kill_switch 1
```

`jarvise rag refresh` / paper-run / paper-expire exit with code 3 (HTTP 409 from jobs) when engaged.

Redis status keys (JSON via jobs → `publish_redis_status`):

| Key | Writer |
|-----|--------|
| `jarvise:ingest:last` | `POST /jobs/ingest` |
| `jarvise:rag:last` | `POST /jobs/rag-refresh` |
| `jarvise:paper:last` | `POST /jobs/paper-run` |
| `jarvise:paper:expire:last` | `POST /jobs/paper-expire` |
| `jarvise:paper:digest:last` | `POST /jobs/paper-pending-digest` |
| `jarvise:paper_auto:last` | `POST /jobs/paper-auto-decide` |
| `jarvise:ingest:health` | `POST /jobs/ingest-health` |
| `jarvise:live:reconcile:last` | `POST /jobs/live-reconcile` (read-only) |
| `jarvise:kill_switch` (+ `:reason`) | control UI / `engage_kill_switch` / redis-cli — **reads fail closed**: web approve and jobs treat an unreadable switch as engaged |
| `jarvise:lock:<job>` | single-flight `SET NX EX` held while a job runs (ingest, paper_run, paper_expire, rag, paper_pending_digest, paper_auto_decide, live_reconcile); a second trigger gets HTTP 409 `<job>_running` |
| `jarvise:circuit:<provider>:*` | provider circuit breaker (5 consecutive exhausted GET failures → skip 15 min; shows as `circuit_open` in ingest `provider_errors`) |

Job subprocesses have wall-clock limits (`JARVISE_JOB_TIMEOUT_*_S`; defaults ingest 900s, paper-run 300s, expire 120s, rag 900s). A timeout returns exit code 124, publishes `error: timeout after Ns`, and sends a Telegram job-failure alert.

## Verify Tailscale path (laptop)

```bash
tailscale ping <vps-magicdns-or-ip>
export TAILSCALE_IP=$(tailscale ip -4 <vps-magicdns-or-ip>)
curl -fsS "http://${TAILSCALE_IP}:8080/healthz"
```

Open web `:8080` and n8n `:5678` only over Tailscale. The Hermes dashboard, when the profile is up, is Tailscale-only on its published port.

## Hermes digests and tactic-note RAG

- **News digests:** `data/hermes/digests`, written by `hermes-ingest`. Jobs mounts that directory read-only at `/digests`. Owner steps: `docs/ops/hermes-stage-a.md`.
- **Tactic notes:** `data/openclaw/exports/*.md` → `jarvise rag sync-openclaw` → `jarvise_doctrine` (`kind=openclaw`). Deploy does not delete `data/openclaw`. The OpenClaw skills pack is archived at `docs/archive/openclaw/` and is not mounted.
- **Backup:** `infra/backup/backup.sh` writes `hermes-digests.tgz` (digests + adapter state, not the gateway and not `*.env`) and, when the directory exists, `tactics.tgz` (`data/openclaw/exports/tactics`). `--all` restores `hermes-digests.tgz`, legacy `openclaw.tgz`, and `tactics.tgz` only when `SHA256SUMS` lists them. Explicit `--openclaw` and `--tactics` only extract files and do not start a container. A Hermes digest restore stops `hermes-ingest` and does not start it.
