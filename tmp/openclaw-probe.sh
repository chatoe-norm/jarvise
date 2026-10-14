#!/usr/bin/env bash
set -u
for i in 1 2 3 4 5 6 7 8 9 10 12 14 16; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://100.93.110.48:18789/ || echo fail)
  echo "try_$i $code"
  if [ "$code" = "200" ]; then
    break
  fi
  sleep 10
done
echo "=== HEALTH ==="
docker inspect jarvise-openclaw-1 --format 'Status={{.State.Status}} Health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'
echo "=== LISTEN ==="
ss -lntp | grep 18789 || true
echo "=== LOG TAIL ==="
docker logs --tail 40 jarvise-openclaw-1 2>&1 | grep -E 'ready|listening|error|Error|fail|reachable|memory' || true
echo "=== MEM ==="
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' jarvise-openclaw-1
