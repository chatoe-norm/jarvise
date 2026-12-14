# Hermes Reviewer MVP — progress (branch feat/hermes-reviewer-mvp)
Updated: 2026-12-14 03:35 BKK by J.A.R.V.I.S.E (Project Leader)

Sources: spec rev 4 (docs/ops/hermes-reviewer.md), matrix rev 6 (docs/ops/hermes-reviewer-test-matrix.md), fixtures tests/fixtures/reviewer/.
Worktree (MacBook): worktrees/feat-hermes-reviewer-mvp, base origin/main 14142fc. Prompts + logs: worktrees/_agent-notes/reviewer/p1.txt p2.txt p3.txt (+ .log).
Approval: Chana 02:23 BKK covers implement, review, <=2 Codex rounds, push, open PR. NO merge, NO VPS.

## Plan
- [x] Worktree + sources copied; Trader verify.py ALL OK on the Mac
- [x] WIP backup: docs + fixtures committed and pushed (no PR)
- [ ] Pass 1 cursor-agent (grok-4.7-xhigh): jobs side (settings, bundle, hermes_review table, budget guard, prepare/finish, send_owner_message, tests A3/A4 B C D F) — started 03:20 BKK
- [ ] Pass 2: hermes-ingest /review + reviewer Hermes profile + compose (A1 A2 A5-A7 F5 G1-G4)
- [ ] Pass 3: n8n workflow + render script (G5) + docs runbook + full checks
- [ ] Review round 1: Codex gpt-6.2-sol high (read-only) + Claude no-writes
- [ ] Fix round via cursor-agent, review round 2
- [ ] Open PR only with 0 HIGH / 0 MED from both reviewers

## Notes
- Claude CLI on the Mac at 03:20 BKK: claude 2.1.316 installed but "Not logged in · Please run /login" in the non-interactive shell -> Codex-only review unless that changes.
- After every pass/fix round: commit "wip: ..." and push (never amend/force/--no-verify; gh login must be chatoe-norm).

## Update 2026-12-14 05:55 BKK
- Pass 1 c81b50a (jobs core), pass 2 05c2023 (hermes-ingest /review + reviewer profile), pass 3 4731f74 (n8n + render + docs) committed; 4731f74 pushed (pre-push full suite green: 9632 passed).
- Codex r1 (gpt-6.2-sol high): CHANGES-NEEDED HIGH=4 MED=9 LOW=2 -> codex-r1-findings.md.
- Fix round 1 running: cursor-agent, prompt fix1.txt, log fix1.log. Leader decision: new HMAC ticket secret JARVISE_HERMES_REVIEW_TICKET_KEY (owner-OK deploy step).
- Claude CLI: "Not logged in" (03:20 and 05:00 BKK) -> Codex-only review so far.
- Next: when fix1 commits -> wip push -> Codex round 2 (last). PR only with 0 HIGH / 0 MED.

## Update 2026-12-14 06:30 BKK
- Fix round 1 committed 4f161b6 (all 15 Codex r1 findings reported fixed). Push follows.
- Next: Codex round 2 (last). No PR regardless: signed-ticket design (JARVISE_HERMES_REVIEW_TICKET_KEY) needs Chana OK.

## Update 2026-12-14 07:00 BKK
- Codex r2: CHANGES-NEEDED HIGH=4 MED=6 LOW=1 -> codex-r2-findings.md. Max 2 Codex rounds reached; STOP. No PR. HEAD cf5a2af (pushed).

## Update 2026-12-14 09:40 BKK
- Chana approved (09:34 BKK) the budget+ticket redesign, secret NAME JARVISE_HERMES_REVIEW_TICKET_KEY (code + .env.example only), and a 3rd Codex round. Next: fix2 cursor-agent round -> full suite -> Codex r3 + Claude co-review -> PR if 0 HIGH/0 MED.
