# Deploy rebuilds a running Hermes container when it is stale

Paper-stack deploy still does not select the `hermes` profile. After web `/healthz` passes, it rebuilds and recreates Hermes-profile containers that are already running and stale, then checks that the new containers actually came up. A failed check fails the deploy. After the first verified rollout (see below) a service that is not running is left stopped.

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

0. Drop any `DEPLOY_WINDOW_*` and `COMPOSE_PROJECT_NAME`/`COMPOSE_FILE`/`COMPOSE_PROFILES` from the environment (the ICT table is fixed on the production entry point), take the host lock `/var/lock/jarvise-deploy.lock` (`infra/deploy/deploy_lock.py`: the script re-executes itself under an exclusive `flock`, waiting up to 600s, so a GitHub run, a manual run and a standalone `hermes-redeploy.sh` never overlap; the nested Hermes step re-enters only through the inherited descriptor, which must be on the lock file's own inode, and a stray `JARVISE_DEPLOY_LOCK_FD` cannot skip the wait), and set `COMPOSE_PROFILES` to empty. Every Compose call of the deploy passes `--project-name jarvise`.
1. After checkout, resolve the effective configuration **once** (`compose_guard.py freeze`: `docker compose config --format json` with the deploy's own args, `--project-name jarvise --env-file .env -f docker-compose.yml -f docker-compose.prod.yml`) into a private run directory under `/var/lib/jarvise/deploy` (0700; the file is 0600 and deleted on exit, because it holds resolved secrets). The file must round-trip (read back through Compose it is identical, so `$` escaping and absolute paths survive), or the deploy is refused. The guard, the build and every container change then read only that file (`--project-directory /opt/jarvise -f <run>/paper.json`), so an edit to `.env` or the compose files after the guard cannot slip in. Refuse (exit 2) if the frozen `jobs`/`web` configuration has a live flag on (guard option 1): `JARVISE_LIVE_TRADING`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER` must be empty/0/off/false/no (absent counts as off); `JARVISE_QUICK_EXECUTE` may also be `dryrun`; `JARVISE_ASSIST_EXECUTE` must equal the mode of the one running, non-one-off container of that service: **any change is refused, `live` to `off` included** (owner ruling, 14 Dec 2026 22:27 ICT; the owner changes the mode by hand). With no such container (none, only exited or one-off ones, or more than one) only off is allowed; an unrecognised running mode, an unreadable config or a failed inspect fails closed. Only flag names are logged. `paper_deploy.py` runs the check again inside the admitted span, with the running mode captured right before `jobs` and `web` are stopped.
1. Record `deploy_start_epoch` before `git fetch`.
2. After checkout, validate settings with `--check-settings` on the health check and the Hermes helper. An invalid setting exits 3 and names the variable, before `build`.
3. Build the paper stack. Nothing is stopped yet.
4. `infra/deploy/paper_deploy.py span` owns everything from here to settled writers, inside **one admitted span** of 870s: stop 30s grace (+30), ownership 300s, paper `up` 300s, `/healthz` 120s, the jobs/web settle 30s, and a 60s recovery reserve. The admission (`deploy_window.py`) happens first; then the final live-flag guard; then the state of every `jobs`/`web` container row (one-off containers included) is read; `stop -t 30 jobs web` always runs; every row must then be stopped (`created`, `exited` or `dead`; anything else, or an unreadable state, counts as active). Only then does `infra/deploy/fix-ownership.sh` change ownership. Every command runs with a hard timeout capped to the span end minus the recovery reserve, so a slow step shortens the next one instead of getting a fresh budget. A failure after the stop and before the paper `up` finished unpauses/starts the writers that were active and exits 1.
5. The span brings the paper stack up (named services), waits for web `/healthz`, then requires `jobs` and `web` each to be running, healthy and unchanged (same id, StartedAt, RestartCount) across the settle window, and re-checks both at the end: web healthy with jobs unhealthy is a failed deploy. Then the old OpenClaw container is retired by label.
6. Run `infra/deploy/hermes-redeploy.sh` with the deployed SHA and `deploy_start_epoch`.

The paper `up` names its services explicitly (`compose_guard.py paper-services`: the services without a profile), so a profile set in `.env` cannot start Hermes there. The Hermes helper is the only step that passes the `hermes` profile, and it always names one service. It never runs a bare `up -d`, never `down`, never `-v`, never `--no-cache`, and never `docker exec`.

## First deploy after the merge

Auto-deploy after merge stays enabled (owner decision 2026-12-14 13:21 ICT; no extra gate in `deploy.yml`).

The services in `DEPLOY_HERMES_REQUIRED` (`hermes-firecrawl-proxy`, and `jarvise-context-mcp` only while `HERMES_CONTEXT_MCP` is on in the environment or `.env`, quotes stripped as Compose does) are the **first rollout**: until one run has verified every service, they are recreated even when their image is a cached identical build, and started when stopped or missing. A verified run writes `$DEPLOY_HERMES_STATE_DIR/first-rollout-done`; from then on a stopped service stays stopped and a required one is only rolled forward like the others. Delete that file to repeat the first rollout. A failed run leaves the marker absent, so the next run repeats it. The first-rollout services run even when `DEPLOY_HERMES_SERVICES` is narrowed; so does any service still in the pending list.

The runner starts the copy of `vps-deploy.sh` already on disk under `/opt/jarvise`, and that script then checks out the new commit. The window and the Hermes recreate first run on the deploy **after** the merge that introduces them. A manual run of the checked-out `vps-deploy.sh`, with owner OK, applies them immediately. Until that following deploy, recreate a running service by name with the commands in [hermes-stage-a.md](hermes-stage-a.md). Those manual commands stay the way to start a service that is stopped.

## No-deploy windows

All clocks are Asia/Bangkok (UTC+7, fixed). `infra/deploy/deploy_window.py` places the windows with wall time and measures every wait and deadline on the monotonic clock. There is no off switch and no setting: the table is code.

| Window | Blocked | Clear |
| --- | --- | --- |
| Morning batch | 08:13:00 through 08:21:59 | 08:22:00 |
| Scan slots on hours 00, 04, 08, 12, 16, 20 | minutes :18 through :26 | :27:00 of that hour |

Hour 08 chains. 08:13 is inside the morning window, and 08:22 is still inside the 08:18–08:26 scan slot, so a wait that starts at 08:13 or 08:22 runs until 08:27.

A span of N seconds is admitted only when no window starts before now + N (08:12:55 with N = 300 waits until 08:27). The caller gets the span end and caps every command to it. A wait longer than 1800s, or one that would end past the caller's run deadline, is refused before anything moves. A wall clock stepped back keeps it waiting.

`infra/deploy/deploy-window.sh` is now a compatibility shim over `deploy_window.py` (`--check-settings`, `--need N`, `DEPLOY_WINDOW_MAX_WAIT_S`) for a launcher already on disk during the first automatic deploy. It is removed once no launcher calls it.

## Settings

Environment, then a name-only lookup in `.env`, then the default. Values from `.env` are not printed. Unset uses the default. A set empty value is invalid and does not fall back. Every number is a positive integer of at most 18 digits, at or below its `*_MAX`. An invalid value exits 3 and names the variable. sudo `env_reset` drops these on GitHub Deploy, so the defaults apply there and are changed by PR.

| Variable | Default | Max | Meaning |
| --- | --- | --- | --- |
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
| `DEPLOY_HERMES_BUDGET_S` | 1800 (max `DEPLOY_HERMES_BUDGET_S_MAX`, 3600) | Whole-run budget, window waits included. A recreate that cannot finish inside it is not started; exit 1 and the next run continues. `deploy.yml` allows 10 (lock) + 40 + 30 (window) + 30 minutes, cap 120 |
| `DEPLOY_HERMES_BUILD_S` | 900 | Cap for the `compose build` step |
| `DEPLOY_HERMES_REQUIRED` | `jarvise-context-mcp hermes-firecrawl-proxy` | First rollout only (marker file, above); the context server counts only while `HERMES_CONTEXT_MCP` is on. `none` turns it off |
| `DEPLOY_HERMES_FORCE` | `none` | Recreated even when current (first manual rollout) |
| `DEPLOY_HERMES_STATE_DIR` | `/var/lib/jarvise/hermes-redeploy` | Private (mode 0700, owned by the deploy user, never a symlink; anything else is refused). Holds `pending`, `first-rollout-done`, `rollback/<service>`, `extra/<service>`, and the staged config |
| `DEPLOY_HERMES_RENDER_CONFIG` | `missing` | `missing`: render `data/hermes/gateway/config.yaml` from env when absent; `force`: re-render after a `.bak-<UTC>` copy; `off`: never render. The `--check` guard runs in every mode |

`DEPLOY_HERMES_SERVICES`, `DEPLOY_HERMES_REQUIRED`, and `DEPLOY_HERMES_FORCE` accept only the six Hermes-profile services; `jobs`, `web`, and other paper services exit 3. Every Compose call passes `--project-name jarvise`. Error messages name the variable and never echo its value; `NAME=` with an empty value in `.env` is invalid, not the default.

## Which services, and why `jarvise-context-mcp`

Only a container that `docker ps` shows as running for project `jarvise` and that service label is touched. The lookup is those labels plus `status=running`. It is not a name glob, and it never selects a `learningyard-*` container. If none of the six are running, the helper exits 0. After the first rollout, a service that is not running gets a `::notice::` and is not started.

`jarvise-context-mcp` is in the list because it is on the `hermes` profile and the gateway calls it. It runs `python -m jarvise_context_mcp` from the worker image (`jarvise-worker:local`). A paper deploy already rebuilds that image for `jobs`. If the context server is running and the image id changed, this step recreates it onto that image. If it is stopped, this step does not start it (unless it is part of the first rollout).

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

- **Stale reasons, checked in this order:** the container image differs from the one `docker compose config --images <service>` resolves to after this run's build, or it started before the commit; the `com.docker.compose.config-hash` label differs from `docker compose config --hash <service>`; the recorded hash of the service's networks and named volumes (`extra/<service>`, from `compose_guard.py extra-hash`; Compose's service hash does not cover a changed top-level network or volume definition, and the first sighting is only a baseline); health is not `healthy` (or there is no healthcheck); the service is forced, pending, or part of the first rollout.
- **Pending list:** before the first container moves, the run writes the services it will change to `$DEPLOY_HERMES_STATE_DIR/pending`. A service leaves it only after its own verification, so a narrowed `DEPLOY_HERMES_SERVICES` still retires older entries (they are processed too). A failed `up --wait`, a budget stop (every planned service stays listed), or a crash leaves them, and the next run recreates (or starts) those services again and fails until they verify. An exited or unhealthy container is never reported as fresh.
- **Budget:** one monotonic deadline (`DEPLOY_HERMES_BUDGET_S`) covers the build, window waits and every recreate; each wait is capped by what is left and the budget is checked again after it.
- **Per-service verification** right after each `up`: a new container id, `running`, healthy, the image id this run built (read before the swap), StartedAt after the deploy start, and the config hash. Image `Created` older than the bake commit is a warning (a cached BuildKit build), not a failure.
- **Owner override:** a container whose `com.docker.compose.project.config_files` label names a file other than this checkout's two compose files (for example `/root/hermes-dashboard.compose.yml`) stops the run before any build: do the owner cutover in [hermes-stage-a.md](hermes-stage-a.md) first.
- **Gateway config:** `infra/deploy/hermes_deploy.py` is the only writer of `data/hermes/gateway/config.yaml` during a deploy; `vps-deploy.sh` no longer seeds or renders it. Before the build, `HERMES_MODEL`, `HERMES_PROVIDER` and `HERMES_CONTEXT_MCP` are read from the frozen effective `hermes` config (no dotenv parse, the shell environment is ignored). `missing` renders when the live file is absent, `force` always renders, `off` never does; a render goes to a run-local staged file via `render_hermes_config.py` (provider `openrouter`, `cli` = `- web` plus the managed `no_mcp` block). Otherwise the live file is the candidate and must exist, be a regular file and not be blank. `hermes_config_toolsets.py --check` then runs on the candidate with the container's own `HERMES_CONTEXT_MCP` (exactly `1` validates; any other value skips validation, as in the container). A refusal stops the run before the build. Inside the admitted span, just before `hermes` is recreated, the staged file is published atomically (same-directory temp file, fsync, rename; mode 0600, `HERMES_UID` from the frozen build args) after a `.bak-<UTC>` copy. If the `hermes` up or its settle fails, the exact prior bytes and mode are restored, or the file is removed when there was none. To repair a bad file, run with `DEPLOY_HERMES_RENDER_CONFIG=force`.

## What was checked for the path list

Confirmed in `docker-compose.yml` (the `hermes` profile services above), their `build:` / `image:` / volume lines, `docker-compose.prod.yml` (dashboard env and the proxy publish only; no extra git volumes), and the `COPY` lines of `Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, and `Dockerfile.worker`.

Git bind mounts that are on the path list: `config/hermes` (egress and ingest), and on `hermes` the plugins dir, `config.yaml.template`, `init-hermes-plugins.sh`, `hermes_config_toolsets.py`, and `hermes-entrypoint.sh`. `data/*` mounts are host state, not git pathspecs. `mcp/jarvise-mcp.json.example` is not copied and not mounted, so it is not on the list. `src/jarvise_context_mcp` is, because the context server imports it from the worker image's `COPY src`.

Default pathspecs: `infra/docker/Dockerfile.hermes`, `Dockerfile.hermes-egress`, `Dockerfile.hermes-ingest`, `hermes-entrypoint.sh`, `hermes-dashboard-proxy.py`, `hermes_config_toolsets.py`, `hermes_runtime_identity_patch.py`, `jarvise_runtime_identity.py`, `init-hermes-plugins.sh`, `hermes-firecrawl-requirements.txt`, `config/hermes`, `src/jarvise_trader`, `src/jarvise_intel`, `src/jarvise/hermes`, `src/jarvise/hermes_external`, `src/jarvise_context_mcp`.

## Rollback

Before you roll back, record what is running and what this checkout would deploy. Do this outside the no-deploy windows. Do not `down -v`, do not prune volumes, and do not edit `.env`.

Rollback runs under the deploy lock so it cannot overlap a deploy: prefix each command with `python3 /opt/jarvise/infra/deploy/deploy_lock.py exec --file /var/lock/jarvise-deploy.lock --wait 600 --`.

1. Before each recreate the helper saves `$DEPLOY_HERMES_STATE_DIR/rollback/<service>`: `previous_sha` (the checkout before this deploy), `previous_image` (the image id the container ran), `previous_config_hash` and `recorded_epoch`. Also see the `::notice::<service> pre-recreate image <id>` line in the deploy log.
2. If the problem is a bind-mounted file or the Compose config, an image retag does not undo it. Do not move the checkout: render the old Compose files without changing the work tree, `git -C /opt/jarvise show <previous-sha>:docker-compose.yml > /root/rollback-compose.yml` (and the same for `docker-compose.prod.yml`), and recreate that service with those two files plus `--project-name jarvise --profile hermes`, or rerun the previous deploy once the cause is understood.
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

4. Verify after the restore: `docker inspect --format '{{.State.Health.Status}} {{.Image}}' <container>` shows `healthy` and the old image id; if the service has no healthcheck, check its log and `/healthz` of `web` before calling it done. The next deploy refuses a container built from that override file (owner cutover check), so remove the override and recreate from the repo compose when the fix lands.

## Left unchanged

LearningYard containers are not selected and not named. No `.env` value is read into the log and no `.env` line is written. Live trading stays off. The manual named rebuild and cutover steps in [hermes-stage-a.md](hermes-stage-a.md) stay valid for starting a stopped service and for the first deploy after this merge.
