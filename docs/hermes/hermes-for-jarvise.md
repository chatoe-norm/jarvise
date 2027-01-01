# Hermes Agent for Jarvise

**Research overlay and digest producer. Not trading doctrine.** This page maps official [Hermes Agent docs](https://hermesagent.com/docs) and the named NousResearch repos into what Jarvise may and may not do. Do not index this page, Hermes vendor docs, or community user stories into Qdrant `jarvise_doctrine`. Do not silent-merge them into SQLite or the paper ledger.

Official index: [llms.txt](https://hermesagent.com/docs/llms.txt)  
Docs landing: [hermesagent.com/docs](https://hermesagent.com/docs)  
Repo: [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)  
Runtime pin: [`docs/ops/hermes-stage-a.md`](../ops/hermes-stage-a.md) — image tag `nousresearch/hermes-agent:v0.23.4`, source `8fc0374`  
Local digest: [`data/analytics/sources/hermes-agent-jarvise.txt`](../../data/analytics/sources/hermes-agent-jarvise.txt)  
Research note: [`docs/research/2026-12-31-hermes-knowledge-skills-usecases.md`](../research/2026-12-31-hermes-knowledge-skills-usecases.md)

Current docs describe a Hermes newer than the `v0.23.4` pin. Record the drift. Do not bump the image from this overlay.

## Source of truth

| Layer | Where |
| --- | --- |
| Official concepts | [Hermes Agent docs](https://hermesagent.com/docs) |
| Knowledge / memory | [Persistent Memory](https://hermesagent.com/docs/user-guide/features/memory), [Memory in Plain English](https://hermesagent.com/docs/getting-started/memory-explained), [Which File Does What?](https://hermesagent.com/docs/user-guide/which-file-does-what) |
| Skills | [Skills System](https://hermesagent.com/docs/user-guide/features/skills), [Working with Skills](https://hermesagent.com/docs/guides/work-with-skills), [Creating Skills](https://hermesagent.com/docs/developer-guide/creating-skills), [Curator](https://hermesagent.com/docs/user-guide/features/curator) |
| Tactics | [Tips](https://hermesagent.com/docs/guides/tips), [Delegation](https://hermesagent.com/docs/guides/delegation-patterns), [Context Files](https://hermesagent.com/docs/user-guide/features/context-files) |
| Use cases | [Learning Path](https://hermesagent.com/docs/getting-started/learning-path), [Daily Briefing Bot](https://hermesagent.com/docs/guides/daily-briefing-bot), [Automation Blueprints](https://hermesagent.com/docs/guides/automation-blueprints), [User Stories](https://hermesagent.com/docs/user-stories) |
| Security / MCP / Docker | [Security](https://hermesagent.com/docs/user-guide/security), [MCP](https://hermesagent.com/docs/user-guide/features/mcp), [Docker](https://hermesagent.com/docs/user-guide/docker) |
| Jarvise filter | This doc + Stage A isolation in `docs/ops/hermes-stage-a.md` |
| Doctrine RAG | **Out of scope** — keep Hermes notes out of `jarvise_doctrine` |
| Research notebook | Stack-gap notebook `46cb8581-a191-4a90-a359-6e82dd1d4c04` only. Doctrine notebook `14e11c63` stays trading rules. |

## What Jarvise uses today

| Capability | Jarvise |
| --- | --- |
| Hermes gateway as digest producer | **Allowed** — opt-in `hermes` Compose profile; n8n 07:00/19:00 Bangkok slots; jobs read `/digests` read-only |
| `/v1/runs` toolsets | **`web` and `mcp-jarvise-context`**. `skills` is removed because `skill_manage` is a persistent write path. CLI stays `web` plus `no_mcp`. MCP may still list `skill_view` / `skills_list`. |
| Hermes memory, USER.md, session search | **Not Jarvise truth.** Digest text may mention them. SQLite and Qdrant doctrine stay the controlled stores. |
| Hermes skills / Skills Hub / `/learn` | **Research context only.** Do not enable the `skills` toolset on the VPS gateway. |
| Hermes cron / messaging gateway | **Not the Jarvise control plane.** n8n owns ingest and digest slots. |
| Community trading stories (StrategyQuant, Polymarket, 24/7 crosschain) | **Forbidden as execution or paper fills.** Context only, and never a signal. |
| Live orders / kill switch / universe | Unchanged. Hermes output never enqueues, sizes, or raises confidence. |

## Knowledge model (official, then Jarvise filter)

Hermes keeps two curated files under `~/.hermes/memories/` (or the named profile):

- `MEMORY.md` — agent notes, default 2,200 characters
- `USER.md` — user profile, default 1,375 characters

Both inject as a frozen snapshot at session start. Mid-session writes persist to disk and appear in the system prompt after `/new`, compaction, or the next session. `session_search` is FTS5 over `state.db`. Official practice: `/new` at topic or day boundaries so the learning loop can run.

File roles from [Which File Does What?](https://hermesagent.com/docs/user-guide/which-file-does-what):

- `SOUL.md` — who the agent is
- `USER.md` — who the owner is
- `MEMORY.md` — what the agent learned
- `AGENTS.md` / `.hermes.md` — what the project needs

Jarvise keeps trading rules in `AGENTS.md` and the doctrine notebook. Hermes memory is not a second doctrine store.

## Skills model (official, then Jarvise filter)

Skills are on-demand `SKILL.md` documents, agentskills.io compatible, with progressive disclosure: `skills_list` → `skill_view(name)` → `skill_view(name, path)`. `/learn` authors a skill from sources. `skill_manage` is the write path. The curator maintains agent-created skills; LLM consolidation is opt-in. Hub installs go through a security scan; `skills.sh` and ClawHub are refused for new sourcing.

Jarvise already uses Cursor skills (`.cursor/skills/`) for agent work. That is a different surface from the Hermes VPS skill store. Do not copy Hermes hub skills onto the VPS gateway, and do not enable `skill_manage` there.

## Named NousResearch repos

| Repo | Status (read 2026-12-31) | Jarvise stance |
| --- | --- | --- |
| [hermes-agent](https://github.com/NousResearch/hermes-agent) | Active | Runtime already pinned at v0.23.4. Overlay knowledge only. |
| [hermes-agent-self-evolution](https://github.com/NousResearch/hermes-agent-self-evolution) | Active | Holdout-gated skill/prompt evolution. `--apply` does not deploy. Do not auto-apply into doctrine or the gateway. |
| [hermes-paperclip-adapter](https://github.com/NousResearch/hermes-paperclip-adapter) | Active | Paperclip employee adapter. Do not install as Jarvise jobs/n8n. |
| [Hermes-Function-Calling](https://github.com/NousResearch/Hermes-Function-Calling) | Active | Hermes 2 Pro / Hermes 3 tool-call format. yfinance demo is not Jarvise numeric truth. |
| [autonovel](https://github.com/NousResearch/autonovel) | Active | Fiction pipeline. Evaluate–keep/discard is a research-method pattern only. |
| `tropos` | **404** | No such NousResearch repo. |
| [atropos](https://github.com/NousResearch/atropos) | **Archived** | Closest match. Hermes learning path names Atropos for RL training. Do not add to compose. |
| [tinker-atropos](https://github.com/NousResearch/tinker-atropos) | Active | Atropos + Tinker LoRA glue. Research only. |

## Allowed vs forbidden

**Allowed**

- Read official Hermes docs and the research note as chat context.
- Query stack-gap notebook `46cb8581` for this overlay.
- Keep the existing VPS Hermes digest path as documented in Stage A.

**Forbidden**

- Index Hermes docs, this map, or the research note into `jarvise_doctrine`.
- Add Hermes sources to doctrine notebook `14e11c63`.
- Enable Hermes `skills` / `skill_manage` on the VPS gateway.
- Install Paperclip, Atropos, autonovel, or Function-Calling as Jarvise runtime.
- Treat Hermes, community trading stories, or yfinance demos as prices, paper fills, or live orders.
- Change floors 0.55/0.70, `same_side_hold`, 1.5× ATR, live flag, universe, or VPS `.env`.
- Bump the Hermes image from current docs.

## Related ops

- Stage A isolation: [`docs/ops/hermes-stage-a.md`](../ops/hermes-stage-a.md)
- MCP server-set proposal: [`docs/research/2026-12-09-hermes-mcp-server-set.md`](../research/2026-12-09-hermes-mcp-server-set.md)
- Reviewer profile: [`docs/ops/hermes-reviewer.md`](../ops/hermes-reviewer.md)
