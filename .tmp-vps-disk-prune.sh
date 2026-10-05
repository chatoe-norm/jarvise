#!/bin/bash
set -euo pipefail

echo "===DF_BEFORE==="
df -h /

echo "===JOURNAL_VACUUM==="
journalctl --vacuum-size=200M || true

echo "===APT_CLEAN==="
apt-get clean
apt-get autoremove -y || true

echo "===DOCKER_CONTAINER_PRUNE==="
docker container prune -f || true

echo "===DOCKER_BUILDER_PRUNE==="
docker builder prune -af || true

echo "===DOCKER_IMAGE_PRUNE==="
docker image prune -a -f || true

echo "===TRUNCATE_FAT_LOGS==="
# Truncate any container logs larger than 100MB (log rotation already configured)
find /var/lib/docker/containers -name '*-json.log' -size +100M -print -exec truncate -s 0 {} \; 2>/dev/null || true

echo "===RUNNER_WORK_CLEAN==="
# Clean old runner work/diag older than 7 days; keep runner itself
if [ -d /opt/actions-runner/_work ]; then
  find /opt/actions-runner/_work -mindepth 1 -mtime +7 -print -delete 2>/dev/null || true
fi
if [ -d /opt/actions-runner/_diag ]; then
  find /opt/actions-runner/_diag -type f -mtime +7 -print -delete 2>/dev/null || true
fi
# Also clean t4trip-runner work caches if present and older than 7 days
if [ -d /opt/t4trip-runner/_work ]; then
  find /opt/t4trip-runner/_work -mindepth 1 -mtime +7 -print -delete 2>/dev/null || true
fi

echo "===TMP_CLEAN==="
find /tmp /var/tmp -type f -mtime +7 -size +50M -print -delete 2>/dev/null || true

echo "===DF_AFTER==="
df -h /
echo "===DOCKER_DF_AFTER==="
docker system df
