#!/usr/bin/env bash
set -euo pipefail
echo "==== MEMORY.md ===="
sed -n '1,220p' /opt/jarvise/data/openclaw/workspace/chief/MEMORY.md
echo
echo "==== SKILL.md ===="
sed -n '1,260p' /opt/jarvise/data/openclaw/agents/chief/agent/workshop-skills/jarvise-paper-trade-review/SKILL.md
echo
echo "==== exports mtime today? ===="
find /opt/jarvise/data/openclaw/exports -type f -newermt '2026-10-14 00:00' -printf '%T+ %p\n' || true
echo
echo "==== protected unchanged? ===="
stat -c '%y %n' \
  /opt/jarvise/data/openclaw/workspace/chief/USER.md \
  /opt/jarvise/data/openclaw/workspace/chief/SOUL.md \
  /opt/jarvise/data/openclaw/workspace/chief/IDENTITY.md \
  /opt/jarvise/plugins/jarvise-openclaw/skills/jarvise-paper-research/SKILL.md
echo
echo "==== reindex chief ===="
timeout 120 docker exec jarvise-openclaw-1 openclaw memory index --agent chief
echo
echo "==== skill visible? ===="
docker exec jarvise-openclaw-1 openclaw skills list --agent chief 2>&1 | grep -n -i -E 'jarvise-paper-trade-review|paper-trade' || true
