#!/usr/bin/env bash
set -euo pipefail
echo "==== dreaming.md ===="
docker exec jarvise-openclaw-1 sed -n '1,180p' /app/docs/concepts/dreaming.md
echo
echo "==== memory-search index paths ===="
docker exec jarvise-openclaw-1 grep -n -E 'memory/|MEMORY.md|index|workspace' /app/docs/concepts/memory-search.md | head -60
echo
echo "==== workspace tree ===="
docker exec jarvise-openclaw-1 sh -c 'ls -la /home/node/.openclaw/workspace; echo --- chief ---; ls -la /home/node/.openclaw/workspace/chief; echo --- chief memory ---; ls -la /home/node/.openclaw/workspace/chief/memory 2>/dev/null || true; echo --- shared memory ---; ls -la /home/node/.openclaw/workspace/memory 2>/dev/null || true'
echo
echo "==== self-improve skills ===="
docker exec jarvise-openclaw-1 sh -c 'find /app /home/node/.openclaw -iname "*self*" -o -iname "*dream*" 2>/dev/null | head -40'
