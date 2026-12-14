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
# A service that is not running is not started, unless it is listed in
# DEPLOY_HERMES_REQUIRED or DEPLOY_HERMES_FORCE or left over from a run that did
# not finish (see the state file below). If none are selected, exit 0.
# Every compose call passes --project-name jarvise, so an ambient
# COMPOSE_PROJECT_NAME cannot point Compose at another project.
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
#   DEPLOY_HERMES_GATEWAY_WAIT_S default 300  --wait-timeout for hermes (healthcheck
#                              start_period is 180s); at most DEPLOY_HERMES_WAIT_S_MAX
#   DEPLOY_HERMES_STOP_GRACE_S default 90     stop_grace_period budgeted per recreate
#   DEPLOY_HERMES_BUDGET_S     default 1800   whole-run budget; a recreate that would
#   DEPLOY_HERMES_BUDGET_S_MAX default 3600   pass it is not started (exit 1, rerun)
#   DEPLOY_HERMES_BUILD_S      default 900    cap for the docker compose build step
#   DEPLOY_HERMES_REQUIRED     default "jarvise-context-mcp hermes-firecrawl-proxy";
#                              the FIRST ROLLOUT: until one run verifies every service,
#                              these are recreated, or started when stopped or missing
#                              (the context server only while HERMES_CONTEXT_MCP is on).
#                              A verified run writes $DEPLOY_HERMES_STATE_DIR/first-rollout-done;
#                              after that a stopped service stays stopped. "none" turns it off.
#   DEPLOY_HERMES_FORCE        default "none"; services recreated even when current
#                              (a manual rollout of chosen services).
#   DEPLOY_HERMES_STATE_DIR    default /var/lib/jarvise/hermes-redeploy; holds the
#                              "pending" list that survives a failed run.
#   DEPLOY_HERMES_RENDER_CONFIG default missing. Before hermes is recreated,
#                              data/hermes/gateway/config.yaml is rendered from
#                              env by render_hermes_config.py (openrouter /
#                              HERMES_MODEL, cli = web + managed no_mcp block)
#                              into a staged file when absent (missing) or
#                              always (force); off never renders. Whatever file
#                              will run is checked by hermes_config_toolsets.py
#                              --check with HERMES_CONTEXT_MCP as Compose passes
#                              it (off included); a refusal stops the run before
#                              anything moves. A staged file is installed (with a
#                              .bak-<UTC> copy of the old one) only after the
#                              window check, just before hermes is recreated.
# Service names must be Hermes-profile services (the default list); jobs, web
# and other paper services are refused. Error messages name the variable and
# never echo its value.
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
# Also stale: the running container's com.docker.compose.config-hash differs
# from docker compose config --hash (a Compose-only change), its health is not
# healthy (or none), or it is forced / pending.
#
# Each recreate is gated by deploy-window.sh --need (stop grace + wait), then
# verified at once: a new container id, running, healthy, the image id this
# run built, StartedAt after deploy start, and the config hash.
# A container whose com.docker.compose.project.config_files label is not this
# checkout's compose files (an owner override) stops the run: owner cutover.
#
# Image Created check (verification d, informational): for each recreated service, Created
# older than reference - DEPLOY_HERMES_CLOCK_SKEW_S is a warning, not a failure
# (a cached BuildKit result keeps its old Created). The reference is the deployed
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
# The gateway healthcheck start_period is 180s, so hermes uses
# DEPLOY_HERMES_GATEWAY_WAIT_S (300). The whole run, window waits included, is
# capped by DEPLOY_HERMES_BUDGET_S (1800s): deploy.yml allows 40 min for the
# paper rebuild + 25 min for its window wait + 30 min here, under 100 minutes.
# A run cut short by the budget leaves the pending list, and the next run
# finishes it.
set -euo pipefail

export LC_ALL=C
export GIT_TERMINAL_PROMPT=0

# >>> deploy-lock
# The same host lock as vps-deploy.sh. Nested under vps-deploy.sh the inherited
# descriptor (JARVISE_DEPLOY_LOCK_FD, checked against the lock file's inode)
# re-enters at once; run standalone it waits for the lock like any deploy.
# JARVISE_DEPLOY_LOCK_FILE is test-only (vps-deploy.sh unsets it); do not set it
# on the VPS.
if [[ "${1:-}" != "--check-settings" ]]; then
  deploy_lock_file="${JARVISE_DEPLOY_LOCK_FILE:-/var/lock/jarvise-deploy.lock}"
  deploy_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if ! python3 "$deploy_dir/deploy_lock.py" check --file "$deploy_lock_file"; then
    if [[ -n "${JARVISE_DEPLOY_LOCK_REEXEC:-}" ]]; then
      echo "deploy refused: the deploy lock could not be confirmed" >&2
      exit 2
    fi
    export JARVISE_DEPLOY_LOCK_REEXEC=1
    exec python3 "$deploy_dir/deploy_lock.py" exec --file "$deploy_lock_file" --wait 600 -- \
      bash "$deploy_dir/hermes-redeploy.sh" "$@"
  fi
  unset JARVISE_DEPLOY_LOCK_REEXEC
fi
# <<< deploy-lock

max_digits=18

usage() {
  echo "usage: hermes-redeploy.sh DEPLOY_SHA DEPLOY_START_EPOCH | hermes-redeploy.sh --check-settings" >&2
}

die_error() {
  printf '::error::%s\n' "$1" >&2
  exit 1
}

require_pos_int() {
  local name="$1"
  local value="$2"
  local pattern='^[1-9][0-9]*$'
  if [[ ! "$value" =~ $pattern ]]; then
    echo "invalid ${name}: not a positive integer" >&2
    exit 3
  fi
  if (( ${#value} > max_digits )); then
    echo "invalid ${name}: exceeds ${max_digits} digits" >&2
    exit 3
  fi
}

require_at_most() {
  local name="$1"
  local value="$2"
  local max_name="$3"
  local max_value="$4"
  if (( value > max_value )); then
    echo "invalid ${name}: above ${max_name}" >&2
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
  # A key present in .env wins even when empty, so NAME= fails validation.
  if [[ -f .env ]] && from_file=$(awk -F= -v k="$name" '$1==k{sub(/^[^=]*=/,""); print; found=1; exit} END{exit !found}' .env); then
    from_file=${from_file//$'\r'/}
    # Strip one pair of matching quotes, as Compose does for .env values.
    if [[ ${#from_file} -ge 2 ]]; then
      case "$from_file" in
        \"*\") from_file=${from_file:1:${#from_file}-2} ;;
        \'*\') from_file=${from_file:1:${#from_file}-2} ;;
      esac
    fi
    printf '%s' "$from_file"
    return 0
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
gateway_wait_s=$(setting_value DEPLOY_HERMES_GATEWAY_WAIT_S 300)
build_s=$(setting_value DEPLOY_HERMES_BUILD_S 900)
stop_grace_s=$(setting_value DEPLOY_HERMES_STOP_GRACE_S 90)
budget_s=$(setting_value DEPLOY_HERMES_BUDGET_S 1800)
budget_max=$(setting_value DEPLOY_HERMES_BUDGET_S_MAX 3600)
required_raw=$(setting_value DEPLOY_HERMES_REQUIRED "jarvise-context-mcp hermes-firecrawl-proxy")
forced_raw=$(setting_value DEPLOY_HERMES_FORCE none)
state_dir=$(setting_value DEPLOY_HERMES_STATE_DIR /var/lib/jarvise/hermes-redeploy)
render_mode=$(setting_value DEPLOY_HERMES_RENDER_CONFIG missing)

require_pos_int DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_pos_int DEPLOY_HERMES_CLOCK_SKEW_S_MAX "$skew_max"
require_pos_int DEPLOY_HERMES_WAIT_S "$wait_s"
require_pos_int DEPLOY_HERMES_CLOCK_SKEW_S "$skew_s"
require_at_most DEPLOY_HERMES_WAIT_S "$wait_s" DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_at_most DEPLOY_HERMES_CLOCK_SKEW_S "$skew_s" DEPLOY_HERMES_CLOCK_SKEW_S_MAX "$skew_max"
require_pos_int DEPLOY_HERMES_BUDGET_S_MAX "$budget_max"
require_pos_int DEPLOY_HERMES_GATEWAY_WAIT_S "$gateway_wait_s"
require_pos_int DEPLOY_HERMES_STOP_GRACE_S "$stop_grace_s"
require_pos_int DEPLOY_HERMES_BUDGET_S "$budget_s"
require_pos_int DEPLOY_HERMES_BUILD_S "$build_s"
require_at_most DEPLOY_HERMES_BUILD_S "$build_s" DEPLOY_HERMES_BUDGET_S_MAX "$budget_max"
require_at_most DEPLOY_HERMES_GATEWAY_WAIT_S "$gateway_wait_s" DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_at_most DEPLOY_HERMES_STOP_GRACE_S "$stop_grace_s" DEPLOY_HERMES_WAIT_S_MAX "$wait_max"
require_at_most DEPLOY_HERMES_BUDGET_S "$budget_s" DEPLOY_HERMES_BUDGET_S_MAX "$budget_max"
if [[ ! "$state_dir" =~ ^/[A-Za-z0-9._/-]+$ || "$state_dir" == *..* ]]; then
  echo "invalid DEPLOY_HERMES_STATE_DIR: not an absolute path" >&2
  exit 3
fi
case "$render_mode" in
  missing|force|off) ;;
  *)
    echo "invalid DEPLOY_HERMES_RENDER_CONFIG: use missing, force, or off" >&2
    exit 3
    ;;
esac
allowed_services=($default_services)

# parse_service_list NAME RAW: sets svc_list; "none" is the empty list.
svc_list=()
parse_service_list() {
  local name="$1"
  local raw="$2"
  local item
  svc_list=()
  if [[ "$raw" == "none" ]]; then
    return 0
  fi
  read -r -a svc_list <<< "$raw"
  if [[ ${#svc_list[@]} -eq 0 ]]; then
    echo "invalid ${name}: empty (use none)" >&2
    exit 3
  fi
  for item in "${svc_list[@]}"; do
    case " ${allowed_services[*]} " in
      *" ${item} "*) ;;
      *)
        echo "invalid ${name}: a name is not a Hermes-profile service" >&2
        exit 3
        ;;
    esac
  done
}
parse_service_list DEPLOY_HERMES_REQUIRED "$required_raw"
required=("${svc_list[@]+"${svc_list[@]}"}")
parse_service_list DEPLOY_HERMES_FORCE "$forced_raw"
forced=("${svc_list[@]+"${svc_list[@]}"}")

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
  case " ${allowed_services[*]} " in
    *" ${svc_name} "*) ;;
    *)
      echo "invalid DEPLOY_HERMES_SERVICES: a name is not a Hermes-profile service" >&2
      exit 3
      ;;
  esac
done
svc_i=0
svc_j=0
for (( svc_i=0; svc_i<${#services[@]}; svc_i++ )); do
  for (( svc_j=svc_i+1; svc_j<${#services[@]}; svc_j++ )); do
    if [[ "${services[$svc_i]}" == "${services[$svc_j]}" ]]; then
      echo "invalid DEPLOY_HERMES_SERVICES: duplicate name" >&2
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

compose=(docker compose --project-name jarvise -f docker-compose.yml -f docker-compose.prod.yml --profile hermes)
script_dir=$(cd "$(dirname "$0")" && pwd)
window_sh=${DEPLOY_WINDOW_SH:-$script_dir/deploy-window.sh}
guard_py="$script_dir/compose_guard.py"
guard_py_cmd=(python3 "$guard_py")
render_py="$script_dir/render_hermes_config.py"
repo_dir=$(pwd -P)
restore_s=60

# run_bounded SECONDS CMD...: timeout(1) when present; exit 124 on expiry.
run_bounded() {
  local s="$1"
  shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$s" "$@"
  else
    "$@"
  fi
}

# State lives in a dedicated private directory (never /tmp). One we create is
# 0700. An existing one must be a real directory owned by this user with no
# group or other access, or the run stops.
if [[ -L "$state_dir" ]]; then
  die_error "DEPLOY_HERMES_STATE_DIR is a symlink"
fi
if [[ ! -e "$state_dir" ]]; then
  mkdir -p -m 0700 "$state_dir" || die_error "DEPLOY_HERMES_STATE_DIR could not be created"
fi
if ! python3 -I -c 'import os, stat, sys
s = os.lstat(sys.argv[1])
ok = stat.S_ISDIR(s.st_mode) and s.st_uid == os.geteuid() and (s.st_mode & 0o077) == 0
raise SystemExit(0 if ok else 1)' "$state_dir"; then
  die_error "DEPLOY_HERMES_STATE_DIR must be a private directory (mode 0700) owned by the deploy user"
fi

work="$state_dir/work.$$"
rm -rf "$work"
mkdir -p -m 0700 "$work/s" "$state_dir/rollback" "$state_dir/extra"
trap 'rm -rf "$work"' EXIT
pending_file="$state_dir/pending"
marker_file="$state_dir/first-rollout-done"

in_list() {
  local needle="$1"
  shift
  local item
  for item in "$@"; do
    if [[ "$item" == "$needle" ]]; then
      return 0
    fi
  done
  return 1
}

pending_add() {
  grep -qxF "$1" "$pending_file" 2>/dev/null || printf '%s\n' "$1" >> "$pending_file"
}

pending_remove() {
  [[ -f "$pending_file" ]] || return 0
  awk -v s="$1" '$0 != s' "$pending_file" > "$pending_file.new"
  mv -f "$pending_file.new" "$pending_file"
}

# Services a previous run started to change and did not verify. They are
# processed whatever DEPLOY_HERMES_SERVICES says, and each one leaves the list
# only after its own verification.
pending=()
if [[ -f "$pending_file" ]]; then
  while IFS= read -r svc_name; do
    svc_name=${svc_name//$'\r'/}
    if [[ -n "$svc_name" ]] && in_list "$svc_name" "${allowed_services[@]}" && ! in_list "$svc_name" "${pending[@]+"${pending[@]}"}"; then
      pending+=("$svc_name")
    fi
  done < "$pending_file"
  if [[ ${#pending[@]} -gt 0 ]]; then
    printf '::warning::a previous Hermes redeploy did not finish verification for: %s; recreating them\n' "${pending[*]}"
  fi
fi

# First rollout: until one run verifies everything, the two services the
# profile always needs are recreated or started. The context server only when
# HERMES_CONTEXT_MCP is on. Afterwards a stopped service stays stopped.
context_mcp=$(setting_value HERMES_CONTEXT_MCP 0)
required_eff=()
if [[ ! -e "$marker_file" ]]; then
  for svc_name in "${required[@]+"${required[@]}"}"; do
    if [[ "$svc_name" == "jarvise-context-mcp" ]]; then
      case "$context_mcp" in
        1|true|TRUE|True|yes|on) ;;
        *)
          printf '::notice::jarvise-context-mcp is not required while HERMES_CONTEXT_MCP is off\n'
          continue
          ;;
      esac
    fi
    required_eff+=("$svc_name")
  done
fi
first_rollout=0
if [[ ${#required_eff[@]} -gt 0 ]]; then
  first_rollout=1
fi

must=()
for svc_name in "${required_eff[@]+"${required_eff[@]}"}" "${forced[@]+"${forced[@]}"}" "${pending[@]+"${pending[@]}"}"; do
  if ! in_list "$svc_name" "${must[@]+"${must[@]}"}"; then
    must+=("$svc_name")
  fi
  if ! in_list "$svc_name" "${services[@]}"; then
    services+=("$svc_name")
  fi
done

service_must_run() {
  in_list "$1" "${must[@]+"${must[@]}"}"
}

# docker_ps_id SERVICE [all]: sets ps_id (empty when none). Not called in a
# command substitution, so a die_error here reaches the log and stops the run.
ps_id=""
docker_ps_id() {
  local svc="$1"
  local scope="${2:-running}"
  local ids id count only
  local filters=(--filter label=com.docker.compose.project=jarvise --filter "label=com.docker.compose.service=${svc}")
  if [[ "$scope" == "running" ]]; then
    filters+=(--filter status=running)
    if ! ids=$(docker ps -q "${filters[@]}"); then
      die_error "${svc}: container lookup failed"
    fi
  else
    if ! ids=$(docker ps -a -q "${filters[@]}"); then
      die_error "${svc}: container lookup failed"
    fi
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
    die_error "${svc}: more than one container for project jarvise"
  fi
  ps_id=$only
}

inspect_format='{{.State.Status}}|{{.Image}}|{{.Config.Image}}|{{.State.StartedAt}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{index .Config.Labels "com.docker.compose.config-hash"}}|{{index .Config.Labels "com.docker.compose.project.config_files"}}'

# load_view SERVICE CID: the container's own metadata, independent of any tag.
load_view() {
  local svc="$1"
  local cid="$2"
  local row status image tag started health cfg_hash cfg_files
  if ! row=$(docker inspect --format "$inspect_format" "$cid"); then
    die_error "${svc} verification failed: docker inspect failed"
  fi
  row=${row//$'\r'/}
  IFS='|' read -r status image tag started health cfg_hash cfg_files <<< "$row"
  if [[ -z "$status" || -z "$image" || -z "$tag" || -z "$started" ]]; then
    die_error "${svc} verification failed: container inspect is missing a field"
  fi
  view_status=$status
  view_image=$image
  view_started_raw=$started
  view_health=${health:-none}
  view_cfg_hash=$cfg_hash
  view_cfg_files=$cfg_files
  view_started_epoch=""
  if [[ "$status" == "running" ]]; then
    if ! view_started_epoch=$(epoch_of_rfc3339 "$started"); then
      die_error "${svc} verification failed: container StartedAt ${started} is not a timestamp"
    fi
  fi
}

# load_want SERVICE: the image Compose will run for it, resolved after the
# build from the Compose config (not from the old container's tag).
load_want() {
  local svc="$1"
  local tag irow iid created
  if ! tag=$("${compose[@]}" config --images "$svc"); then
    die_error "${svc}: docker compose config --images failed"
  fi
  tag=$(printf '%s\n' "${tag//$'\r'/}" | awk 'NF { print $1; exit }')
  if [[ -z "$tag" ]]; then
    die_error "${svc}: docker compose config --images returned no image"
  fi
  if ! irow=$(docker image inspect --format '{{.Id}}|{{.Created}}' "$tag"); then
    die_error "${svc} verification failed: docker image inspect failed for the built image"
  fi
  irow=${irow//$'\r'/}
  IFS='|' read -r iid created <<< "$irow"
  if [[ -z "$iid" || -z "$created" ]]; then
    die_error "${svc} verification failed: image ${tag} inspect is missing a field"
  fi
  if ! want_created_epoch=$(epoch_of_rfc3339 "$created"); then
    die_error "${svc} verification failed: image ${tag} Created ${created} is not a timestamp"
  fi
  want_tag=$tag
  want_built=$iid
  want_created_raw=$created
}

# Refuse a container that a compose file outside this checkout created (for
# example the owner-run /root/hermes-dashboard.compose.yml override). Replacing
# it from the repo compose is the owner cutover in docs/ops/hermes-stage-a.md.
check_config_files() {
  local svc="$1"
  local files="$2"
  local file
  local -a items=()
  if [[ -z "$files" ]]; then
    die_error "${svc}: container has no compose config_files label; owner cutover required (docs/ops/hermes-stage-a.md)"
  fi
  IFS=',' read -r -a items <<< "$files"
  for file in "${items[@]}"; do
    if [[ "$file" != "$repo_dir/docker-compose.yml" && "$file" != "$repo_dir/docker-compose.prod.yml" ]]; then
      die_error "${svc}: container was created from a compose file outside this checkout; owner cutover required (docs/ops/hermes-stage-a.md)"
    fi
  done
}

want_config_hash() {
  local svc="$1"
  local out name hash
  if ! out=$("${compose[@]}" config --hash "$svc"); then
    die_error "${svc}: docker compose config --hash failed"
  fi
  out=${out//$'\r'/}
  read -r name hash <<< "$out"
  if [[ "$name" != "$svc" || ! "$hash" =~ ^[0-9a-f]+$ ]]; then
    die_error "${svc}: docker compose config --hash returned an unexpected line"
  fi
  printf '%s\n' "$hash"
}

summary_line() {
  local svc="$1"
  local dir="$work/s/$svc"
  printf '%s %s created=%s started=%s\n' "$svc" "$(short_id "$(cat "$dir/built")")" "$(cat "$dir/created_raw")" "$(cat "$dir/started_raw")"
}

selected=()
running_list=()
for svc_name in "${services[@]}"; do
  docker_ps_id "$svc_name"
  cid=$ps_id
  mkdir -p "$work/s/$svc_name"
  if [[ -z "$cid" ]]; then
    if ! service_must_run "$svc_name"; then
      printf '::notice::%s is not running; not starting it\n' "$svc_name"
      continue
    fi
    docker_ps_id "$svc_name" all
    printf '%s\n' "$ps_id" > "$work/s/$svc_name/cid"
    if [[ -n "$ps_id" ]]; then
      load_view "$svc_name" "$ps_id"
      check_config_files "$svc_name" "$view_cfg_files"
    fi
    printf '::notice::%s is not running; it is required, so it is started\n' "$svc_name"
  else
    printf '%s\n' "$cid" > "$work/s/$svc_name/cid"
    running_list+=("$svc_name")
  fi
  selected+=("$svc_name")
done

if [[ ${#selected[@]} -eq 0 ]]; then
  printf '::notice::no Hermes-profile service is running\n'
  exit 0
fi

# Check where each running container came from before building anything.
for svc_name in "${running_list[@]+"${running_list[@]}"}"; do
  cid=$(cat "$work/s/$svc_name/cid")
  load_view "$svc_name" "$cid"
  check_config_files "$svc_name" "$view_cfg_files"
done

build_list=()
for svc_name in "${selected[@]}"; do
  if service_has_build "$svc_name"; then
    build_list+=("$svc_name")
  fi
done
if [[ ${#build_list[@]} -gt 0 ]]; then
  if ! run_bounded "$build_s" "${compose[@]}" build "${build_list[@]}"; then
    die_error "docker compose build failed or exceeded DEPLOY_HERMES_BUILD_S"
  fi
fi

for svc_name in "${selected[@]}"; do
  load_want "$svc_name"
  printf '%s\n' "$want_tag" > "$work/s/$svc_name/want_tag"
  printf '%s\n' "$want_built" > "$work/s/$svc_name/built"
  printf '%s\n' "$want_created_raw" > "$work/s/$svc_name/created_raw"
  printf '%s\n' "$want_created_epoch" > "$work/s/$svc_name/created_epoch"
  want_config_hash "$svc_name" > "$work/s/$svc_name/want_hash"
done
if ! "${guard_py_cmd[@]}" extra-hash --profile hermes "${selected[@]}" > "$work/extra"; then
  die_error "compose network and volume definitions could not be hashed"
fi

# Decide, in the configured order, which services change and why.
stale=()
for svc_name in "${selected[@]}"; do
  cid=$(cat "$work/s/$svc_name/cid")
  if ! in_list "$svc_name" "${running_list[@]+"${running_list[@]}"}"; then
    stale+=("$svc_name")
    printf '::notice::%s will be started (%s)\n' "$svc_name" "not running"
    continue
  fi
  load_view "$svc_name" "$cid"
  printf '%s\n' "$view_started_raw" > "$work/s/$svc_name/started_raw"
  printf '%s\n' "$view_image" > "$work/s/$svc_name/prev_image"
  printf '%s\n' "$view_cfg_hash" > "$work/s/$svc_name/prev_hash"
  stale_rc=0
  if service_is_stale "$view_image" "$(cat "$work/s/$svc_name/built")" "$view_started_epoch" "$path_ct"; then
    stale_rc=0
  else
    stale_rc=$?
  fi
  if (( stale_rc == 2 )); then
    die_error "${svc_name} verification failed: stale check timestamps are unparseable"
  fi
  reason=""
  extra_now=$(awk -v s="$svc_name" '$1 == s { print $2 }' "$work/extra")
  extra_was=""
  if [[ -f "$state_dir/extra/$svc_name" ]]; then
    extra_was=$(cat "$state_dir/extra/$svc_name")
  fi
  if (( stale_rc == 0 )); then
    reason="image or start time"
  elif [[ "$view_cfg_hash" != "$(cat "$work/s/$svc_name/want_hash")" ]]; then
    reason="compose config changed"
  elif [[ -n "$extra_was" && "$extra_was" != "$extra_now" ]]; then
    reason="compose network or volume definition changed"
  elif [[ "$view_health" != "healthy" ]]; then
    reason="health ${view_health}"
  elif service_must_run "$svc_name"; then
    reason="forced, first rollout, or unfinished previous run"
  fi
  if [[ -n "$reason" ]]; then
    stale+=("$svc_name")
    printf '::notice::%s pre-recreate image %s (%s)\n' "$svc_name" "$view_image" "$reason"
  fi
done

record_extra() {
  local svc="$1"
  awk -v s="$svc" '$1 == s { print $2 }' "$work/extra" > "$state_dir/extra/$svc"
}

if [[ ${#stale[@]} -eq 0 ]]; then
  for svc_name in "${running_list[@]}"; do
    summary_line "$svc_name"
    record_extra "$svc_name"
  done
  rm -f "$pending_file"
  exit 0
fi

if [[ ! -f "$window_sh" ]]; then
  die_error "deploy window helper is missing"
fi

# The gateway config is rendered to a staged file and checked by the same guard
# the container runs (HERMES_CONTEXT_MCP as Compose passes it), before any
# container moves. It is installed only inside the admitted window, just before
# hermes is recreated, so a refused run leaves the live file untouched.
# >>> gateway-config
gateway_config="data/hermes/gateway/config.yaml"
staged_config="$state_dir/staged-config.yaml"
rm -f "$staged_config"
install_staged=0
if in_list hermes "${stale[@]}"; then
  if [[ -L "$gateway_config" ]]; then
    die_error "hermes not recreated: data/hermes/gateway/config.yaml is a symlink"
  fi
  render=0
  if [[ "$render_mode" == "force" ]]; then
    render=1
  elif [[ "$render_mode" == "missing" && ! -e "$gateway_config" ]]; then
    render=1
  fi
  check_target=$gateway_config
  if (( render == 1 )); then
    if ! python3 "$render_py" --template config/hermes/config.yaml.template --output "$staged_config" --env-file .env; then
      die_error "hermes not recreated: rendering config.yaml from env failed"
    fi
    check_target=$staged_config
    install_staged=1
  fi
  if [[ ! -f "$check_target" ]]; then
    die_error "hermes not recreated: data/hermes/gateway/config.yaml is not a regular file"
  fi
  if ! HERMES_CONTEXT_MCP="${context_mcp:-0}" python3 infra/docker/hermes_config_toolsets.py \
    --check --template config/hermes/config.yaml.template "$check_target"; then
    die_error "hermes not recreated: hermes_config_toolsets.py refused config.yaml (render it with DEPLOY_HERMES_RENDER_CONFIG=force)"
  fi
fi

install_gateway_config() {
  local stamp new
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  new="$gateway_config.new.$$"
  mkdir -p "$(dirname "$gateway_config")"
  if [[ -f "$gateway_config" ]]; then
    cp -p "$gateway_config" "$gateway_config.bak-$stamp" || die_error "hermes not recreated: backing up config.yaml failed"
  fi
  cp "$staged_config" "$new" || die_error "hermes not recreated: staging config.yaml failed"
  chmod 0600 "$new" || die_error "hermes not recreated: chmod on config.yaml failed"
  if [[ "$(id -u)" == "0" ]]; then
    chown "$(setting_value HERMES_UID 10000):$(setting_value HERMES_GID 10000)" "$new" || die_error "hermes not recreated: chown on config.yaml failed"
  fi
  mv -f "$new" "$gateway_config" || die_error "hermes not recreated: installing config.yaml failed"
}
# <<< gateway-config

# Record what this run is about to change before the first container moves.
# An entry leaves the list only after that service verifies.
for svc_name in "${stale[@]}"; do
  pending_add "$svc_name"
done
for svc_name in "${pending[@]+"${pending[@]}"}"; do
  pending_add "$svc_name"
done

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
    printf '::notice::%s image %s: no commit touches its bake inputs\n' "$svc" "$tag"
    return 0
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
    # BuildKit may return a cached image whose Created predates a comment-only
    # commit. The image id resolved from Compose after this run's build is the
    # proof (checked before and after the recreate), so this is informational.
    printf '::warning::%s image %s Created %s is older than reference %s (%s); accepted because the container runs the image id this build produced\n' \
      "$svc" "$tag" "$created_raw" "$reference" "$reason"
  fi
}

previous_sha=${DEPLOY_PREVIOUS_SHA:-unknown}
if [[ ! "$previous_sha" =~ ^[0-9a-f]{40}$ ]]; then
  previous_sha=unknown
fi

: > "$work/recreated"
for svc_name in "${stale[@]}"; do
  old_cid=$(cat "$work/s/$svc_name/cid")
  prebuilt=$(cat "$work/s/$svc_name/built")
  svc_wait=$wait_s
  if [[ "$svc_name" == "hermes" ]]; then
    svc_wait=$gateway_wait_s
  fi
  need_s=$((stop_grace_s + svc_wait + restore_s))
  if (( SECONDS + need_s > budget_s )); then
    die_error "${svc_name} not recreated: ${SECONDS}s used plus ${need_s}s needed exceeds DEPLOY_HERMES_BUDGET_S (${budget_s}); rerun to finish"
  fi
  # The whole stop + recreate + readiness + restore reserve must finish before
  # the next window, and any wait for that slot must fit in the run budget.
  window_cap=1800
  if [[ "${DEPLOY_WINDOW_MAX_WAIT_S:-}" =~ ^[1-9][0-9]{0,5}$ ]]; then
    window_cap=$DEPLOY_WINDOW_MAX_WAIT_S
  fi
  window_wait=$((budget_s - SECONDS - need_s))
  if (( window_wait > window_cap )); then
    window_wait=$window_cap
  fi
  if (( window_wait < 1 )); then
    window_wait=1
  fi
  DEPLOY_WINDOW_MAX_WAIT_S="$window_wait" bash "$window_sh" --need "$need_s"
  # The wait used part of the budget: check it again before anything moves.
  if (( SECONDS + need_s > budget_s )); then
    die_error "${svc_name} not recreated: waiting for a clear slot used the DEPLOY_HERMES_BUDGET_S budget (${budget_s}); rerun to finish"
  fi
  {
    printf 'previous_sha=%s\n' "$previous_sha"
    printf 'previous_image=%s\n' "$(awk 'NF { print; exit }' "$work/s/$svc_name/prev_image" 2>/dev/null || true)"
    printf 'previous_config_hash=%s\n' "$(awk 'NF { print; exit }' "$work/s/$svc_name/prev_hash" 2>/dev/null || true)"
    printf 'recorded_epoch=%s\n' "$(date +%s)"
  } > "$state_dir/rollback/$svc_name"
  if [[ "$svc_name" == "hermes" && $install_staged -eq 1 ]]; then
    install_gateway_config
  fi
  if ! run_bounded "$((need_s + 30))" "${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout "$svc_wait" "$svc_name"; then
    die_error "${svc_name} recreate failed; the next run recreates it again"
  fi
  docker_ps_id "$svc_name"
  cid=$ps_id
  if [[ -z "$cid" ]]; then
    die_error "${svc_name} verification failed: not running after recreate"
  fi
  if [[ "$cid" == "$old_cid" ]]; then
    die_error "${svc_name} verification failed: container id did not change after recreate"
  fi
  printf '%s\n' "$cid" > "$work/s/$svc_name/cid"
  load_view "$svc_name" "$cid"
  printf '%s\n' "$view_started_raw" > "$work/s/$svc_name/started_raw"
  if [[ "$view_status" != "running" ]]; then
    die_error "${svc_name} verification failed: status ${view_status} is not running"
  fi
  if [[ "$view_health" != "healthy" ]]; then
    die_error "${svc_name} verification failed: health ${view_health} is not healthy"
  fi
  if [[ "$view_image" != "$prebuilt" ]]; then
    die_error "${svc_name} verification failed: container image ${view_image} does not match built image ${prebuilt}"
  fi
  if (( view_started_epoch < deploy_start )); then
    die_error "${svc_name} verification failed: container StartedAt ${view_started_raw} (${view_started_epoch}) is older than deploy start ${deploy_start}"
  fi
  if [[ "$view_cfg_hash" != "$(cat "$work/s/$svc_name/want_hash")" ]]; then
    die_error "${svc_name} verification failed: compose config hash does not match this checkout"
  fi
  verify_created "$svc_name" "$(cat "$work/s/$svc_name/want_tag")" "$(cat "$work/s/$svc_name/created_epoch")" "$(cat "$work/s/$svc_name/created_raw")"
  printf '%s\n' "$svc_name" >> "$work/recreated"
  record_extra "$svc_name"
  pending_remove "$svc_name"
done

for svc_name in "${stale[@]}"; do
  if ! in_list "$svc_name" "${running_list[@]+"${running_list[@]}"}"; then
    running_list+=("$svc_name")
  fi
done

for svc_name in "${running_list[@]}"; do
  cid=$(cat "$work/s/$svc_name/cid")
  load_view "$svc_name" "$cid"
  printf '%s\n' "$view_started_raw" > "$work/s/$svc_name/started_raw"
  stale_rc=0
  if service_is_stale "$view_image" "$(cat "$work/s/$svc_name/built")" "$view_started_epoch" "$path_ct"; then
    stale_rc=0
  else
    stale_rc=$?
  fi
  if (( stale_rc == 2 )); then
    pending_add "$svc_name"
    die_error "${svc_name} verification failed: stale check timestamps are unparseable"
  fi
  if (( stale_rc == 0 )); then
    pending_add "$svc_name"
    die_error "${svc_name} verification failed: still stale (container image ${view_image}, built $(cat "$work/s/$svc_name/built"), StartedAt ${view_started_raw} (${view_started_epoch}), Hermes-path commit ${path_ct:-none})"
  fi
  if [[ "$view_health" != "healthy" ]]; then
    pending_add "$svc_name"
    die_error "${svc_name} verification failed: health ${view_health} is not healthy"
  fi
  summary_line "$svc_name"
  record_extra "$svc_name"
done

if (( first_rollout == 1 )); then
  : > "$marker_file"
fi
[[ -s "$pending_file" ]] || rm -f "$pending_file"
exit 0
