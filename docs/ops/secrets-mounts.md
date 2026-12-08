# Secret file mounts

## Secrets mounts (A05)

Compose bind-mounts credential files per service. File mode does not separate services that share a uid. The mount set does.

| Service | What it mounts |
| --- | --- |
| web | Three read-only files: the read PEM (`binance-ed25519-prv.pem`), `partner_web.key`, and `partner_kyc.key`. Not the `secrets/` directory. |
| jobs | `./secrets` → `/opt/jarvise/secrets` (read-only). This is where the futures trade PEM is visible. |
| worker | `./secrets` → `/opt/jarvise/secrets` (read-only). Same directory mount as jobs. |
| account-snapshot | One read-only file: the read PEM. Not the directory. |
| n8n | No secret files and no repo-root mount. Workflows stay at `./infra/n8n/workflows` → `/workflows` (read-only), plus the `jarvise_n8n` data volume. |

Web host paths are compose-only (not catalog settings): `WEB_READ_KEY_FILE`, `WEB_PARTNER_WEB_KEY_FILE`, `WEB_PARTNER_KYC_KEY_FILE`. Each defaults under `./secrets/` to the file name above. The container path is the env var that service already receives (`BINANCE_API_PRIVATE_KEY_PATH`, `JARVISE_PARTNER_WEB_KEY_PATH`, `JARVISE_PARTNER_KYC_KEY_PATH`). Partner code defaults are `/opt/jarvise/secrets/partner_web.key` and `/opt/jarvise/secrets/partner_kyc.key` when those variables are empty. `resolve_binance_auth` has no path default: an empty `BINANCE_API_PRIVATE_KEY_PATH` means web does not open a PEM. The read-file mount still defaults to `/opt/jarvise/secrets/binance-ed25519-prv.pem`, which is the path to set when web should sign with that PEM.

`JARVISE_PARTNER_WEB_KEY` (inline base64) still overrides the partner web file when it is set. The file mount stays, so the file must exist even when the inline value is used.

Docker creates a **directory** at a bind-mount host path when that path is missing. `docker compose config` does not check this. A missing key file becomes a root-owned directory, and the process then cannot read a key. The three web files, the account-snapshot read PEM, and the jobs trade PEM must already be regular files before `up`.

### Pre-deploy checks

Names only. Do not print file contents or env values.

1. On the host, confirm these paths are regular files, not directories: `secrets/binance-ed25519-prv.pem`, `secrets/partner_web.key`, `secrets/partner_kyc.key`, and the trade PEM named by `BINANCE_TRADE_PRIVATE_KEY_PATH` (default file name `binance-trade-ed25519-prv.pem`).
2. If a web key file is not at the default name, set `WEB_READ_KEY_FILE`, `WEB_PARTNER_WEB_KEY_FILE`, or `WEB_PARTNER_KYC_KEY_FILE` to that host path. The container path stays the existing `*_PATH` variable.
3. Confirm no live n8n workflow reads `/host/jarvise` or `JARVISE_ROOT`. Committed workflows under `infra/n8n/workflows/` do not. A workflow saved only in the n8n volume would.

### Rollback

Revert the merge commit and redeploy that previous revision. This is compose-only. There is no data migration and no ledger change.

## Known follow-ups (not in this PR)

Worker and jobs still share the `secrets/` directory and one uid. Web and jobs still share that uid, so file permissions still do not separate them; the per-file mounts do. A distinct web uid (Option B), plus `read_only` and `user` on n8n, stay open under A05.
