#!/usr/bin/env bash
set -euo pipefail
echo "=== now ==="
date -u
echo "=== containers ==="
docker ps --filter name=jarvise --format '{{.Names}} {{.Status}} {{.Ports}}'
echo "=== health ==="
curl -sS --max-time 10 http://100.89.171.36:8080/healthz || echo healthz_fail
echo
python3 <<'PY'
import json, time, urllib.request
from datetime import datetime, timezone
s = json.loads(urllib.request.urlopen("http://100.89.171.36:8080/api/status", timeout=20).read())
now = time.time() * 1000

def age(ms):
    if not ms:
        return "n/a"
    mins = (now - ms) / 60000.0
    ts = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"{ts} ({mins:.0f}m ago)"

print("kill_switch", s.get("kill_switch"), s.get("kill_switch_state"))
print("live", s.get("live_trading"), "paper_only", s.get("paper_only"))
for name in ["ingest", "rag", "paper", "paper_expire", "risk_monitor", "ingest_health", "paper_auto"]:
    d = s.get(name) or {}
    print(f"{name}: ok={d.get('ok')} skipped={d.get('skipped')} reason={d.get('reason')} at={age(d.get('at_ms'))}")
ih = s.get("ingest_health") or {}
print("ingest_alerts", ih.get("alerts"))
syms = ih.get("symbols") or {}
for sym, row in syms.items():
    print(f"  {sym}: rows={row.get('rows')} newest_age_min={row.get('newest_age_min')} gaps={row.get('gaps')}")
rm = s.get("risk_monitor") or {}
print("equity", ((rm.get("mtm") or {}).get("equity")), "halted", rm.get("halted"))
print("qdrant", s.get("qdrant"))
pa = s.get("paper_auto") or {}
print("paper_auto processed", pa.get("processed"), "approved", len(pa.get("approved") or []), "filtered", len(pa.get("filtered_out") or []))
PY
echo "=== analysis newest ==="
python3 <<'PY'
import json, urllib.request
from datetime import datetime, timezone
s = json.loads(urllib.request.urlopen("http://100.89.171.36:8080/api/analysis?limit=8", timeout=20).read())
print("total", s.get("total"), "summary", s.get("summary"))
for row in s.get("rows") or []:
    ts = row.get("timestamp")
    when = datetime.fromtimestamp(ts/1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "?"
    out = (row.get("outcome") or {}).get("kind")
    print(f"{when} {row.get('symbol')} {row.get('action')} conf={row.get('confidence_score')} outcome={out}")
PY
echo "=== redis kill ==="
docker exec jarvise-redis-1 redis-cli GET jarvise:kill_switch
echo
echo "=== n8n workflows ==="
docker exec jarvise-n8n-1 n8n list:workflow 2>/dev/null | head -40 || docker logs jarvise-n8n-1 --since 24h 2>&1 | tail -5
