# Account snapshot writer (S4w PR-3)

Status: **implementation only**. A normal deploy does not create or start this service. Turning it on is an owner approval (E1–E9 below). This document does not authorize a VPS `.env` edit, a volume chown, or a container start.

The service writes a read-only account snapshot for a later consumer. It uses the read key, talks to `fapi.binance.com` on `jarvise_net`, and stores files on the named volume `jarvise_account_snapshot`. It has no HTTP port, no Redis, and no database. Jobs mounts the same volume read-only so a later consumer can read it. Hermes, the Hermes side services, web, n8n, OpenClaw, and `worker` do not mount it.

## Two off switches

Both are required before any fetch. Either one leaves the writer idle.

1. **Profile.** The service is in profile `acctsnap` only. `infra/deploy/vps-deploy.sh` runs `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d` with no profile, so a deploy never creates or starts `account-snapshot`.
2. **Flag.** `HERMES_ACCOUNT_SNAPSHOT_WRITER_ON` defaults to `false`. While it is false the process logs `disabled` once and does not call Binance. No status file is written.

## What a deploy does

A deploy recreates `jobs`. That container gains the read-only snapshot mount and `group_add` of `HERMES_ACCOUNT_SNAPSHOT_SHARED_GID` (default `10011`). Jobs `/healthz` is unchanged. The writer status is not on that endpoint.

The same `up -d` does not select profile `acctsnap`. A writer container that was started earlier keeps the image it was created with until it is recreated with the single-service command in E5.

The service sets `entrypoint: []`. The image `ENTRYPOINT` is `/entrypoint.sh`, which exports `REDIS_URL` and `QDRANT_URL`. Skipping that script keeps both names out of the writer process. `JARVISE_PAPER_ONLY=true` still comes from the image `ENV`.

The first jobs start creates `jarvise_account_snapshot` if it is missing. Docker creates that volume root as `root:root`. The writer is not root, so it cannot prepare the directory until E4.

## File group

The writer `fchmod`s its directory to `0750` and writes files as `0640`. It never `chgrp`. New files take the process primary gid.

Compose sets `user` to `JARVISE_UID`:`HERMES_ACCOUNT_SNAPSHOT_SHARED_GID` (defaults `1000:10011`). `ACCOUNT_SNAPSHOT_WRITER_UID` and `ACCOUNT_SNAPSHOT_WRITER_GID` stay `10010` in the catalog. Neither is interpolated, and neither is the process id.

`vps-deploy.sh` chowns `./secrets` to `JARVISE_UID`:`JARVISE_GID` on every deploy (defaults `1000:1000`), then sets directories to `0500` and files to `0400`. Those modes are owner-read (directories also owner-execute). The writer runs as that same uid, so it can read the read-key PEM. The writer's uid owns `./secrets` on the host, trade PEM included (`0400`). Only the mount set keeps the trade key out of the writer. File permissions no longer do. This change does not edit `vps-deploy.sh`.

The writer shares that uid with jobs. A separate uid is not what stops jobs from writing the snapshot. Jobs cannot write because its mount is `:ro` and jobs itself has `cap_drop ALL` and `no-new-privileges`. The directory is mode `0750` with the owner-write bit set, and jobs is that owner. The reader's directory check accepts this layout only because the mount is read-only (`ST_RDONLY` waives owner-write and `os.access(W_OK)`). Group-write, when the reader is in the directory group, and other-write stay refused.

`ACCOUNT_SNAPSHOT_EXPECTED_UID` stays default `10010`. This PR does not change jobs env and does not change that default. When a later PR turns the reader on, `ACCOUNT_SNAPSHOT_EXPECTED_UID` must equal `JARVISE_UID` or the reader reports `bad_owner`. That is a PR-4 gate.

E4 must chown the volume root to `JARVISE_UID` and the shared gid (defaults `1000:10011`). A chown to `10010:10010` or `10010:10011` leaves the directory owned by `ACCOUNT_SNAPSHOT_WRITER_UID`. The writer process is `JARVISE_UID` and cannot prepare that directory.

`Dockerfile.worker` is unchanged. The numeric `user` does not need a passwd entry. There is no root init container in the stack.

## Read key

The production read key is a PEM file. `resolve_binance_auth` reads `BINANCE_API_PRIVATE_KEY_PATH` and does not need a sibling file. The writer mounts that one file read-only. It does not mount `./secrets`, so the trade-key PEM in that directory is not visible to the writer.

Host path: `HERMES_ACCOUNT_SNAPSHOT_READ_KEY_FILE`, default `./secrets/binance-ed25519-prv.pem`. This name is compose-only. It is not a catalog key. Container path: `BINANCE_API_PRIVATE_KEY_PATH`, passed through as `${BINANCE_API_PRIVATE_KEY_PATH:-}`. The documented value is `/opt/jarvise/secrets/binance-ed25519-prv.pem`, which is also the mount target when the variable is unset in the mount spec. Set the variable to the container path before E5 so the process opens the mounted file. The worker image has no `/opt/jarvise` directory. The file bind is what places the PEM there.

The host file must already be a regular file before E4 and before E5. `docker compose config` does not check host paths. If the path is missing, docker compose `up` or `run` (E4) creates a root-owned directory there. `compose run` materialises every bind the service has, including this file. Confirm the host path is a regular file, not a directory, before E4 and again before E5.

## Health

The compose healthcheck is `python -m jarvise_trader_writer.healthcheck`. It reads `writer_status.json` next to the snapshot, except when the process is enabled and its effective uid is 0: that case is `config_invalid` before the file is read, even when the file is a fresh `ok`. A disabled process, including uid 0, is judged only from the file. The check does not use the network, Binance, or the key, and it does not write. On failure it prints one reason code on stderr and exits 1. It does not print the file. Exit 0 prints nothing.

Exit 0 requires a regular non-symlink file of at most 4096 bytes, the allowlisted fields only, `last_attempt_ms` within `HERMES_ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S`, and `last_reason` outside the terminal set. A symlink in any directory component is `symlink`. The age default is 662 seconds (`60 + 2 + 600`: slow interval, jitter rounded up to a second, backoff cap). The catalog range is 62–86400. A timestamp exactly at the limit is healthy. Older than the limit, or in the future, is `stale`. A multi-day ban is stale on purpose.

| Result | Meaning |
| --- | --- |
| exit 0 | Fresh non-terminal status (`ok`, `incomplete`, `writer_failed`, `rate_limited`, `clock_skew`) |
| `config_invalid` | Settings cannot fit a slow cycle, or the process is enabled and its effective uid is 0. Unhealthy even when a leftover status file is fresh. A settings mismatch still publishes a marker whose reason stays `writer_failed`, then stops refreshing the status file. An enabled root process writes nothing, including when a status file is already there. |
| `key_unsafe` | The key is unsafe and the writer has stopped, or a key-audit retry is in progress (timeout, HTTP 5xx, or `-1021`). Unhealthy even when the timestamp is new. A successful retry clears it. |
| `missing` | No status file. This is also the result while the flag is off, because a disabled writer writes nothing. A disabled container whose effective uid is 0 is unchanged: no file is `missing`, and a leftover fresh file is assessed as usual. The writer still logs `disabled` when the flag is off, including uid 0. |
| `stale` | `last_attempt_ms` is outside the age window |
| `bad_path`, `symlink`, `bad_file`, `too_large`, `bad_json`, `bad_document` | The path or the file cannot be trusted |

The flag-off `missing` result is acceptable. Deploy never starts the service while it is dormant. If the container is started with the flag still false, Docker reports it unhealthy.

Read health from `docker compose ps` or the healthcheck log (`docker inspect` `State.Health.Log`). Use the reason code. Do not print the snapshot.

## Approval list

Nothing in this list is done by the deploy. Each step needs an explicit owner approval.

| Step | What | When |
| --- | --- | --- |
| E1 | One-off read-only key audit on the VPS. This PR does not add an audit-only command and does not run one. The startup key audit inside the writer runs only after E2. Also confirm the read-key host path is a regular file, not a directory, before E4 (see Read key). | Before R1 |
| E2 | Set `HERMES_ACCOUNT_SNAPSHOT_WRITER_ON=true` in the VPS `.env`. | R1 |
| E3 | Set `HERMES_ACCOUNT_SNAPSHOT_READER_MODE=shadow`. | R2, later PR |
| E4 | Confirm the read-key host path is a regular file, not a directory. Then chown the volume root to `JARVISE_UID` and the shared gid. Defaults `1000:10011`. See below. | After the volume exists and the host path is a file, before E5 |
| E5 | Confirm the read-key path is still a regular file, not a directory, then start the single service with the command below. After start, inspect the process as described under that command. | R1 |
| E6 | Set `HERMES_ACCOUNT_SNAPSHOT_ALERTS_ON=true`. | R2, later PR |
| E7 | Recreate `jobs` for the read-only mount and `group_add`. A normal deploy of this change does that. The writer stays stopped. | This deploy |
| E8 | Override a catalog default in `.env` only if needed. Names are `HERMES_` plus the catalog key. | Optional |
| E9 | Roll back the flag: set E2 false and recreate with the E5 command, or stop the one service: `docker compose -f docker-compose.yml -f docker-compose.prod.yml stop account-snapshot`. Set E3 and E6 false when those later switches are on. Editing `.env` does not change a running container. | If needed |

E4, from `/opt/jarvise`, after the volume exists, after the host read-key path is a regular file, and before E5. This is not an init container and it is not part of `vps-deploy.sh`.

```text
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile acctsnap run --rm --no-deps --user 0:0 --cap-add CHOWN --entrypoint chown account-snapshot -R 1000:10011 /var/lib/jarvise/account-snapshot
```

`--cap-add CHOWN` is required because the service drops every capability. `--entrypoint chown` replaces the empty service entrypoint for this one-off. The volume mount stays writable for this one-off; the long-running service is unchanged. The target is `JARVISE_UID`:`HERMES_ACCOUNT_SNAPSHOT_SHARED_GID`. The command shows the defaults `1000:10011`. Use the configured values when they differ. Do not chown to `ACCOUNT_SNAPSHOT_WRITER_UID` or `ACCOUNT_SNAPSHOT_WRITER_GID`.

E5 start command, from `/opt/jarvise`. It names one service. A profile flag without the service name is not this step.

```text
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile acctsnap up -d account-snapshot
```

After E5, confirm the running process skipped the image entrypoint:

```text
docker inspect -f '{{.Path}} {{json .Args}}' <writer container>
```

The output must show `python` with `["-m","jarvise_trader_writer.account_snapshot"]` and must not show `/entrypoint.sh`. Do not use `exec env` or `/proc/1/environ` for this check. Those print secret values, and an exec'd process does not see PID 1's exports.

## Settings added for compose

Env names are `HERMES_` plus the key. Existing catalog defaults are unchanged.

| Key | Default | Range | Used as |
| --- | --- | --- | --- |
| `ACCOUNT_SNAPSHOT_WRITER_PIDS_LIMIT` | 128 | 32–1024 | `pids_limit` |
| `ACCOUNT_SNAPSHOT_HEALTH_INTERVAL_S` | 30 | 5–300 | healthcheck interval |
| `ACCOUNT_SNAPSHOT_HEALTH_TIMEOUT_S` | 5 | 1–30 | healthcheck timeout |
| `ACCOUNT_SNAPSHOT_HEALTH_RETRIES` | 3 | 1–10 | healthcheck retries |
| `ACCOUNT_SNAPSHOT_HEALTH_START_PERIOD_S` | 90 | 0–600 | healthcheck start period |
| `ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S` | 662 | 62–86400 | healthcheck age window, also passed into the container |

Uid, shared gid, memory, and cpu were already in the catalog. Compose `user` is `JARVISE_UID` (default 1000) and `HERMES_ACCOUNT_SNAPSHOT_SHARED_GID` (10011). `HERMES_ACCOUNT_SNAPSHOT_WRITER_UID` and `HERMES_ACCOUNT_SNAPSHOT_WRITER_GID` are not interpolated. Memory and cpu are `HERMES_ACCOUNT_SNAPSHOT_WRITER_MEM_MB` (128) and `HERMES_ACCOUNT_SNAPSHOT_WRITER_CPUS` (0.25).

An empty pass-through in the container env keeps the catalog default.

## Networks

`account-snapshot` is on `jarvise_net` only, the same egress path jobs uses for Binance. It does not join `openclaw_net`, `hermes_net`, `hermes_api`, `hermes_ingress`, or `hermes_egress`. It does not join a LearningYard network. This change does not modify LearningYard. The Hermes isolation check is unchanged and still covers the Hermes profile only.
