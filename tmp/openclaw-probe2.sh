#!/usr/bin/env bash
set -u
echo "bind=$(docker inspect jarvise-openclaw-1 --format '{{json .HostConfig.PortBindings}}')"
for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 http://100.93.110.48:18789/ || echo fail)
  echo "try_$i $code"
  if [ "$code" = "200" ]; then
    break
  fi
  sleep 8
done
echo "=== LOG ==="
docker logs --since 3m jarvise-openclaw-1 2>&1 | grep -E 'ready|listening|FATAL|heap out of memory' | tail -20
docker stats --no-stream --format 'cpu={{.CPUPerc}} mem={{.MemUsage}}' jarvise-openclaw-1
