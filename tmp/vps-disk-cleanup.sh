#!/usr/bin/env bash
set -euo pipefail

echo "=== BEFORE ==="
df -h /
free -h
docker system df
echo

echo "=== 1) Prune unused build cache (keep in-use) ==="
docker builder prune -f
echo

echo "=== 2) Prune dangling images ==="
docker image prune -f
echo

echo "=== 3) Remove unused tagged images (not used by any container) ==="
# Only remove if truly unused by any container (running or stopped)
for img in jarvise-worker:local jarvise-web:local t4trip-qdrant-mcp:local; do
  id=$(docker images -q "$img" 2>/dev/null || true)
  if [ -z "$id" ]; then
    echo "skip missing $img"
    continue
  fi
  used=$(docker ps -a --filter "ancestor=$id" -q | wc -l)
  if [ "$used" = "0" ]; then
    echo "removing unused $img ($id)"
    docker rmi "$img" || echo "warn: could not remove $img"
  else
    echo "keep in-use $img"
  fi
done
echo

echo "=== 4) Remove anonymous dangling volumes only (NOT named jarvise_/t4trip_) ==="
while IFS= read -r v; do
  [ -z "$v" ] && continue
  # safety: only anonymous hex names (64 chars), never named volumes
  if [[ "$v" =~ ^[0-9a-f]{64}$ ]]; then
    labels=$(docker volume inspect -f '{{index .Labels "com.docker.volume.anonymous"}}' "$v" 2>/dev/null || true)
    if [ "$labels" = "true" ] || [ -n "$labels" ]; then
      echo "removing anonymous dangling volume $v"
      docker volume rm "$v" || echo "warn: could not remove $v"
    fi
  else
    echo "REFUSING named/non-anon volume $v"
  fi
done < <(docker volume ls -q -f dangling=true)
echo

echo "=== 5) apt cache + old journals ==="
apt-get clean || true
journalctl --vacuum-size=80M || true
echo

echo "=== 6) tmp + old docker buildx leftovers under /tmp ==="
find /tmp -maxdepth 1 -type f -mtime +3 -delete 2>/dev/null || true
rm -rf /var/tmp/docker-build* 2>/dev/null || true
echo

echo "=== 7) Drop page cache (safe; frees reclaimable RAM) ==="
sync
echo 3 > /proc/sys/vm/drop_caches || true
echo

echo "=== AFTER ==="
df -h /
free -h
docker system df
echo
echo "=== CONTAINERS STILL UP ==="
docker ps --format 'table {{.Names}}\t{{.Status}}' | head -30
echo
echo "=== NAMED VOLUMES STILL PRESENT ==="
docker volume ls | grep -E 'jarvise_|t4trip_' || true
