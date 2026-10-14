#!/usr/bin/env python3
import json
import time
import urllib.request
from datetime import datetime, timezone

s = json.loads(
    urllib.request.urlopen("http://100.89.171.36:8080/api/status", timeout=15).read()
)
now = time.time() * 1000


def age(ms):
    if not ms:
        return "n/a"
    mins = (now - ms) / 60000.0
    ts = datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"{ts} ({mins:.0f}m ago)"


print("kill_switch_ui:", s.get("kill_switch"), s.get("kill_switch_state"))
for name in [
    "ingest",
    "rag",
    "paper",
    "paper_expire",
    "risk_monitor",
    "ingest_health",
    "paper_auto",
]:
    d = s.get(name) or {}
    print(
        f"{name}: ok={d.get('ok')} skipped={d.get('skipped')} "
        f"reason={d.get('reason')} at={age(d.get('at_ms'))}"
    )
print("ingest_health_alerts:", (s.get("ingest_health") or {}).get("alerts"))
print("risk equity:", ((s.get("risk_monitor") or {}).get("mtm") or {}).get("equity"))
print("qdrant:", s.get("qdrant"))
print("live:", s.get("live_trading"), "paper_only:", s.get("paper_only"))
