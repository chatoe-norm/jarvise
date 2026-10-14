#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 sh -c "grep -n -i -E 'gemini-embedding|embedding-001|text-embedding-004|provider: .gemini' /app/docs/concepts/memory-search.md /app/docs/reference/memory-config.md /app/docs/plugins/memory-lancedb.md 2>/dev/null | head -60"
