#!/usr/bin/env bash
set -euo pipefail
echo "=== stage workflows (skip live reconcile) ==="
docker exec jarvise-n8n-1 sh -c 'rm -rf /tmp/wf-import && mkdir -p /tmp/wf-import && cp /workflows/*.json /tmp/wf-import/ && rm -f /tmp/wf-import/jarvise-live-reconcile.json && ls -1 /tmp/wf-import'
echo "=== import ==="
docker exec jarvise-n8n-1 n8n import:workflow --separate --input=/tmp/wf-import
echo "=== list ==="
docker exec jarvise-n8n-1 n8n list:workflow
