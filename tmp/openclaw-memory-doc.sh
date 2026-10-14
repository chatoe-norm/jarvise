#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 cat /app/docs/plugins/memory-lancedb.md
echo
echo "========== REFERENCE =========="
docker exec jarvise-openclaw-1 cat /app/docs/plugins/reference/memory-lancedb.md
