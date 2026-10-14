#!/usr/bin/env bash
set -euo pipefail
python3 - <<'PY'
import json
from pathlib import Path
d = json.loads(Path("/opt/jarvise/data/openclaw/openclaw.json").read_text(encoding="utf-8"))
print("slots", json.dumps((d.get("plugins") or {}).get("slots"), indent=2))
entry = ((d.get("plugins") or {}).get("entries") or {}).get("memory-lancedb")
print("memory-lancedb", json.dumps(entry, indent=2))
PY
echo "=== google embedding mentions ==="
docker exec jarvise-openclaw-1 sh -c "grep -l embedding /app/docs/providers/google.md /app/docs/concepts/memory-search.md 2>/dev/null || true"
docker exec jarvise-openclaw-1 sh -c "grep -n -i -E 'embed|gemini-embedding|text-embedding' /app/docs/concepts/memory-search.md | head -40"
