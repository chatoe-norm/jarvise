#!/usr/bin/env bash
set -euo pipefail

echo "=== Remove anonymous dangling volumes ==="
while IFS= read -r v; do
  [ -z "$v" ] && continue
  if [[ "$v" =~ ^[0-9a-f]{64}$ ]]; then
    size=$(du -sh "$(docker volume inspect -f '{{.Mountpoint}}' "$v")" 2>/dev/null | awk '{print $1}')
    echo "removing anonymous dangling $v ($size)"
    docker volume rm "$v" || echo "warn: keep $v"
  else
    echo "REFUSING $v"
  fi
done < <(docker volume ls -q -f dangling=true)

echo
echo "=== actions-runner size ==="
du -xh --max-depth=2 /opt/actions-runner 2>/dev/null | sort -hr | head -20

echo
echo "=== Older unused build cache (>48h, unused) ==="
docker builder prune -f --filter until=48h || true

echo
echo "=== FINAL ==="
df -h /
free -h
docker system df
docker volume ls | grep -E 'jarvise_|t4trip_'
docker ps -q | wc -l
echo containers_running
