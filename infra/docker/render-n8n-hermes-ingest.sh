#!/usr/bin/env bash
# Render Hermes digest workflows and the reviewer workflow into a unique temp directory.
# jarvise-hermes-ingest.json needs JARVISE_HERMES_INGEST_TOKEN.
# jarvise-hermes-backfill.json also needs JARVISE_JOBS_TOKEN.
# jarvise-hermes-reviewer.json needs JARVISE_JOBS_TOKEN and JARVISE_HERMES_REVIEW_TOKEN.
# The reviewer token is required even though the two digest files do not contain it.
# Does not print tokens. Does not edit /opt/jarvise/.env. Does not activate.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="$ROOT/infra/n8n/workflows"
OUT="$(mktemp -d "${TMPDIR:-/tmp}/jarvise-n8n-hermes.XXXXXX")"
chmod 700 "$OUT"

refuse() {
  echo "$1" >&2
  exit 1
}

if [[ -z "${JARVISE_HERMES_INGEST_TOKEN:-}" ]]; then
  refuse "JARVISE_HERMES_INGEST_TOKEN is unset; refusing to render"
fi
if [[ "$JARVISE_HERMES_INGEST_TOKEN" == "__JARVISE_HERMES_INGEST_TOKEN__" ]]; then
  refuse "JARVISE_HERMES_INGEST_TOKEN is still the placeholder; refusing to render"
fi
if [[ ${#JARVISE_HERMES_INGEST_TOKEN} -lt 16 ]]; then
  refuse "JARVISE_HERMES_INGEST_TOKEN is too short; refusing to render"
fi
if [[ -z "${JARVISE_JOBS_TOKEN:-}" ]]; then
  refuse "JARVISE_JOBS_TOKEN is unset; refusing to render"
fi
if [[ "$JARVISE_JOBS_TOKEN" == "__JARVISE_JOBS_TOKEN__" ]]; then
  refuse "JARVISE_JOBS_TOKEN is still the placeholder; refusing to render"
fi
if [[ ${#JARVISE_JOBS_TOKEN} -lt 16 ]]; then
  refuse "JARVISE_JOBS_TOKEN is too short; refusing to render"
fi
if [[ -z "${JARVISE_HERMES_REVIEW_TOKEN:-}" ]]; then
  refuse "JARVISE_HERMES_REVIEW_TOKEN is unset; refusing to render"
fi
if [[ "$JARVISE_HERMES_REVIEW_TOKEN" == "__JARVISE_HERMES_REVIEW_TOKEN__" ]]; then
  refuse "JARVISE_HERMES_REVIEW_TOKEN is still the placeholder; refusing to render"
fi
if [[ ${#JARVISE_HERMES_REVIEW_TOKEN} -lt 16 ]]; then
  refuse "JARVISE_HERMES_REVIEW_TOKEN is too short; refusing to render"
fi

python3 - "$SRC" "$OUT" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

src = Path(sys.argv[1])
out = Path(sys.argv[2])
ingest = os.environ.get("JARVISE_HERMES_INGEST_TOKEN", "")
jobs = os.environ.get("JARVISE_JOBS_TOKEN", "")
review = os.environ.get("JARVISE_HERMES_REVIEW_TOKEN", "")
if (
    not ingest
    or ingest == "__JARVISE_HERMES_INGEST_TOKEN__"
    or not jobs
    or jobs == "__JARVISE_JOBS_TOKEN__"
    or not review
    or review == "__JARVISE_HERMES_REVIEW_TOKEN__"
):
    raise SystemExit("refusing to render without real tokens")
ingest_escaped = json.dumps(ingest)[1:-1]
jobs_escaped = json.dumps(jobs)[1:-1]
review_escaped = json.dumps(review)[1:-1]
leftover = re.compile(r"__[A-Za-z0-9_]+__")
names = (
    "jarvise-hermes-ingest.json",
    "jarvise-hermes-backfill.json",
    "jarvise-hermes-reviewer.json",
)
for name in names:
    path = src / name
    if not path.is_file():
        raise SystemExit(f"missing {path}")
    raw = path.read_text(encoding="utf-8")
    if name != "jarvise-hermes-reviewer.json" and "__JARVISE_HERMES_INGEST_TOKEN__" not in raw:
        raise SystemExit(f"ingest placeholder missing in {name}")
    if name.endswith("backfill.json") and "__JARVISE_JOBS_TOKEN__" not in raw:
        raise SystemExit(f"jobs placeholder missing in {name}")
    if name == "jarvise-hermes-reviewer.json":
        if "__JARVISE_JOBS_TOKEN__" not in raw:
            raise SystemExit(f"jobs placeholder missing in {name}")
        if "__JARVISE_HERMES_REVIEW_TOKEN__" not in raw:
            raise SystemExit(f"review placeholder missing in {name}")
    rendered = raw.replace("__JARVISE_HERMES_INGEST_TOKEN__", ingest_escaped)
    rendered = rendered.replace("__JARVISE_JOBS_TOKEN__", jobs_escaped)
    rendered = rendered.replace("__JARVISE_HERMES_REVIEW_TOKEN__", review_escaped)
    if (
        "__JARVISE_HERMES_INGEST_TOKEN__" in rendered
        or "__JARVISE_JOBS_TOKEN__" in rendered
        or "__JARVISE_HERMES_REVIEW_TOKEN__" in rendered
    ):
        raise SystemExit(f"render failed for {name}")
    if name == "jarvise-hermes-reviewer.json" and leftover.search(rendered):
        raise SystemExit(f"placeholder left in {name}")
    if name == "jarvise-hermes-reviewer.json" and (
        jobs_escaped not in rendered or review_escaped not in rendered
    ):
        raise SystemExit(f"render failed for {name}")
    if "hooks/agent" in rendered or "openclaw:" in rendered.lower():
        raise SystemExit(f"refusing to render a retired hook workflow: {name}")
    dest = out / name
    dest.write_text(rendered, encoding="utf-8")
    os.chmod(dest, 0o600)
    print(f"rendered {dest.name} under {out} (mode 0600)")
PY

echo "CLI import deactivates the workflow and does not activate it."
echo "Activate in the n8n UI after the owner's OK, and only if the import command exits 0. Do not publish from this script."
echo "Import (tokens not printed). The exit status is n8n import's status. Do not copy a root 0600 file into the container (EACCES):"
for name in jarvise-hermes-ingest.json jarvise-hermes-backfill.json jarvise-hermes-reviewer.json; do
  echo "  docker exec -i jarvise-n8n-1 sh -c 'umask 077; d=\$(mktemp -d); trap '\"'\"'rm -rf \"\$d\"'\"'\"' EXIT; cat > \"\$d/${name}\"; n8n import:workflow --input=\"\$d/${name}\"' < ${OUT}/${name}"
done
echo "Then: rm -rf $OUT"
