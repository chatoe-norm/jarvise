# OpenClaw archive

Retired 2026-12-10. These files are history only. They are not deployed, not mounted, and not imported.

Hermes writes the news digest at `data/hermes/digests`. The owner runbook is `docs/ops/hermes-stage-a.md`.

Layout matches the old repo paths:

- `plugins/jarvise-openclaw/` — skills pack
- `config/openclaw/` — example gateway config and the ingest watchlist
- `infra/docker/seed-openclaw-config.sh` and `seed-openclaw-ingest-agent.sh`
- `scripts/verify_openclaw_paper_pipeline.py`
- `data/openclaw/` — tracked export placeholders only

Host `data/openclaw` on the VPS is a separate owner decision. Deploy does not delete it. Tactic notes may still be dropped in `data/openclaw/exports` for `jarvise rag sync-openclaw`.
