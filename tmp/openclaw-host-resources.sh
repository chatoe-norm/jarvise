#!/usr/bin/env bash
set -u
cd /opt/jarvise
echo "=== HOST ==="
nproc
free -h
echo "TAILSCALE=$(tailscale ip -4 2>/dev/null || true)"
echo "=== OPENCLAW INSPECT ==="
docker inspect jarvise-openclaw-1 --format 'mem={{.HostConfig.Memory}} swap={{.HostConfig.MemorySwap}} nano={{.HostConfig.NanoCpus}} pids={{.HostConfig.PidsLimit}} oom={{.State.OOMKilled}} status={{.State.Status}}'
echo "=== NODE_OPTIONS ==="
docker inspect jarvise-openclaw-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep -E 'NODE_OPTIONS|OPENCLAW_IMAGE|GEMINI' || true
echo "=== STATS ==="
docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}'
echo "=== COMPOSE LIMITS ==="
awk '/^  [a-z]/ {svc=$1} /mem_limit:|cpus:/ {print svc, $0}' docker-compose.yml
echo "=== LEARNINGYARD MEM ==="
docker stats --no-stream --format '{{.Name}} mem={{.MemUsage}}' $(docker ps -q --filter name=learningyard)
