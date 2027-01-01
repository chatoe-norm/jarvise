# Hermes knowledge, skills, tactics, and use cases vs Jarvise

**Research overlay — not trading doctrine.** Do not index this page, Hermes vendor docs, GitHub READMEs, or community user stories into Qdrant `jarvise_doctrine`. Do not silent-merge them into SQLite or the paper ledger. Do not retune analyzer floors **0.55 / 0.70**, do not change `same_side_hold`, and do not set `JARVISE_LIVE_TRADING=true`.

Queried **2026-12-31**. Official docs: [hermesagent.com/docs](https://hermesagent.com/docs). Filter map: [`docs/hermes/hermes-for-jarvise.md`](../hermes/hermes-for-jarvise.md). Local digest: [`data/analytics/sources/hermes-agent-jarvise.txt`](../../data/analytics/sources/hermes-agent-jarvise.txt).

| Surface | Id / URL |
| --- | --- |
| Doctrine (rules only; not a Hermes source) | [`jarvise`](https://notebook.google.com/notebook/14e11c63-e2ee-4b49-898f-b0cc4c61cb4e) `14e11c63-e2ee-4b49-898f-b0cc4c61cb4e` |
| Research notebook (this overlay) | [Jarvise autotrade stack gap](https://notebook.google.com/notebook/46cb8581-a191-4a90-a359-6e82dd1d4c04) `46cb8581-a191-4a90-a359-6e82dd1d4c04` |
| Jarvise Hermes pin | `nousresearch/hermes-agent:v0.23.4` / `8fc0374447313e276f6b9a2764bfc750190c966a` |

Weight official docs and repo READMEs. Community user stories are anecdotes. Current docs are newer than the pinned runtime.

---

## Knowledge

Hermes knowledge is a closed learning loop: curated memory, skills, and session recall. [Memory docs](https://hermesagent.com/docs/user-guide/features/memory) and [Memory in Plain English](https://hermesagent.com/docs/getting-started/memory-explained):

- `MEMORY.md` holds environment facts, conventions, and lessons (default 2,200 chars).
- `USER.md` holds owner preferences (default 1,375 chars).
- Both load as a frozen snapshot at session start. Writes persist immediately and reach the prompt after a session boundary.
- `session_search` is FTS5 over past conversations in `state.db`. Memory is always-on facts; session search is "did we discuss X?"
- Messaging sessions last until `/new`. Official advice is to reset at task, topic, or day boundaries.
- `memory.write_approval` can stage writes. Background review can save memory or patch skills after a turn.
- Long procedures belong in a skill, not in the 2,200-character memory budget.

[Which File Does What?](https://hermesagent.com/docs/user-guide/which-file-does-what) and [Context Files](https://hermesagent.com/docs/user-guide/features/context-files): `SOUL.md` is identity, `USER.md` is the owner, `MEMORY.md` is learned notes, `AGENTS.md` is project rules. One project-context type per session. Startup scans project files for injection.

**Jarvise implication.** Trading doctrine stays the Gemini notebook `14e11c63` plus allowlisted Qdrant extracts. Hermes memory on the VPS is gateway state, not a second rule book. Digests remain immutable research context under `data/hermes/digests`.

---

## Skills

[Skills System](https://hermesagent.com/docs/user-guide/features/skills): skills are on-demand knowledge documents. Source of truth is `~/.hermes/skills/`. Progressive disclosure keeps the index small (~3k tokens) until `skill_view` loads a skill or a `references/` file.

Techniques:

- `/skill-name` slash commands; stack up to five leading skills; bundles in `~/.hermes/skill-bundles/`.
- `/learn` turns a path, URL, or just-finished workflow into a `SKILL.md`. Large sources become knowledge-base skills with distilled `references/`, not verbatim copies.
- `skill_manage` create/patch/delete. Prefer targeted `patch`. `skills.write_approval` stages writes.
- Background review patches skills after retries, repeated tool failure, or a skill that turned out wrong.
- Skills store procedures; memory stores small always-on facts.
- Hub trust: builtin, official, trusted repos, community. New sourcing from `skills.sh` and ClawHub is refused. Project skills need `hermes skills trust` and a scan.
- [Curator](https://hermesagent.com/docs/user-guide/features/curator) maintains agent-created skills: stale at 14 days, archive at 30. LLM consolidation is off by default. Hub skills are off-limits. Lock/pin stop agent mutation.

**Jarvise implication.** Stage A already removed the `skills` toolset from `/v1/runs` because `skill_manage` is a persistent write path. MCP may still list `skills_list` / `skill_view`. Cursor skills in this repo stay the agent procedure surface. Do not install Hermes hub skills onto the VPS gateway from this overlay.

---

## Tactics and techniques

From [Tips](https://hermesagent.com/docs/guides/tips), [Delegation](https://hermesagent.com/docs/guides/delegation-patterns), [Daily Briefing](https://hermesagent.com/docs/guides/daily-briefing-bot), and [Automation Blueprints](https://hermesagent.com/docs/guides/automation-blueprints):

- Put recurring rules in `AGENTS.md`. Keep memory for facts and skills for procedures.
- `/compress` before the context limit. Keep the system prompt stable for cache hits.
- `delegate_task` children get only `goal` and `context`, not parent history. Defaults: `max_concurrent_children` 10, `max_spawn_depth` 1. Durable work belongs on cron, not delegation.
- Cron jobs start a fresh session, so the prompt must be self-contained. `[SILENT]` suppresses delivery when there is nothing to report.
- Delivery targets include origin, local, Telegram, Discord, Slack, and GitHub comments.
- Untrusted code: `terminal.backend: docker`. Never combine `GATEWAY_ALLOW_ALL_USERS` with terminal.
- Gateway auth is fail-closed: no allowlist and no allow-all means deny.

[Security](https://hermesagent.com/docs/user-guide/security), [MCP](https://hermesagent.com/docs/user-guide/features/mcp), [Docker](https://hermesagent.com/docs/user-guide/docker): stdio MCP gets a baseline env only; per-server `tools.include` / `tools.exclude`; Docker state mounts at `/opt/data`. These match Stage A isolation, not a reason to loosen it.

**Jarvise implication.** n8n remains the scheduler. Hermes cron is not a second jobs plane. Delegation and terminal stay off the VPS `/v1/runs` toolset.

---

## Use cases

[Learning Path](https://hermesagent.com/docs/getting-started/learning-path) lists CLI assistant, Telegram/Discord bot, cron automation, specialist agents, custom tools/skills, Python library, and RL training powered by [Atropos](https://github.com/NousResearch/atropos).

Official tutorials:

- Daily briefing bot: morning web search, top stories with links, Telegram/Discord delivery.
- Team Telegram assistant.
- GitHub PR review agent and webhook comments.
- Automation blueprints: nightly issue triage, PR review, docs drift, CVE audit, deploy verify, competitor scout, weekly AI digest, arXiv → Obsidian.

[User Stories](https://hermesagent.com/docs/user-stories) (read 2026-12-31) is a live catalog: **440** stories, **15** categories, **11** sources. Patterns that match Hermes docs: daily research briefs, cron ledgers, skill packs, Obsidian/memory backbones, skill-audit crons. Patterns Jarvise must not copy: community trading bots (StrategyQuant backtests, Polymarket, 24/7 crosschain). Those stories are not Jarvise fills, not paper EV, and not a reason to change floors.

Jarvise already runs one Hermes use case: scheduled research digests. That path stays context for the owner. It does not enqueue paper or assist orders.

---

## Named repos

| Repo | Finding | Jarvise |
| --- | --- | --- |
| [hermes-agent](https://github.com/NousResearch/hermes-agent) | Self-improving agent: memory, skills, gateway, cron, MCP, delegation, batch trajectories. Official docs at hermesagent.com. | Already the digest runtime, pinned. |
| [hermes-agent-self-evolution](https://github.com/NousResearch/hermes-agent-self-evolution) | Evolve skills/prompts with DSPy + GEPA. Holdout + paired permutation *p* < 0.05. `--apply` rewrites a local skill only; no commit, PR, or deploy. Session import needs consent. | Do not auto-apply into doctrine, paper, or the VPS skill store. |
| [hermes-paperclip-adapter](https://github.com/NousResearch/hermes-paperclip-adapter) | Runs Hermes as a Paperclip employee via `hermes chat -q`. Syncs Paperclip and `~/.hermes/skills/`. Toolsets include terminal, file, web, browser, code_execution. | Do not install. n8n/jobs stay the control plane. |
| [Hermes-Function-Calling](https://github.com/NousResearch/Hermes-Function-Calling) | Hermes 2 Pro / Hermes 3 ChatML tool calls (`<tools>`, `<tool_call>`, `<tool_response>`), optional Hermes 3 `<scratch_pad>`, JSON mode with a schema. Demo tools use yfinance. | Format reference only. yfinance is not SQLite truth. |
| [autonovel](https://github.com/NousResearch/autonovel) | Autonomous novel pipeline. Modify–evaluate–keep/discard, mechanical slop scan plus LLM judge, dual-persona review. | Research-method pattern only. Not a trading tool. |
| `NousResearch/tropos` | GitHub **404** on 2026-12-31. | Do not cite as a dependency. |
| [atropos](https://github.com/NousResearch/atropos) | Archived LLM RL gym. Trajectory API, dataset/game/RLAIF/tool-calling/code/multimodal envs. Learning path names it for "I want to train models". | Do not add to compose. Archived: no security patches. |
| [tinker-atropos](https://github.com/NousResearch/tinker-atropos) | Active glue from Atropos envs to the Tinker LoRA API. | Research only. |

---

## Version drift vs v0.23.4

Current docs describe features that may postdate the Jarvise pin. Record them; do not bump the image from this note.

- Curator adopt/lock/ledger and opt-in consolidate
- `/journey` learning timeline
- Skill blueprints and `/suggestions`
- s6-supervised `gateway run` in the official image
- Docker WAL virtiofs note tagged `v2026.9.14`
- NVIDIA SkillEvaluator advisory scan
- `skills.sh` / ClawHub refusal
- Background-review defer on a managed local GPU

Stage A already verified v0.23.4 source for toolsets, `skill_manage`, and Docker entrypoint. Treat current docs as upstream context.

---

## Open gaps

- User-stories markdown via `.md` was a stub in one worker scrape; the HTML page is the catalog. Re-read HTML if a later note needs category counts.
- Atropos is archived; Hermes docs still link it for RL. Jarvise does not run that pipeline.
- `tropos` was the requested name. Evidence supports Atropos, not a missing private repo.
- This overlay does not change VPS Hermes config, toolsets, or the image pin.

---

## Hard rules this note does not change

Live off. VPS `.env` untouched. Floors 0.55/0.70. Analyzer formula. 1.5× ATR stop. `flat_exit`. `same_side_hold`. Universe owner-controlled. Hermes output is not a trade signal.
