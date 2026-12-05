# Partner ledger fresh-start reset

This runbook is the operator path for `jarvise assist partner-reset`. The command
cuts the partner ledger at an epoch. Old `partner_event` rows stay. New seeds
and retire closes are appended after that rowid. Deploying the migration does
not reset anyone.

Do this only when the owner has named the reset id, the seed amounts, and who
is retired. Amounts come from the command line at apply time. Nothing in the
program hard-codes a partner id or an amount.

Example ids below are illustrations. Confirm the live rows before you type them.

- Admin `pt_e581908ec213468d`
- ToTo (retire, do not seed) `pt_9447212ea5a94fc1`
- Continuing partners are seeded by id once the owner says which LINE name is which

## When not to run

Asia/Bangkok, do not apply during:

- 08:13–08:21
- minute :18–:26 of hours 00, 04, 08, 12, 16, and 20

Finish Binance transfers that belong to the old ledger before apply. A transfer
whose time is before the cutover is ignored after the reset. A transfer that is
still in flight can land on the wrong side of the cut.

`JARVISE_LIVE_TRADING` stays off. This command does not place orders.

## Preflight

1. `user_version` equals the current `SCHEMA_VERSION`. A mismatch exits 2 and writes nothing.
2. Wallet is flat: no open positions and no resting orders. The command reads the same account value as `p init`.
3. No payout is `due`, and no USDT carry is outstanding.
4. Every partner with units greater than 0 is either in `--seed` or in `--retire`.
5. A seed target is active. If they have a web account, its approval is `approved`.
6. A retire target is not admin, not already closed, not also seeded, has no web account, and has no due payout.
7. Live pending requests are listed. Expired pending requests are cancelled by the apply. A live one needs `--cancel-pending`.
8. The reason is at least 10 characters (`JARVISE_PARTNER_RESET_REASON_MIN_CHARS`).

`--retire-default` adds every active non-admin partner who has no `partner_web_account` row. Dry-run prints the resolved names. Explicit `--retire` rows are merged with that list.

A retired partner is renamed to `<name>-closed` (`JARVISE_PARTNER_RETIRE_NAME_SUFFIX`). The base name is shortened to fit `JARVISE_PARTNER_RETIRE_NAME_MAX_LEN` (default 24). If that name is taken, the command appends a short piece of the partner id. Telegram id and invite hash are cleared. `partner_web_commands` keeps the old command text; those rows are history, and a partner with a web account cannot be retired. `partner.name` is the live name.

## Dry-run

Dry-run is the default. It opens the database read-only, writes nothing, and does not create a backup.

```bash
jarvise assist partner-reset \
  --db /opt/jarvise/data/analytics/jarvise.db \
  --reset-id fresh-2026-12-06 \
  --seed pt_e581908ec213468d=1000 \
  --retire pt_9447212ea5a94fc1 \
  --retire-default \
  --json
```

Read `confirm_phrase`. It looks like:

```text
RESET PARTNER LEDGER fresh-2026-12-06 1000 RETIRE 3
```

The amount is the sum of the seed USDT values. `RETIRE` is how many partners will be closed. Copy the line exactly.

Exit 0 means the preview is acceptable. Exit 1 is a refusal. Exit 2 is bad input or a schema mismatch. Exit 3 means this reset id was already applied with the same inputs.

## Apply

Run the same arguments plus `--apply`, `--reason`, and `--confirm` set to the dry-run phrase. The command first checks the phrase and the reason, then takes a SQLite online backup, then writes in one transaction. A wrong phrase or a short reason does not create that backup.

```bash
jarvise assist partner-reset \
  --db /opt/jarvise/data/analytics/jarvise.db \
  --reset-id fresh-2026-12-06 \
  --seed pt_e581908ec213468d=1000 \
  --retire pt_9447212ea5a94fc1 \
  --retire-default \
  --reason "owner approved fresh start" \
  --confirm "RESET PARTNER LEDGER fresh-2026-12-06 1000 RETIRE 3" \
  --apply \
  --json
```

The backup file is `<db dir>/backups/partner-reset-<reset_id>-<timestamp>.db` unless `--backup-dir` or `JARVISE_PARTNER_RESET_BACKUP_DIR` is set. Apply refuses a backup older than 30 minutes (`JARVISE_PARTNER_RESET_BACKUP_MAX_AGE_MIN`).

On success the JSON has `verify_ok: true`. Repeating the same command exits 3 and does not write again. The same reset id with different inputs exits 1 (`reset_id_conflict`). Another reset id inside 24 hours exits 1 (`reset_too_soon`).

## Verify

- `partner_epoch` has one row for this `reset_id`, and `cutover_event_rowid` is below the new seed and retire events.
- Seeded partners are active, with units equal to the seed at the reset NAV (default 1).
- Retired partners are `closed`, units 0, cost 0, telegram cleared, name ending in the retire suffix.
- No new due payout, THB-awaiting row, or carry row.
- The partner audit no longer lists the pre-cutover transfers as findings. They are `pre_init_ignored`.
- `partner_kyc*` and web-account rows are unchanged.

## Rollback

There is no logical undo. If apply fails, the transaction rolls back and the ledger is untouched.

If apply committed and the result is wrong:

1. Stop jobs and web so nothing else writes the ledger.
2. Move the live database aside, including its `-wal` and `-shm` files.
3. Copy the backup file from the epoch row's `backup_path` into place. Check `backup_sha256` first.
4. Start jobs and web from the restored file.
5. Do not `VACUUM` the ledger. Vacuum can renumber rowids.

## Settings

Each value is an environment variable, read when the command runs.

| Variable | Default | Bounds |
| --- | --- | --- |
| `JARVISE_PARTNER_RESET_NAV_SEED` | 1.00 | 0.01–100 |
| `JARVISE_PARTNER_RESET_TOLERANCE_USDT` | 1.00 | 0–50 |
| `JARVISE_PARTNER_RESET_BACKUP_MAX_AGE_MIN` | 30 | 1–1440 |
| `JARVISE_PARTNER_RESET_MIN_INTERVAL_HOURS` | 24 | 1–720 |
| `JARVISE_PARTNER_RESET_REQUIRE_FLAT` | true | true/false |
| `JARVISE_PARTNER_RESET_RESTART_JOIN_CLOCK` | true | true/false |
| `JARVISE_PARTNER_RESET_ALLOW_NO_KYC` | false | true/false |
| `JARVISE_PARTNER_RESET_BACKUP_DIR` | `<db dir>/backups` | absolute path |
| `JARVISE_PARTNER_RESET_REASON_MIN_CHARS` | 10 | 1–200 |
| `JARVISE_PARTNER_RETIRE_NAME_SUFFIX` | `-closed` | charset of a partner name |
| `JARVISE_PARTNER_RETIRE_NAME_MAX_LEN` | 24 | 8–64 |

The values used for an apply are stored on `partner_epoch.settings_json`.

Names ending in the retire suffix should stay reserved for retired rows. `partner.name` is already unique, so an exact reuse is refused.

## Username note

A parallel username change should treat a name that ends with the retire suffix as reserved for new usernames. Existing rows already block an exact reuse through `partner.name`.
