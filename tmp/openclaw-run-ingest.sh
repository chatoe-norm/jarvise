#!/usr/bin/env bash
set -euo pipefail
sed -i 's/\r$//' /tmp/openclaw-ingest-task.md
docker cp /tmp/openclaw-ingest-task.md jarvise-openclaw-1:/tmp/openclaw-ingest-task.md
echo "==== index chief ===="
timeout 180 docker exec jarvise-openclaw-1 openclaw memory index --agent chief --verbose || echo "INDEX_CHIEF_EXIT:$?"
echo "==== index researcher ===="
timeout 180 docker exec jarvise-openclaw-1 openclaw memory index --agent researcher --verbose || echo "INDEX_RESEARCHER_EXIT:$?"
echo "==== agent turn ===="
docker exec jarvise-openclaw-1 openclaw agent \
  --agent chief \
  --session-key agent:chief:research-ingest-2026-10-14 \
  --message-file /tmp/openclaw-ingest-task.md \
  --thinking high \
  --timeout 600 \
  --json
