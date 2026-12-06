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
7. Live pending requests are listed. Expired pending requests are cancelled by the apply. A live one needs `--cancel-pending`. The same flag cancels live web commands that are still `pending` and not expired. A `confirmed` row is not cancelled and does not block: a finished command already wrote, and a command still running is refused inside its own write if the reset commits first, including when that command was created after the cutover time. Without the flag a live pending web command exits 1 with `web_commands_pending`.
8. The reason is at least 10 characters (`JARVISE_PARTNER_RESET_REASON_MIN_CHARS`).

`--retire-default` adds every active non-admin partner who has no `partner_web_account` row. Dry-run prints the resolved names. Explicit `--retire` rows are merged with that list.

A retired partner is renamed to `<name>-closed` (`JARVISE_PARTNER_RETIRE_NAME_SUFFIX`). The base name is shortened to fit `JARVISE_PARTNER_RETIRE_NAME_MAX_LEN` (default 24). If that name is taken, the command appends a short piece of the partner id. Telegram id and invite hash are cleared. A partner with a web account cannot be retired. `partner.name` is the live name. Pending web-command rows are cancelled with `--cancel-pending` (reason `epoch_reset:<reset_id>`) and listed on the dry-run. A `confirmed` row stays as it is. A stored command is refused with `stale_epoch` when it was created before the cutover, or when the epoch changes between the tap and the write. Owner chat `p` commands, and a stored command created after the reset has committed, are unchanged. Finished web-command rows stay as history and keep their old command text.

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

Read `confirm_phrase`. The text preview prints that line, the NAV seed, and one line per resolved retire target (id, current name, resulting name), including every name `--retire-default` selected:

```text
RESET PARTNER LEDGER fresh-2026-12-06 1000 RETIRE 3
nav_seed=1.00
retire pt_9447212ea5a94fc1 ToTo ToTo-closed
```

The amount is the sum of the seed USDT values. `RETIRE` is how many partners will be closed. `--confirm` is the first line only. `nav_seed` and the `retire` lines are display, not part of the phrase. JSON includes `confirm_phrase`, `nav_seed`, and `retires`.

Exit 0 means the preview is acceptable. Exit 1 is a refusal. Exit 2 is bad input or a schema mismatch. Exit 3 means this reset id was already applied with the same inputs.

## Apply

Run the same arguments plus `--apply`, `--reason`, and `--confirm` set to the dry-run phrase. The command first checks the phrase and the reason, then takes a SQLite online backup, then reads the account once more and writes in one transaction. Event times and the minimum-interval check use a fresh clock taken after that backup, not the clock from the start of the command. When `--cutover-at` is omitted, the cutover is that apply-time clock. A wrong phrase or a short reason does not create that backup.

The backup match fingerprints ledger tables only (`partner`, `partner_event`, `partner_request`, `partner_payout_fx`, `partner_usdt_carry`, `partner_epoch*`). Each fingerprint is a sha256 of the rows in rowid order, so an update with no new row is a mismatch. `owner_decision_log`, web session tables, and `partner_kyc*` are not part of the match. A web login between the backup and the lock does not fail the match.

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
5. The epoch stores `cutover_event_id` (the last `partner_event` id at cutover, or NULL when there was none). Readers resolve the floor from that id, and use the stored rowid only when the id is absent. A vacuum that renumbers implicit rowids still finds the same event when the id is stored.

## Settings

Each value is an environment variable, read when the command runs.

| Variable | Default | Bounds |
| --- | --- | --- |
| `JARVISE_PARTNER_RESET_NAV_SEED` | 1.00 | 0.01–100, refuse outside |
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

`JARVISE_PARTNER_RESET_NAV_SEED` is not clamped. An unparsable value, or a value outside 0.01–100, exits 2 with `bad_nav_seed` and writes nothing. The other settings in this table still fall back or clamp. A seed uses this NAV for every partner's units, so a typo must stop the command.

## Cutover time

`--cutover-at` is epoch milliseconds. Omit it to use the apply-time clock. The command refuses a value later than that clock (`cutover_in_future`) and, when an epoch already exists, a value earlier than that epoch's cutover (`cutover_before_epoch`). A value equal to the latest cutover is accepted. This flag is not an environment setting.

## KYC and a seed deposit

A seed appends a `deposit` event, including a seed of 0. `deposit_kyc_required` treats any deposit event as proof the partner has deposited, so that partner is exempt from the first-deposit KYC gate afterwards. `--allow-no-kyc` (or `JARVISE_PARTNER_RESET_ALLOW_NO_KYC`) is what lets a partner with no saved KYC and no prior deposit receive that seed. The exemption is permanent for that partner: later deposits do not ask for first-deposit KYC again. Use the flag only when that permanent exemption is what you want.

Names ending in the retire suffix should stay reserved for retired rows. `partner.name` is already unique, so an exact reuse is refused.

## Username note

A parallel username change should treat a name that ends with the retire suffix as reserved for new usernames. Existing rows already block an exact reuse through `partner.name`.
