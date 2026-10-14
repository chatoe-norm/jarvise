#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 sh -c 'find /app -iname "*memory-lancedb*" -o -iname "*memory*lance*" | head -50'
echo "===="
docker exec jarvise-openclaw-1 sh -c 'ls /app/dist/extensions 2>/dev/null | head -40'
