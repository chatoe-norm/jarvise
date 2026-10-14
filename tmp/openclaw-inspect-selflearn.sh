#!/usr/bin/env bash
set -euo pipefail
echo "==== self-learning.md ===="
docker exec jarvise-openclaw-1 sed -n '1,220p' /app/docs/tools/self-learning.md
echo
echo "==== agents list ===="
docker exec jarvise-openclaw-1 openclaw agents list 2>&1 | head -80
echo
echo "==== memory status ===="
docker exec jarvise-openclaw-1 openclaw memory status --agent chief 2>&1 | head -40
echo
echo "==== chief AGENTS.md ===="
docker exec jarvise-openclaw-1 sed -n '1,80p' /home/node/.openclaw/workspace/chief/AGENTS.md
echo
echo "==== root MEMORY? ===="
docker exec jarvise-openclaw-1 sh -c 'ls -la /home/node/.openclaw/workspace/MEMORY.md /home/node/.openclaw/workspace/chief/MEMORY.md 2>&1 | head'
