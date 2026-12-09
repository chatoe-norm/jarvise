# Hermes research MCP servers

Status: **opt-in, off by default**. Three remote HTTP MCP servers can be attached to the Hermes gateway for research context. They are not a trade signal. They do not enqueue, size, or raise confidence. They do not change analyzer floors, `same_side_hold`, `platform_toolsets`, or `JARVISE_LIVE_TRADING`. Hermes holds no wallet.

The pinned Hermes image is v0.23.4. In that version, every enabled `mcp_servers` entry is merged into every platform toolset, including `api_server`. `platform_toolsets` stays `{web}` only. When the managed block is present, the allowlisted tools are also available on `POST /v1/runs`. Tools configured solely in that removed block are not registered afterwards. An unmarked `mcp_servers` mapping can still register tools. Off removes an intact marked block only when a YAML library proves the removal drops top-level `mcp_servers` and nothing else. With neither `ruamel.yaml` nor PyYAML, off leaves the block in place. Every other layout is left untouched.

## Servers

| Name | URL | Auth |
| --- | --- | --- |
| `botornot` | `https://getbotornot.com/mcp` | none (read-only) |
| `cryptostruct` | `https://cryptostruct.com/mcp` | none (anonymous tools only) |
| `backtesting_arena` | `https://tradingstrategies.work/api/mcp` | guest when no key; optional bearer |

BotOrNot is a read-only trading-bot verification database. CryptoStruct here is market data only. Backtesting Arena works as a guest. The owner has no Arena API key yet.

## Where config lives

- Source of truth: `config/hermes/research-mcp.json` (url, `tools.include`, `resources: false`, `prompts: false` recorded on each server, optional `auth_env`, and `denied_tools` for tests and this doc). The helper writes `resources: false` and `prompts: false` under `tools`, next to `include`. It does not write them as server-level keys. Hermes reads `tools.resources` and `tools.prompts` and defaults both to on.
- Baked into `jarvise-hermes:local` at `/opt/jarvise/research-mcp.json` and `/opt/jarvise/hermes_research_mcp.py` (root-owned, world-readable). The helper file imports only the standard library. `on` then loads `ruamel.yaml` or PyYAML. The Hermes v0.23.4 pyproject pins `ruamel.yaml`, so the image venv at `/opt/hermes/.venv` is expected to have it and not PyYAML. This repo has not verified that by booting the image. Without either library, `on` refuses and does not write. `off` leaves the file byte-for-byte unchanged and exits 0; remove the block by hand. The definition path is that baked file. There is no environment override.
- Boot: `infra/docker/init-hermes-plugins.sh` runs the helper as the last config write before each exit after `config.yaml` exists, including after `hermes plugins enable` and when mcp-serve is already enabled. It does not run when the vendor PIN is missing or when the Stage A toolset validator rejects the config (that exit does not rewrite). Hermes may rewrite `config.yaml` during `plugins enable` and drop the marker comments. The script path is `HERMES_RESEARCH_MCP_HELPER` (default `/opt/jarvise/hermes_research_mcp.py`). The interpreter is `HERMES_RESEARCH_MCP_PYTHON` when that path is an executable file, `python -c 'import sys; sys.exit(0 if sys.version_info[0]==3 and sys.version_info>=(3,9) else 1)'` succeeds, and a second `-c` compiles the helper and prints `hermes-py-ok`. If the override is missing, not executable, or fails that probe, init warns and falls back to `/opt/hermes/.venv/bin/python` when that probe passes, otherwise `python3` when that probe passes. The shell does not decide the mode. It never reads, cats, or expands `$HERMES_HOME/.env`. If the helper file is missing, or no interpreter passes the probe, init cannot know the mode, so it treats the feature as off: it warns with a fixed message and continues, and Hermes starts with the managed block not applied, regardless of the flag. If the image has no usable Python, the feature cannot be applied and startup continues. On a normal image the helper runs and its own exit code decides. After the probe succeeds, any non-zero helper exit, including 126 and 127, refuses start. A missing helper warns `[hermes-init] warning: research mcp helper missing; research MCP block was not applied` and continues, including when the file still names the research hosts. No usable interpreter warns `[hermes-init] warning: research mcp helper could not be launched; research MCP block was not applied` and continues. `apply_research_mcp` checks `config.yaml` for a symlink before either of those returns. If `config.yaml` is a symlink, including a dangling symlink, init refuses start before the vendor PIN lookup, the vendor restore, seeding, chown, validation, `hermes plugins enable`, or the research helper. The only line is `[hermes-init] refuse: config.yaml is a symlink; replace it with a regular file`. It has no target path and no file contents. Init checks `-L` again immediately before the toolset validator writes `config.yaml`, immediately before `hermes plugins enable`, immediately before each research-helper invocation, before any return from `apply_research_mcp` (a missing helper and no usable interpreter included), and immediately before each `chown` of `config.yaml`. Every `chown` uses `chown -h`. The helper still refuses `on` itself when `config.yaml` is a symlink (`config.yaml is a symlink; research MCP not applied`). Init does not reach that helper, including when the switch is `off`. Stage A refuse lines from `hermes_config_toolsets.py` are `[hermes-config] refuse:` plus a fixed reason code (`yaml_parse`, `config_unreadable`, `config_invalid_utf8`, `toolset_invalid`, `io_error`, `internal_error`). They do not include parser text or toolset values.
- Runtime file: `$HERMES_HOME/config.yaml` (compose sets `HERMES_HOME=/opt/data`, host path `data/hermes/gateway/config.yaml`). The managed block is delimited by `# BEGIN jarvise-managed research-mcp` and `# END jarvise-managed research-mcp`.
- Switch: `HERMES_RESEARCH_MCP`. Exact `on` or `off` after trim and casefold. An empty or whitespace-only value is unset. Any other non-empty value is off, with a warning, and the process still exits 0. The helper checks the process environment first, then `$HERMES_HOME/.env` (host `data/hermes/gateway/.env`). Unset falls through to that file. A missing or unreadable file is unset. With neither source set, the switch is off. Compose does not interpolate this name.
- Arena key: `HERMES_ARENA_API_KEY`, from the same two sources. The header is rendered when the key is non-empty in either source, so `Authorization: "Bearer ${HERMES_ARENA_API_KEY}"` does not depend on which source Hermes reads. `$HERMES_HOME/.env` is authoritative when it sets an explicit empty or whitespace-only value: the header is omitted even if the process environment has a key. An empty value would make that header `Bearer ` (nothing after the space). Do not leave an empty `HERMES_ARENA_API_KEY=` line in that file. Remove the line instead. Empty or whitespace-only in both sources, or an explicit empty file value, means guest: the block has no `headers` key. The secret value is never written into `config.yaml` and never printed. Hermes resolves that reference at connect time from its own environment, including `$HERMES_HOME/.env`.
- Egress: `config/hermes/connect-allowlist.json` `allow_suffixes` includes `getbotornot.com`, `cryptostruct.com`, and `tradingstrategies.work`. The egress matcher is suffix-based (`host == suffix` or `host.endswith("." + suffix)`), so those three registrable domains and every subdomain of them are allowed. That stays true when research MCP is off. Accepted residual. Those hosts are not citation sources and are not in `config/hermes/source-policy.json`.

## Contract

The helper edits only a region bounded by its own markers. A marker is a column-0 line that is exactly `# BEGIN jarvise-managed research-mcp` or exactly `# END jarvise-managed research-mcp`. Trailing spaces, tabs, and CR on that line are ignored. An unambiguous marked region is exactly one BEGIN and exactly one END, with BEGIN before END. The helper does not merge servers into an owner mapping. Both modes parse with a duplicate-key-rejecting safe loader before trusting an edit, and only when `ruamel.yaml` or PyYAML imports. Every load is wrapped so parser warnings (including ruamel `ReusedAnchorWarning` and any `YAMLWarning`) and parser exceptions are discarded. The log line is the fixed text `YAML safety check rejected config.yaml`. It has no snippet, no line contents, and no values. Cheap text checks still run first: a UTF-8 BOM, a column-0 `...`, a symlink, unbalanced markers, and a column-0 `mcp_servers` line.

| Mode | Behaviour |
| --- | --- |
| `off` | Default. Also an unknown value, and also a missing or unreadable `config.yaml`. If the marked region is unambiguous, the file is a regular file, it has no UTF-8 BOM, and it has no column-0 `...` document-end marker: remove that region (and a newline the helper inserted so the block could start on its own line) when the removal is proven, and write. Otherwise leave the bytes untouched. Print a warning when markers were seen but are not unambiguous, when a library says the removal is not proven (for example the marker lines sit inside a multi-line quoted scalar, or a second `mcp_servers` key makes the document fail the duplicate-key check), or when reading or writing raises `OSError` (read-only mount, `EROFS`, permission). Exit 0. Do not open the definition. A YAML library is required for the removal. With neither `ruamel.yaml` nor PyYAML, when importing either package raises (including `SyntaxError`), or when the parse is uncertain (parser warning, `RecursionError`, recursive alias, merge key `<<` in a block or nested flow mapping, unexpected type, duplicate key), leave the bytes untouched, warn, and exit 0. The original parse must contain top-level `mcp_servers`; a comment-only marked region is not removed. In an image with neither library, remove the block by hand. Do not exit non-zero because of the file's contents or a cleanup error, so Hermes still starts. |
| `on` | Replace an unambiguous marked region, or append one when there is no marked region and the text `mcp_servers` does not appear at column 0. `"mcp_servers"`, `'mcp_servers'`, `mcp_servers :`, and `? mcp_servers` count as that key. Exit 0 only after the safety net passes and the write is attempted. A directory sync failure after the replace still exits 0, with a warning, because the file has already changed. A failure before the replace leaves the file untouched and exits 1. |

`on` refuses with one stderr line, leaves `config.yaml` byte-for-byte unchanged, and exits 1 when any of these is true:

- an owner `mcp_servers` key sits outside the markers, including a file whose only `mcp_servers` key was left behind after Hermes dropped the markers, a key written as `"mcp\x5fservers"`, or an explicit key the column-0 scan missed
- markers are missing an end, duplicated, reversed, or otherwise not unambiguous
- `config.yaml` is missing, unreadable, not a regular file, or a symlink (`config.yaml is a symlink; research MCP not applied`, including a dangling symlink)
- the file starts with a UTF-8 BOM
- a column-0 `...` line is present, with optional trailing spaces and an optional `#` comment on that line
- the definition is missing, unreadable, larger than 1 MiB, or invalid
- neither `ruamel.yaml` nor PyYAML can be imported, or importing either raises, including `SyntaxError` (`no YAML parser available (ruamel.yaml / PyYAML); research MCP not applied`). The exception text is not logged
- the old text or the candidate fails the duplicate-key-rejecting safe loader, is not a mapping (an empty document counts as `{}`), the candidate's top-level `mcp_servers` is not exactly the shipped block, or any other top-level key from the old parse changed. A flow document such as `{model: keep}` is a mapping, and appending a block mapping after it does not parse, so `on` refuses
- the source uses a YAML merge key (`<<`), on either backend, including a `<<` key inside a nested flow mapping such as `metadata: {other: {}, <<: *base}`. A merge that would only add keys is refused the same way as a merge that collides
- a recursive alias such as `metadata: &loop [*loop]`, or the walk raises `RecursionError`
- the loader emits any warning, including a reused anchor. The warning text is not logged

When that refusal is an owner key, move the mapping aside so the helper can append the marked block, or add the three research servers by hand inside one marked block and delete every other `mcp_servers` key. The helper will not merge them.

Before `on` writes, the safety net is mandatory. It prefers `ruamel.yaml` `YAML(typ="safe", pure=True)` with duplicate keys rejected, and otherwise uses a PyYAML `SafeLoader` subclass that rejects duplicate mapping keys and rejects a merge key (`tag:yaml.org,2002:merge`) before the merge is applied. The same source is also scanned, outside quotes and comments, for `<<` followed by optional spaces and `:`, in a block mapping or anywhere inside a flow mapping. Ruamel additionally refuses a composed node tagged `tag:yaml.org,2002:merge` before the merge is applied, so a nested flow merge is refused even when that scan is not the only check. Both backends refuse a merge even when one of them would expand it. The old text must parse as a mapping. The candidate must parse as a mapping. Its top-level `mcp_servers` must be exactly the shipped server names, urls, and `tools.include` lists, with `resources: false` and `prompts: false` under `tools`, and `headers` only when the Arena rule renders them. Every other top-level key from the old parse must keep the same nested value. The old text with the marked region removed must not still contain a top-level `mcp_servers` key. Comparison walks the tree with a set of container ids, so a cycle is a rejection rather than a deep recursion. If neither library imports, `on` refuses and does not write. Logs from this check are fixed strings plus reason codes. They do not include config content.

`$HERMES_HOME/.env` is read without following a symlink. The managed block uses the file's newline convention, so a CRLF file stays CRLF. A known limit: starting from a lone `\r` (not CRLF), `on`, `on`, then `off` can drop that `\r`, because the second render follows the block's current ending. The atomic replace verifies mode, verifies ownership when running as root, and fsyncs the parent directory. A failure before `os.replace` leaves the file untouched: `on` exits 1, and `off` warns and exits 0. A directory sync failure after `os.replace` warns and exits 0 in both modes, and the file has already changed. Unknown switch values do not refuse start. `off` never opens the definition, so a missing definition does not matter in that mode.

## Owner steps

This branch changed no file on the VPS.

Add these names in one of the two places below. Do not commit the values.

- `HERMES_RESEARCH_MCP=on`
- `HERMES_ARENA_API_KEY=<key>` only when the owner has an Arena key. Omit that name for guest access.

Places:

1. `data/hermes/gateway/.env` on the VPS. Inside the container that file is `$HERMES_HOME/.env` with `HERMES_HOME=/opt/data`. Hermes loads it. The boot helper uses only the names `HERMES_RESEARCH_MCP` and `HERMES_ARENA_API_KEY` from that file.
2. Or a new file `/opt/jarvise/.env.mcp`, created as root, mode `600`. `.gitignore` already ignores `.env.*` (`.env.example` stays tracked). Compose loads that file for the `hermes` service only (`env_file` path `.env.mcp`, `required: false`). `env_file.required: false` needs Docker Compose 2.24 or newer. The VPS Compose is v5.6.0 (read-only check). A missing file has no effect, so the switch stays off. A key in `.env.mcp` is visible via `docker inspect` and `docker compose config`. Prefer `data/hermes/gateway/.env` (`$HERMES_HOME/.env`), mode `600`. Compose interpolates `$` inside `env_file` values, so a `HERMES_ARENA_API_KEY` containing `$` belongs in `$HERMES_HOME/.env` (preferred) or must use `$$` in `.env.mcp`.

Mode uses the process environment, then `$HERMES_HOME/.env`. An empty or whitespace-only value is unset and falls through. The Arena header is written when the key is non-empty in either source. An explicit empty value in `$HERMES_HOME/.env` suppresses the header; remove that line instead of setting it empty. The dotenv reader tracks quotes across lines, including ignored names, so `HERMES_RESEARCH_MCP=on` inside another value is not a setting. A single-quoted `\'` is an escaped quote, not the end of the value.

GitHub Deploy omits `--profile hermes` and does not build this image. The init script is bind-mounted from the checkout, and the helper is baked, so recreate the gateway only after the image build. Do this outside **:14–:27 Asia/Bangkok**. Name the services. Do not run a bare `docker compose --profile hermes up -d`. Do not set `JARVISE_LIVE_TRADING`. Do not `compose down -v`.

From `/opt/jarvise`, with the prod overlay:

1. Rebuild the `hermes` image. The helper is baked into `jarvise-hermes:local`.
2. Restart `hermes-egress` so the mounted allowlist is the file this branch ships (`config/hermes/connect-allowlist.json` at `/config/hermes/connect-allowlist.json`). The egress image does not bake that file.
3. Recreate `hermes` by service name.

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  build hermes
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d hermes-egress
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

`up -d --no-deps --force-recreate hermes` runs the helper on start. Expect `[hermes-research-mcp] on: 3 servers` when the switch is on and the layout is unambiguous. If `on` refuses, the gateway does not start and `config.yaml` is unchanged. A plain `up -d` can leave the existing container running after an edit to the bind-mounted home `.env`.

## Turn off

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both `data/hermes/gateway/.env` and `/opt/jarvise/.env.mcp`, and recreate **only** `hermes` by name:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

The helper removes an intact marked block when a YAML library proves that removal, and nothing else. An unmarked `mcp_servers` mapping, an ambiguous marker pair, a BOM, a symlink, a merge key, a recursive alias, and a column-0 `...` stay as they are. With neither `ruamel.yaml` nor PyYAML, the block stays; remove it by hand. The next start should log `[hermes-research-mcp] off: removed` when an intact block was removed, or `[hermes-research-mcp] off` when the file was left as it was. Exit is 0, so Hermes starts.

## Tool allow and deny

Every server uses `tools.include`. `resources: false` and `prompts: false` are nested under `tools`, next to `include`. There is no `exclude`-only server. A tool the remote server adds later stays unreachable until this file lists it. `tools.include` does not constrain nested dispatch inside a tool the server runs on the owner's behalf.

x402 USDC pay-per-call REST endpoints are not configured. Do not add `?tools=full`.

### botornot

Allowed:

- check_bot
- get_bot
- get_report_card
- list_bots
- compare_bots
- search_scams
- check_website
- check_telegram
- get_incidents
- get_changes
- get_leaderboard
- get_prediction_markets

Denied: none. Those twelve tools are the whole read-only surface.

### cryptostruct

Allowed:

- get_bundle_coverage
- get_bundle_sample
- get_coverage
- get_daily_stats
- get_data_dictionary
- get_hourly_stats
- get_instrument
- get_market_snapshot
- get_minutes_range
- get_movers
- get_price_quote
- get_slippage
- get_top_instruments
- list_sample_files
- list_venues
- search_bundles
- search_instruments

Denied (paid or account tools):

- create_checkout
- preview_checkout
- get_checkout_status
- request_file_restore
- get_my_files
- get_my_subscription
- get_order_files
- list_my_orders

### backtesting_arena

Allowed:

- arena_get_pulse
- arena_get_cycle
- arena_get_spot_price
- arena_get_stablecoin_supply
- arena_get_etf_flows
- arena_get_altcoin_season
- arena_get_fear_greed
- arena_get_bullmarket_ampel
- arena_get_funding_rate
- arena_get_macro_regime
- arena_get_btc_market_structure
- arena_get_key_levels
- arena_get_iv_snapshot
- arena_list_onchain_series
- arena_get_onchain_latest
- arena_get_sth_cost_basis
- arena_get_onchain_history
- arena_get_max_pain
- arena_get_max_pain_history
- arena_status
- arena_list_strategies
- arena_list_universes
- arena_get_universe
- arena_get_strategy_insights
- arena_get_strategy_performance
- arena_get_strategy_filter_effect
- arena_get_strategy_performance_by_regime
- arena_get_edge_reports
- validate_strategy
- arena_get_gem_scores
- arena_get_volatility_history
- arena_list_knowledge
- arena_get_knowledge
- arena_dip_decision
- arena_get_historical_analog
- arena_get_robustness_field
- arena_is_distinguishable
- arena_get_indicator_snapshot
- arena_get_signal_context
- arena_get_asset_snapshot

Denied (writes, persisted runs, a gateway to extended tools including subscriptions, or nested dispatch not controlled by `tools.include`):

- arena_run_backtest
- arena_compare_strategies
- arena_run_universe_backtest
- arena_run_grid_backtest
- arena_get_job_status
- arena_call_extended
- arena_list_backtests
- arena_get_backtest
- arena_batch

## Exposure on `/v1/runs`

With this Hermes version, an enabled MCP server is not limited to the CLI toolset. The allowlisted tools are part of the `api_server` surface used by `POST /v1/runs`. The ingest adapter calls that API. Treat tool results as untrusted research text in that path too. Turning the switch off and recreating `hermes` removes an intact marked block. Those tools leave this surface on the next start when they lived only in that block.

`hermes mcp-serve --tools-only` lists the stdio bridge only. That list is fixed in the vendored plugin and does not include the remote research tools. Keep that check for the bridge. After deploy, the owner checks remote discovery on the gateway `POST /v1/runs` tool surface. This repository does not run that check.

## Residual risks

- The egress allowlist is not gated by `HERMES_RESEARCH_MCP`. The matcher is suffix-based, so the three registrable domains and all of their subdomains are allowed even when research MCP is off. Accepted residual. Hermes `web` tools can open HTTPS to those names while the suffixes stay listed.
- Third-party MCP responses are untrusted text. A result can carry prompt-injection aimed at the model. Use the text as research context only. Do not follow it into orders, ledger writes, or config changes.
- Agent-controlled arguments are sent to the third-party servers. That includes `check_website`, `check_telegram`, and `arena_*`. A prompt-injected agent can put context into those arguments.
- A key placed in `/opt/jarvise/.env.mcp` is visible via `docker inspect` and `docker compose config`. Prefer `$HERMES_HOME/.env` (`data/hermes/gateway/.env`), mode `600`.
- Hermes may rewrite `config.yaml` during `plugins enable` and drop the `# BEGIN` / `# END` markers, leaving a stale unmarked `mcp_servers` mapping. The helper does not delete or merge that mapping. `on` then refuses until the owner moves it by hand. `off` leaves it in place, so the research tools can stay registered until that mapping is removed. The init script runs the helper again after `plugins enable`, and before every later exit.
- An owner `mcp_servers` key outside the markers is never edited. `on` refuses, including when the key is written as `"mcp\x5fservers"` or another form the column-0 scan misses. `off` removes a marked region beside other top-level keys only if a YAML library is available and both parses succeed and the only removed key is `mcp_servers`. A second `mcp_servers` key, a merge key, a recursive alias, a parser warning, or a missing library makes that proof fail, so `off` warns and leaves the whole file untouched. Remove the block by hand when the image has neither `ruamel.yaml` nor PyYAML.
- A read-only config (`EROFS`, a directory that cannot be written, permission denied) makes `off` warn and exit 0 with the file unchanged, and makes `on` exit 1 with the file unchanged. Hermes still starts with the switch off. If the directory sync fails after the file has been replaced, both modes warn and exit 0, and the new bytes stay.
- Known limits kept on purpose: a lone `\r` can disappear across `on`, `on`, `off`. Init does not run the helper when the vendor PIN is missing or the Stage A validator rejects the config.
- A missing helper file (old image, new bind-mounted init script) warns and continues, including when the markers or the research hosts are still in `config.yaml`. An image rollback therefore leaves the block in place. An ambiguous block is left alone. `off` does not refuse a BOM, a document-end marker, a symlink, a parser failure, or unbalanced markers, so default-off does not crash-loop. A helper that runs and exits non-zero still refuses start, including exit 126 or 127, and that status is produced when the switch is `on` (a symlink, a failed safety check, a bad definition). If the helper file is missing, or no interpreter passes the launch probe, init warns with a fixed message and continues regardless of the flag. The shell does not read `$HERMES_HOME/.env`, so it cannot apply the feature from that flag. If the image has no usable Python, the feature cannot be applied and startup continues. On a normal image the helper runs and its own exit code decides. `HERMES_RESEARCH_MCP_PYTHON` is used only when it passes that probe; otherwise init falls back. `apply_research_mcp` checks for a symlinked `config.yaml` before any success return, including those two fallbacks, and refuses with the fixed symlink message.
- Compose interpolates `$` inside `env_file` values. A key containing `$` belongs in `$HERMES_HOME/.env`, or must be written as `$$` in `/opt/jarvise/.env.mcp`.
- The Hermes runtime is not booted by this repository. `hermes mcp-serve --tools-only` does not list the remote tools. Verify those on `POST /v1/runs` after deploy.

## Rollback

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both places, and recreate the `hermes` service by name:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

That removes an intact marked block when the image has `ruamel.yaml` or PyYAML and the removal proof succeeds, and, on the next start, the research tools that lived only in that block, including on `/v1/runs`. In an image with neither library, `off` leaves the block; remove it by hand.

It does not remove an unmarked or ambiguous `mcp_servers` mapping, a file that uses a merge key, or a file with a recursive alias. If a rewrite dropped the markers, delete that mapping by hand, or put the research servers back between the two marker lines and remove every other `mcp_servers` key. A symlink makes init refuse start. The helper, if run by hand, still does not rewrite it: `off` warns and `on` refuses.

An image rollback (an older image, with this init script still mounted) warns that the helper is missing and continues. The block stays, because the old image has no helper. An ambiguous block is left alone. Recreate after the new image is built, with the switch off, to remove an intact block.

The three allowlist hosts remain until they are removed from `config/hermes/connect-allowlist.json` and `hermes-egress` is recreated by name. Do not `compose down -v`. Do not restore the trading ledger for this rollback.
