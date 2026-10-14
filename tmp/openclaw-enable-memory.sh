#!/usr/bin/env bash
set -euo pipefail
python3 <<'PY'
import json
import shutil
from pathlib import Path

p = Path("/opt/jarvise/data/openclaw/openclaw.json")
backup = p.with_name("openclaw.json.bak-pre-memory-embed")
shutil.copy2(p, backup)
d = json.loads(p.read_text(encoding="utf-8"))

plugins = d.setdefault("plugins", {})
plugins.setdefault("slots", {})["memory"] = "memory-lancedb"
entry = plugins.setdefault("entries", {}).setdefault("memory-lancedb", {})
entry["enabled"] = True
cfg = entry.setdefault("config", {})
cfg["autoRecall"] = True
cfg["autoCapture"] = True
cfg["embedding"] = {
    "provider": "gemini",
    "model": "gemini-embedding-001",
    "dimensions": 768,
}

search = d.setdefault("memory", {}).setdefault("search", {})
search["provider"] = "gemini"
search["model"] = "gemini-embedding-001"

# Keep identity objects intact
for aid, item in (d.get("agents") or {}).get("entries", {}).items():
    ident = (item or {}).get("identity")
    if aid in {"chief", "researcher", "writer", "reviewer"} and not isinstance(ident, dict):
        raise SystemExit(f"identity for {aid} is not an object; abort")

p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
print("patched", p)
print("backup", backup)
PY
chown github-runner:github-runner /opt/jarvise/data/openclaw/openclaw.json /opt/jarvise/data/openclaw/openclaw.json.bak-pre-memory-embed

echo "=== validate ==="
docker exec jarvise-openclaw-1 openclaw config validate
echo "=== wait for reload ==="
sleep 8
docker logs jarvise-openclaw-1 --since 30s 2>&1 | grep -Ei 'memory-lancedb|reload|invalid config|embedding' | tail -30 || true
