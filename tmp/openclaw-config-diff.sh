#!/usr/bin/env bash
set -euo pipefail
cd /opt/jarvise
echo "=== container ==="
docker inspect jarvise-openclaw-1 --format 'created={{.Created}} started={{.State.StartedAt}} status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{end}}'
docker port jarvise-openclaw-1
echo "=== json files ==="
ls -l --time-style=long-iso /opt/jarvise/data/openclaw/openclaw.json* | head -20
python3 <<'PY'
import json
from pathlib import Path
root = Path("/opt/jarvise/data/openclaw")
files = ["openclaw.json", "openclaw.json.last-good", "openclaw.json.bak", "openclaw.json.bak.1"]
for name in files:
    p = root / name
    if not p.exists():
        print(name, "MISSING")
        continue
    d = json.loads(p.read_text(encoding="utf-8"))
    agents = (d.get("agents") or {}).get("entries") or {}
    ids = list(agents) if isinstance(agents, dict) else []
    themes = {}
    for aid in ("chief", "researcher", "writer", "reviewer", "main"):
        ident = (agents.get(aid) or {}).get("identity") if isinstance(agents, dict) else None
        if isinstance(ident, dict):
            themes[aid] = ident.get("theme")
        elif ident is not None:
            themes[aid] = type(ident).__name__
    gw = d.get("gateway") or {}
    auth = gw.get("auth") or {}
    token_keys = [k for k in auth.keys()] if isinstance(auth, dict) else []
    print(f"\n== {name} bytes={p.stat().st_size} agents={ids}")
    print("  identity:", themes)
    print("  gateway.auth keys:", token_keys, "mode:", auth.get("mode") if isinstance(auth, dict) else None)
    print("  skills.extraDirs:", ((d.get("skills") or {}).get("load") or {}).get("extraDirs"))
    print("  top keys:", sorted(d.keys()))
PY
echo
echo "=== env token present (length only) ==="
docker exec jarvise-openclaw-1 sh -c 'v="$OPENCLAW_GATEWAY_TOKEN"; echo "env_len=${#v}"'
echo "=== recent openclaw logs (auth/config) ==="
docker logs jarvise-openclaw-1 --since 12h 2>&1 | grep -Ei 'token|auth|config|reset|migrat|invalid|maintenance|device' | tail -40
