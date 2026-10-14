#!/usr/bin/env bash
set -euo pipefail
echo "=== redis last payloads (keys + at_ms) ==="
docker exec jarvise-redis-1 redis-cli --scan --pattern 'jarvise:*' 
echo "---"
for k in jarvise:ingest:last jarvise:paper:last jarvise:paper:expire:last jarvise:risk_monitor:last jarvise:ingest:health jarvise:paper_auto:last jarvise:rag:last; do
  echo "KEY $k"
  docker exec jarvise-redis-1 redis-cli GET "$k" | python3 -c 'import sys,json
raw=sys.stdin.read().strip()
print(raw[:500])'
  echo
done
echo "=== jobs logs since Oct 8 ==="
docker logs jarvise-jobs-1 --since 36h 2>&1 | grep -Ei 'POST /jobs|ingest|paper-run|error|409' | tail -40
echo "=== n8n recent ==="
docker logs jarvise-n8n-1 --since 36h 2>&1 | grep -Ei 'workflow|error|activat|Jarvise' | tail -40
echo "=== n8n db workflows ==="
docker exec jarvise-n8n-1 sh -c 'ls /home/node/.n8n 2>/dev/null | head'
# sqlite if present
docker exec jarvise-n8n-1 sh -c 'find /home/node/.n8n -name "*.sqlite" -o -name "database.sqlite" | head'
