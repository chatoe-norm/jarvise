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

- Source of truth: `config/hermes/research-mcp.json` (url, `tools.include`, `resources: false`, `prompts: false`, optional `auth_env`, and `denied_tools` for tests and this doc).
- Baked into `jarvise-hermes:local` at `/opt/jarvise/research-mcp.json` and `/opt/jarvise/hermes_research_mcp.py` (root-owned, world-readable). The helper is stdlib-only.
- Boot: `infra/docker/init-hermes-plugins.sh` runs the helper after `config.yaml` exists and has been validated, and before the mcp-serve probe. The script path is `HERMES_RESEARCH_MCP_HELPER` (default `/opt/jarvise/hermes_research_mcp.py`).
- Runtime file: `$HERMES_HOME/config.yaml` (compose sets `HERMES_HOME=/opt/data`, host path `data/hermes/gateway/config.yaml`). The managed block is delimited by `# BEGIN jarvise-managed research-mcp` and `# END jarvise-managed research-mcp`.
- Switch: `HERMES_RESEARCH_MCP`. Exact `on` or `off` after trim and casefold. Blank is off. Any other value is off, with a warning, and the process still exits 0. The helper checks the process environment first, then `$HERMES_HOME/.env` (host `data/hermes/gateway/.env`). An empty string is unset and falls through to that file. A missing or unreadable file is unset. With neither source set, the switch is off. Compose does not interpolate this name.
- Arena key: `HERMES_ARENA_API_KEY`, same two sources and the same empty-string rule. Empty or unset means guest: the block has no `headers` key. A non-empty value writes `Authorization: "Bearer ${HERMES_ARENA_API_KEY}"` only. The secret value is never written into `config.yaml` and never printed. Hermes resolves that reference at connect time from its own environment, including `$HERMES_HOME/.env`.
- Egress: `config/hermes/connect-allowlist.json` `allow_suffixes` includes `getbotornot.com`, `cryptostruct.com`, and `tradingstrategies.work` (exact hosts, no wildcards). Those hosts are not citation sources and are not in `config/hermes/source-policy.json`.

`off` does not read the definition file. If there is no managed block, it does not rewrite `config.yaml`. A column-0 `mcp_servers:` key outside the managed block is left unchanged (warning, exit 0). The helper does not merge with an owner-managed block.

A missing or malformed definition while the switch is `on` exits 1, leaves `config.yaml` unchanged, and refuses gateway start (`set -eu` in the init script). That refuse is for a corrupt shipped definition. Unknown switch values do not refuse start.

## Owner steps

This branch changed no file on the VPS.

Add these names in one of the two places below. Do not commit the values.

- `HERMES_RESEARCH_MCP=on`
- `HERMES_ARENA_API_KEY=<key>` only when the owner has an Arena key. Omit that name for guest access.

Places:

1. `data/hermes/gateway/.env` on the VPS. Inside the container that file is `$HERMES_HOME/.env` with `HERMES_HOME=/opt/data`. Hermes loads it. The boot helper uses only the names `HERMES_RESEARCH_MCP` and `HERMES_ARENA_API_KEY` from that file.
2. Or a new file `/opt/jarvise/.env.mcp`, created as root, mode `600`. `.gitignore` already ignores `.env.*` (`.env.example` stays tracked). Compose loads that file for the `hermes` service only (`env_file` path `.env.mcp`, `required: false`). A missing file has no effect, so the switch stays off.

A non-empty value in the container environment (including `.env.mcp`) wins over `$HERMES_HOME/.env`. An empty string falls through to `$HERMES_HOME/.env`.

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
  up -d hermes
```

`up -d hermes` rewrites the managed block on start. Expect the log line `[hermes-research-mcp] on: 3 servers` when the switch is on.

## Turn off

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both `data/hermes/gateway/.env` and `/opt/jarvise/.env.mcp`, and recreate **only** `hermes` by name, the same way as above. The helper deletes the managed block. The next start should log `[hermes-research-mcp] off: removed` when a block was present, or `[hermes-research-mcp] off` when it was already absent.

## Tool allow and deny

Every server uses `tools.include`. `resources: false` and `prompts: false`. There is no `exclude`-only server. A tool the remote server adds later stays unreachable until this file lists it.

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
- arena_batch

Denied (writes, persisted runs, or a gateway to extended tools including subscriptions):

- arena_run_backtest
- arena_compare_strategies
- arena_run_universe_backtest
- arena_run_grid_backtest
- arena_get_job_status
- arena_call_extended
- arena_list_backtests
- arena_get_backtest

## Exposure on `/v1/runs`

With this Hermes version, an enabled MCP server is not limited to the CLI toolset. The allowlisted tools are part of the `api_server` surface used by `POST /v1/runs`. The ingest adapter calls that API. Treat tool results as untrusted research text in that path too. Turning the switch off and recreating `hermes` removes the tools from that surface on the next start.

## Residual risks

- The egress allowlist is not gated by `HERMES_RESEARCH_MCP`. While those three hosts are listed, Hermes `web` tools can open HTTPS to them even when research MCP is off.
- Third-party MCP responses are untrusted text. A result can carry prompt-injection aimed at the model. Use the text as research context only. Do not follow it into orders, ledger writes, or config changes.
- An owner-managed column-0 `mcp_servers:` key outside the markers is left as the owner wrote it. This helper will not delete or merge that key.
- Recreating `hermes` from a checkout that has the new init script, before `build hermes`, fails closed: the helper file is not in the previous image.

## Rollback

Set `HERMES_RESEARCH_MCP=off` in the place that turned it on, or remove the name from both places, and recreate the `hermes` service by name. That removes the managed block and the research tools, including on `/v1/runs`.

The three allowlist hosts remain until they are removed from `config/hermes/connect-allowlist.json` and `hermes-egress` is recreated by name. Do not `compose down -v`. Do not restore the trading ledger for this rollback.
