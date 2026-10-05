#!/bin/bash
set -eu
echo "===DF==="
df -h /
echo "===DOCKER_DF==="
docker system df
echo "===CONTAINERD==="
du -sh /var/lib/containerd /var/lib/docker 2>/dev/null || true
echo "===COMPOSE_PS==="
cd /opt/jarvise
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
echo "===HEALTHZ==="
TS_IP=$(tailscale ip -4)
curl -fsS "http://${TS_IP}:8080/healthz" && echo
echo "===OPT_SIZES==="
du -sh /opt/jarvise /opt/actions-runner /opt/t4trip /opt/t4trip-runner 2>/dev/null
echo "===DONE==="
