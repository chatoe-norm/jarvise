#!/bin/bash
set -euo pipefail
cd /opt/jarvise
python3 - << 'PY'
from pathlib import Path
p = Path("docker-compose.yml")
text = p.read_text()
start = text.find("\n  openclaw:\n")
end = text.find("\n  web:\n", start)
if start < 0 or end < 0:
    raise SystemExit("openclaw service block not found")
block = text[start:end]
old = "    mem_limit: 1g\n    cpus: 1.0\n"
new = (
    "    # Control UI OOMs on the default V8 heap at 1g (gateway RSS passes ~800MiB while\n"
    "    # sessions load, then the page stays on \"gateway not reachable\").\n"
    "    mem_limit: 2g\n"
    "    cpus: 1.5\n"
)
if old not in block:
    if "mem_limit: 2g" in block and "cpus: 1.5" in block:
        print("compose already at 2g/1.5")
    else:
        raise SystemExit("unexpected openclaw resource block")
else:
    block = block.replace(old, new, 1)
token = "      - OPENCLAW_GATEWAY_TOKEN=${OPENCLAW_GATEWAY_TOKEN:-}\n"
if "NODE_OPTIONS=" not in block:
    if token not in block:
        raise SystemExit("gateway token line missing")
    block = block.replace(
        token,
        token + "      - NODE_OPTIONS=--max-old-space-size=1280\n",
        1,
    )
text = text[:start] + block + text[end:]
p.write_text(text)
print("compose patched")
PY
echo "=== OPENCLAW COMPOSE ==="
awk 'BEGIN{p=0} /^  openclaw:/{p=1} p && /^  web:/{exit} p{print}' docker-compose.yml
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-deps --force-recreate --wait --wait-timeout 180 openclaw
echo "=== AFTER ==="
docker inspect jarvise-openclaw-1 --format 'mem={{.HostConfig.Memory}} nano={{.HostConfig.NanoCpus}} oom={{.State.OOMKilled}} status={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{end}}'
docker inspect jarvise-openclaw-1 --format '{{range .Config.Env}}{{println .}}{{end}}' | grep NODE_OPTIONS
docker stats --no-stream --format '{{.Name}} cpu={{.CPUPerc}} mem={{.MemUsage}}' jarvise-openclaw-1
ip=$(awk -F= '$1=="TAILSCALE_IP"{print $2; exit}' .env)
code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "http://${ip}:18789/" || echo fail)
echo "ui_http=${code} tailscale=${ip}"
echo "=== NEIGHBORS ==="
docker ps --filter name=learningyard --format '{{.Names}} {{.Status}}'
