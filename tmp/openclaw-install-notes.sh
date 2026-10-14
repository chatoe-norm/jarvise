#!/usr/bin/env bash
set -euo pipefail
sed -i 's/\r$//' /tmp/openclaw-list-sessions.sh /tmp/openclaw-ingest-task.md /tmp/2026-10-14-*.md
bash /tmp/openclaw-list-sessions.sh
for agent in chief researcher; do
  dest="/opt/jarvise/data/openclaw/workspace/${agent}/memory"
  mkdir -p "$dest"
  cp -f \
    /tmp/2026-10-14-binance-futures-10-to-50.md \
    /tmp/2026-10-14-rumers-3r-and-sneaky-pivot.md \
    /tmp/2026-10-14-youtube-notes-vs-jarvise.md \
    /tmp/2026-10-14-claude-tradingview-mcp.md \
    /tmp/2026-10-14-humbled-trader-ai-pnl.md \
    "$dest/"
  chown -R 1000:1000 "$dest"
  echo "==== $agent ===="
  ls -la "$dest"
done
