#!/usr/bin/env bash
set -euo pipefail
rm -rf /tmp/n8n-db
mkdir -p /tmp/n8n-db
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite /tmp/n8n-db/database.sqlite
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite-wal /tmp/n8n-db/database.sqlite-wal || true
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite-shm /tmp/n8n-db/database.sqlite-shm || true
python3 <<'PY'
import sqlite3
con = sqlite3.connect("/tmp/n8n-db/database.sqlite")
cur = con.cursor()
tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
print("tables:", ", ".join(tables))
for t in tables:
    if "workflow" not in t.lower():
        continue
    cols = [c[1] for c in cur.execute(f"PRAGMA table_info({t})")]
    print(f"\nTABLE {t}: {cols}")
    name_col = "name" if "name" in cols else None
    active_cols = [c for c in cols if c.lower() in {"active", "ispublished", "published", "activeversionid"}]
    pick = [c for c in ["id", "name", "active", "isArchived", "activeVersionId", "updatedAt", "createdAt"] if c in cols]
    if not pick:
        print("  rows", cur.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
        continue
    rows = cur.execute(f"SELECT {', '.join(pick)} FROM {t}").fetchall()
    print("  count", len(rows))
    for row in rows:
        print(" ", row)
PY
echo "=== jobs access last lines ==="
docker logs jarvise-jobs-1 --since 30h 2>&1 | tail -30
