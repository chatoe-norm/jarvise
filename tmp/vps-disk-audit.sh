#!/usr/bin/env bash
set -euo pipefail

echo "=== RUNNING CONTAINERS ==="
docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
echo

echo "=== DANGLING VOLUME DETAIL ==="
while IFS= read -r v; do
  [ -z "$v" ] && continue
  mp=$(docker volume inspect -f '{{.Mountpoint}}' "$v")
  labels=$(docker volume inspect -f '{{json .Labels}}' "$v")
  size=$(du -sh "$mp" 2>/dev/null | awk '{print $1}')
  echo "VOL $v size=$size labels=$labels"
done < <(docker volume ls -q -f dangling=true)
echo

echo "=== NAMED LEFTOVER LOOKALIKES ==="
docker volume ls
echo

echo "=== IMAGES NOT USED BY ANY CONTAINER ==="
while IFS= read -r line; do
  id=$(echo "$line" | awk '{print $3}')
  repo=$(echo "$line" | awk '{print $1":"$2}')
  used=$(docker ps -a --filter "ancestor=$id" -q | wc -l)
  if [ "$used" = "0" ]; then
    size=$(echo "$line" | awk '{print $7}')
    echo "UNUSED $repo $id $size"
  fi
done < <(docker images --format '{{.Repository}} {{.Tag}} {{.ID}} {{.Size}}')
echo

echo "=== DOCKER ROOT ==="
du -xh --max-depth=1 /var/lib/docker 2>/dev/null | sort -hr | head -15
echo

echo "=== DATA DIRS ==="
du -sh /opt/jarvise/data /opt/t4trip /opt/t4trip-runner /tmp /var/tmp /var/cache/apt 2>/dev/null || true
echo

echo "=== JOURNAL ==="
journalctl --disk-usage 2>/dev/null || true
echo

echo "=== OPENCLAW IMAGE IN USE ==="
docker ps --filter name=openclaw --format '{{.Names}} {{.Image}}' || true
docker images 'ghcr.io/openclaw/openclaw' --format '{{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' || true
