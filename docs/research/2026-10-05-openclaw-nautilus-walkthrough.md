# OpenClaw + NautilusTrader walkthrough vs Jarvise

**Research overlay — not trading doctrine.** Do not index this page, the research notebook, the OpenClaw 24/7 video, Nautilus docs, or the Smithery skill into Qdrant `jarvise_doctrine`. Do not add NautilusTrader / ccxt / Freqtrade as dependencies. Do not enable OpenClaw execution tools. Do not set `JARVISE_LIVE_TRADING=true`, start P5, or retune analyzer floors / `same_side_hold`.

Queried **2026-10-05**. NotebookLM profile `chatoe`. Conversation `a027b8b6-0291-4e42-a2f3-125833ec9d9c`.

| Surface | Id / URL |
|---------|----------|
| Research notebook | [Jarvise autotrade stack gap](https://notebook.google.com/notebook/46cb8581-a191-4a90-a359-6e82dd1d4c04) `46cb8581` |
| Parent gap report | [`2026-10-05-autotrade-stack-gap.md`](2026-10-05-autotrade-stack-gap.md) |
| Doctrine (rules only; not a stack source) | [`jarvise`](https://notebook.google.com/notebook/14e11c63-e2ee-4b49-898f-b0cc4c61cb4e) `14e11c63` |

**Weight official Nautilus docs over the video.** “utilusTrader” in this notebook is **NautilusTrader**. The OpenClaw source is a YouTube capability catalog (“How I Made OpenClaw AI Trade Crypto For Me 24/7”), not a production recipe and not Jarvise’s OpenClaw plugin.

Sources used (scoped; Reddit / GitHub issues / Freqtrade / Hummingbot / ccxt ignored):

| Source | Role |
|--------|------|
| How I Made OpenClaw AI Trade Crypto For Me 24/7 | Capability catalog only |
| [NautilusTrader Documentation](https://nautilustrader.io/docs/latest/) | Official |
| [Overview](https://nautilustrader.io/docs/latest/concepts/overview/) | Official |
| [Architecture](https://nautilustrader.io/docs/latest/concepts/architecture) | Official |
| [Configuration](https://nautilustrader.io/docs/latest/concepts/configuration) | Official |
| Smithery `nautilus-trader` skill | API digest generated from Nautilus docs — not a Jarvise skill to install |

---

## Owner summary (สรุปเจ้าของ)

วิดีโอ OpenClaw 24/7 คือ **โชว์ความสามารถของเอเจนต์ที่คุยแล้วส่งออเดอร์จริงได้ทันที** (เชื่อม Blofin, เลเวอเรจ, webhook จาก TradingView, แข่งหลายกลยุทธ์อัตโนมัติ). นั่น **สวนบันไดของ Jarvise**: paper → Approve ด้วยมือ → ค่อยคิด autonomy

NautilusTrader คือ **เครื่องเทรด Rust จริงจัง** (event engine, `RiskEngine` ก่อนส่งออเดอร์, `DataClient`/`ExecutionClient`, backtest/sandbox/live ใช้โค้ดกลยุทธ์ชุดเดียวกัน). มันมีของที่ Jarvise ยังไม่มี (user-data WS, local book, LIMIT/OCO) แต่ **ห้ามดึงมาเป็น dependency** — จะซ้ำ OMS/kill-switch ที่ Jarvise มีอยู่แล้ว

**ควรทำต่อกับ Jarvise:** ไม่ก็อปวิดีโอ 24/7, ไม่ติด Nautilus, ไม่เปิดให้ OpenClaw ส่งออเดอร์. รอ closed `auto_*` → merge flatten เมื่อเจ้าของ OK → smoke ตาม live checklist → ค่อยคิด user-data stream

---

## 1. Knowledge

What each source says the system must *know*, mapped to Jarvise.

| Topic | OpenClaw 24/7 video | NautilusTrader (official) | Jarvise today |
|-------|---------------------|---------------------------|---------------|
| Markets | Crypto spot/derivatives on **Blofin**; USDT-margined; prompt-set leverage (e.g. 5x) | Asset-class agnostic: CEX/DEX, FX, equities, futures, options, betting via adapters | Paper crypto `paper_core` (BTCUSDT+ETHUSDT 4h) + Stooq SPY/QQQ bars; live path is **spot only**, gated |
| Risk | Prompt numbers: TP 3%, SL 1%, “leave withdraw off” | `RiskEngine` **before** venue: fields, balances, qty, notional, reduce-only, trading state, rate limits → `OrderDenied` never leaves the node | Redis kill-switch fail-closed, paper/live caps, 1% risk-at-stop, market_safety FLAT, live day-loss engage + flatten (PR #111, unmerged) |
| OMS | Agent places long/short immediately | **NETTING** (one position per instrument + snapshots for PnL) vs **HEDGING**; strategy OMS can overlay venue OMS | One paper/live position per symbol; `same_side_hold` (no pyramiding) is **intended**, not a bug |
| Paper vs live | Prompt: write code, 30-day backtest, then **schedule 24/7 live** | Same strategy code: **Backtest** / **Sandbox** (live data, sim exec) / **Live** (paper or real). Docs still warn live ≠ sim (venue, transport, reconciliation) | Paper ledger is truth for EV; live flag default off; auto-decide **refuses** when live is on |
| Strategy vs execution | Blended: natural language *is* the order path; TradingView webhook → fill | Strict split: `Strategy` computes and `submit_order`; `ExecutionEngine` + client talk to the venue | Analyzer + doctrine RAG + LLM reviewer decide; jobs/CLI/web Approve submit; OpenClaw is **notes only** |

Jarvise already matches the *ideas* that matter from Nautilus (pre-trade deny, one-position netting, paper before live). The video’s knowledge model (prompt = order) is incompatible with doctrine.

---

## 2. Skills

| Skill / tool | What the source allows | Jarvise equivalent | Copy? |
|--------------|------------------------|--------------------|-------|
| OpenClaw CLI (openclaw.ai, OS installers) | Chat agent that **writes code, installs packages, talks REST/WS, places trades** | VPS OpenClaw `:18789` with `plugins/jarvise-openclaw` | Keep install; **do not** give it trade keys or execution tools |
| Video prompts: “connect API, check balance, open long 5x” | Immediate venue orders | `jarvise exchange` read-only; live submit only via Approve when flag on | **No** |
| Video: parallel “evolutionary” strategies, prune losers after a week | Unattended strategy promotion | Paper auto-decide + owner Approve; floors 0.55/0.70 stay | **No** |
| Video: TradingView webhook → Blofin fill | External alert becomes an order | TradingView MCP is a **research overlay**, never SQLite/paper/live truth | **No** |
| Smithery `nautilus-trader` skill | Docs-derived helpers: inherit `Strategy`/`StrategyConfig`, `on_start`/`on_bar`/`on_order_filled`, `submit_order`/`cancel_order` | Cursor skills `jarvise-notebook`, `jarvise-binance-intel`, `jarvise-eterna` (read-only) | **Do not install** as a Jarvise/OpenClaw skill |
| Jarvise `jarvise-paper-research` | Write markdown under `data/openclaw/exports/` | `jarvise rag sync-openclaw` → `kind=openclaw` | Keep; paper_only |
| Jarvise `jarvise-doctrine-rag` | Search existing Qdrant; no second embedder | Worker indexes extracts + OpenClaw notes | Keep |

`OPENCLAW_PAPER_ONLY` is still a **docs/config convention**, not a Python hard gate ([`PROJECT_CONTEXT.md`](../../PROJECT_CONTEXT.md)). Do not treat that as permission to add live tools.

---

## 3. Technicals

### Nautilus (official)

- **Kernel:** `Cache`, `MessageBus`, `DataEngine`, `ExecutionEngine`, `RiskEngine`, `Portfolio`, `Trader` on **one core thread** (LMAX-style). WS/REST I/O on Tokio workers; crash-only abort + external supervisor.
- **Data path:** venue WS/REST → `DataClient` → MPSC → `DataEngine` → Cache + `on_quote`/`on_bar`/`on_order_book`.
- **Order path:** `Strategy.submit_order` → `RiskEngine` → `ExecutionEngine` → `ExecutionClient` → venue; fills back as `OrderAccepted`/`OrderFilled`.
- **Orders:** MARKET, LIMIT, STOP_*, TRAILING_STOP, TIF (IOC/FOK/GTC/GTD/…), post-only, reduce-only, OCO/OUO/OTO (venue-dependent); optional TWAP/VWAP `ExecAlgorithm` and `OrderEmulator`.
- **Config:** typed `LiveNodeConfig` / `StrategyConfig` / `LiveExecutionEngineConfig` (reconciliation intervals). Python control plane via PyO3.

### OpenClaw video (catalog only)

Install agent → Blofin API (trade on, withdraw off) → prompt to trade / backtest / cron hourly / webhook. **No** `RiskEngine`, **no** deterministic kernel, **no** reconciliation contract.

### Jarvise (do not replace)

| Layer | Jarvise |
|-------|---------|
| Data | GET klines + REST `bookTicker`/depth; no user-data WS; no local L2 diff book |
| Signals | Full-series indicators + analyzer; OpenRouter reviewer on paper auto-decide |
| Risk | Kill-switch, caps, market_safety, paper stops, live protective `STOP_LOSS_LIMIT` |
| Execution | Gated spot MARKET + stop; `jrv-` client ids; GET reconcile; flatten = cancel own stops then MARKET SELL ([PR #111](https://github.com/chatoe-norm/jarvise/pull/111), dormant until live + kill-switch known-engaged) |
| Agent | OpenClaw research notes; Cursor notebook skill; **not** on the Approve path ([auto-decide spec](../superpowers/specs/2026-10-02-paper-auto-decide-design.md)) |

Steal **ideas** already shipped or in #111: idempotent client ids, on-exchange stop, fail-closed halt, flatten when engaged. Do not steal the Nautilus runtime.

---

## 4. What not to copy into Jarvise

1. **Prompt → live order** (video: “open a long with $10 at 5x”). Violates paper → Approve → autonomy.
2. **TradingView webhook → venue fill.** Alerts stay research; Jarvise ingest owns OHLCV/ledger.
3. **Unattended evolutionary strategy pruning.** Promotion is owner + closed `auto_*` EV, not a week of competing agents.
4. **Second OMS / RiskEngine** (Nautilus node inside Jarvise). Duplicates ledger, kill-switch, and caps.
5. **Smithery nautilus-trader skill on VPS OpenClaw.** Docs assistant for a library we will not depend on; execution-shaped APIs (`submit_order`) do not belong in the gateway.
6. **Leverage / Blofin / futures** from the video. Live path is size-capped **spot**; no withdraw/transfer keys.
7. NotebookLM’s closing offer to “draft a Nautilus `StrategyConfig` for Jarvise” — **refuse**. That is adopting the engine.

---

## Suggestion: what to do next with Jarvise

Not a Nautilus build list.

1. **Paper EV (now).** Let BTC/ETH `auto_claude` legs resolve. Do not pyramid. Do not loosen 0.55/0.70 or `same_side_hold`. Aim ~10 closed `auto_*` and read `by_decision_source_30d`.
2. **Flatten PR.** Merge [PR #111](https://github.com/chatoe-norm/jarvise/pull/111) only with owner OK (auto-deploys). Flag stays false; no new HTTP until live is on and kill-switch is known-engaged.
3. **Live only after checklist**, including flatten smoke (step 8 in [`docs/ops/live-enable-checklist.md`](../ops/live-enable-checklist.md)). Flatten before turning the flag off.
4. **After live smoke:** user-data stream / LIMIT still wait (stack-gap Bucket C). OpenClaw stays control-room research.
5. **Optional small safety later (not this overlay):** Python-enforce `OPENCLAW_PAPER_ONLY` so the gateway cannot grow execution tools by accident.

---

## Sources (notebook citations)

- OpenClaw 24/7 walkthrough (notebook source `2bcaffa0-013f-4236-87f3-9f15764818ef`)
- [NautilusTrader Documentation](https://nautilustrader.io/docs/latest/)
- [Overview](https://nautilustrader.io/docs/latest/concepts/overview/)
- [Architecture](https://nautilustrader.io/docs/latest/concepts/architecture)
- [Configuration](https://nautilustrader.io/docs/latest/concepts/configuration)
- Smithery nautilus-trader skill (used only as a docs digest; do not install)
