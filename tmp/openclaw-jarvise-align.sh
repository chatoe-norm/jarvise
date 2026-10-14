#!/usr/bin/env bash
# Step 1–3: verify Jarvise OpenClaw skills, bind roles, sync one export note.
set -euo pipefail
cd /opt/jarvise

echo "========== STEP 1: verify extraDirs + skills =========="
python3 <<'PY'
import json
from pathlib import Path
p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
skills = d.get("skills") or {}
load = skills.get("load") or {}
extra = load.get("extraDirs") or []
print("extraDirs:", json.dumps(extra, indent=2))
need = "/plugins/jarvise-openclaw/skills"
ok = need in extra or any(need.rstrip("/") == str(x).rstrip("/") for x in extra)
print("has_jarvise_extraDirs:", ok)
# agents list if present
agents = d.get("agents") or {}
print("agents.keys:", list(agents.keys()))
list_block = agents.get("list")
if list_block is not None:
    print("agents.list:", json.dumps(list_block, indent=2)[:4000])
PY

echo "--- plugin mount ---"
docker exec jarvise-openclaw-1 ls -la /plugins/jarvise-openclaw/skills

echo "--- openclaw skills list ---"
docker exec jarvise-openclaw-1 sh -lc '
  if command -v openclaw >/dev/null 2>&1; then
    openclaw skills list 2>&1 || true
  elif [ -x /app/node_modules/.bin/openclaw ]; then
    /app/node_modules/.bin/openclaw skills list 2>&1 || true
  else
    find / -name openclaw -type f 2>/dev/null | head -5
    ls /app 2>/dev/null | head
  fi
'

echo "========== STEP 1b: ensure extraDirs if missing =========="
python3 <<'PY'
import json
from pathlib import Path
p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
need = "/plugins/jarvise-openclaw/skills"
skills = d.setdefault("skills", {})
load = skills.setdefault("load", {})
extra = list(load.get("extraDirs") or [])
changed = False
if need not in extra:
    extra.append(need)
    load["extraDirs"] = extra
    changed = True
# Keep paper-only env convention
env = d.setdefault("env", {}).setdefault("vars", {})
for k, v in (
    ("OPENCLAW_PAPER_ONLY", "true"),
    ("JARVISE_PAPER_ONLY", "true"),
):
    if env.get(k) != v:
        env[k] = v
        changed = True
if changed:
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    print("UPDATED openclaw.json")
else:
    print("openclaw.json already OK")
print("extraDirs now:", json.dumps(load.get("extraDirs"), indent=2))
PY

echo "========== STEP 2: bind skills to researcher/writer =========="
# OpenClaw agent identity files live under workspace per agent id.
# Write/update AGENTS.md or skills allowlists if the runtime supports them.
# Also drop short role cards into exports for operator clarity + doctrine context.

mkdir -p /opt/jarvise/data/openclaw/workspace-bindings
mkdir -p /opt/jarvise/data/openclaw/exports

# Discover agent dirs
echo "--- agent state dirs ---"
find /opt/jarvise/data/openclaw -maxdepth 3 -type d \( -name 'researcher' -o -name 'writer' -o -name 'chief' -o -name 'reviewer' -o -name 'agents' \) 2>/dev/null | head -40
ls -la /opt/jarvise/data/openclaw/ | head -40

# Write binding notes used by operators + sync as openclaw kind
DATE=$(date -u +%Y-%m-%d)
cat > "/opt/jarvise/data/openclaw/workspace-bindings/jarvise-agent-skill-bindings.md" <<EOF
# Jarvise OpenClaw agent ↔ skill bindings

paper_only: true
updated: ${DATE}

| Agent | Primary Jarvise skills | Role |
|-------|------------------------|------|
| researcher | jarvise-binance-intel, jarvise-doctrine-rag | evidence-led market/intel research; never orders |
| writer | jarvise-paper-research | write export markdown under exports/ for RAG sync |
| reviewer | jarvise-doctrine-rag | independent check vs doctrine; refuse trade asks |
| chief | jarvise-doctrine-rag, jarvise-paper-research | coordinate paper-only; no Approve/live tools |

Hard rules: OPENCLAW_PAPER_ONLY=true. No live or paper order placement. No Approve queue mutation.
Jarvise CLI owns ingest/paper/approve. OpenClaw only research notes → exports → rag sync-openclaw.
EOF

# Per-agent IDENTITY snippets if agent workspaces exist
for agent in researcher writer reviewer chief; do
  # common OpenClaw layouts
  for base in \
    "/opt/jarvise/data/openclaw/agents/${agent}" \
    "/opt/jarvise/data/openclaw/workspace/${agent}" \
    "/opt/jarvise/data/openclaw/${agent}"
  do
    if [ -d "$base" ]; then
      echo "Found agent dir: $base"
      mkdir -p "$base"
      case "$agent" in
        researcher)
          skills_line="jarvise-binance-intel, jarvise-doctrine-rag"
          role="curious, evidence-led Jarvise research (paper-only)"
          ;;
        writer)
          skills_line="jarvise-paper-research"
          role="clear paper research notes to exports/ for doctrine RAG"
          ;;
        reviewer)
          skills_line="jarvise-doctrine-rag"
          role="careful review against Jarvise doctrine; never approve trades"
          ;;
        chief)
          skills_line="jarvise-doctrine-rag, jarvise-paper-research"
          role="calm paper-only coordination for Jarvise research team"
          ;;
      esac
      cat > "$base/JARVISE_SKILLS.md" <<EOF2
# Jarvise skill binding — ${agent}

paper_only: true
preferred_skills: ${skills_line}
role: ${role}

Always refuse order placement, withdraw, Approve, or kill-switch changes.
Point trade actions to Jarvise CLI / Command Dashboard (paper path).
EOF2
      echo "Wrote $base/JARVISE_SKILLS.md"
    fi
  done
done

# Also patch openclaw.json agents.defaults or per-agent if schema supports tools/skills
python3 <<'PY'
import json
from pathlib import Path
p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
agents = d.setdefault("agents", {})
# Prefer documenting bindings under a jarvise-safe custom key ONLY if already used;
# OpenClaw may reject unknown keys — store under env note instead.
bindings = {
    "researcher": ["jarvise-binance-intel", "jarvise-doctrine-rag"],
    "writer": ["jarvise-paper-research"],
    "reviewer": ["jarvise-doctrine-rag"],
    "chief": ["jarvise-doctrine-rag", "jarvise-paper-research"],
}
# Write sidecar next to config (not inside openclaw.json to avoid schema reject)
side = Path("/opt/jarvise/data/openclaw/jarvise-agent-skill-bindings.json")
side.write_text(json.dumps({"paper_only": True, "bindings": bindings}, indent=2) + "\n", encoding="utf-8")
print("Wrote", side)

# If agents.list exists as dict/list, attach identity hints where safe
lst = agents.get("list")
print("agents.list type:", type(lst).__name__)
if isinstance(lst, list):
    for item in lst:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or item.get("name") or "")
        if aid in bindings:
            # identity is often free text; append jarvise line if missing
            ident = str(item.get("identity") or item.get("soul") or "")
            marker = "Jarvise paper-only"
            if marker not in ident:
                hint = f"{marker}. Prefer skills: {', '.join(bindings[aid])}."
                if "identity" in item or not item.get("soul"):
                    item["identity"] = (ident + "\n" + hint).strip() if ident else hint
                else:
                    item["soul"] = (ident + "\n" + hint).strip()
    agents["list"] = lst
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    print("Patched agents.list identity hints")
elif isinstance(lst, dict):
    for aid, item in lst.items():
        if aid not in bindings or not isinstance(item, dict):
            continue
        ident = str(item.get("identity") or "")
        marker = "Jarvise paper-only"
        if marker not in ident:
            item["identity"] = (
                (ident + "\n" if ident else "")
                + f"{marker}. Prefer skills: {', '.join(bindings[aid])}."
            ).strip()
    agents["list"] = lst
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    print("Patched agents.list (dict) identity hints")
else:
    print("No agents.list to patch; bindings sidecar + JARVISE_SKILLS.md only")
PY

echo "========== Restart openclaw to reload skills =========="
cd /opt/jarvise
docker compose up -d openclaw
sleep 8
docker ps --filter name=jarvise-openclaw --format '{{.Names}} {{.Status}}'

echo "--- skills list after restart ---"
docker exec jarvise-openclaw-1 sh -lc '
  openclaw skills list 2>&1 | head -80 || true
'

echo "========== STEP 3: one export note + rag sync =========="
DATE=$(date -u +%Y-%m-%d)
NOTE="/opt/jarvise/data/openclaw/exports/${DATE}-jarvise-openclaw-align-smoke.md"
cat > "$NOTE" <<EOF
---
symbol: BTCUSDT
thesis: OpenClaw Jarvise skill-binding smoke note (paper-only); no trade signal
regime: range
confidence: 0.0
invalidation: n/a — research ops note, not a trade thesis
paper_only: true
---

# Jarvise OpenClaw align smoke (${DATE})

Operator verification that OpenClaw exports land in doctrine RAG via
\`jarvise rag sync-openclaw\` then index.

Bindings: researcher→binance-intel+doctrine-rag; writer→paper-research;
reviewer→doctrine-rag; chief→coordinate paper-only.

**Do not trade from this note.**
EOF
echo "Wrote $NOTE"
ls -la "$NOTE"

echo "--- rag sync-openclaw + index via jobs/worker ---"
# Prefer jobs container which has jarvise CLI
docker exec jarvise-jobs-1 sh -lc '
  jarvise rag sync-openclaw --json 2>&1 || python -m jarvise.cli rag sync-openclaw --json 2>&1
'
docker exec jarvise-jobs-1 sh -lc '
  jarvise rag index --json 2>&1 | tail -40 || python -m jarvise.cli rag index --json 2>&1 | tail -40
'

echo "--- confirm source file copied ---"
ls -la /opt/jarvise/data/analytics/sources/openclaw/ 2>/dev/null | tail -20

echo "--- qdrant points (best effort) ---"
docker exec jarvise-qdrant-1 wget -qO- http://127.0.0.1:6333/collections/jarvise_doctrine 2>/dev/null | head -c 800 || true
echo
echo "DONE steps 1-3"
