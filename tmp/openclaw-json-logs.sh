#!/bin/bash
set -u
id=$(docker inspect jarvise-openclaw-1 --format '{{.Id}}')
log="/var/lib/docker/containers/${id}/${id}-json.log"
echo "log=$log"
python3 - "$log" << 'PY'
import json, sys
path = sys.argv[1]
n = 0
with open(path, "r", encoding="utf-8", errors="replace") as f:
    for line in f:
        try:
            rec = json.loads(line)
        except Exception:
            continue
        ts = rec.get("time", "")
        if ts < "2026-10-07T05:18:00":
            continue
        n += 1
        msg = rec.get("log", "").rstrip()
        print(f"{ts} {msg}")
print("--- count", n)
PY
echo "=== HEALTH ==="
docker inspect jarvise-openclaw-1 --format '{{range .State.Health.Log}}{{.Start}} exit={{.ExitCode}} {{.Output}}{{println "---"}}{{end}}'
