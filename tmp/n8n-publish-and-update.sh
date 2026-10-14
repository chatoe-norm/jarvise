#!/usr/bin/env bash
set -euo pipefail
ids="jrvsIngestHealth1h yUNXVWFwPMVmml5q jrvsPaperExp1h001 jrvsPaperDig1h001 jrvsPaperRun4h001 35SsQu3qlaETwgF9 jrvsRiskMon15m001"
for id in $ids; do
  echo "=== publish $id ==="
  docker exec jarvise-n8n-1 n8n publish:workflow --id="$id"
done
echo "=== published versions ==="
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite /tmp/n8n-after.sqlite
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite-wal /tmp/n8n-after.sqlite-wal || true
docker cp jarvise-n8n-1:/home/node/.n8n/database.sqlite-shm /tmp/n8n-after.sqlite-shm || true
python3 <<'PY'
import sqlite3
con = sqlite3.connect("/tmp/n8n-after.sqlite")
cur = con.cursor()
print("workflows", cur.execute("SELECT id, name, active, activeVersionId FROM workflow_entity").fetchall())
print("published", cur.execute("SELECT workflowId, publishedVersionId FROM workflow_published_version").fetchall())
PY
echo "=== catch-up jobs ==="
run() {
  echo "---- $1 ----"
  docker exec jarvise-jobs-1 curl -sS -X POST --max-time 300 "http://127.0.0.1:8090$1"
  echo
}
run /jobs/ingest
run /jobs/ingest-health
run /jobs/paper-expire
run /jobs/risk-monitor
run /jobs/paper-run
run /jobs/paper-auto-decide
echo "=== status ages ==="
bash /tmp/check-jarvise-status.sh
