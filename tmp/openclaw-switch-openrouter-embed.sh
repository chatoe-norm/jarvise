#!/usr/bin/env bash
set -euo pipefail
python3 <<'PY'
import json
from pathlib import Path
p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
entry = d["plugins"]["entries"]["memory-lancedb"]
entry["enabled"] = True
entry["hooks"] = {"allowConversationAccess": True}
entry["config"] = {
    "autoRecall": True,
    "autoCapture": True,
    "embedding": {
        "provider": "openai-compatible",
        "apiKey": "${OPENROUTER_API_KEY}",
        "baseUrl": "https://openrouter.ai/api/v1",
        "model": "openai/text-embedding-3-small",
        "dimensions": 1536,
    },
}
d["memory"] = {
    "search": {
        "provider": "openai-compatible",
        "model": "openai/text-embedding-3-small",
        "remote": {
            "baseUrl": "https://openrouter.ai/api/v1",
            "apiKey": "${OPENROUTER_API_KEY}",
        },
    }
}
for aid in ("chief", "researcher", "writer", "reviewer"):
    ident = d["agents"]["entries"][aid]["identity"]
    if not isinstance(ident, dict):
        raise SystemExit("bad identity " + aid)
p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
print("patched")
PY
chown github-runner:github-runner /opt/jarvise/data/openclaw/openclaw.json
docker exec jarvise-openclaw-1 openclaw config validate
echo "validate_ok"
