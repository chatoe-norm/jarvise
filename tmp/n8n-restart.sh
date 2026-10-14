#!/usr/bin/env bash
set -euo pipefail
docker restart jarvise-n8n-1
for i in $(seq 1 18); do
  st=$(docker inspect -f '{{.State.Health.Status}}' jarvise-n8n-1)
  echo "try $i $st"
  if [ "$st" = "healthy" ]; then
    break
  fi
  sleep 5
done
echo "=== activation log ==="
docker logs jarvise-n8n-1 --since 3m 2>&1 | grep -Ei 'Activating|Activated|published|deactivat|error|Jarvise' | tail -40
echo "=== list ==="
docker exec jarvise-n8n-1 n8n list:workflow
