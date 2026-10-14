#!/bin/bash
set -u
cd /opt/jarvise
echo "=== INSPECT ==="
docker inspect jarvise-openclaw-1 --format 'mem={{.HostConfig.Memory}} nano={{.HostConfig.NanoCpus}} status={{.State.Status}} oom={{.State.OOMKilled}} exit={{.State.ExitCode}} started={{.State.StartedAt}}'
docker inspect jarvise-openclaw-1 --format '{{if .State.Health}}health={{.State.Health.Status}} failing={{.State.Health.FailingStreak}}{{end}}'
echo "=== NODE ==="
docker inspect jarvise-openclaw-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep NODE_OPTIONS || true
echo "=== HEALTH LOG ==="
docker inspect jarvise-openclaw-1 --format '{{range .State.Health.Log}}{{.ExitCode}} {{.Output}}{{end}}' | tail -c 2000
echo "=== LOGS ==="
docker logs --tail 60 jarvise-openclaw-1 2>&1 | tail -60
echo "=== CURL ==="
ip=$(awk -F= '$1=="TAILSCALE_IP"{print $2; exit}' .env)
curl -sS -o /dev/null -w 'ui_http=%{http_code}\n' --max-time 8 "http://${ip}:18789/" || echo curl_fail
echo "=== NEIGHBORS ==="
docker ps --filter name=learningyard --format '{{.Names}} {{.Status}}'
docker ps --filter name=jarvise- --format '{{.Names}} {{.Status}}'
