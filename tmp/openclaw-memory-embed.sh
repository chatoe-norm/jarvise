#!/usr/bin/env bash
set -euo pipefail
echo "=== plugin paths ==="
docker exec jarvise-openclaw-1 sh -c 'find /app -iname "*lancedb*" -type d | head -30'
echo "=== env keys present (names only) ==="
docker exec jarvise-openclaw-1 sh -c 'env | awk -F= "{print \$1}" | grep -Ei "GEMINI|OPENAI|OPENROUTER|EMBED|LANCEDB|MEMORY" | sort'
echo "=== config plugins.memory ==="
python3 - <<'PY'
import json
from pathlib import Path
p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
plugins = d.get("plugins") or {}
print("plugin top keys", list(plugins)[:30])
entries = plugins.get("entries") or plugins.get("list") or {}
if isinstance(entries, dict):
    for k in entries:
        if "memory" in k.lower() or "lance" in k.lower() or "embed" in k.lower():
            print("ENTRY", k, json.dumps(entries[k], indent=2)[:2000])
elif isinstance(entries, list):
    for item in entries:
        name = str(item.get("id") or item.get("name") or "")
        if any(s in name.lower() for s in ("memory", "lance", "embed")):
            print("ENTRY", name, json.dumps(item, indent=2)[:2000])
print("--- memory key ---")
print(json.dumps(d.get("memory"), indent=2)[:3000] if d.get("memory") else "no memory key")
PY
