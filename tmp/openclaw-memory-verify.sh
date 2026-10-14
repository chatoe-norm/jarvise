#!/usr/bin/env bash
set -euo pipefail
for i in $(seq 1 24); do
  st=$(docker inspect -f '{{.State.Health.Status}}' jarvise-openclaw-1 2>/dev/null || echo missing)
  echo "try $i health=$st"
  if [ "$st" = "healthy" ]; then
    break
  fi
  sleep 5
done
echo "=== recent memory logs ==="
docker logs jarvise-openclaw-1 --since 3m 2>&1 | grep -Ei 'memory-lancedb|embedding|invalid config|error' | tail -40
echo "=== ltm stats ==="
docker exec jarvise-openclaw-1 openclaw ltm stats --agent chief || true
echo "=== plugin inspect snippet ==="
docker exec jarvise-openclaw-1 openclaw plugins inspect memory-lancedb --runtime --json 2>/dev/null | python3 -c 'import json,sys
raw=sys.stdin.read()
print(raw[:2500])' || true
