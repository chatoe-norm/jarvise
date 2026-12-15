# Deploy rebuilds a running Hermes container when it is stale

The paper `up` still does not select the `hermes` profile. After the paper writers have settled, the Hermes step force-recreates every running (or not yet created) Hermes target on every deploy from the images this run built, then proves each new container is fresh, on that image, healthy and stable. A stopped target stays stopped. A failed check fails the deploy and the next deploy repeats the whole step; there is no marker or pending list.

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

Two stages. **Stage 1** (`infra/deploy/vps-deploy.sh`, the copy already on disk): drop `DEPLOY_WINDOW_*` and `COMPOSE_*` from the environment, take the host lock `/var/lock/jarvise-deploy.lock` (`deploy_lock.py`: exclusive `flock`, up to 600s wait; a GitHub run, a manual run and `hermes-redeploy.sh` never overlap; a nested step re-enters only through the inherited descriptor on the lock file's own inode), fetch, resolve the SHA CI tested, `git checkout`, then `exec` **stage 2** from the new tree: `infra/deploy/deploy-run.sh <sha>`. Every step after the checkout is the tested code. Stage 2 refuses to run without the lock.

Stage 2, in order. Any refusal before the paper span moves nothing.

1. **One deadline.** `deploy_containers.py deadline --budget $DEPLOY_BUDGET_S` (monotonic, default 6000s). The build, both no-deploy-window waits and both admitted spans must end before it, and no container change is started that could not. `deploy.yml` allows 10 min of lock wait + 6600s inside `timeout-minutes: 120`, so the deadline fires before the job is killed, with 5 minutes of slack even at the 6600s max.
2. **Freeze once.** `compose_guard.py mkrun --clear-stale` makes a private run directory under `/var/lib/jarvise/deploy` (0700; stale `run.*` left by a killed deploy are removed first, they hold resolved secrets; the run directory is removed on exit). `compose_guard.py freeze` writes `<run>/config.json` (0600): `docker compose config --format json` with the deploy's own args (`--project-name jarvise --env-file .env -f docker-compose.yml -f docker-compose.prod.yml --profile hermes`). It must round-trip (read back through Compose it is identical), and `docker compose config --hash '*'` must give the same hash for every service from the frozen file as from the repo args, or the deploy is refused. Every later step reads only that file (`--project-directory /opt/jarvise --env-file <run>/empty.env -f <run>/config.json`).
3. **Guard** (option 1, names only, exit 2): see [Live-flag guard](#live-flag-guard).
4. **Preflight** from the frozen file: the n8n password is set and not `change-me`; web is published on a host IP (gives the `/healthz` URL). The ids for `fix-ownership.sh` (`JARVISE_UID/GID`, `HERMES_UID/GID`) come from the frozen build args too and are passed as arguments. `.env` is never parsed by the deploy scripts.
5. **Hermes prepare** (nothing moves): targets, the foreign-compose-file refusal, the gateway config check (below). A refusal stops before the build.
6. **Build once**: the paper services and the Hermes targets that have `build:`, one per image (`compose_guard.py build-services`: `jarvise-worker:local` is built once), under `timeout --kill-after=10 min(900, time left before the deadline)` (`deploy_containers.py left --deadline --cap`; with less than the minimum step left the deploy is refused here, before anything is stopped). Nothing is stopped yet.
7. **Paper span** (`paper_deploy.py span`): one admitted span of 870s (stop 30s grace +30, ownership 300, paper `up` 300, `/healthz` 120, settle 30, recovery reserve 60), ending before the deadline. Admission, then the final guard (running mode captured now), then every `jobs`/`web` row is read, `stop -t 30 jobs web`, every row must be stopped, `fix-ownership.sh`, `up -d --no-build` of the named paper services, `/healthz`, `jobs` and `web` settled (same id, StartedAt, RestartCount, healthy), the retired OpenClaw container/network removed by label. The snapshots go to `<run>/settled-paper.json`.
8. **Hermes apply** (below).
9. **Final whole-deploy check** (`deploy_containers.py verify`, read-only, also after a failed Hermes step): `jobs`, `web` and every Hermes target that settled must still be the same healthy container with the same RestartCount. A writer that restarted during the Hermes span fails the deploy.

**Every container change goes through `deploy_containers.Span.mutate`:** it is not started unless it can end before the span's cutoff minus the recovery reserve, and its timeout never passes the cutoff. If a step fails after `stop jobs web` and before the paper `up` finished, the writers that were active are unpaused/started again, inside the cutoff (never past it), and their state is confirmed; if time ran out the log says so and names the services to start by hand (outside a window). **A TERM/INT/HUP** (a cancelled job) is forwarded by `deploy-run.sh` to the running step, which takes the same path (writers restored, a published gateway config put back) and exits; the script exits 143.

The paper `up` names its services (the services without a profile). Only the Hermes apply passes `--profile hermes`, one named service per `up`. Nothing runs a bare `up -d`, `down`, `-v`, `--no-cache` or `docker exec`.

### Live-flag guard

Values are read exactly as the app reads them: `(v or "").strip().lower()`, quotes are part of the value (`src/jarvise_assist/execute.py`). `JARVISE_LIVE_TRADING`, `JARVISE_ASSIST_REDUCE`, `JARVISE_ASSIST_CANCEL_OWNER` must be empty/0/off/false/no (absent is off). `JARVISE_QUICK_EXECUTE` may also be `dryrun`. `JARVISE_ASSIST_EXECUTE` must equal the effective mode (off/testnet/live, as the app runs it) of the one live (running, restarting or paused) non-one-off container of that service: **any change is refused, `live` to `off` included** (owner ruling, 14 Dec 2026 22:27 ICT; the owner changes the mode by hand). No live container: only off. More than one live container: ambiguous, refused. A word the app does not know (wanted or running, e.g. a quoted `"live"`), an unreadable config, a failed `docker ps` or inspect: refused. It runs before the build, again inside the paper span right before the stop, and before each Hermes target.

## First deploy after the merge

Auto-deploy after merge stays enabled (owner decision 2026-12-14 13:21 ICT; no extra gate in `deploy.yml`).

The runner starts the copy of `vps-deploy.sh` already on disk, and bash keeps reading that old file after the checkout. **The first deploy after this merge therefore runs main's launcher from before this merge** (the old `vps-deploy.sh`) (no lock, window, guard, two stages or Hermes step; it calls `healthz-wait.sh` and `hermes_config_toolsets.py --seed` from the new tree, both unchanged). The new code first runs on the **second** deploy. J.A.R.V.I.S.E watches both deploys read-only (owner Q3). Merge outside the 30 minutes before any window.

Before merge, with owner OK, J.A.R.V.I.S.E runs a read-only check on the VPS: from `/opt/jarvise`, `docker compose --project-name jarvise --env-file .env -f docker-compose.yml -f docker-compose.prod.yml --profile hermes config --hash '*'` against the same with `config --format json` written to a 0600 temp file and read back via `--env-file <empty> -f <file>` (then delete the file). Every service hash must match; no values are printed. The repo tests only prove the comparison logic against a stub. Running containers' `com.docker.compose.config-hash` labels are not a gate: 7 running services (jobs, web, n8n, qdrant, redis, hermes, hermes-dashboard-proxy) already differ from the repo, which is what the deploy fixes.

## The Hermes step

`hermes_deploy.py prepare` and `apply` read the same `<run>/config.json`. Standalone: `sudo infra/deploy/hermes-redeploy.sh` takes the lock and runs `deploy-run.sh --hermes-only` (freeze, guard, prepare, build, apply, final check).

Targets, in order, chosen from the services' container state:

| Service | When | Image |
| --- | --- | --- |
| `hermes-firecrawl-proxy` | running, or no container yet | `jarvise-worker:local` |
| `jarvise-context-mcp` | `HERMES_CONTEXT_MCP` in the frozen `hermes` config is exactly `1`, and running or no container yet | `jarvise-worker:local` |
| `hermes` | running, or no container yet | `jarvise-hermes:local` |
| `hermes-dashboard-proxy` | only when running | `jarvise-hermes:local` |

**A stopped target stays stopped** (all its containers exited/created/dead/paused: the owner kill-switch); the log has a notice. **A stopped `hermes` skips the whole Hermes step** (no build, no gateway config change, no window wait). A deploy that skips any Hermes target ends green but logs `::warning::Hermes NOT deployed` / `Hermes NOT fully deployed: <services> left stopped`. Restarting counts as running. One-off containers (`docker compose run`) never count as a target's container.

**If `hermes` was stopped after the plan, the whole step stands aside** (firecrawl and context-mcp are not recreated either). **The state is read again right before each target** (the plan was made before the build and the window wait). A target with no running or restarting container at that moment is skipped with the notice `<service> is stopped and stays stopped (it was stopped after the plan was made)`; skipping `hermes` also skips `hermes-dashboard-proxy`, which is also skipped when `hermes` is found stopped at its turn. The state is checked once more (inspect) after the flag guard, right before the publish and the `up`. A target the plan marked as a first create (no container then) is still created only if it is still absent. Skipped targets are left out of `settled-hermes.json` and of the final check.

**apply**: one admitted span for all targets, ending before the deadline; per target: the budget is rechecked first (the whole step - recreate, readiness, settle - must still fit, or nothing is touched, not even the gateway config), the guard again, the gateway config publish (only before `hermes`), `up -d --no-deps --force-recreate --no-build <service>` through `Span.mutate`, then settle: exactly one running non-one-off container, a new id, on the built image id (`services.<service>.image` resolved with `docker image inspect`), with a healthcheck, `healthy` within the wait (`hermes` 300s, others 120s), and unchanged over `DEPLOY_HERMES_SETTLE_S`. Then every target is re-read (whole-run check) and the snapshots go to `<run>/settled-hermes.json` for the final check. Span need per target: stop grace (90s for the gateway) + 60s + wait + settle + a 30s read allowance (the state re-read, the guard and the inspects before its recreate), plus a 60s reserve once.

**Known gap:** `hermes-egress` and `hermes-ingest` are neither built nor recreated (owner ruling, 14 Dec 2026). They keep the code they were started with until rebuilt by hand ([hermes-stage-a.md](hermes-stage-a.md)). The reviewer deploy must build and recreate `hermes-ingest` itself.

## Settings

Environment only; `.env` is not read for these. A set empty value is invalid. An invalid value exits 3 and names the variable, before anything else. sudo `env_reset` drops them on GitHub Deploy, so the defaults apply there and are changed by PR.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DEPLOY_BUDGET_S` | 6000 (max 6600) | The one deadline for stage 2: build, window waits and both spans |
| `DEPLOY_HERMES_SETTLE_S` | 30 (max 600) | Stability window per Hermes target |
| `DEPLOY_HERMES_RENDER_CONFIG` | `missing` | `missing`: render when the live file is absent; `force`: always; `off`: never. The `--check` runs in every mode |

`DEPLOY_*` lines left in the VPS `.env` are ignored (the deploy scripts never read `.env`); the file itself is not touched, so remove them by hand if wanted.

Removed: `DEPLOY_HERMES_BUDGET_S` (replaced by `DEPLOY_BUDGET_S`), `DEPLOY_HERMES_STATE_DIR` (the run root is fixed), `JARVISE_DEPLOY_LOCK_FILE` (the lock path is fixed), and the `.env` lookup of settings. The old `/var/lib/jarvise/hermes-redeploy` directory is no longer used and can be deleted.

## Gateway config

`infra/deploy/hermes_deploy.py` (through `gateway_config.GatewayConfig`) is the only writer of `data/hermes/gateway/config.yaml` during a deploy. `HERMES_MODEL`, `HERMES_PROVIDER` and `HERMES_CONTEXT_MCP` come from the frozen `hermes` config. A render goes to a run-local file (`render_hermes_config.py`; an empty `HERMES_MODEL` refuses). Otherwise the live file is the candidate: it is read no-follow and must be a regular, non-blank file; its bytes are copied into the run directory. `hermes_config_toolsets.py --check` runs on that copy (exactly `HERMES_CONTEXT_MCP=1` validates, as in the container). A refusal stops before the build.

**Publish refuses an edit it did not check.** `prepare` records the sha256 of the live file (`live_sha`, or absent). A render is published only if the live file is still that; a kept file is published only if it still equals the bytes just checked. Otherwise the deploy stops before `hermes` is touched, nothing is written and no backup slot is used (`<LABEL> changed since it was checked; nothing was published`). A backup identical to the newest one is not written again.

**Check and publish act on the same bytes.** Just before `hermes` is recreated, the checked bytes are published, also when the live file was kept (if it changed since the check, its new bytes are checked again first; a refusal stops before the `up`). So every deploy rewrites the file with mode 0600 and owner `HERMES_UID` and makes a backup (unless the newest backup already holds the same bytes). Every path component under `data/hermes/gateway` is opened no-follow through directory fds (a symlink anywhere is refused); the temp file is created exclusively with a random name, fsynced, renamed, and the directory fsynced. **The backup** is written exclusively to the root-only directory `/var/lib/jarvise/deploy/gateway-bak` (0700) as `config.yaml.bak-<UTC>-<random>`, newest 10 kept, never in the gateway tree. If the publish (also after the rename), the `hermes` up, its settle or a stop signal fails the step, the exact prior bytes, mode and owner are restored, or the file is removed when there was none; a failed restore names the backup to copy back by hand.

**No automatic rollback after a later failure** (owner Q1): if a later target or the final check fails, the gateway keeps the new file and the deploy is red. Roll back by hand (below).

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

2. Bind-mounted files (gateway config, plugins, `config/hermes`, entrypoint scripts): an image retag does not undo them. **Gateway config (manual, owner Q1):** pick the backup from before the bad deploy, `ls -l /var/lib/jarvise/deploy/gateway-bak/` (root only; names `config.yaml.bak-<UTC>-<random>`, newest 10 kept), then `install -m 0600 -o <HERMES_UID> -g <HERMES_GID> /var/lib/jarvise/deploy/gateway-bak/<file> /opt/jarvise/data/hermes/gateway/config.yaml` (check first that no path component under `data/hermes/gateway` is a symlink), then recreate `hermes` by name with the command above minus the override file, and check it turns `healthy`. For a file from git, do not move the checkout: `git -C /opt/jarvise show <previous-sha>:<path>` into a file outside the repo, compare, then put it in place by hand (owner OK) and recreate the service by name with the command above minus the override file. The next deploy puts the repo version back.

3. Verify: `docker inspect --format '{{.State.Health.Status}} {{.Image}}' <container>` shows `healthy` and the old image id. The next deploy refuses a container created from that override file (owner cutover check), so remove the override and recreate from the repo compose when the fix lands.

## Topology changes are a manual migration

The step recreates the existing Hermes targets with `--no-deps`. It does not migrate anything else. Adding, removing or renaming a Hermes-profile service, changing a named volume or a network definition, or moving a service between profiles is done by hand outside the windows, with owner OK, under the deploy lock, before the deploy that needs it: create or remove the network or volume, then start or stop the service by name with the named commands in [hermes-stage-a.md](hermes-stage-a.md). Compose does not recreate a container for a changed top-level network or volume definition, and this step does not detect it.

## Left unchanged

LearningYard containers are not selected and not named. No `.env` value is read into the log and no `.env` line is written. Live trading stays off. The manual named rebuild and cutover steps in [hermes-stage-a.md](hermes-stage-a.md) stay valid.
