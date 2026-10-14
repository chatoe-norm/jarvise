#!/usr/bin/env bash
set -euo pipefail
docker exec jarvise-n8n-1 python3 - <<'PY' || docker exec jarvise-n8n-1 node <<'JS'
import sqlite3
con = sqlite3.connect("/home/node/.n8n/database.sqlite")
cur = con.cursor()
tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
print("tables", tables)
for t in tables:
    if "workflow" in t.lower():
        cols = [c[1] for c in cur.execute(f"PRAGMA table_info({t})")]
        print("TABLE", t, cols)
JS
const fs = require("fs");
console.log("no python, trying sqlite3 cli later");
PY
echo "=== sqlite3 ==="
docker exec jarvise-n8n-1 sh -c 'command -v sqlite3 || true'
# node is definitely there
docker exec jarvise-n8n-1 node <<'JS'
const { DatabaseSync } = require("node:sqlite");
const db = new DatabaseSync("/home/node/.n8n/database.sqlite", { readOnly: true });
const tables = db.prepare("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1").all();
console.log(tables.map(t => t.name).join(","));
for (const t of tables) {
  if (!/workflow/i.test(t.name)) continue;
  const cols = db.prepare(`PRAGMA table_info(${t.name})`).all().map(c => c.name);
  console.log("TABLE", t.name, cols.join(","));
}
JS
