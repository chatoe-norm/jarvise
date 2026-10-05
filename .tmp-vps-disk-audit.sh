#!/bin/bash
set -euo pipefail
echo "===DOCKER_ROOT==="
docker info 2>/dev/null | grep -E 'Docker Root Dir|Storage Driver'
echo "===VAR==="
du -xh --max-depth=1 /var 2>/dev/null | sort -hr | head -20
echo "===VAR_LIB==="
du -xh --max-depth=1 /var/lib 2>/dev/null | sort -hr | head -25
echo "===OVERLAY==="
du -sh /var/lib/docker/overlay2 /var/lib/containerd /var/lib/docker 2>/dev/null
ls /var/lib/docker/
