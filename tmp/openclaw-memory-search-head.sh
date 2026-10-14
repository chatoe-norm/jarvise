#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 sed -n '16,90p' /app/docs/concepts/memory-search.md
