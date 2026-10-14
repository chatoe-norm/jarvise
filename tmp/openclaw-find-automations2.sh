#!/usr/bin/env bash
set -euo pipefail
echo "=== named files ==="
find /opt/jarvise/data/openclaw \
  \( -path '*/cache/*' -o -path '*/npm/*' -o -path '*/extensions/*' -o -name '*.sqlite*' \) -prune \
  -o -type f -print 2>/dev/null | head -200
echo "=== rg names (no cache) ==="
grep -RIl --exclude-dir=cache --exclude-dir=npm --exclude-dir=extensions --exclude='*.sqlite*' \
  -e "Memory Dreaming" -e "Skill collection" -e "dreaming" \
  /opt/jarvise/data/openclaw/state /opt/jarvise/data/openclaw/agents /opt/jarvise/data/openclaw/workspace \
  /opt/jarvise/data/openclaw/skill-workshop /opt/jarvise/data/openclaw/cron \
  /opt/jarvise/data/openclaw/automations 2>/dev/null | head -30 || true
echo "=== dirs of interest ==="
ls -la /opt/jarvise/data/openclaw/state 2>/dev/null | head
ls /opt/jarvise/data/openclaw | head -40
echo "=== cron help ==="
docker exec jarvise-openclaw-1 openclaw cron --help 2>&1 | head -40 || true
docker exec jarvise-openclaw-1 openclaw automation --help 2>&1 | head -20 || true
