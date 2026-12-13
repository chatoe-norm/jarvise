#!/usr/bin/env bash
# Render __JARVISE_JOBS_TOKEN__ from the environment into a temp directory.
# Does not print the token. Does not render jarvise-live-reconcile.json,
# the Hermes digest workflows (those also carry the Hermes ingest token),
# or jarvise-hermes-reviewer.json (that file also carries the review token).
# Does not edit /opt/jarvise/.env.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SRC="$ROOT/infra/n8n/workflows"
OUT="${TMPDIR:-/tmp}/jarvise-n8n-jobs-rendered"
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
rm -rf "$OUT"
mkdir -p "$OUT"
chmod 700 "$OUT"
python3 - "$SRC" "$OUT" <<'PY'
import json
import os
import sys
from pathlib import Path

src, out = (Path(p) for p in sys.argv[1:])
token = os.environ.get("JARVISE_JOBS_TOKEN", "")
if not token or token == "__JARVISE_JOBS_TOKEN__":
    raise SystemExit("refusing to render without a real token")
manifest = []
skip = {
        "jarvise-live-reconcile.json",
        "jarvise-hermes-ingest.json",
        "jarvise-hermes-backfill.json",
        "jarvise-hermes-reviewer.json",
    }
for path in sorted(src.glob("*.json")):
    if path.name in skip:
        continue
    raw = path.read_text(encoding="utf-8")
    if "jobs:8090" not in raw or "__JARVISE_JOBS_TOKEN__" not in raw:
        continue
    rendered = raw.replace("__JARVISE_JOBS_TOKEN__", token)
    if "__JARVISE_JOBS_TOKEN__" in rendered or token not in rendered:
        raise SystemExit(f"render failed for {path.name}")
    dest = out / path.name
    dest.write_text(rendered, encoding="utf-8")
    os.chmod(dest, 0o600)
    workflow_id = json.loads(rendered).get("id") or ""
    manifest.append(f"{path.name}\t{workflow_id}")
for name in (
        "jarvise-live-reconcile.json",
        "jarvise-hermes-ingest.json",
        "jarvise-hermes-backfill.json",
        "jarvise-hermes-reviewer.json",
    ):
    if (out / name).exists():
        raise SystemExit(f"refusing to leave a rendered {name}")
(out / "manifest.tsv").write_text("\n".join(manifest) + "\n", encoding="utf-8")
print(f"rendered {len(manifest)} workflows")
PY
echo "Skipped jarvise-live-reconcile.json. Do not import or publish it while live trading is off."
echo "Skipped Hermes digest workflows and jarvise-hermes-reviewer.json. Render them only with infra/docker/render-n8n-hermes-ingest.sh."
echo "CLI import deactivates a workflow and does not activate it. publish:workflow needs a restart, or activate in the n8n UI."
echo "Import the rendered files, then delete them. Do not copy a root 0600 file into the container (EACCES):"
echo "Run publish only when the import on that line exits 0. The import exit status is n8n's status."
while IFS=$'\t' read -r name wid; do
  [[ -z "$name" ]] && continue
  import_line="  docker exec -i jarvise-n8n-1 sh -c 'umask 077; d=\$(mktemp -d); trap '\"'\"'rm -rf \"\$d\"'\"'\"' EXIT; cat > \"\$d/${name}\"; n8n import:workflow --input=\"\$d/${name}\"' < ${OUT}/${name}"
  if [[ -n "$wid" ]]; then
    echo "${import_line} && docker exec jarvise-n8n-1 n8n publish:workflow --id=$wid"
  else
    echo "$import_line"
  fi
done < "$OUT/manifest.tsv"
echo "After every import above exits 0: rm -rf $OUT && docker restart jarvise-n8n-1"
