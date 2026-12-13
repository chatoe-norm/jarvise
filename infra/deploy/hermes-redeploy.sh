#!/usr/bin/env bash
# Rebuild and recreate already-running Hermes-profile containers when they are stale.
#
# Usage (from the checkout, normally /opt/jarvise, after vps-deploy.sh has
# proved web /healthz):
#   hermes-redeploy.sh DEPLOY_SHA DEPLOY_START_EPOCH
#   hermes-redeploy.sh --check-settings
#
# Compose files and profile (always named; never a bare profile up):
#   docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes
# Containers are selected with
#   label=com.docker.compose.project=jarvise
#   label=com.docker.compose.service=<service>
#   status=running
# A service that is not running is not started. If none are running, exit 0.
#
# Exit codes:
#   exit 0  nothing to do, recreate verified, or --check-settings is valid
#   exit 1  build, recreate, git, or verification failed (::error::)
#   exit 2  usage error (wrong arguments or a bad sha / deploy-start epoch)
#   exit 3  invalid setting. The message names the variable.
#
# Settings: environment, then the same awk lookup vps-deploy.sh uses on .env
# (names only; values are not echoed except validated numbers and service
# names), then the defaults. Unset uses the default. A set empty value is
# invalid and does not fall back. --check-settings checks the shape of the
# settings and does not require the pathspecs to exist, and does not run
# docker or git.
#
#   DEPLOY_HERMES_SERVICES     default below; order is recreate order
#   DEPLOY_HERMES_PATHS        default below; missing pathspecs are dropped
#   DEPLOY_HERMES_WAIT_S       default 120    compose --wait-timeout per service
#   DEPLOY_HERMES_WAIT_S_MAX   default 900
#   DEPLOY_HERMES_CLOCK_SKEW_S default 5      image Created may lead the commit by this many seconds
#   DEPLOY_HERMES_CLOCK_SKEW_S_MAX default 300
#
# DEPLOY_WINDOW_SH (test-only) replaces the sibling deploy-window.sh path.
# It is read from the environment only, not from .env. Do not set it on the VPS.
#
# Stale (pure service_is_stale): the container image id differs from the id of
# the tag in .Config.Image after the build, OR .State.StartedAt is strictly
# older than the committer time (git log -1 --format=%ct) of the newest commit
# from DEPLOY_SHA that touches DEPLOY_HERMES_PATHS. Equal StartedAt is not stale.
# No touching commit means the time check does not apply. Not stale: leave it.
#
# Image Created check (verification d): for each recreated service, Created must
# be >= reference - DEPLOY_HERMES_CLOCK_SKEW_S. The reference is the deployed
# commit time when that commit touches this image's bake inputs, otherwise the
# newest commit that touches those bake inputs. A bind-mounted file is in
# DEPLOY_HERMES_PATHS so it recreates the container, but it is not a bake input:
# an unrelated or bind-mount-only commit cannot make the image newer. The log
# prints the deployed commit time and the newest Hermes-path commit time.
#
# What was checked for the default path list (files not edited):
#   docker-compose.yml profile hermes: hermes-egress, hermes-firecrawl-proxy,
#   hermes, hermes-ingest, hermes-dashboard-proxy, jarvise-context-mcp.
#   build: all of those except hermes-dashboard-proxy, which uses image
#   jarvise-hermes:local (built by hermes) and bind-mounts
#   infra/docker/hermes-dashboard-proxy.py.
#   Dockerfile.hermes COPY: hermes-firecrawl-requirements.txt, src/jarvise_trader,
#   jarvise_runtime_identity.py, hermes_runtime_identity_patch.py.
#   Dockerfile.hermes-egress and Dockerfile.hermes-ingest COPY src/jarvise_intel.
#   Dockerfile.worker COPY (jarvise-context-mcp and hermes-firecrawl-proxy,
#   image jarvise-worker:local): requirements/worker.lock, pyproject.toml,
#   README.md, src, scripts, config, bin, worker-entrypoint.sh.
#   Those worker inputs are the Created-check bake set for jarvise-worker:local.
#   They are not all on DEPLOY_HERMES_PATHS, so a paper-only edit does not
#   recreate hermes-egress; a changed worker image id still recreates the two
#   services that run that image.
#   Git bind mounts: config/hermes (egress and ingest), and on hermes:
#   config/hermes/plugins, config/hermes/config.yaml.template,
#   init-hermes-plugins.sh, hermes_config_toolsets.py, hermes-entrypoint.sh.
#   data/* mounts are host state, not git pathspecs.
#   docker-compose.prod.yml adds hermes dashboard env and the proxy port only.
#   mcp/jarvise-mcp.json.example is not copied and not mounted, so it is not
#   in the default list. src/jarvise_context_mcp is: the context MCP runs
#   python -m jarvise_context_mcp out of the worker image's COPY src.
#
# The gateway healthcheck start_period is 180s. DEPLOY_HERMES_WAIT_S default
# 120 can be short for a cold gateway; raise it (still <= the MAX) if --wait
# times out. This script does not change that healthcheck.
set -euo pipefail

export LC_ALL=C
export GIT_TERMINAL_PROMPT=0

max_digits=18

usage() {
  echo "usage: hermes-redeploy.sh DEPLOY_SHA DEPLOY_START_EPOCH | hermes-redeploy.sh --check-settings" >&2
}

die_error() {
  printf '::error::%s\n' "$1"
  exit 1
}

require_pos_int() {
  local name="$1"
  local value="$2"
  local pattern='^[1-9][0-9]*$'
  if [[ ! "$value" =~ $pattern ]]; then
    echo "invalid ${name}: '${value}' is not a positive integer" >&2
    exit 3
  fi
  if (( ${#value} > max_digits )); then
    echo "invalid ${name}: '${value}' exceeds ${max_digits} digits" >&2
    exit 3
  fi
}

require_at_most() {
  local name="$1"
  local value="$2"
  local max_name="$3"
  local max_value="$4"
  if (( value > max_value )); then
    echo "invalid ${name}: '${value}' is above ${max_name} (${max_value})" >&2
    exit 3
  fi
}

# >>> hermes-stale
# service_is_stale CONTAINER_IMAGE_ID BUILT_IMAGE_ID STARTED_EPOCH HERMES_COMMIT_EPOCH
# Exit 0 stale, 1 not stale, 2 unparseable. Empty HERMES_COMMIT_EPOCH skips the time check.
# StartedAt equal to the commit time is not stale.
service_is_stale() {
  local container_image="$1"
  local built_image="$2"
  local started="$3"
  local commit="$4"
  local num='^(0|[1-9][0-9]*)$'
  if [[ -z "$container_image" || -z "$built_image" ]]; then
    return 2
  fi
  if [[ ! "$started" =~ $num ]]; then
    return 2
  fi
  if [[ -n "$commit" && ! "$commit" =~ $num ]]; then
    return 2
  fi
  if (( ${#started} > 12 )); then
    return 2
  fi
  if [[ -n "$commit" ]] && (( ${#commit} > 12 )); then
    return 2
  fi
  if [[ "$container_image" != "$built_image" ]]; then
    return 0
  fi
  if [[ -n "$commit" ]] && (( started < commit )); then
    return 0
  fi
  return 1
}

# image_created_ok CREATED_EPOCH REFERENCE_EPOCH SKEW_S
# Exit 0 when created >= reference - skew, 1 when older, 2 when unparseable.
image_created_ok() {
  local created="$1"
  local ref="$2"
  local skew="$3"
  local num='^(0|[1-9][0-9]*)$'
  if [[ ! "$created" =~ $num || ! "$ref" =~ $num || ! "$skew" =~ $num ]]; then
    return 2
  fi
  if (( ${#created} > 12 || ${#ref} > 12 || ${#skew} > 12 )); then
    return 2
  fi
  if (( created + skew >= ref )); then
    return 0
  fi
  return 1
}
# <<< hermes-stale

epoch_of_rfc3339() {
  python3 -I - "$1" 2>/dev/null <<'PY'
import sys
from datetime import datetime

raw = sys.argv[1].strip()
if not raw or raw.startswith("0001-"):
    raise SystemExit(1)
if raw.endswith("Z"):
    raw = raw[:-1] + "+00:00"
if "." in raw:
    head, tail = raw.split(".", 1)
    digits = []
    i = 0
    while i < len(tail) and tail[i].isdigit():
        digits.append(tail[i])
        i += 1
    rest = tail[i:]
    frac = ("".join(digits) + "000000")[:6]
    raw = head + "." + frac + rest
try:
    parsed = datetime.fromisoformat(raw)
except ValueError:
    raise SystemExit(1)
if parsed.tzinfo is None:
    raise SystemExit(1)
epoch = int(parsed.timestamp())
if epoch < 1:
    raise SystemExit(1)
print(epoch)
PY
}

env_get() {
  awk -F= -v k="$1" '$1==k{sub(/^[^=]*=/,""); print; exit}' .env
}

setting_value() {
  local name="$1"
  local default="$2"
  local from_file=""
  # A set variable wins, including an empty one (that fails validation).
  # ${!name+x} is x when the variable is set, and empty when it is unset.
  if [[ -n "${!name+x}" ]]; then
    printf '%s' "${!name}"
    return 0
  fi
  if [[ -f .env ]]; then
    from_file=$(env_get "$name")
    from_file=${from_file//$'\r'/}
    if [[ -n "$from_file" ]]; then
      printf '%s' "$from_file"
      return 0
    fi
  fi
  printf '%s' "$default"
}

service_has_build() {
  case "$1" in
    hermes-egress|hermes-firecrawl-proxy|hermes|hermes-ingest|jarvise-context-mcp)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Prints bake inputs for a local image tag, or returns 1 when the tag is not one we build.
bake_paths_for_tag() {
  case "$1" in
    jarvise-hermes:local)
      printf '%s\n' \
        infra/docker/Dockerfile.hermes \
        infra/docker/hermes-firecrawl-requirements.txt \
        src/jarvise_trader \
        infra/docker/jarvise_runtime_identity.py \
        infra/docker/hermes_runtime_identity_patch.py
      ;;
    jarvise-hermes-egress:local)
      printf '%s\n' \
        infra/docker/Dockerfile.hermes-egress \
        src/jarvise_intel
      ;;
    jarvise-hermes-ingest:local)
      printf '%s\n' \
        infra/docker/Dockerfile.hermes-ingest \
        src/jarvise_intel
      ;;
    jarvise-worker:local)
      printf '%s\n' \
        infra/docker/Dockerfile.worker \
        infra/docker/worker-entrypoint.sh \
        requirements/worker.lock \
        pyproject.toml \
        README.md \
        src \
        scripts \
        config \
        bin
      ;;
    *)
      return 1
      ;;
  esac
}

# Prints "HASH CT" for the newest commit from SHA touching the pathspecs, or nothing.
git_tip() {
  local sha="$1"
  shift
  local hash ct
  if ! hash=$(git log -1 --format=%H "$sha" -- "$@"); then
    return 1
  fi
  hash=${hash//$'\r'/}
  if [[ -z "$hash" ]]; then
    return 0
  fi
  if ! ct=$(git log -1 --format=%ct "$sha" -- "$@"); then
    return 1
  fi
  ct=${ct//$'\r'/}
  printf '%s %s\n' "$hash" "$ct"
}

short_id() {
  local id="${1#sha256:}"
  printf '%s\n' "${id:0:12}"
}

default_services="hermes-egress hermes-firecrawl-proxy hermes hermes-ingest hermes-dashboard-proxy jarvise-context-mcp"
default_paths="infra/docker/Dockerfile.hermes infra/docker/Dockerfile.hermes-egress infra/docker/Dockerfile.hermes-ingest infra/docker/hermes-entrypoint.sh infra/docker/hermes-dashboard-proxy.py infra/docker/hermes_config_toolsets.py infra/docker/hermes_runtime_identity_patch.py infra/docker/jarvise_runtime_identity.py infra/docker/init-hermes-plugins.sh infra/docker/hermes-firecrawl-requirements.txt config/hermes src/jarvise_trader src/jarvise_intel src/jarvise/hermes src/jarvise/hermes_external src/jarvise_context_mcp"

mode="run"
deploy_sha=""
deploy_start=""
if [[ $# -eq 1 && "$1" == "--check-settings" ]]; then
  mode="check"
elif [[ $# -eq 2 ]]; then
  deploy_sha="$1"
  deploy_start="$2"
else
  usage
  exit 2
fi

wait_s=$(setting_value DEPLOY_HERMES_WAIT_S 120)
wait_max=$(setting_value DEPLOY_HERMES_WAIT_S_MAX 900)
skew_s=$(setting_value DEPLOY_HERMES_CLOCK_SKEW_S 5)
skew_max=$(setting_value DEPLOY_HERMES_CLOCK_SKEW_S_MAX 300)
services_raw=$(setting_value DEPLOY_HERMES_SERVICES "$default_services")
paths_raw=$(setting_value DEPLOY_HERMES_PATHS "$default_paths")

require_pos_int DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_pos_int DEPLOY_HERMES_CLOCK_SKEW_S_MAX "$skew_max"
require_pos_int DEPLOY_HERMES_WAIT_S "$wait_s"
require_pos_int DEPLOY_HERMES_CLOCK_SKEW_S "$skew_s"
require_at_most DEPLOY_HERMES_WAIT_S "$wait_s" DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_at_most DEPLOY_HERMES_CLOCK_SKEW_S "$skew_s" DEPLOY_HERMES_CLOCK_SKEW_S_MAX "$skew_max"

services=()
read -r -a services <<< "$services_raw"
if [[ ${#services[@]} -eq 0 ]]; then
  echo "invalid DEPLOY_HERMES_SERVICES: empty" >&2
  exit 3
fi
svc_name=""
for svc_name in "${services[@]}"; do
  if [[ ! "$svc_name" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "invalid DEPLOY_HERMES_SERVICES: a name does not match ^[a-z0-9][a-z0-9-]*$" >&2
    exit 3
  fi
done
svc_i=0
svc_j=0
for (( svc_i=0; svc_i<${#services[@]}; svc_i++ )); do
  for (( svc_j=svc_i+1; svc_j<${#services[@]}; svc_j++ )); do
    if [[ "${services[$svc_i]}" == "${services[$svc_j]}" ]]; then
      echo "invalid DEPLOY_HERMES_SERVICES: duplicate '${services[$svc_i]}'" >&2
      exit 3
    fi
  done
done

path_items=()
read -r -a path_items <<< "$paths_raw"
if [[ ${#path_items[@]} -eq 0 ]]; then
  echo "invalid DEPLOY_HERMES_PATHS: empty" >&2
  exit 3
fi
path_item=""
for path_item in "${path_items[@]}"; do
  if [[ ! "$path_item" =~ ^[A-Za-z0-9._/-]+$ || "$path_item" == *..* || "$path_item" == /* || "$path_item" == "." ]]; then
    echo "invalid DEPLOY_HERMES_PATHS: a pathspec is not a relative repo path" >&2
    exit 3
  fi
done

if [[ "$mode" == "check" ]]; then
  exit 0
fi

sha_pattern='^[0-9a-f]{40}$'
if [[ ! "$deploy_sha" =~ $sha_pattern ]]; then
  usage
  echo "deploy sha must be 40 lowercase hex characters" >&2
  exit 2
fi
start_pattern='^[1-9][0-9]*$'
if [[ ! "$deploy_start" =~ $start_pattern || ${#deploy_start} -gt 12 ]]; then
  usage
  echo "deploy start epoch must be a positive integer" >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  die_error "python3 is required to parse docker timestamps"
fi
if ! command -v docker >/dev/null 2>&1; then
  die_error "docker is required"
fi
if ! command -v git >/dev/null 2>&1; then
  die_error "git is required"
fi
if ! git rev-parse --verify --quiet "${deploy_sha}^{commit}" >/dev/null; then
  die_error "deploy sha ${deploy_sha} is not a commit in this checkout"
fi

paths=()
dropped=0
for path_item in "${path_items[@]}"; do
  if [[ -e "$path_item" ]]; then
    paths+=("$path_item")
  else
    dropped=$((dropped + 1))
  fi
done
if [[ ${#paths[@]} -eq 0 ]]; then
  die_error "DEPLOY_HERMES_PATHS has no path that exists in the checkout"
fi
if (( dropped > 0 )); then
  printf '::notice::DEPLOY_HERMES_PATHS: dropped %s missing path(s); %s remain\n' \
    "$dropped" "${#paths[@]}"
fi

if ! deploy_ct=$(git log -1 --format=%ct "$deploy_sha"); then
  die_error "git log failed while reading the deployed commit time"
fi
deploy_ct=${deploy_ct//$'\r'/}
if [[ ! "$deploy_ct" =~ ^[1-9][0-9]*$ ]]; then
  die_error "deployed commit time is not a timestamp"
fi

path_tip=""
if ! path_tip=$(git_tip "$deploy_sha" "${paths[@]}"); then
  die_error "git log failed while reading Hermes path timestamps"
fi
path_hash=""
path_ct=""
if [[ -n "$path_tip" ]]; then
  path_hash=${path_tip%% *}
  path_ct=${path_tip#* }
  if [[ ! "$path_hash" =~ ^[0-9a-f]{40}$ || ! "$path_ct" =~ ^[1-9][0-9]*$ ]]; then
    die_error "Hermes path commit time is not a timestamp"
  fi
else
  printf '::notice::no commit from %s touches the Hermes paths; image id is the only stale check\n' \
    "$deploy_sha"
fi

compose=(docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile hermes)
script_dir=$(cd "$(dirname "$0")" && pwd)
window_sh=${DEPLOY_WINDOW_SH:-$script_dir/deploy-window.sh}

work=$(mktemp -d "${TMPDIR:-/tmp}/hermes-redeploy.XXXXXX")
mkdir -p "$work/s"
trap 'rm -rf "$work"' EXIT

docker_ps_id() {
  local svc="$1"
  local ids id count only
  if ! ids=$(docker ps -q \
    --filter label=com.docker.compose.project=jarvise \
    --filter "label=com.docker.compose.service=${svc}" \
    --filter status=running); then
    die_error "${svc}: container lookup failed"
  fi
  ids=${ids//$'\r'/}
  count=0
  only=""
  while IFS= read -r id; do
    [[ -n "$id" ]] || continue
    count=$((count + 1))
    only=$id
  done <<< "$ids"
  if (( count > 1 )); then
    die_error "${svc}: more than one running container for project jarvise"
  fi
  printf '%s\n' "$only"
}

load_view() {
  local svc="$1"
  local cid="$2"
  local row status image tag started
  local irow iid created
  if ! row=$(docker inspect --format '{{.State.Status}}|{{.Image}}|{{.Config.Image}}|{{.State.StartedAt}}' "$cid"); then
    die_error "${svc} verification failed: docker inspect failed"
  fi
  row=${row//$'\r'/}
  IFS='|' read -r status image tag started <<< "$row"
  if [[ -z "$status" || -z "$image" || -z "$tag" || -z "$started" ]]; then
    die_error "${svc} verification failed: container inspect is missing a field"
  fi
  if ! irow=$(docker image inspect --format '{{.Id}}|{{.Created}}' "$tag"); then
    die_error "${svc} verification failed: docker image inspect failed for ${tag}"
  fi
  irow=${irow//$'\r'/}
  IFS='|' read -r iid created <<< "$irow"
  if [[ -z "$iid" || -z "$created" ]]; then
    die_error "${svc} verification failed: image ${tag} inspect is missing a field"
  fi
  view_status=$status
  view_image=$image
  view_tag=$tag
  view_started_raw=$started
  view_built=$iid
  view_created_raw=$created
  if ! view_started_epoch=$(epoch_of_rfc3339 "$started"); then
    die_error "${svc} verification failed: container StartedAt ${started} is not a timestamp"
  fi
  if ! view_created_epoch=$(epoch_of_rfc3339 "$created"); then
    die_error "${svc} verification failed: image ${tag} Created ${created} is not a timestamp"
  fi
}

save_view() {
  local dir="$1"
  mkdir -p "$dir"
  printf '%s\n' "$view_status" > "$dir/status"
  printf '%s\n' "$view_image" > "$dir/image"
  printf '%s\n' "$view_tag" > "$dir/tag"
  printf '%s\n' "$view_started_raw" > "$dir/started_raw"
  printf '%s\n' "$view_started_epoch" > "$dir/started_epoch"
  printf '%s\n' "$view_built" > "$dir/built"
  printf '%s\n' "$view_created_raw" > "$dir/created_raw"
  printf '%s\n' "$view_created_epoch" > "$dir/created_epoch"
}

summary_line() {
  local svc="$1"
  local dir="$work/s/$svc"
  local built started created short
  built=$(cat "$dir/built")
  started=$(cat "$dir/started_raw")
  created=$(cat "$dir/created_raw")
  short=$(short_id "$built")
  printf '%s %s created=%s started=%s\n' "$svc" "$short" "$created" "$started"
}

running_n=0
for svc_name in "${services[@]}"; do
  cid=$(docker_ps_id "$svc_name")
  if [[ -z "$cid" ]]; then
    printf '::notice::%s is not running; not starting it\n' "$svc_name"
    continue
  fi
  printf '%s\n' "$svc_name" >> "$work/running"
  mkdir -p "$work/s/$svc_name"
  printf '%s\n' "$cid" > "$work/s/$svc_name/cid"
  running_n=$((running_n + 1))
done

if (( running_n == 0 )); then
  printf '::notice::no Hermes-profile service is running\n'
  exit 0
fi

build_list=()
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  if service_has_build "$svc_name"; then
    build_list+=("$svc_name")
  fi
done < "$work/running"
if [[ ${#build_list[@]} -gt 0 ]]; then
  if ! "${compose[@]}" build "${build_list[@]}"; then
    die_error "docker compose build failed"
  fi
fi

stale_n=0
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  cid=$(cat "$work/s/$svc_name/cid")
  load_view "$svc_name" "$cid"
  save_view "$work/s/$svc_name"
  stale_rc=0
  if service_is_stale "$view_image" "$view_built" "$view_started_epoch" "$path_ct"; then
    stale_rc=0
  else
    stale_rc=$?
  fi
  if (( stale_rc == 2 )); then
    die_error "${svc_name} verification failed: stale check timestamps are unparseable"
  fi
  if (( stale_rc == 0 )); then
    printf '%s\n' "$svc_name" >> "$work/stale"
    stale_n=$((stale_n + 1))
    printf '::notice::%s pre-recreate image %s\n' "$svc_name" "$view_image"
  fi
done < "$work/running"

if (( stale_n == 0 )); then
  while IFS= read -r svc_name; do
    [[ -n "$svc_name" ]] || continue
    summary_line "$svc_name"
  done < "$work/running"
  exit 0
fi

if [[ ! -f "$window_sh" ]]; then
  die_error "deploy window helper is missing"
fi

while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  bash "$window_sh"
  if ! "${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout "$wait_s" "$svc_name"; then
    die_error "${svc_name} recreate failed"
  fi
  printf '%s\n' "$svc_name" >> "$work/recreated"
done < "$work/stale"

verify_created() {
  local svc="$1"
  local tag="$2"
  local created_epoch="$3"
  local created_raw="$4"
  local line bake_line bake_hash bake_ct reference reason
  local created_rc
  bake=()
  if ! bake_paths_for_tag "$tag" >/dev/null; then
    die_error "${svc} verification failed: image ${tag} is not a repo image this deploy can date"
  fi
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    bake+=("$line")
  done < <(bake_paths_for_tag "$tag")
  if ! bake_line=$(git_tip "$deploy_sha" "${bake[@]}"); then
    die_error "${svc} verification failed: git log failed for image ${tag}"
  fi
  if [[ -z "$bake_line" ]]; then
    die_error "${svc} verification failed: no commit timestamp for image ${tag} bake inputs"
  fi
  bake_hash=${bake_line%% *}
  bake_ct=${bake_line#* }
  if [[ ! "$bake_ct" =~ ^[1-9][0-9]*$ ]]; then
    die_error "${svc} verification failed: image ${tag} bake commit time is not a timestamp"
  fi
  if [[ "$bake_hash" == "$deploy_sha" ]]; then
    reference=$deploy_ct
    reason="deployed commit touches this image bake inputs"
  else
    reference=$bake_ct
    reason="newest bake-input commit; a bind-mount or unrelated commit cannot make this image newer"
  fi
  printf '::notice::%s image %s created %s reference %s (%s); deployed commit time %s; newest Hermes-path commit time %s\n' \
    "$svc" "$tag" "$created_epoch" "$reference" "$reason" "$deploy_ct" "${path_ct:-none}"
  created_rc=0
  if image_created_ok "$created_epoch" "$reference" "$skew_s"; then
    created_rc=0
  else
    created_rc=$?
  fi
  if (( created_rc == 2 )); then
    die_error "${svc} verification failed: image ${tag} Created ${created_raw} is not a timestamp"
  fi
  if (( created_rc != 0 )); then
    die_error "${svc} verification failed: image ${tag} Created ${created_raw} (${created_epoch}) is older than reference ${reference} (${reason}); deployed commit time ${deploy_ct}; newest Hermes-path commit time ${path_ct:-none}"
  fi
}

while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  cid=$(docker_ps_id "$svc_name")
  if [[ -z "$cid" ]]; then
    die_error "${svc_name} verification failed: not running after recreate"
  fi
  printf '%s\n' "$cid" > "$work/s/$svc_name/cid"
  load_view "$svc_name" "$cid"
  if [[ "$view_status" != "running" ]]; then
    die_error "${svc_name} verification failed: status ${view_status} is not running"
  fi
  if [[ "$view_image" != "$view_built" ]]; then
    die_error "${svc_name} verification failed: container image ${view_image} does not match built image ${view_built}"
  fi
  if (( view_started_epoch < deploy_start )); then
    die_error "${svc_name} verification failed: container StartedAt ${view_started_raw} (${view_started_epoch}) is older than deploy start ${deploy_start}"
  fi
  verify_created "$svc_name" "$view_tag" "$view_created_epoch" "$view_created_raw"
  save_view "$work/s/$svc_name"
done < "$work/recreated"

while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  cid=$(cat "$work/s/$svc_name/cid")
  load_view "$svc_name" "$cid"
  save_view "$work/s/$svc_name"
  stale_rc=0
  if service_is_stale "$view_image" "$view_built" "$view_started_epoch" "$path_ct"; then
    stale_rc=0
  else
    stale_rc=$?
  fi
  if (( stale_rc == 2 )); then
    die_error "${svc_name} verification failed: stale check timestamps are unparseable"
  fi
  if (( stale_rc == 0 )); then
    die_error "${svc_name} verification failed: still stale (container image ${view_image}, built ${view_built}, StartedAt ${view_started_raw} (${view_started_epoch}), Hermes-path commit ${path_ct:-none})"
  fi
  summary_line "$svc_name"
done < "$work/running"

exit 0
