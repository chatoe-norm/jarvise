#!/usr/bin/env bash
set -euo pipefail

echo "Wait for openclaw healthy..."
for i in $(seq 1 36); do
  st=$(docker inspect -f '{{.State.Health.Status}}' jarvise-openclaw-1 2>/dev/null || echo missing)
  echo "  try $i health=$st"
  if [ "$st" = "healthy" ]; then
    break
  fi
  sleep 5
done

echo "========== STEP 1 verify skills per agent =========="
for a in chief researcher writer reviewer; do
  echo "=== agent=$a ==="
  docker exec jarvise-openclaw-1 openclaw skills list --agent "$a" 2>&1 | head -60 || true
done

echo "========== STEP 2 patch agents.entries if present =========="
python3 <<'PY'
import json
from pathlib import Path

p = Path("/opt/jarvise/data/openclaw/openclaw.json")
d = json.loads(p.read_text(encoding="utf-8"))
entries = (d.get("agents") or {}).get("entries")
print("entries type:", type(entries).__name__)
print("entries preview:", json.dumps(entries, indent=2)[:6000] if entries is not None else None)

bindings = {
    "researcher": ["jarvise-binance-intel", "jarvise-doctrine-rag"],
    "writer": ["jarvise-paper-research"],
    "reviewer": ["jarvise-doctrine-rag"],
    "chief": ["jarvise-doctrine-rag", "jarvise-paper-research"],
}
changed = False
if isinstance(entries, dict):
    for aid, skills in bindings.items():
        item = entries.get(aid)
        if not isinstance(item, dict):
            # create minimal entry hint only if OpenClaw already has the agent key
            continue
        # Prefer identity/soul free-text hints (safe). Avoid unknown schema keys.
        for key in ("identity", "soul", "description"):
            if key in item and isinstance(item[key], str):
                text = item[key]
                marker = "Jarvise paper-only"
                if marker not in text:
                    item[key] = (
                        text.rstrip()
                        + f"\n{marker}. Prefer skills: {', '.join(skills)}."
                    )
                    changed = True
                break
        else:
            # no identity field — set identity
            item["identity"] = (
                f"Jarvise paper-only. Prefer skills: {', '.join(skills)}."
            )
            changed = True
        entries[aid] = item
    d["agents"]["entries"] = entries
elif isinstance(entries, list):
    by_id = {str(x.get("id") or x.get("name")): x for x in entries if isinstance(x, dict)}
    for aid, skills in bindings.items():
        item = by_id.get(aid)
        if not isinstance(item, dict):
            continue
        text = str(item.get("identity") or item.get("soul") or "")
        marker = "Jarvise paper-only"
        if marker not in text:
            item["identity"] = (
                (text.rstrip() + "\n" if text else "")
                + f"{marker}. Prefer skills: {', '.join(skills)}."
            ).strip()
            changed = True
    d["agents"]["entries"] = entries

if changed:
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    print("Patched agents.entries identity hints")
else:
    print("No agents.entries patch applied (missing fields or already bound)")

# Ensure workspace AGENTS.md mentions Jarvise skills for researcher/writer
for agent, skills in bindings.items():
    ws = Path(f"/opt/jarvise/data/openclaw/workspace/{agent}")
    if not ws.is_dir():
        continue
    agents_md = ws / "AGENTS.md"
    block = (
        "\n\n## Jarvise skill binding (paper-only)\n\n"
        f"Prefer skills: {', '.join(skills)}.\n"
        "Never place orders, Approve, withdraw, or flip live trading. "
        "Write research notes to `/home/node/.openclaw/exports/` via jarvise-paper-research.\n"
    )
    if agents_md.exists():
        cur = agents_md.read_text(encoding="utf-8", errors="replace")
        if "Jarvise skill binding" not in cur:
            agents_md.write_text(cur.rstrip() + block, encoding="utf-8")
            print("Appended", agents_md)
        else:
            print("Already has binding:", agents_md)
    else:
        agents_md.write_text(
            f"# {agent}\n" + block,
            encoding="utf-8",
        )
        print("Created", agents_md)
PY

# Fix ownership on files we wrote as root
chown -R github-runner:github-runner \
  /opt/jarvise/data/openclaw/exports \
  /opt/jarvise/data/openclaw/workspace-bindings \
  /opt/jarvise/data/openclaw/jarvise-agent-skill-bindings.json \
  /opt/jarvise/data/openclaw/agents/*/JARVISE_SKILLS.md \
  /opt/jarvise/data/openclaw/workspace/*/JARVISE_SKILLS.md \
  /opt/jarvise/data/openclaw/workspace/*/AGENTS.md \
  2>/dev/null || true

echo "========== STEP 3 rag sync-openclaw + index =========="
NOTE="/opt/jarvise/data/openclaw/exports/2026-10-07-jarvise-openclaw-align-smoke.md"
if [ ! -f "$NOTE" ]; then
  cat > "$NOTE" <<'EOF'
---
symbol: BTCUSDT
thesis: OpenClaw Jarvise skill-binding smoke note (paper-only); no trade signal
regime: range
confidence: 0.0
invalidation: n/a — research ops note, not a trade thesis
paper_only: true
---

# Jarvise OpenClaw align smoke

Operator verification that OpenClaw exports land in doctrine RAG.
**Do not trade from this note.**
EOF
  chown github-runner:github-runner "$NOTE"
fi
ls -la "$NOTE"

docker exec jarvise-jobs-1 jarvise rag sync-openclaw --output json
echo
docker exec jarvise-jobs-1 jarvise rag index --query "OpenClaw Jarvise skill-binding smoke" --output json
echo

echo "--- sources/openclaw ---"
ls -la /opt/jarvise/data/analytics/sources/openclaw/ | tail -20

echo "--- qdrant collection ---"
docker exec jarvise-jobs-1 python - <<'PY'
import json, urllib.request
try:
    raw = urllib.request.urlopen("http://qdrant:6333/collections/jarvise_doctrine", timeout=10).read()
    print(raw.decode()[:1200])
except Exception as e:
    print("qdrant err", e)
PY

echo "DONE finish"
