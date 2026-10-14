#!/usr/bin/env bash
set -euo pipefail

echo "========== Fix agents.entries.identity if overwritten =========="
python3 <<'PY'
import json
from pathlib import Path

p = Path("/opt/jarvise/data/openclaw/openclaw.json")
# Prefer last-good / bak if current identity is broken
candidates = [
    p,
    Path("/opt/jarvise/data/openclaw/openclaw.json.last-good"),
    Path("/opt/jarvise/data/openclaw/openclaw.json.bak"),
]

def load(path):
    return json.loads(path.read_text(encoding="utf-8"))

cur = load(p)
entries = (cur.get("agents") or {}).get("entries") or {}
broken = []
for aid in ("chief", "researcher", "writer", "reviewer"):
    ident = (entries.get(aid) or {}).get("identity")
    if not isinstance(ident, dict):
        broken.append(aid)
print("broken_identity_agents:", broken)

# Recover identity dicts from last-good/bak
donor = None
for c in candidates[1:]:
    if not c.exists():
        continue
    d = load(c)
    e = (d.get("agents") or {}).get("entries") or {}
    if all(isinstance((e.get(a) or {}).get("identity"), dict) for a in ("chief", "researcher", "writer", "reviewer")):
        donor = e
        print("donor:", c)
        break

theme_suffix = {
    "researcher": " | Jarvise paper-only; prefer jarvise-binance-intel, jarvise-doctrine-rag",
    "writer": " | Jarvise paper-only; prefer jarvise-paper-research → exports/",
    "reviewer": " | Jarvise paper-only; prefer jarvise-doctrine-rag; never Approve/trade",
    "chief": " | Jarvise paper-only; prefer jarvise-doctrine-rag, jarvise-paper-research",
}

defaults = {
    "chief": {"name": "Chief of Staff", "emoji": "🧭", "theme": "calm, accountable coordination"},
    "researcher": {"name": "Researcher", "emoji": "🔎", "theme": "curious, evidence-led research"},
    "writer": {"name": "Writer", "emoji": "✍️", "theme": "clear, audience-aware writing"},
    "reviewer": {"name": "Reviewer", "emoji": "🔍", "theme": "careful, independent review"},
}

changed = False
for aid, suffix in theme_suffix.items():
    item = entries.setdefault(aid, {})
    if not isinstance(item, dict):
        continue
    ident = item.get("identity")
    if not isinstance(ident, dict):
        if donor and isinstance(donor.get(aid, {}).get("identity"), dict):
            ident = dict(donor[aid]["identity"])
        else:
            ident = dict(defaults[aid])
        item["identity"] = ident
        changed = True
    theme = str(ident.get("theme") or defaults[aid]["theme"])
    # strip prior jarvise suffix then re-add once
    base = theme.split(" | Jarvise paper-only")[0].strip()
    new_theme = base + suffix
    if ident.get("theme") != new_theme:
        ident["theme"] = new_theme
        item["identity"] = ident
        changed = True
    entries[aid] = item

cur.setdefault("agents", {})["entries"] = entries

# Ensure skills.extraDirs
skills = cur.setdefault("skills", {})
load = skills.setdefault("load", {})
extra = list(load.get("extraDirs") or [])
need = "/plugins/jarvise-openclaw/skills"
if need not in extra:
    extra.append(need)
    load["extraDirs"] = extra
    changed = True

if changed:
    p.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
    print("FIXED openclaw.json identity themes + extraDirs")
else:
    print("identity already OK")

# show themes
for aid in theme_suffix:
    print(aid, "->", ((entries.get(aid) or {}).get("identity") or {}).get("theme"))
PY

chown github-runner:github-runner /opt/jarvise/data/openclaw/openclaw.json || true

echo "========== Restart openclaw only =========="
cd /opt/jarvise
docker compose up -d --no-deps openclaw
sleep 20
for i in $(seq 1 24); do
  st=$(docker inspect -f '{{.State.Health.Status}}' jarvise-openclaw-1 2>/dev/null || echo missing)
  echo "health=$st"
  if [ "$st" = "healthy" ]; then break; fi
  sleep 5
done

echo "========== Grep jarvise skills =========="
for a in chief researcher writer reviewer; do
  echo "=== $a ==="
  docker exec jarvise-openclaw-1 openclaw skills list --agent "$a" 2>&1 | grep -i jarvise || echo "(no jarvise line in skills list)"
done

echo "========== plugin-skills / extraDirs on disk =========="
ls -la /opt/jarvise/data/openclaw/plugin-skills 2>/dev/null | head
docker exec jarvise-openclaw-1 sh -lc 'ls -la /plugins/jarvise-openclaw/skills; ls -la /home/node/.openclaw/plugin-skills 2>/dev/null | head'

echo "========== Confirm RAG smoke still indexed =========="
ls -la /opt/jarvise/data/analytics/sources/openclaw/2026-10-07-jarvise-openclaw-align-smoke.md
docker exec jarvise-jobs-1 jarvise rag index --skip-index --query "OpenClaw Jarvise skill-binding smoke" --output json | head -c 1500
echo
docker ps --filter name=jarvise-openclaw --format '{{.Names}} {{.Status}}'
