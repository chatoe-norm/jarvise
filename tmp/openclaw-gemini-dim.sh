#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 sed -n '190,260p' /app/docs/reference/memory-config.md
