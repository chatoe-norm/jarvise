# MCP server set for Hermes on the VPS

Date: 2026-12-09. Status: design proposal, nothing built. The owner decides scope (§6) before any Cursor work.

## 1. Baseline (origin/main `738f077`, read 2026-12-09)

- Hermes gateway `jarvise-hermes:local` (v0.23.4 base, pinned digest) runs under the opt-in `hermes` Compose profile. Its `/v1/runs` toolsets are `web` only. Terminal, file, code execution, delegation, messaging, and approvals are disabled (`config/hermes/config.yaml.template`, `docs/ops/hermes-stage-a.md`).
- Networks: `hermes_net`, `hermes_api`, and `hermes_ingress` are internal. Only `hermes-egress` (a CONNECT proxy on port 443 that admits only `allow_suffixes`) reaches the internet. Hermes has no path to Qdrant, jobs, web, Redis, or the ledger.
- `hermes mcp-serve --tools-only` exposes Hermes to Cursor as a server over SSH stdio. That is Hermes as an MCP **server**. This note is about Hermes as an MCP **client**.
- `src/jarvise_trader` (S1–S3, S2b account snapshot) is baked into the gateway image and is not wired to Main, assist, analyze, jobs, or web.
- Cutover status on the VPS was not checked for this note. The last local progress file (2026-11-27) stopped at step 1. Read the runtime before any work.
- mcpservers.org returned HTTP 403 to automated fetch. The candidates below come from the repo and known upstreams. Cursor must verify each pin.

## 2. What "accuracy" can mean here

Trade decisions come from the deterministic analyzer and the risk gates. Hermes output is research context only. Doctrine says news and sentiment never trigger a trade. The pre-registered shadow-veto study closed with `n_scored=64` and `passed=false`.

So MCP servers can improve **digest accuracy** (prices, funding, and dates that match Jarvise's own data, valid dated sources, no stale numbers). They cannot by themselves improve trade EV. Using Hermes output in any decision needs its own pre-registered study.

Digest accuracy metric (fix it before Phase 1 ships): for each digest, count the numeric claims about universe symbols (price, funding, OI, dominance, F&G) and the claims that contradict the Jarvise snapshot `as_of` the run by more than 0.5% (price) or one funding tick. Window: 14 scheduled slots before and 14 after. Pass: the contradiction rate drops and no slot is missed. Source validity (allowlist, timestamp) must stay at 100%.

## 3. Design principles

1. **Curated, read-only tools instead of generic database MCPs.** Generic servers expose write tools: the Redis MCP has `set`/`delete`, and Redis holds `jarvise:kill_switch`. `mcp-server-qdrant` has `qdrant-store`, which could poison `jarvise_doctrine`. SQLite MCPs have `write_query`. One in-house server with a fixed tool list removes the whole class.
2. **No path to the live ledger, Redis, or keys.** Hermes reads a periodic snapshot, never `jarvise.db`.
3. **Every tool result carries `as_of`, `source`, and `stale`.** The ingest prompt requires the digest to quote `as_of` for any number it uses.
4. **Few tools.** Each tool adds context tokens and choices per run. Keep at most 8.
5. **External MCPs go through the existing egress allowlist.** No new egress route.

## 4. Proposed set

### Phase 1: `jarvise-context-mcp` (in-house, internal only)

A FastMCP server with streamable HTTP, built from the existing worker image (`requirements/worker.lock` already has sentence-transformers and the Qdrant client, so no new lockfile is needed).

| Tool | Returns | Source |
| --- | --- | --- |
| `universe_active()` | active universe symbols and timeframe | snapshot |
| `market_snapshot(symbol, tf)` | last closed candle, ATR-14, RSI-14, EMA-20/200, `analysis_output` regime/action/confidence | snapshot |
| `market_safety_state()` | latest safety verdict, freshness of book/derivatives/macro | snapshot |
| `derivatives_context(symbol)` | latest known funding/OI (bitemporal, as known at `as_of`) | snapshot |
| `macro_context()` | BTC dominance, total mcap, Fear & Greed | snapshot |
| `doctrine_search(query, k<=5)` | disabled pending Qdrant JWT; not registered | Qdrant `jarvise_doctrine`, read-only key, not wired |
| `recent_digests(n<=6)` | titles and URLs of earlier digests (dedupe) | digest dir, read-only |

The tool set has no account, position, order, approval, kill-switch, or assist data. The S2b account snapshot stays out until the owner asks for a Hermes trader stage with its own review.

Data path:

- A jobs endpoint `POST /jobs/context-snapshot` (n8n, every 15 minutes) streams allowlisted columns and the latest rows per key into `data/hermes-context/context.db.tmp` inside one read transaction, then fsyncs and renames atomically. It does not load the ledger into memory. The server opens the file with `mode=ro&immutable=1`, one connection per read. `stale` is true when the snapshot is older than 45 minutes or the row's own `as_of` is past its source threshold.
- `doctrine_search` stays unregistered until Qdrant JWT is on. There is no `rag_ro` network. The checklist for turning the tool back on, including re-adding `rag_ro`, is in `docs/ops/hermes-stage-a.md`.
- Hermes reaches the server on a new internal network `hermes_tools` (`internal: true`, IPv6 off) that has only `hermes` and `jarvise-context-mcp` as members. Bearer token `JARVISE_CONTEXT_MCP_TOKEN` (owner sets it in `.env`). No host port is published.
- Bounds: 768m, 0.5 CPU, 128 pids, read-only root filesystem, `no-new-privileges`, no secrets except the context bearer. `QDRANT_READ_ONLY_API_KEY` is reserved and not forwarded.
- Hermes config: add the server under the pinned image's MCP-client key, with a tool include-list, and add its toolset to `platform_toolsets.api_server` next to `web`. Verify the key names against the v0.23.4 `DEFAULT_CONFIG`, as was done for the other keys.

### Phase 2: external research, through egress (owner approves each host)

| Server | Use | Host to add to `connect-allowlist.json` |
| --- | --- | --- |
| Hermes built-in `web` with one search backend (Firecrawl, Tavily, or Exa; pick the one v0.23.4 supports natively) | news search and extraction | the chosen backend's API host (Stage C open item) |
| CoinGecko official remote MCP `https://mcp.api.coingecko.com/mcp` | coin metadata, categories, trending | `mcp.api.coingecko.com` |

CoinGecko MCP numbers stay a research overlay. They never go into SQLite or paper. Numeric macro truth stays `GET /api/v3/global` via ingest (AGENTS.md).

A separate search MCP is not needed when the built-in `web` toolset has a backend.

### Phase 3: only after a pre-registered study passes

- DefiLlama (stablecoin supply and flows, TVL) or exchange netflow sources, as context for the reserved `macro_onchain_sentiment` fields. The study must show in-sample value first (CLAUDE.md research rules).

## 5. Rejected for the VPS and Hermes

| Server | Reason |
| --- | --- |
| Redis MCP (`mcp/jarvise-mcp.json.example`) | write tools on the key that holds the kill-switch; keep it local-only, never on the VPS |
| Qdrant MCP with store | can write into doctrine RAG |
| SQLite/Postgres generic MCP | write queries; live ledger exposure |
| n8n MCP for Hermes | can activate or edit workflows |
| Binance or any exchange execution MCP, Eterna MCP | forbidden by AGENTS.md |
| TradingView MCP | unofficial scraping; research overlay on the owner's machine only |
| CoinGlass | the current key plan trips the kill-switch; keep it off the VPS |
| Neo4j or graph memory, Obsidian | forbidden or discarded in AGENTS.md |
| Generic memory MCP | a persistent write path that can carry prompt injection across runs |
| Filesystem, shell, Docker, SSH MCPs | break the Stage A capability matrix |
| Sequential-thinking | adds tokens with no data; the model already reasons |

## 6. Owner decisions

1. Start Phase 1 now, or wait until the Hermes cutover is stable (14 scheduled slots with no miss)? Recommendation: wait. Phase 1 changes Hermes networks and must not overlap the cutover.
2. Accept the digest accuracy metric in §2 as the Phase 1 pass rule?
3. Phase 2 search backend: which provider (the owner adds its key to `.env`)?
4. Memory budget: with OpenClaw still at 4g, the Hermes stack (3456m) plus this server (768m) needs about 8.2g of headroom on the 16 GB host. After OpenClaw retires, the new set fits the old envelope.
