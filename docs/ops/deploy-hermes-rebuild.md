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

1. Record `deploy_start_epoch` before `git fetch`.
2. After checkout, validate settings with `--check-settings` on the health check, the window helper, and the Hermes helper. An invalid setting exits 3 and names the variable, before `build`.
3. Build the paper stack.
4. Run `infra/deploy/deploy-window.sh` immediately before `stop jobs web`. That stop restarts jobs, which the windows protect.
5. Bring the paper stack up, retire the old OpenClaw container by label, and wait for web `/healthz`.
6. Run `infra/deploy/hermes-redeploy.sh` with the deployed SHA and `deploy_start_epoch`.

Paper-stack `up` still does not select the `hermes` profile. The Hermes helper is the only step that passes that profile, and it always names one service. It never runs a bare `up -d`, never `down`, never `-v`, never `--no-cache`, and never `docker exec`.

## First deploy after the merge

The runner starts the copy of `vps-deploy.sh` already on disk under `/opt/jarvise`, and that script then checks out the new commit. The window and the Hermes recreate first run on the deploy **after** the merge that introduces them. A manual run of the checked-out `vps-deploy.sh`, with owner OK, applies them immediately. Until that following deploy, recreate a running service by name with the commands in [hermes-stage-a.md](hermes-stage-a.md). Those manual commands stay the way to start a service that is stopped.

## No-deploy windows

All clocks are Asia/Bangkok (UTC+7). `deploy-window.sh` adds `DEPLOY_WINDOW_UTC_OFFSET_S` to a UTC epoch and does arithmetic. It does not call `date -d`. There is no off switch.

| Window | Blocked | Clear |
| --- | --- | --- |
| Morning batch | 08:13:00 through 08:21:59 | 08:22:00 |
| Scan slots on hours 00, 04, 08, 12, 16, 20 | minutes :18 through :26 | :27:00 of that hour |

Hour 08 chains. 08:13 is inside the morning window, and 08:22 is still inside the 08:18–08:26 scan slot, so a wait that starts at 08:13 runs until 08:27.

Outside every window the helper exits 0 at once. Inside, it prints `::notice::` and sleeps (plain `sleep`, so a test can shim it), then checks again. If the wait until clear would exceed `DEPLOY_WINDOW_MAX_WAIT_S`, it prints `::error::` and exits 1 without sleeping, and the deploy does not continue. A wait equal to the maximum is allowed. The same helper runs again before each Hermes recreate, so a deploy does not recreate inside a window either.

`DEPLOY_WINDOW_NOW_EPOCH` overrides the clock. It is test-only. Do not set it on the VPS.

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

## What was checked for the path list

Confirmed in `docker-compose.yml` (the `hermes` profile services above), their `build:` / `image:` / volume lines, `docker-compose.prod.yml` (dashboard env and the proxy publish only; no extra git volumes), and the `COPY` lines of `Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, and `Dockerfile.worker`.

Git bind mounts that are on the path list: `config/hermes` (egress and ingest), and on `hermes` the plugins dir, `config.yaml.template`, `init-hermes-plugins.sh`, `hermes_config_toolsets.py`, and `hermes-entrypoint.sh`. `data/*` mounts are host state, not git pathspecs. `mcp/jarvise-mcp.json.example` is not copied and not mounted, so it is not on the list. `src/jarvise_context_mcp` is, because the context server imports it from the worker image's `COPY src`.

Default pathspecs: `infra/docker/Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, `hermes-entrypoint.sh`, `hermes-dashboard-proxy.py`, `hermes_config_toolsets.py`, `hermes_runtime_identity_patch.py`, `jarvise_runtime_identity.py`, `init-hermes-plugins.sh`, `hermes-firecrawl-requirements.txt`, `config/hermes`, `src/jarvise_trader`, `src/jarvise_intel`, `src/jarvise/hermes`, `src/jarvise/hermes_external`, `src/jarvise_context_mcp`.

## Rollback

Each recreate prints `::notice::<service> pre-recreate image <full image id>` before the container is replaced. To roll one service back, tag that id onto the local tag, then recreate that service by name. Do this outside the no-deploy windows. Do not `down -v`, do not prune volumes, and do not edit `.env`.

```bash
docker tag <pre-recreate-image-id> jarvise-hermes:local
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

Use the tag that service actually runs (`jarvise-hermes-egress:local`, `jarvise-hermes-ingest:local`, or `jarvise-worker:local` for the context server and the Firecrawl proxy). The proxy shares `jarvise-hermes:local` with the gateway.

## Left unchanged

LearningYard containers are not selected and not named. No `.env` value is read into the log and no `.env` line is written. Live trading stays off. The manual named rebuild and cutover steps in [hermes-stage-a.md](hermes-stage-a.md) stay valid for starting a stopped service and for the first deploy after this merge.
