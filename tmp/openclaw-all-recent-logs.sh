#!/bin/bash
set -u
id=$(docker inspect jarvise-openclaw-1 --format '{{.Id}}')
log="/var/lib/docker/containers/${id}/${id}-json.log"
python3 - "$log" << 'PY'
import json, sys
path = sys.argv[1]
with open(path, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        rec = json.loads(line)
        ts = rec.get("time", "")
        if ts < "2026-10-07T05:13:00":
            continue
        msg = rec.get("log", "").replace("\n", " ")
        if len(msg) > 240:
            msg = msg[:240] + "..."
        print(f"{ts} {msg}")
PY
echo "=== RESTART COUNT ==="
docker inspect jarvise-openclaw-1 --format 'restarts={{.RestartCount}} status={{.State.Status}}'
echo "=== PS ==="
ps aux | awk 'NR==1 || /openclaw|18789/ {print}'
