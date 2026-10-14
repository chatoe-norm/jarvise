#!/bin/bash
set -euo pipefail
cd /opt/jarvise
target=$(date -u -d '2026-10-07 05:18:05' +%s)
now=$(date -u +%s)
wait=$((target - now))
if [ "$wait" -gt 0 ]; then
  echo "waiting ${wait}s for migration lock expiry"
  sleep "$wait"
fi
echo "starting at $(date -u)"
docker update --restart=unless-stopped jarvise-openclaw-1 >/dev/null
docker start jarvise-openclaw-1
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
  sleep 15
  st=$(docker inspect jarvise-openclaw-1 --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}} oom={{.State.OOMKilled}}')
  echo "try_${i} ${st} $(date -u +%H:%M:%S)"
  case "$st" in
    *" healthy"*) break ;;
  esac
  if ! docker inspect jarvise-openclaw-1 --format '{{.State.Status}}' | grep -qx running; then
    echo "not running"
    docker logs --tail 20 jarvise-openclaw-1 2>&1 | tail -20
    exit 1
  fi
done
docker inspect jarvise-openclaw-1 --format 'mem={{.HostConfig.Memory}} nano={{.HostConfig.NanoCpus}} health={{if .State.Health}}{{.State.Health.Status}}{{end}}'
docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}' jarvise-openclaw-1
ip=$(awk -F= '$1=="TAILSCALE_IP"{print $2; exit}' .env)
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "http://${ip}:18789/" || echo fail)
echo "ui_http=${code}"
docker logs --tail 30 jarvise-openclaw-1 2>&1 | grep -E 'ready|listening|FATAL|heap|migration|lease|error|Error' | tail -20 || true
docker ps --filter name=learningyard --format '{{.Names}} {{.Status}}'
