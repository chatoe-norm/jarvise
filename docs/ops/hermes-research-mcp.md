# Hermes research MCP servers

Status: **opt-in, off by default**. Three remote HTTP MCP servers can be attached to the Hermes gateway for research context. They are not a trade signal. They do not enqueue, size, or raise confidence. They do not change analyzer floors, `same_side_hold`, `platform_toolsets`, or `JARVISE_LIVE_TRADING`. Hermes holds no wallet.

The pinned Hermes image is v0.23.4. In that version, every enabled `mcp_servers` entry is merged into every platform toolset, including `api_server`. `platform_toolsets` stays `{web}` only. When the managed block is present, the allowlisted tools are also available on `POST /v1/runs`. When the block is absent, those tools are not registered. Off means the block is removed.

## Servers

| Name | URL | Auth |
| --- | --- | --- |
| `botornot` | `https://getbotornot.com/mcp` | none (read-only) |
| `cryptostruct` | `https://cryptostruct.com/mcp` | none (anonymous tools only) |
| `backtesting_arena` | `https://tradingstrategies.work/api/mcp` | guest when no key; optional bearer |

BotOrNot is a read-only trading-bot verification database. CryptoStruct here is market data only. Backtesting Arena works as a guest. The owner has no Arena API key yet.

## Where config lives

- Source of truth: `config/hermes/research-mcp.json` (url, `tools.include`, `resources: false`, `prompts: false` recorded on each server, optional `auth_env`, and `denied_tools` for tests and this doc). The helper writes `resources: false` and `prompts: false` under `tools`, next to `include`. It does not write them as server-level keys. Hermes reads `tools.resources` and `tools.prompts` and defaults both to on.
- Baked into `jarvise-hermes:local` at `/opt/jarvise/research-mcp.json` and `/opt/jarvise/hermes_research_mcp.py` (root-owned, world-readable). The helper is stdlib-only. The definition path is that baked file. There is no environment override.
- Boot: `infra/docker/init-hermes-plugins.sh` runs the helper as the last config write before each exit after `config.yaml` exists, including after `hermes plugins enable` and when mcp-serve is already enabled. Hermes may rewrite `config.yaml` during `plugins enable` and drop the marker comments. The script path is `HERMES_RESEARCH_MCP_HELPER` (default `/opt/jarvise/hermes_research_mcp.py`). A missing helper file warns and continues only when `config.yaml` contains neither the marker text `jarvise-managed research-mcp` nor the hosts `getbotornot.com`, `cryptostruct.com`, or `tradingstrategies.work`. If any of those are present, init exits 1, so a reverted image cannot leave the research tools active. The helper does not run when the Stage A toolset validator rejects the config. A symlinked `config.yaml` is refused before chown, validation, or rewrite. A non-zero helper still refuses start.
- Runtime file: `$HERMES_HOME/config.yaml` (compose sets `HERMES_HOME=/opt/data`, host path `data/hermes/gateway/config.yaml`). The managed block is delimited by `# BEGIN jarvise-managed research-mcp` and `# END jarvise-managed research-mcp`.
- Switch: `HERMES_RESEARCH_MCP`. Exact `on` or `off` after trim and casefold. An empty or whitespace-only value is unset. Any other non-empty value is off, with a warning, and the process still exits 0. The helper checks the process environment first, then `$HERMES_HOME/.env` (host `data/hermes/gateway/.env`). Unset falls through to that file. A missing or unreadable file is unset. With neither source set, the switch is off. Compose does not interpolate this name.
- Arena key: `HERMES_ARENA_API_KEY`, from the same two sources. The header is rendered when the key is non-empty in either source, so `Authorization: "Bearer ${HERMES_ARENA_API_KEY}"` does not depend on which source Hermes reads. `$HERMES_HOME/.env` is authoritative when it sets an explicit empty or whitespace-only value: the header is omitted even if the process environment has a key. An empty value would make that header `Bearer ` (nothing after the space). Do not leave an empty `HERMES_ARENA_API_KEY=` line in that file. Remove the line instead. Empty or whitespace-only in both sources, or an explicit empty file value, means guest: the block has no `headers` key. The secret value is never written into `config.yaml` and never printed. Hermes resolves that reference at connect time from its own environment, including `$HERMES_HOME/.env`.
- Egress: `config/hermes/connect-allowlist.json` `allow_suffixes` includes `getbotornot.com`, `cryptostruct.com`, and `tradingstrategies.work`. The egress matcher is suffix-based (`host == suffix` or `host.endswith("." + suffix)`), so those three registrable domains and every subdomain of them are allowed. That stays true when research MCP is off. Accepted residual. Those hosts are not citation sources and are not in `config/hermes/source-policy.json`.

`off` does not read the definition when `config.yaml` has no column-0 `mcp_servers:` key outside the markers, and it does not read it for an empty remnant. It reads the definition only to decide whether an unmarked mapping is a stale remnant of a Hermes YAML rewrite (the rewrite drops the marker comments). A stale remnant is a column-0 `mcp_servers:` mapping, outside the markers, whose whole body — blank lines included — contains only names from the shipped definition and whose url values equal the shipped urls. A subset of the shipped servers still matches. Nested keys under those servers are ignored. `off` removes that mapping. `on` replaces it with a fresh marked block. Both print a loud warning. The next column-0 key ends the mapping, including a dotted key such as `owner.note:` and a quoted key, but only when that key is outside an open flow collection (`{` / `[`) and outside a quoted scalar. A column-0 continuation of either is not a root sibling. If a bracket or quote never closes, the end of the mapping is uncertain: the helper preserves the file, writes nothing, and exits 0. A column-0 comment, or any other column-0 line that is not a key and is followed by indented lines, makes the span ambiguous. That span references a managed research server only when a server entry's parsed `url:` host is `getbotornot.com`, `cryptostruct.com`, or `tradingstrategies.work`, or a subdomain of one of them. Comment lines, sibling keys, and other text do not count. If a server url does, both `on` and `off` exit 1 and write nothing. If none does, the mapping is the owner's: the helper warns, deletes nothing, and moves nothing (exit 0). Any extra server or key, or a different url, is an owner key. A quoted column-0 key (`"mcp_servers":` or `'mcp_servers':`) is an owner key and is not removed as a stale remnant. An intact marker-delimited region is removed by `off` even when an owner `mcp_servers:` key also exists. Only the managed region is removed. `on` exits 1 and writes nothing when an owner `mcp_servers` key and an intact managed block both exist, leaving both for repair.

A column-0 `mcp_servers:`, `mcp_servers: {}`, `mcp_servers: null`, or `mcp_servers: ~` with no indented children is an empty remnant. `on` replaces that line with the marked block. `off` leaves it untouched.

A missing END marker, a duplicate BEGIN, or any other unbalanced marker layout is not written. Both `on` and `off` exit 1 and refuse start, because a stale allowlist could otherwise stay active. A symlink, a leading UTF-8 BOM, or a last YAML document that ends with a column-0 `...` (optional whitespace and an optional `#` comment, including `... # comment`; comment-only lines and blank lines after the marker still count) is refused only when a write is actually needed: `on` is about to render, or `off` is about to remove a managed block or a stale remnant. `off` with nothing to remove exits 0 and writes nothing, including when the file has a BOM, ends with `...`, or is a symlink. `$HERMES_HOME/.env` is read with no-follow semantics. The managed block uses the file's existing newline convention, so a CRLF file stays CRLF. The atomic replace verifies mode, verifies ownership when running as root, and fsyncs the parent directory. A failed replace exits 1, and the init script refuses start. Invalid UTF-8 inside an outside `mcp_servers` block is classified as the owner's and left unchanged. It does not traceback.

A missing or malformed definition while the switch is `on` exits 1, leaves `config.yaml` unchanged, and refuses gateway start (`set -eu` in the init script). That refuse is for a corrupt shipped definition. Unknown switch values do not refuse start. If `off` cannot read the definition, an unmarked `mcp_servers:` key is left in place, because the helper cannot prove it is the shipped set.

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

`up -d --no-deps --force-recreate hermes` rewrites the managed block on start. Expect the log line `[hermes-research-mcp] on: 3 servers` when the switch is on. A plain `up -d` can leave the existing container running after an edit to the bind-mounted home `.env`.

## Turn off

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both `data/hermes/gateway/.env` and `/opt/jarvise/.env.mcp`, and recreate **only** `hermes` by name:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

The helper deletes the managed block, including a stale unmarked remnant of the shipped servers. The next start should log `[hermes-research-mcp] off: removed` when a block was present, or `[hermes-research-mcp] off` when it was already absent.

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

With this Hermes version, an enabled MCP server is not limited to the CLI toolset. The allowlisted tools are part of the `api_server` surface used by `POST /v1/runs`. The ingest adapter calls that API. Treat tool results as untrusted research text in that path too. Turning the switch off and recreating `hermes` removes the tools from that surface on the next start.

`hermes mcp-serve --tools-only` lists the stdio bridge only. That list is fixed in the vendored plugin and does not include the remote research tools. Keep that check for the bridge. After deploy, the owner checks remote discovery on the gateway `POST /v1/runs` tool surface. This repository does not run that check.

## Residual risks

- The egress allowlist is not gated by `HERMES_RESEARCH_MCP`. The matcher is suffix-based, so the three registrable domains and all of their subdomains are allowed even when research MCP is off. Accepted residual. Hermes `web` tools can open HTTPS to those names while the suffixes stay listed.
- Third-party MCP responses are untrusted text. A result can carry prompt-injection aimed at the model. Use the text as research context only. Do not follow it into orders, ledger writes, or config changes.
- Agent-controlled arguments are sent to the third-party servers. That includes `check_website`, `check_telegram`, and `arena_*`. A prompt-injected agent can put context into those arguments.
- A key placed in `/opt/jarvise/.env.mcp` is visible via `docker inspect` and `docker compose config`. Prefer `$HERMES_HOME/.env` (`data/hermes/gateway/.env`), mode `600`.
- Hermes may rewrite `config.yaml` and drop the `# BEGIN` / `# END` markers. The stale-remnant rule removes or replaces an unmarked mapping that is only the shipped servers with the shipped urls. The init script runs the helper again after `plugins enable`, and before every later exit, so that rewrite cannot strand the block.
- An owner-managed column-0 `mcp_servers:` key that is not that stale remnant is left as the owner wrote it. This helper will not delete or merge that key. `off` still removes an intact marked region beside it. `on` refuses to start when that owner key and an intact managed block both exist.
- A missing helper file (old image, new bind-mounted init script) warns and continues only when `config.yaml` has neither the managed marker nor `getbotornot.com`, `cryptostruct.com`, or `tradingstrategies.work`. Any of those still present exits 1. A non-zero helper still refuses start. `off` does not refuse a BOM, a document-end marker, or a symlink when there is nothing to remove, so default-off does not crash-loop on those files. Unbalanced markers refuse start in both modes.
- `hermes mcp-serve --tools-only` does not list the remote tools. Verify those on `POST /v1/runs` after deploy.

## Rollback

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both places, and recreate the `hermes` service by name:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes \
  up -d --no-deps --force-recreate hermes
```

That removes the managed block and the research tools, including on `/v1/runs`.

The three allowlist hosts remain until they are removed from `config/hermes/connect-allowlist.json` and `hermes-egress` is recreated by name. Do not `compose down -v`. Do not restore the trading ledger for this rollback.
