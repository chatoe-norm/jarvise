# Deploy rebuilds a running Hermes container when it is stale

Paper-stack deploy still does not select the `hermes` profile. After web `/healthz` passes, it rebuilds and recreates Hermes-profile containers that are already running and stale, then checks that the new containers actually came up. A failed check fails the deploy. A service that is not running is left stopped.

The Hermes base image stays the pin in `infra/docker/Dockerfile.hermes` (`v0.23.4`). This change does not upgrade Hermes.

## Root cause

`infra/deploy/vps-deploy.sh` builds and starts the paper stack without the `hermes` profile. In `docker-compose.yml` these services are `profiles: [hermes]`:

- `hermes-egress`
- `hermes-firecrawl-proxy`
- `hermes`
- `hermes-ingest`
- `hermes-dashboard-proxy`
- `jarvise-context-mcp`

Compose skipped them. A merge rebuilt `jobs` and `web` and left `jarvise-hermes-1` on the previous image. There was also no guard for the Bangkok no-deploy windows.

## What a deploy does now

0. Drop any `DEPLOY_WINDOW_*` and `COMPOSE_PROJECT_NAME`/`COMPOSE_FILE`/`COMPOSE_PROFILES` from the environment (the ICT table is fixed on the production entry point), take the host lock `/var/lock/jarvise-deploy.lock` (`flock`, waits up to 900s; a GitHub run and a manual run never overlap), and refuse (exit 2) if any live flag resolves to on: `JARVISE_LIVE_TRADING`, `JARVISE_QUICK_EXECUTE`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER` (anything but empty/0/off/false/no), or `JARVISE_ASSIST_EXECUTE=live`. A shell variable wins over `.env` as in Compose, every `.env` occurrence counts, and only flag names are logged.
1. Record `deploy_start_epoch` before `git fetch`.
2. After checkout, validate settings with `--check-settings` on the health check, the window helper, and the Hermes helper. An invalid setting exits 3 and names the variable, before `build`.
3. Build the paper stack.
4. Run `infra/deploy/deploy-window.sh --need 900` immediately before stopping `jobs` and `web`, so the stop, chown, `up`, and `/healthz` span cannot run into a window. The stop is checked: if a writer is still running afterwards, the ones that did stop are started again and the deploy exits 1 before any `chown`.
5. Bring the paper stack up, retire the old OpenClaw container by label, and wait for web `/healthz`.
6. Run `infra/deploy/hermes-redeploy.sh` with the deployed SHA and `deploy_start_epoch`.

Paper-stack `up` still does not select the `hermes` profile. The Hermes helper is the only step that passes that profile, and it always names one service. It never runs a bare `up -d`, never `down`, never `-v`, never `--no-cache`, and never `docker exec`.

## First deploy after the merge

Auto-deploy after merge stays enabled (owner decision 2026-12-14 13:21 ICT; no extra gate in `deploy.yml`).

To make sure the first rollout recreates the context server and the Firecrawl proxy even when their image is a cached, identical build, the owner can run it once by hand outside the windows with `sudo DEPLOY_HERMES_FORCE="jarvise-context-mcp hermes-firecrawl-proxy" /opt/jarvise/infra/deploy/vps-deploy.sh <sha>` (or put that line in `.env` for one run and remove it after). Both are in `DEPLOY_HERMES_REQUIRED` by default, so a stopped or missing one is started on every deploy.

The runner starts the copy of `vps-deploy.sh` already on disk under `/opt/jarvise`, and that script then checks out the new commit. The window and the Hermes recreate first run on the deploy **after** the merge that introduces them. A manual run of the checked-out `vps-deploy.sh`, with owner OK, applies them immediately. Until that following deploy, recreate a running service by name with the commands in [hermes-stage-a.md](hermes-stage-a.md). Those manual commands stay the way to start a service that is stopped.

## No-deploy windows

All clocks are Asia/Bangkok (UTC+7). `deploy-window.sh` adds `DEPLOY_WINDOW_UTC_OFFSET_S` to a UTC epoch and does arithmetic. It does not call `date -d`. There is no off switch.

| Window | Blocked | Clear |
| --- | --- | --- |
| Morning batch | 08:13:00 through 08:21:59 | 08:22:00 |
| Scan slots on hours 00, 04, 08, 12, 16, 20 | minutes :18 through :26 | :27:00 of that hour |

Hour 08 chains. 08:13 is inside the morning window, and 08:22 is still inside the 08:18–08:26 scan slot, so a wait that starts at 08:13 runs until 08:27.

Outside every window the helper exits 0 at once. Inside, it prints `::notice::` and sleeps (plain `sleep`, so a test can shim it), then checks again. If the wait until clear would exceed `DEPLOY_WINDOW_MAX_WAIT_S`, it prints `::error::` and exits 1 without sleeping, and the deploy does not continue. A wait equal to the maximum is allowed. The same helper runs again before each Hermes recreate, so a deploy does not recreate inside a window either.

`--need SECONDS` also treats a window that starts within SECONDS as active, so a restart that needs that long waits for a clear slot (08:12:55 with `--need 300` waits until 08:27). The paper deploy passes 900; each Hermes recreate passes its stop grace plus its readiness wait. Without the test override the helper reads the real clock again after every sleep (a clock stepped back keeps it waiting), and `DEPLOY_WINDOW_MAX_WAIT_S` counts seconds actually slept.

`DEPLOY_WINDOW_NOW_EPOCH` overrides the clock. It is test-only. Do not set it on the VPS. `vps-deploy.sh` unsets every `DEPLOY_WINDOW_*` variable, so a manual shell cannot move the table.

## Settings

Environment, then a name-only lookup in `.env` (the Hermes helper only; the window helper is environment or default), then the default. Values from `.env` are not printed. Unset uses the default. A set empty value is invalid and does not fall back. Every number is a positive integer of at most 18 digits, at or below its `*_MAX`. An invalid value exits 3 and names the variable. sudo `env_reset` drops these on GitHub Deploy, so the defaults apply there and are changed by PR.

| Variable | Default | Max | Meaning |
| --- | --- | --- | --- |
| `DEPLOY_WINDOW_UTC_OFFSET_S` | 25200 | 50400 | Seconds added to UTC. 25200 is Bangkok |
| `DEPLOY_WINDOW_MORNING_START_MIN` | 493 | 1439 | Minute of day, 08:13 |
| `DEPLOY_WINDOW_MORNING_END_MIN` | 501 | 1439 | Minute of day, 08:21. At least the start |
| `DEPLOY_WINDOW_SCAN_HOUR_STEP` | 4 | 24 | hour % step == 0 is a scan hour |
| `DEPLOY_WINDOW_SCAN_START_MIN` | 18 | 59 | First blocked minute of a scan hour |
| `DEPLOY_WINDOW_SCAN_END_MIN` | 26 | 59 | Last blocked minute. At least the start |
| `DEPLOY_WINDOW_MAX_WAIT_S` | 1500 | 3600 | Longest total sleep (25 minutes) |
| `DEPLOY_WINDOW_POLL_S` | 15 | 600 | Re-check after each sleep |
| `DEPLOY_HERMES_SERVICES` | see below |  | Recreate order. Each name matches `^[a-z0-9][a-z0-9-]*$` |
| `DEPLOY_HERMES_PATHS` | see below |  | Git pathspecs. A missing path is dropped and not printed |
| `DEPLOY_HERMES_WAIT_S` | 120 | 900 | `compose --wait-timeout` per service |
| `DEPLOY_HERMES_CLOCK_SKEW_S` | 5 | 300 | Image `Created` may be this many seconds older than the reference commit |

Default service order: `hermes-egress`, `hermes-firecrawl-proxy`, `hermes`, `hermes-ingest`, `hermes-dashboard-proxy`, `jarvise-context-mcp`.

The gateway healthcheck `start_period` is 180s. The default wait of 120s can be short for a cold gateway. Raise `DEPLOY_HERMES_WAIT_S` (still at or below the max) if `--wait` times out. This change does not edit that healthcheck.

### Recreate safety settings (Hermes helper)

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEPLOY_HERMES_GATEWAY_WAIT_S` | 300 (max `DEPLOY_HERMES_WAIT_S_MAX`) | `--wait-timeout` for `hermes`; its healthcheck `start_period` is 180s. Other services use `DEPLOY_HERMES_WAIT_S` |
| `DEPLOY_HERMES_STOP_GRACE_S` | 90 | Stop grace added to each recreate's window `--need` and budget |
| `DEPLOY_HERMES_BUDGET_S` | 1800 (max `DEPLOY_HERMES_BUDGET_S_MAX`, 3600) | Whole-run budget, window waits included. A recreate that cannot finish inside it is not started; exit 1 and the next run continues. `deploy.yml` allows 40 + 25 + 30 minutes, cap 100 |
| `DEPLOY_HERMES_REQUIRED` | `jarvise-context-mcp hermes-firecrawl-proxy` | Started when stopped or missing. `none` turns it off |
| `DEPLOY_HERMES_FORCE` | `none` | Recreated even when current (first manual rollout) |
| `DEPLOY_HERMES_STATE_DIR` | `/var/lib/jarvise/hermes-redeploy` | Holds `pending`, the services a run started to change |
| `DEPLOY_HERMES_RENDER_CONFIG` | `missing` | `missing`: render `data/hermes/gateway/config.yaml` from env when absent; `force`: re-render after a `.bak-<UTC>` copy; `off`: skip |

`DEPLOY_HERMES_SERVICES`, `DEPLOY_HERMES_REQUIRED`, and `DEPLOY_HERMES_FORCE` accept only the six Hermes-profile services; `jobs`, `web`, and other paper services exit 3. Every Compose call passes `--project-name jarvise`. Error messages name the variable and never echo its value; `NAME=` with an empty value in `.env` is invalid, not the default.

## Which services, and why `jarvise-context-mcp`

Only a container that `docker ps` shows as running for project `jarvise` and that service label is touched. The lookup is those labels plus `status=running`. It is not a name glob, and it never selects a `learningyard-*` container. If none of the six are running, the helper exits 0. A service that is not running gets a `::notice::` and is not started.

`jarvise-context-mcp` is in the list because it is on the `hermes` profile and the gateway calls it. It runs `python -m jarvise_context_mcp` from the worker image (`jarvise-worker:local`). A paper deploy already rebuilds that image for `jobs`. If the context server is running and the image id changed, this step recreates it onto that image. If it is stopped, this step does not start it.

`hermes-dashboard-proxy` has no `build:` of its own. It uses `jarvise-hermes:local`, which `hermes` builds. The helper does not pass the proxy to `compose build`. If `hermes` itself is stopped, the helper does not build it either, even when the proxy is running. A gateway Dockerfile change then fails the image `Created` check instead of building a stopped service. Start `hermes` with the named commands in [hermes-stage-a.md](hermes-stage-a.md) before expecting that image to roll forward.

Build runs once, before any recreate, and only for running services that have a `build:` section. It does not use `--no-cache` or `--pull`.

## Stale test

A running service is stale when either of these is true:

- The container's image id differs from `docker image inspect` of the tag in `.Config.Image` after the build.
- `.State.StartedAt` is strictly older than the committer time (`git log -1 --format=%ct`) of the newest commit, from the deployed SHA, that touches `DEPLOY_HERMES_PATHS`.

Equal `StartedAt` is not stale. If no commit from that SHA touches those paths, only the image id is checked. Not stale means leave the container alone, including on a merge that does not touch Hermes.

The path list is global, so a change under one listed path marks every running Hermes service stale, including egress. That is what makes a bind-mounted config change recreate a container compose would otherwise leave in place. The worker tree (`Dockerfile.worker`, `src` as a whole, and the lockfile) is not on this list, so a paper-only commit does not recreate egress by the clock. A changed `jarvise-worker:local` id still recreates `jarvise-context-mcp` and `hermes-firecrawl-proxy` when those two are running, because they use that image.

Before the first recreate, and between services, the helper runs `deploy-window.sh`. Recreate is:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate --wait --wait-timeout "$DEPLOY_HERMES_WAIT_S" <service>
```

The service name is always present.

## Verification

For every service that was recreated, all of these must hold. A miss prints `::error::` with the service and both timestamps (or both image ids) and exits 1. A missing or unparseable timestamp is a failure.

1. The container is running.
2. The container image id equals the freshly built image id.
3. `.State.StartedAt` is at or after `deploy_start_epoch`.
4. For an image built from this repo, image `Created` is at or after the reference commit time minus `DEPLOY_HERMES_CLOCK_SKEW_S`.

The reference is per image, not the global path list. If the newest commit that touches **that image's bake inputs** is the deployed commit, the reference is the deployed commit's time. Otherwise the reference is the newest bake-input commit's time. An unrelated commit, or a commit that only changes a bind mount, cannot make the image newer, so it must not be required to. The log prints the image `Created` epoch, the reference, the deployed commit time, and the newest Hermes-path commit time.

Bake inputs used for that check:

| Image | Services | Inputs |
| --- | --- | --- |
| `jarvise-hermes:local` | `hermes`, `hermes-dashboard-proxy` | `Dockerfile.hermes`, `hermes-firecrawl-requirements.txt`, `src/jarvise_trader`, `jarvise_runtime_identity.py`, `hermes_runtime_identity_patch.py` |
| `jarvise-hermes-egress:local` | `hermes-egress` | `Dockerfile.hermes-egress`, `src/jarvise_intel` |
| `jarvise-hermes-ingest:local` | `hermes-ingest` | `Dockerfile.hermes-ingest`, `src/jarvise_intel` |
| `jarvise-worker:local` | `jarvise-context-mcp`, `hermes-firecrawl-proxy` | `Dockerfile.worker`, `worker-entrypoint.sh`, `requirements/worker.lock`, `pyproject.toml`, `README.md`, `src`, `scripts`, `config`, `bin` |

After those checks, the stale test runs again on every running service. One that is still stale fails the deploy.

The success log is one line per running service: name, 12-character image id, `created=`, `started=`. Nothing from `.env`.

## Recovery, health, and config checks

- **Also stale:** a running container whose `com.docker.compose.config-hash` label differs from `docker compose config --hash <service>` (a Compose-only change), whose health is not `healthy` (or has no healthcheck), or that is forced or pending.
- **Pending list:** before the first container moves, the run writes the services it will change to `$DEPLOY_HERMES_STATE_DIR/pending`. It is removed only after every service verifies. A failed `up --wait`, a budget stop, or a crash leaves it, and the next run recreates (or starts) those services again and fails until they verify. An exited or unhealthy container is never reported as fresh.
- **Per-service verification** right after each `up`: a new container id, `running`, healthy, the image id this run built (read before the swap), StartedAt after the deploy start, and the config hash. Image `Created` older than the bake commit is a warning (a cached BuildKit build), not a failure.
- **Owner override:** a container whose `com.docker.compose.project.config_files` label names a file other than this checkout's two compose files (for example `/root/hermes-dashboard.compose.yml`) stops the run before any build: do the owner cutover in [hermes-stage-a.md](hermes-stage-a.md) first.
- **Gateway config:** before `hermes` is recreated, `infra/deploy/render_hermes_config.py` writes `data/hermes/gateway/config.yaml` from the template when it is absent (provider `openrouter`, model `HERMES_MODEL` from env or `.env`; `platform_toolsets.cli` is `- web` followed by the managed `# >>> jarvise-context-mcp (managed) cli >>>` block holding `- no_mcp`). Then `hermes_config_toolsets.py --check` runs on it with `HERMES_CONTEXT_MCP` from env/`.env`. A refusal such as `unsafe_toolset:cli` stops the run before the gateway moves, instead of a crash loop. To repair a bad file, run with `DEPLOY_HERMES_RENDER_CONFIG=force`.

## What was checked for the path list

Confirmed in `docker-compose.yml` (the `hermes` profile services above), their `build:` / `image:` / volume lines, `docker-compose.prod.yml` (dashboard env and the proxy publish only; no extra git volumes), and the `COPY` lines of `Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, and `Dockerfile.worker`.

Git bind mounts that are on the path list: `config/hermes` (egress and ingest), and on `hermes` the plugins dir, `config.yaml.template`, `init-hermes-plugins.sh`, `hermes_config_toolsets.py`, and `hermes-entrypoint.sh`. `data/*` mounts are host state, not git pathspecs. `mcp/jarvise-mcp.json.example` is not copied and not mounted, so it is not on the list. `src/jarvise_context_mcp` is, because the context server imports it from the worker image's `COPY src`.

Default pathspecs: `infra/docker/Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, `hermes-entrypoint.sh`, `hermes-dashboard-proxy.py`, `hermes_config_toolsets.py`, `hermes_runtime_identity_patch.py`, `jarvise_runtime_identity.py`, `init-hermes-plugins.sh`, `hermes-firecrawl-requirements.txt`, `config/hermes`, `src/jarvise_trader`, `src/jarvise_intel`, `src/jarvise/hermes`, `src/jarvise/hermes_external`, `src/jarvise_context_mcp`.

## Rollback

Before you roll back, record what is running and what this checkout would deploy. Do this outside the no-deploy windows. Do not `down -v`, do not prune volumes, and do not edit `.env`.

1. Record the revision and the Compose config of the service: `git -C /opt/jarvise rev-parse HEAD`, `docker inspect --format '{{index .Config.Labels "com.docker.compose.config-hash"}}' <container>`, and the `::notice::<service> pre-recreate image <id>` line from the deploy log.
2. If the problem is a bind-mounted file or the Compose config, an image retag does not undo it. Check out the previous revision (`git -C /opt/jarvise checkout -f -B main <previous-sha>`) and recreate that service from it, or rerun the previous deploy.
3. For an image-only rollback, give the old image a rollback tag for that service only, and point only that service at it with a one-off override file outside the repo. Do not retag `jarvise-worker:local`: `jobs` uses the same tag and would pick it up on its next recreate.

```bash
docker tag <pre-recreate-image-id> jarvise-rollback/<service>:<previous-sha>
cat > /root/rollback-<service>.yml <<'YML'
services:
  <service>:
    image: jarvise-rollback/<service>:<previous-sha>
YML
docker compose --project-name jarvise -f docker-compose.yml -f docker-compose.prod.yml \
  -f /root/rollback-<service>.yml --profile hermes \
  up -d --no-deps --force-recreate --wait <service>
```

4. Verify after the restore: `docker inspect --format '{{.State.Health.Status}} {{.Image}}' <container>` shows `healthy` and the old image id. The next deploy refuses a container built from that override file (owner cutover check), so remove the override and recreate from the repo compose when the fix lands.

## Left unchanged

LearningYard containers are not selected and not named. No `.env` value is read into the log and no `.env` line is written. Live trading stays off. The manual named rebuild and cutover steps in [hermes-stage-a.md](hermes-stage-a.md) stay valid for starting a stopped service and for the first deploy after this merge.
