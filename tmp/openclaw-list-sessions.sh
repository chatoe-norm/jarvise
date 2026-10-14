#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 openclaw sessions --help 2>&1 | head -50
echo "==== list ===="
docker exec jarvise-openclaw-1 openclaw sessions 2>&1 | head -80
echo "==== researcher memory ===="
docker exec jarvise-openclaw-1 sh -c 'ls -la /home/node/.openclaw/workspace/researcher/memory 2>&1 | head -30'
