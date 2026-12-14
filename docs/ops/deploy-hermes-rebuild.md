# Deploy rebuilds a running Hermes container when it is stale

Paper-stack deploy still does not select the `hermes` profile. After the paper writers have settled, a separate step rebuilds the Hermes images and force-recreates every Hermes target on every deploy, then proves each new container is fresh, on the image this run built, healthy and stable. A failed check fails the deploy and the next deploy repeats the whole step; there is no marker or pending list.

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
2. Record `deploy_start_epoch` before `git fetch`.
3. After checkout, validate settings with `--check-settings` on the health check and the Hermes helper. An invalid setting exits 3 and names the variable, before `build`.
4. Build the paper stack. Nothing is stopped yet.
5. `infra/deploy/paper_deploy.py span` owns everything from here to settled writers, inside **one admitted span** of 870s: stop 30s grace (+30), ownership 300s, paper `up` 300s, `/healthz` 120s, the jobs/web settle 30s, and a 60s recovery reserve. The admission (`deploy_window.py`) happens first; then the final live-flag guard; then the state of every `jobs`/`web` container row (one-off containers included) is read; `stop -t 30 jobs web` always runs; every row must then be stopped (`created`, `exited` or `dead`; anything else, or an unreadable state, counts as active). Only then does `infra/deploy/fix-ownership.sh` change ownership. Every command runs with a hard timeout capped to the span end minus the recovery reserve, so a slow step shortens the next one instead of getting a fresh budget. A failure after the stop and before the paper `up` finished unpauses/starts the writers that were active and exits 1.
6. The span brings the paper stack up (named services), waits for web `/healthz`, then requires `jobs` and `web` each to be running, healthy and unchanged (same id, StartedAt, RestartCount) across the settle window, and re-checks both at the end: web healthy with jobs unhealthy is a failed deploy. Then the old OpenClaw container is retired by label.
7. Run `infra/deploy/hermes-redeploy.sh` with the deployed SHA and `deploy_start_epoch` (below).

The paper `up` names its services explicitly (`compose_guard.py paper-services`: the services without a profile), so a profile set in `.env` cannot start Hermes there. The Hermes helper is the only step that passes the `hermes` profile, and every `up` names one service. It never runs a bare `up -d`, never `down`, never `-v`, never `--no-cache`, and never `docker exec`.

## First deploy after the merge

Auto-deploy after merge stays enabled (owner decision 2026-12-14 13:21 ICT; no extra gate in `deploy.yml`).

Every deploy recreates every target, so the first deploy is not special: a target that has no container yet (for example `hermes-firecrawl-proxy` on the 14 Dec production snapshot) is created the same way, and it must settle like the others.

The runner starts the copy of `vps-deploy.sh` already on disk under `/opt/jarvise`, and that script then checks out the new commit. The new Hermes step therefore first runs on the deploy **after** the merge that introduces it. A manual run of the checked-out `vps-deploy.sh`, with owner OK, applies it immediately. Until then, recreate a service by name with the commands in [hermes-stage-a.md](hermes-stage-a.md).

## The Hermes step

`infra/deploy/hermes-redeploy.sh` is glue: the deploy lock (re-entered through the inherited descriptor when nested), settings, a private run directory under `DEPLOY_HERMES_STATE_DIR` (deleted on exit), the build, and two calls into `infra/deploy/hermes_deploy.py`.

1. **prepare** (nothing moves): freeze the effective config once with `--profile hermes` into `<run>/hermes.json` (0600, round-trip checked), run the live-flag guard on it, refuse a target container whose `com.docker.compose.project.config_files` label names a file other than this checkout's two compose files or a frozen run file (owner cutover first, [hermes-stage-a.md](hermes-stage-a.md)), and run the gateway config `--check` (render or live file, below). It writes the plan: the targets and the subset that has a `build:` section.
2. **build**: `docker compose ... -f <run>/hermes.json --profile hermes build <targets with build:>` under `timeout 900`. That builds only `jarvise-worker:local` (firecrawl proxy, context server) and `jarvise-hermes:local` (gateway; the dashboard proxy reuses it). No `--no-cache`, no `--pull`.
3. **apply**: admit one span for all targets (`deploy_window.py`, deadline = the run start + `DEPLOY_HERMES_BUDGET_S`), then per target in order: the live-flag guard again (running `JARVISE_ASSIST_EXECUTE` re-captured), publish the gateway config (only before `hermes`), `up -d --no-deps --force-recreate --no-build <service>`, then settle. Every command timeout is capped to the span end minus a 60s reserve.

Targets, in order:

| Service | When | Image |
| --- | --- | --- |
| `hermes-firecrawl-proxy` | always | `jarvise-worker:local` |
| `jarvise-context-mcp` | `HERMES_CONTEXT_MCP` in the frozen `hermes` config is exactly `1` (the container's own predicate) | `jarvise-worker:local` |
| `hermes` | always | `jarvise-hermes:local` |
| `hermes-dashboard-proxy` | only when it is already running | `jarvise-hermes:local` |

The expected image of a service is `services.<service>.image` of the frozen config, resolved to an id with `docker image inspect` after the build. It is never the first line of `config --images`, which is unordered.

**Settle**, per target: exactly one running, non-one-off container for the service; its id is new (not present before the `up`); its image id is the one resolved above; it has a healthcheck and reports `healthy` within the wait (`hermes` 300s, its `start_period` is 180s; others 120s); and id, `StartedAt` and `RestartCount` do not change over `DEPLOY_HERMES_SETTLE_S`. Any miss is exit 1 and the next target is not touched.

**Whole-run check:** after the last target settled, every target is read again and must still be the same container (id, `StartedAt`, `RestartCount`), running and healthy. A target that a later recreate knocked over fails the deploy (exit 1). The gateway config is not restored at this point, because the gateway already settled on it. `jobs` and `web` get the same end check inside the paper span. The span need per target is stop grace (the Compose `stop_grace_period`, 90s for the gateway, 10s default) + 60s + wait + settle, plus the 60s reserve once.

**Known gap:** `hermes-egress` and `hermes-ingest` are neither built nor recreated (owner ruling, 14 Dec 2026). Their containers keep the code they were started with until they are rebuilt by hand with the named commands in [hermes-stage-a.md](hermes-stage-a.md). The reviewer branch (`84aa3c3`) changes `hermes-ingest` code that must roll out in the same window as `jobs` and `n8n`, so the reviewer deploy must build and recreate `hermes-ingest` itself; this step will not do it for that deploy.

## Settings

Environment, then a name-only lookup in `.env`, then the default. Values from `.env` are not printed. A set empty value is invalid and does not fall back. An invalid value exits 3 and names the variable, before the build (`--check-settings`). sudo `env_reset` drops these on GitHub Deploy, so the defaults apply there and are changed by PR.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEPLOY_HERMES_BUDGET_S` | 1800 (max 3600) | Whole-run deadline for the Hermes step, window wait included. `deploy.yml` allows for it in `timeout-minutes: 120` |
| `DEPLOY_HERMES_SETTLE_S` | 30 (max 600) | Stability window per target |
| `DEPLOY_HERMES_RENDER_CONFIG` | `missing` | `missing`: render the gateway config when the live file is absent; `force`: always render; `off`: never render. The `--check` runs in every mode |
| `DEPLOY_HERMES_STATE_DIR` | `/var/lib/jarvise/hermes-redeploy` | Absolute; private (0700, owned by the deploy user, not a symlink) or refused. Holds only the per-run directory |

The older `DEPLOY_HERMES_SERVICES`, `_PATHS`, `_WAIT_S`, `_GATEWAY_WAIT_S`, `_STOP_GRACE_S`, `_CLOCK_SKEW_S`, `_BUILD_S`, `_REQUIRED` and `_FORCE` settings are gone and ignored if set; the old `pending`, `first-rollout-done`, `rollback/` and `extra/` files in the state directory are no longer read and can be deleted.

## Gateway config

`infra/deploy/hermes_deploy.py` is the only writer of `data/hermes/gateway/config.yaml` during a deploy; `vps-deploy.sh` no longer seeds or renders it. `HERMES_MODEL`, `HERMES_PROVIDER` and `HERMES_CONTEXT_MCP` are read from the frozen effective `hermes` config (no dotenv parse; the shell environment is ignored). A render goes to a run-local staged file via `render_hermes_config.py`; an empty `HERMES_MODEL` refuses. Otherwise the live file is the candidate and must exist, be a regular file and not be blank. `hermes_config_toolsets.py --check` then runs on the candidate with the container's own `HERMES_CONTEXT_MCP` (exactly `1` validates; any other value skips validation, as in the container). A refusal stops the run before the build.

Inside the admitted span, just before `hermes` is recreated, the staged file is published atomically (same-directory temp file, fsync, rename; mode 0600, owner `HERMES_UID` from the frozen build args) after a `.bak-<UTC>` copy. If the `hermes` up or its settle fails, the exact prior bytes and mode are restored, or the file is removed when there was none. A failure in a later target keeps the new file (the gateway settled on it). To repair a bad file, run with `DEPLOY_HERMES_RENDER_CONFIG=force`.

## Rollback

Do this outside the no-deploy windows. Do not `down -v`, do not prune volumes, and do not edit `.env`. Run each command under the deploy lock so it cannot overlap a deploy: prefix it with `python3 /opt/jarvise/infra/deploy/deploy_lock.py exec --file /var/lock/jarvise-deploy.lock --wait 600 --`. The success lines `<service> image <id12> container <id12> started <time>` from earlier deploys and `docker image ls` show the old ids.

1. Image rollback: give the old image a rollback tag for that service only and point only that service at it with a one-off override file outside the repo. Do not retag `jarvise-worker:local`: `jobs` uses the same tag.

```bash
docker tag <old-image-id> jarvise-rollback/<service>:<previous-sha>
cat > /root/rollback-<service>.yml <<'YML'
services:
  <service>:
    image: jarvise-rollback/<service>:<previous-sha>
YML
docker compose --project-name jarvise --project-directory /opt/jarvise --env-file /opt/jarvise/.env \
  -f /opt/jarvise/docker-compose.yml -f /opt/jarvise/docker-compose.prod.yml \
  -f /root/rollback-<service>.yml --profile hermes \
  up -d --no-deps --force-recreate --wait <service>
```

2. Bind-mounted files (gateway config, plugins, `config/hermes`, entrypoint scripts): an image retag does not undo them. The gateway config keeps a `.bak-<UTC>` copy next to it from every publish; copy it back (keep mode 0600 and owner `HERMES_UID`) and recreate `hermes` by name. For a file from git, do not move the checkout: `git -C /opt/jarvise show <previous-sha>:<path>` into a file outside the repo, compare, then put it in place by hand (owner OK) and recreate the service by name with the command above minus the override file. The next deploy puts the repo version back.

3. Verify: `docker inspect --format '{{.State.Health.Status}} {{.Image}}' <container>` shows `healthy` and the old image id. The next deploy refuses a container created from that override file (owner cutover check), so remove the override and recreate from the repo compose when the fix lands.

## Topology changes are a manual migration

The step recreates the existing Hermes targets with `--no-deps`. It does not migrate anything else. Adding, removing or renaming a Hermes-profile service, changing a named volume or a network definition, or moving a service between profiles is done by hand outside the windows, with owner OK, under the deploy lock, before the deploy that needs it: create or remove the network or volume, then start or stop the service by name with the named commands in [hermes-stage-a.md](hermes-stage-a.md). Compose does not recreate a container for a changed top-level network or volume definition, and this step does not detect it.

## Left unchanged

LearningYard containers are not selected and not named. No `.env` value is read into the log and no `.env` line is written. Live trading stays off. The manual named rebuild and cutover steps in [hermes-stage-a.md](hermes-stage-a.md) stay valid.
