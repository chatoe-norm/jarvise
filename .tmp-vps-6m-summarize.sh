#!/bin/bash
set -euo pipefail
cd /opt/jarvise
docker compose exec -T jobs python - <<'PY'
import json, sqlite3, os
from datetime import datetime, timezone

live = os.environ.get("JARVISE_DB", "/app/data/analytics/jarvise.db")
copy = "/app/data/analytics/jarvise-bt-6m.db"

def tables(path):
    c = sqlite3.connect(path)
    names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY 1")]
    c.close()
    return names

print("live_tables_paperish", [t for t in tables(live) if "paper" in t.lower() or t in ("analysis_output",)])
print("copy_tables_paperish", [t for t in tables(copy) if "paper" in t.lower() or t in ("analysis_output",)])

lc = sqlite3.connect(live)
print("live_equity", lc.execute("SELECT equity, cash FROM paper_ledger").fetchall() if "paper_ledger" in tables(live) else "no paper_ledger")
# try common names
for t in tables(live):
    if "account" in t.lower() or t == "paper_ledger":
        cols = [r[1] for r in lc.execute(f"PRAGMA table_info({t})")]
        print("live", t, cols, lc.execute(f"SELECT * FROM {t} LIMIT 3").fetchall())

cc = sqlite3.connect(copy)
cc.row_factory = sqlite3.Row
print("copy_analysis_n", cc.execute("SELECT COUNT(*) FROM analysis_output").fetchone()[0])
reg = [dict(r) for r in cc.execute(
    "SELECT regime_state, action, COUNT(*) n FROM analysis_output "
    "WHERE timeframe='4h' GROUP BY 1,2 ORDER BY n DESC"
)]
print("regime_action", json.dumps(reg))
# paper tables
for t in tables(copy):
    if t.startswith("paper"):
        n = cc.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        print("copy", t, "n=", n)

# live analysis count should still be operational book, not 2192 replay
print("live_analysis_n", lc.execute("SELECT COUNT(*) FROM analysis_output").fetchone()[0])
print("live_positions", lc.execute("SELECT symbol, side, qty FROM paper_positions").fetchall())
PY
