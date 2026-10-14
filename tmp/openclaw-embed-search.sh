#!/usr/bin/env bash
set -euo pipefail
sleep 20
docker logs jarvise-openclaw-1 --since 45s 2>&1 | grep -Ei 'memory-lancedb|invalid config|initialized|denied|allowConversation' | tail -20
echo "=== search ==="
docker exec jarvise-openclaw-1 openclaw ltm search paper-only --agent chief --limit 1
