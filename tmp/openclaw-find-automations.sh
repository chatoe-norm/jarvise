#!/usr/bin/env bash
set -euo pipefail
echo "=== search automation names ==="
grep -RIl -e "Memory Dreaming" -e "Skill collection review" -e "memory-core" -e "skill-workshop" /opt/jarvise/data/openclaw 2>/dev/null | head -40
echo "=== cron / automation files ==="
find /opt/jarvise/data/openclaw -iname '*cron*' -o -iname '*automat*' -o -iname '*schedule*' 2>/dev/null | head -40
echo "=== sqlite tables if any ==="
python3 <<'PY'
import sqlite3
from pathlib import Path
db = Path("/opt/jarvise/data/openclaw/state/openclaw.sqlite")
print("sqlite exists", db.exists(), "size", db.stat().st_size if db.exists() else 0)
if db.exists():
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    cur = con.cursor()
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    print("tables:", tables)
    for t in tables:
        if any(k in t.lower() for k in ("cron", "auto", "sched", "job", "task")):
            print("---", t)
            cols = list(cur.execute(f"PRAGMA table_info({t})"))
            print("cols", [c[1] for c in cols])
            try:
                rows = cur.execute(f"SELECT * FROM {t} LIMIT 20").fetchall()
                print("rows", len(rows))
                for r in rows[:8]:
                    s = str(r)
                    print(s[:500])
            except Exception as e:
                print("read err", e)
    # broad search
    for t in tables:
        cols = [c[1] for c in cur.execute(f"PRAGMA table_info({t})")]
        text_cols = []
        # try all columns as text search via sql
        for c in cols:
            try:
                hit = cur.execute(
                    f"SELECT COUNT(*) FROM {t} WHERE CAST({c} AS TEXT) LIKE '%Dreaming%' OR CAST({c} AS TEXT) LIKE '%Skill collection%'"
                ).fetchone()[0]
            except Exception:
                continue
            if hit:
                print(f"HIT {t}.{c} count={hit}")
PY
echo "=== openclaw cron cli ==="
docker exec jarvise-openclaw-1 sh -lc 'openclaw --help 2>&1 | head -80' || true
