---
name: jarvise-notebook
description: Queries the Jarvise Gemini Notebook (crypto trading knowledge base) before market analysis or trade decisions. Use when analyzing charts, fetching market intel, paper/live trading, or when the user mentions Jarvise, NotebookLM, Gemini Notebook, or notebook 14e11c63-e2ee-4b49-898f-b0cc4c61cb4e.
---

# Jarvise Notebook

Trading knowledge lives in Gemini Notebook **Jarvise : Crypto Trader**. Read [`config/notebook.json`](../../../config/notebook.json) for id, alias, and profile. Query it before analyzing markets or recommending trades. Local extracts: `data/analytics/sources/jarvise-doctrine.txt`, `jarvise-doctrine-pullback-entry.txt`, `jarvise-analyzer-stack.txt`, `binance-api-intro-jarvise.txt`, `binance-skills-hub-jarvise.txt`, `shadcn-ui-installation-jarvise.txt`, `hermes-agent-jarvise.txt`, `api-map.json` (synced 2026-09-22; Binance digests 2026-09-23; shadcn digest 2026-09-29; pullback note 2026-10-04; Hermes overlay 2026-12-31). Agent maps: [`docs/exchange/binance-for-jarvise.md`](../../../docs/exchange/binance-for-jarvise.md), [`docs/ux-ui/shadcn-for-jarvise.md`](../../../docs/ux-ui/shadcn-for-jarvise.md), [`docs/hermes/hermes-for-jarvise.md`](../../../docs/hermes/hermes-for-jarvise.md).

## Notebook

| Field | Value |
| --- | --- |
| ID | `14e11c63-e2ee-4b49-898f-b0cc4c61cb4e` |
| Alias | `jarvise` |
| Account | `chatoe@gmail.com` (`nlm` profile `chatoe`) |
| URL | https://notebook.google.com/notebook/14e11c63-e2ee-4b49-898f-b0cc4c61cb4e |

MCP server: `user-gemini-notebook-mcp` (Cursor name `gemini-notebook-mcp`).

## Auth

Sessions expire in about 20 minutes.

1. `nlm login switch chatoe`
2. If auth fails: `nlm login --profile chatoe`
3. MCP `refresh_auth`, then `server_info` until `auth_status` is `configured`

Do not use the `default` profile (`normstudiox@gmail.com`) for this notebook — it returns `PERMISSION_DENIED`.

## Before a trade or market analysis

1. `notebook_get` / `source_list_drive` with `skip_freshness=true` if you need source inventory (Drive count is often 0; web/generated sources dominate).
2. `notebook_query` with the notebook id. Ask for principles, risk rules, venue constraints, and anything matching the current symbol/setup.
3. Combine notebook context with local SQLite price-graph (OHLCV after ingest/backfill) **and** optional research overlays (e.g. TradingView MCP screener/MTF). Notebook is doctrine, not a price feed. Do **not** treat TV MCP output as the sole driver of paper fills or live orders.
4. If query fails with auth errors, re-auth (above) and retry once.

## Skill map

The trading-system context note [`docs/research/jarvise-trading-system-context.md`](../../../docs/research/jarvise-trading-system-context.md) is a research overlay. Its three domains already exist in Python:

| Domain | Code |
| --- | --- |
| Signal | `src/jarvise_analyze` and `src/jarvise_paper/auto_decide.py` |
| Risk | `src/jarvise_risk` and `src/jarvise_paper/stops.py` |
| Execution | `src/jarvise_paper` (paper fills) and `src/jarvise_trade` (gated live path) |

Do not rebuild that note as Prisma, Next.js Server Actions, or a TradingView webhook. Do not add a required 1:3 take-profit, raise risk above the 1% ceiling, boost confidence from Fear & Greed, or turn on `JARVISE_ANALYZE_MTF` from that file. Do not index the note into `jarvise_doctrine`.

## Hard guardrails (from doctrine)

- Capital preservation > activity; prefer **FLAT** over low-confidence guesses.
- Deployment ladder: **paper → manual approval → autonomy**. Current Jarvise stack is **paper analytics / research only — no order placement**.
- Positive EV after fees/slippage before any live unlock; fractional Kelly only; stops ≥ ~1.5× ATR.
- Kill-switch / daily drawdown halt: lock until a **written human review** (never auto-resume).
- Structure first on charts; oscillators are context, never standalone triggers.
- **Venue-agnostic:** trade anywhere Jarvise can run efficiently, stably, and securely. Binance (incl. TH spot costs when relevant) is an example venue/cost model — not a forever lock.
- Binance APIs for Jarvise = public market data (`GET /api/v3/klines`) plus planned read-only spot account (`GET /api/v3/account`, P3). Never order/withdraw endpoints; never keys with withdrawal/transfer permission. See `binance-api-intro-jarvise.txt` and `docs/exchange/binance-for-jarvise.md`.
- Binance Skills Hub is used read-only through skill `jarvise-binance-intel` (public token info, token audit, rank/hype context, tokenized US stocks, Academy). Never install the hub, `binance-cli`, `baw`, the Agentic Wallet, or the Binance MCP Server. Token audit `HIGH` → FLAT; rank/hype is context, never a trigger. See `binance-skills-hub-jarvise.txt`.
- Analytics / control UI is FastAPI HTML (`/analytics`). shadcn/ui Installation knowledge is for a future rewrite only — use skill `jarvise-ux-ui` and `docs/ux-ui/shadcn-for-jarvise.md`. Never `npx shadcn@latest init` in-repo without an owner-approved UI plan.
- Eterna MCP (`mcp.eterna.exchange`) is a research overlay / future venue candidate only, same rule as TradingView MCP — use skill `jarvise-eterna` and `docs/exchange/eterna-for-jarvise.md`. Never call its trading or funding SDK methods; never index Eterna docs into doctrine.
- Hermes Agent notes (`docs/hermes/hermes-for-jarvise.md`, `docs/research/2026-12-31-hermes-knowledge-skills-usecases.md`, `hermes-agent-jarvise.txt`) are a research overlay. Query stack-gap notebook `46cb8581-a191-4a90-a359-6e82dd1d4c04`, never doctrine notebook `14e11c63`. Never index Hermes docs into `jarvise_doctrine`. Hermes output is not a trade signal.

## Query style

Ask concrete questions, for example:

- What risk guardrails and deployment stages must the agent follow?
- What does this notebook say about paper trading vs live autonomy?
- Any Binance TH or capital-preservation rules that veto this setup?
- Price-graph rules for ATR stops and EMA structure on this timeframe?

Cite notebook guidance in the decision (`BUY` / `SELL` / `FLAT`) so the owner can see which rule applied. Default to **FLAT** when confidence is below threshold.

## Do not

- Treat notebook answers as live prices or order-book state.
- Skip risk/paper-first rules from the sources to chase a trade.
- Place live or paper exchange orders from this skill.
- Call Binance (or any venue) order, withdraw, or transfer APIs; treat Binance Agent MCP/REST as execution tooling.
- Scaffold React/shadcn over FastAPI `/analytics` without an owner-approved rewrite (see `jarvise-ux-ui`).
- Delete sources, run studio generation, or switch the default `nlm` profile away from `chatoe` without the owner asking.
