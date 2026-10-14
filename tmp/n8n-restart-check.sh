#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-n8n-1 n8n list:workflow
echo "=== log tail ==="
docker logs jarvise-n8n-1 --since 4m 2>&1 | tail -50
