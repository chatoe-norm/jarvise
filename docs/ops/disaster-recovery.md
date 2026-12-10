# Disaster recovery — Jarvise VPS

**Scope:** `/opt/jarvise` on Hostinger KVM `srv1811101` (Tailscale `100.89.171.36`, public `76.13.218.48`). Co-tenant LearningYard is out of scope and must never be touched by these scripts. Former host `srv1269762` (T4Trip) is also out of scope.

## Objectives

| Item | Target | Why |
|------|--------|-----|
| RPO (data loss) | ≤ 24 h | Nightly backup; paper fills at most every 4 h, live orders are also recorded on the venue |
| RTO (time to serve) | ≤ 60 min | Scripts restore SQLite + volumes; redeploy from `main` rebuilds images |
| Safety after restore | Kill-switch engaged until reviewed | A SQLite or Redis restore engages the kill switch before any writer starts; the owner clears it on Ops after a written review |

## What is backed up

[`infra/backup/backup.sh`](../../infra/backup/backup.sh) writes `/opt/jarvise/backups/YYYY-MM-DD/`:

| Artifact | Source | Method |
|----------|--------|--------|
| `jarvise.db.gz` | `data/analytics/jarvise.db` (market data, paper ledger, approvals, live_orders, LLM reviews) | SQLite online `.backup` + `PRAGMA integrity_check`; works under WAL, no downtime |
| `qdrant.tgz` | `jarvise_qdrant` volume (doctrine RAG) | Container stopped ~seconds, tar of storage |
| `redis.tgz` | `jarvise_redis` volume (kill-switch, job status) | `BGSAVE` then tar |
| `hermes-digests.tgz`, `sources.tgz` | `data/hermes/digests` and `data/hermes/adapter` (not `data/hermes/gateway` and not any `.env`), `data/analytics/sources` | tar |
| `tactics.tgz` | `data/openclaw/exports/tactics` (RAG input; not gateway state). Omitted when that directory is absent | tar |
| `SHA256SUMS`, `MANIFEST` | — | checksums, git SHA, host, UTC time |

Retention: newest 14 days locally (`JARVISE_BACKUP_KEEP`). Off-box copy via `rsync` to `JARVISE_BACKUP_DEST` when set in `/opt/jarvise/.env` (set it to a host or mount the VPS can reach; the Hostinger weekly snapshot is a second layer, not a substitute).

Secrets (`.env`, `secrets/`) are **not** in the archive by design — restore them from the owner's password manager.

## Schedule (root crontab on the VPS)

```bash
# Nightly 03:15 UTC (10:15 Asia/Bangkok)
15 3 * * * cd /opt/jarvise && bash infra/backup/backup.sh >> /var/log/jarvise-backup.log 2>&1
# Weekly retention prune of unbounded market tables (Sunday 03:45 UTC)
45 3 * * 0 cd /opt/jarvise && docker compose -f docker-compose.yml -f docker-compose.prod.yml exec -T jobs jarvise db prune --older-than 180d --json >> /var/log/jarvise-prune.log 2>&1
```

Verify a backup any time without touching the stack:

```bash
bash infra/backup/restore.sh --from /opt/jarvise/backups/$(date -u +%F) --verify
```

## Restore procedures

### A. Corrupt or lost SQLite only

```bash
cd /opt/jarvise
bash infra/backup/restore.sh --from backups/2026-10-03 --sqlite
```

It runs these steps in order:

1. For every requested component it requires the archive (`jarvise.db.gz`, `redis.tgz`, `qdrant.tgz`, `hermes-digests.tgz`, legacy `openclaw.tgz`, or `tactics.tgz`) to be in the backup directory, listed in `SHA256SUMS`, and to pass `sha256sum --strict` (a malformed manifest line fails). The listed name is the full filename after the hash and optional `*`, so an entry named `redis.tgz extra.bak` does not satisfy `redis.tgz`. Each requested tarball (`redis.tgz`, `qdrant.tgz`, `hermes-digests.tgz`, legacy `openclaw.tgz`, or `tactics.tgz`) must extract cleanly and contain at least one member (`backup.sh` writes `.` for Redis and Qdrant, `data/hermes/digests` plus `data/hermes/adapter` for Hermes, and `data/openclaw/exports/tactics` for tactic exports; the `.` entry counts, and a zero-member archive is refused). Gzip that is not a tar and a truncated archive are refused the same way on GNU tar and bsdtar; `jarvise.db.gz` is checked with SQLite `integrity_check`. A missing archive, a name absent from the manifest, a bad or malformed checksum, or a corrupt tarball exits 2 before anything is stopped, the Redis volume is touched, or a file is replaced. A SQLite-only manifest with `--redis` or `--all` is refused. `--all` includes `hermes-digests.tgz`, legacy `openclaw.tgz`, and `tactics.tgz` only when `SHA256SUMS` lists that name; an unlisted name is skipped with a log line, and a listed name is required and verified. Explicit `--hermes-digests`, `--openclaw`, and `--tactics` stay strict. `--verify` alone still only checks the manifest and, when `jarvise.db.gz` is present, SQLite integrity.
2. It refuses while `.env` has live trading on (`JARVISE_LIVE_TRADING=true`, or `1`, `yes`, `on`). A trailing ` # comment` on an unquoted value is ignored, and the same `#` outside quotes is ignored after a quoted value, so `true # comment` and `"true"  # c` still refuse. It also refuses when any existing `jobs`, `web`, or `n8n` container has that flag on (running, stopped, or restarting, because `compose start` reuses that container's environment), when the flag cannot be read, or when listing those containers fails. A service with no container is skipped. The numeric `JARVISE_UID`/`JARVISE_GID` check runs only when the restore includes SQLite. These checks run before anything is stopped. A `--qdrant`, `--hermes-digests`, `--tactics`, or legacy `--openclaw` restore alone skips the live-trading checks. `--openclaw` and `--tactics` only extract files into the tree and never start or stop a container.
3. When the restore includes SQLite or Redis, it stops `jobs`, `web`, and `n8n`. When it includes Hermes digests, it runs `docker compose -p jarvise --profile hermes stop hermes-ingest` before any live file is replaced. That stop is not proof: a failure, including `no such service` or `no such container`, does not by itself mean the writer is absent. It then runs `docker ps -a -q` with `label=com.docker.compose.project=jarvise` and `label=com.docker.compose.service=hermes-ingest` (no name glob, so another project's containers are not selected, including one-off containers). A lookup that exits non-zero aborts. An empty list confirms absence, including after a failed stop. A non-empty list continues only when `docker inspect -f '{{.State.Running}}'` prints `false` for every id. An inspect error or any container still running aborts and prints `hermes-ingest could not be confirmed stopped`. A running match, including a one-off, is left for the owner to stop or remove; the script does not stop it. Writers that were already stopped stay stopped. A confirmed absence does not fail the restore. It never starts `hermes-ingest`. After a confirmed stop or confirmed absence, stderr tells the owner to start `hermes-ingest` by name after review, including when a later step fails.
4. It restores each requested component: SQLite (keeps `jarvise.db.pre-restore.<ts>` and, when those files exist, `jarvise.db-wal` and `jarvise.db-shm` with the same `.pre-restore.<ts>` suffix, then removes the live `-wal`/`-shm` and installs the DB owned by `JARVISE_UID:JARVISE_GID`, default `1000:1000`), then Redis, then Qdrant, then Hermes digests (files only), then legacy OpenClaw files, then tactic exports.
5. It engages the kill switch in Redis and reads it back. A PING counts only when it exits 0 and prints `PONG`; each SET only when it exits 0 and prints `OK`; the GET only when it exits 0 and prints `1`. Engagement is after the Redis restore, so the backup's state cannot clear the switch, and after every other requested component.
6. It starts `jobs`, `web`, and `n8n` only after that readback. It does not start `hermes-ingest`. If Qdrant or the Hermes digest archive fails, the writers stay stopped.

If the switch cannot be engaged, the script exits 3 and leaves the writers stopped. Any abort from the writer stop attempt through the kill-switch readback (including an interrupt) also prints `restore aborted after the writers were stopped; do NOT start jobs web n8n until jarvise:kill_switch=1 is set (see docs/ops/disaster-recovery.md)` to stderr. If Redis was stopped by the failed step, run `docker compose start redis` and `docker compose exec -T redis redis-cli SET jarvise:kill_switch 1` before starting the writers. Opening the DB re-applies pending migrations (`PRAGMA user_version`).

A restored DB can be up to 24 h old, so it is missing recent intents and reservations. Venue-side stops persist. Reconcile against the venue (checklist step 5) before clearing the switch.

### B. Full VPS loss (rebuild)

1. Provision Ubuntu 24.04, install Docker + Tailscale, join the tailnet; follow [hostinger-vps.md](../deploy/hostinger-vps.md) §1–3.
2. `git clone` the repo to `/opt/jarvise`; restore `.env` and `secrets/` from the password manager (`JARVISE_LIVE_TRADING=false`).
3. `docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build` (creates empty volumes).
4. Copy the latest backup directory from the off-box target, then:

   ```bash
   bash infra/backup/restore.sh --from /opt/jarvise/backups/<date> --all
   ```

   `--all` restores `hermes-digests.tgz`, legacy `openclaw.tgz`, and `tactics.tgz` only when `SHA256SUMS` lists them. `backup.sh` can omit that archive when the digest and adapter dirs are absent. Explicit `--hermes-digests`, `--openclaw`, and `--tactics` stay strict.

   Writers stay stopped until SQLite, Redis, Qdrant, and the Hermes digest archive have all been restored and the kill-switch readback has succeeded. A failure in a later component does not start them.

5. Reinstall the self-hosted runner (`/opt/actions-runner`) so deploys resume.
6. Re-import n8n workflows from `infra/n8n/workflows/` (they are files, not in the n8n volume unless `redis.tgz`/`jarvise_n8n` were restored).

### C. Qdrant only

`restore.sh --qdrant`, or simply `POST /jobs/rag-refresh` — doctrine is rebuilt from `data/analytics/sources` (allowlisted extracts) in minutes, so the Qdrant archive is convenience, not truth.

## After any restore — smoke checklist

1. `docker compose ... ps` all healthy; `curl -fsS http://$TAILSCALE_IP:8080/healthz`.
2. Ops page: **kill-switch state**. After a `--sqlite`, `--redis` or `--all` restore the script engages the kill switch, so expect it engaged, with a reason that starts `restore from`. A `--qdrant`, `--hermes-digests`, `--tactics`, or legacy `--openclaw` restore alone does not touch it. A Hermes digest restore leaves `hermes-ingest` stopped; start it by name after review. Clear the switch only after the written review; approve is blocked until then.
3. `docker compose exec -T jobs jarvise db status --json` → `user_version` matches `schema_version_expected`, row counts sane.
4. `docker compose exec -T jobs jarvise paper status --json` → ledger equity and positions match the last known state.
5. If live was ever enabled: `jarvise trade reconcile --json` → `open: 0` or fills reconciled against the venue.
6. `POST /jobs/ingest-health` → no stale/gap alerts after the first ingest.
7. Telegram: send a test via `python scripts/telegram_chat_id.py` or wait for the next pending alert.

## Failure modes this covers

| Scenario | Covered by |
|----------|------------|
| Disk corruption of `jarvise.db` | A (nightly, integrity-checked copy) |
| Bad migration / schema drift | A (pre-restore copy kept; repairs re-run on open) |
| Redis volume loss (kill-switch unknown) | Services fail closed; B/`--redis` restores state |
| Qdrant loss | C |
| Whole VPS loss | B + off-box copy |
| Operator error during deploy | `vps-deploy.sh` prints image digests; roll back per [ops.md](../deploy/ops.md) |
