#!/usr/bin/env bash
# Render jarvise-news-backfill.json with the jobs token and the OpenClaw hook token.
# Does not print tokens. Does not import, publish, activate, or restart n8n.
# Does not edit /opt/jarvise/.env or data/openclaw/openclaw.json.
# JARVISE_HOOK_TOKEN_FILE overrides the hook-token path for tests.
# Default is data/openclaw/hook-token.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="$ROOT/infra/n8n/workflows/jarvise-news-backfill.json"
TOKEN_FILE="${JARVISE_HOOK_TOKEN_FILE:-$ROOT/data/openclaw/hook-token}"

if [[ -z "${JARVISE_JOBS_TOKEN:-}" ]]; then
  echo "JARVISE_JOBS_TOKEN is unset; refusing to render" >&2
  exit 1
fi
if [[ "$JARVISE_JOBS_TOKEN" == "__JARVISE_JOBS_TOKEN__" ]]; then
  echo "JARVISE_JOBS_TOKEN is still the placeholder; refusing to render" >&2
  exit 1
fi
if [[ ${#JARVISE_JOBS_TOKEN} -lt 16 ]]; then
  echo "JARVISE_JOBS_TOKEN is too short; refusing to render" >&2
  exit 1
fi
[[ -f "$SRC" ]] || { echo "missing workflow template" >&2; exit 1; }
if [[ ! -s "$TOKEN_FILE" ]]; then
  echo "hook token file missing; refusing to render" >&2
  exit 1
fi
python3 - "$TOKEN_FILE" <<'PY'
import sys
from pathlib import Path

token = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
if len(token) < 32:
    raise SystemExit("hook token is too short")
PY

OUT="$(mktemp -d "${TMPDIR:-/tmp}/jarvise-n8n-news-backfill.XXXXXX")"
chmod 700 "$OUT"
if ! python3 - "$SRC" "$TOKEN_FILE" "$OUT" <<'PY'
import json
import os
import sys
from pathlib import Path

src, token_path, out = (Path(p) for p in sys.argv[1:])
jobs = os.environ.get("JARVISE_JOBS_TOKEN", "")
hook = token_path.read_text(encoding="utf-8").strip()
if not jobs or jobs == "__JARVISE_JOBS_TOKEN__" or len(jobs) < 16:
    raise SystemExit("refusing to render without a real jobs token")
if len(hook) < 32:
    raise SystemExit("hook token is too short")
for token in (jobs, hook):
    if "__JARVISE_JOBS_TOKEN__" in token or "__OPENCLAW_HOOK_TOKEN__" in token:
        raise SystemExit("token contains a placeholder")
raw = src.read_text(encoding="utf-8")
if "__JARVISE_JOBS_TOKEN__" not in raw or "__OPENCLAW_HOOK_TOKEN__" not in raw:
    raise SystemExit("workflow template is missing a token placeholder")
jobs_escaped = json.dumps(jobs)[1:-1]
hook_escaped = json.dumps(hook)[1:-1]
rendered = raw.replace("__JARVISE_JOBS_TOKEN__", jobs_escaped).replace(
    "__OPENCLAW_HOOK_TOKEN__", hook_escaped
)
if "__JARVISE_JOBS_TOKEN__" in rendered or "__OPENCLAW_HOOK_TOKEN__" in rendered:
    raise SystemExit("placeholder survived rendering")
if jobs_escaped not in rendered or hook_escaped not in rendered:
    raise SystemExit("rendered workflow is missing a token")
workflow = json.loads(rendered)
if workflow.get("id") != "jrvsNewsBackfill0720":
    raise SystemExit("unexpected workflow id")
if workflow.get("active") is not False:
    raise SystemExit("refusing to render an active backfill workflow")
dest = out / src.name
fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    handle.write(rendered)
os.chmod(dest, 0o600)
PY
then
  rm -rf "$OUT"
  exit 1
fi
echo "rendered_file=$OUT/jarvise-news-backfill.json"
echo "Rendered a mode 0600 file in a mode 0700 directory. Tokens were not printed."
echo "This script does not import or activate the workflow."
echo "render-n8n-jobs-workflows.sh skips this file on purpose."
echo "Manual steps:"
echo "  docker cp $OUT/jarvise-news-backfill.json jarvise-n8n-1:/tmp/jarvise-news-backfill.json"
echo "  docker exec jarvise-n8n-1 n8n import:workflow --input=/tmp/jarvise-news-backfill.json"
echo "  docker exec jarvise-n8n-1 n8n publish:workflow --id=jrvsNewsBackfill0720"
echo "  docker exec jarvise-n8n-1 rm -f /tmp/jarvise-news-backfill.json"
echo "n8n 2.40.0: import:workflow deactivates an active workflow it overwrites, and --activeState=fromJson is refused."
echo "Importing this new id does not overwrite jrvsNewsIngest0719. Do not re-import jrvsNewsIngest0719 that way without publishing it again."
echo "publish:workflow takes effect only after an n8n restart. Restart outside :14-:27 Asia/Bangkok and away from 07:00, 19:00, and :20."
echo "Activating jrvsNewsBackfill0720 in the n8n UI needs no restart."
echo "Then: rm -rf $OUT"
echo "Rollback later: unpublish or delete jrvsNewsBackfill0720 in the n8n UI. The Redis claim expires after 6 hours."
