#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-openclaw-1 sh -c 'curl -sS -m 30 -o /tmp/emb.json -w "http:%{http_code}\n" https://openrouter.ai/api/v1/embeddings -H "Authorization: Bearer $OPENROUTER_API_KEY" -H "Content-Type: application/json" -d "{\"model\":\"openai/text-embedding-3-small\",\"input\":\"paper only\"}"'
docker exec jarvise-openclaw-1 python3 - <<'PY'
import json
p="/tmp/emb.json"
try:
    d=json.load(open(p))
except Exception as e:
    print("parse_fail", e)
    print(open(p).read()[:400])
    raise SystemExit(0)
if "error" in d:
    err=d["error"]
    if isinstance(err, dict):
        print("error", err.get("code"), err.get("message","")[:240])
    else:
        print("error", str(err)[:240])
else:
    data=d.get("data") or []
    vec=(data[0].get("embedding") if data else None) or []
    print("ok vectors", len(data), "dim", len(vec) if isinstance(vec, list) else type(vec).__name__)
PY
