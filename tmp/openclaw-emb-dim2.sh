#!/usr/bin/env bash
set -euo pipefail
docker cp jarvise-openclaw-1:/tmp/emb.json /tmp/emb.json
python3 - <<'PY'
import json
d=json.load(open("/tmp/emb.json"))
row=(d.get("data") or [None])[0] or {}
e=row.get("embedding")
print("dim", len(e) if isinstance(e, list) else type(e).__name__)
print("has_error", "error" in d)
PY
rm -f /tmp/emb.json
docker exec jarvise-openclaw-1 rm -f /tmp/emb.json
