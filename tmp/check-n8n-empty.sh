#!/usr/bin/env bash
set -euo pipefail
python3 <<'PY'
import sqlite3
con = sqlite3.connect("/tmp/n8n-db/database.sqlite")
cur = con.cursor()
for t, q in [
    ("user", "SELECT COUNT(*) FROM user"),
    ("execution_entity", "SELECT COUNT(*) FROM execution_entity"),
    ("settings", "SELECT key, value FROM settings LIMIT 20"),
]:
    try:
        rows = cur.execute(q).fetchall()
        print(t, rows)
    except Exception as e:
        print(t, "ERR", e)
PY
echo "=== n8n mounts ==="
docker inspect jarvise-n8n-1 --format '{{range .Mounts}}{{.Source}} -> {{.Destination}}{{println}}{{end}}'
echo "=== volume created ==="
docker inspect jarvise-n8n-1 --format 'created={{.Created}} started={{.State.StartedAt}}'
ls -ld /opt/jarvise/data/n8n 2>/dev/null || true
find /opt/jarvise -maxdepth 3 -iname '*n8n*' -type d 2>/dev/null | head
