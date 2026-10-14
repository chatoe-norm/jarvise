#!/bin/bash
set -u
docker update --restart=no jarvise-openclaw-1 >/dev/null
docker stop -t 20 jarvise-openclaw-1 >/dev/null || true
echo "stopped $(date -u)"
docker inspect jarvise-openclaw-1 --format 'status={{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} err={{.State.Error}} finished={{.State.FinishedAt}}'
echo "=== LOGS SINCE START ==="
docker logs --since 2026-10-07T05:18:00Z jarvise-openclaw-1 2>&1 | tail -80
