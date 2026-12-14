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
#   DEPLOY_HERMES_REQUIRED     default "jarvise-context-mcp hermes-firecrawl-proxy";
#                              started when stopped or missing. "none" turns it off.
#   DEPLOY_HERMES_FORCE        default "none"; services recreated even when current
#                              (first manual rollout: the two required services).
#   DEPLOY_HERMES_STATE_DIR    default /var/lib/jarvise/hermes-redeploy; holds the
#                              "pending" list that survives a failed run.
#   DEPLOY_HERMES_RENDER_CONFIG default missing. Before hermes is recreated,
#                              data/hermes/gateway/config.yaml is rendered from
#                              env by render_hermes_config.py (openrouter /
#                              HERMES_MODEL, cli = web + managed no_mcp block)
#                              when absent (missing) or always, after a backup
#                              (force); off skips rendering. The file is then
#                              checked by hermes_config_toolsets.py --check with
#                              HERMES_CONTEXT_MCP from env/.env, and a refusal
#                              stops the run before the gateway moves.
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
    echo "invalid ${name}: above ${max_name} (${max_value})" >&2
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
repo_dir=$(pwd -P)

work=$(mktemp -d "${TMPDIR:-/tmp}/hermes-redeploy.XXXXXX")
mkdir -p "$work/s"
trap 'rm -rf "$work"' EXIT

if ! mkdir -p "$state_dir" || [[ -L "$state_dir" || ! -d "$state_dir" ]]; then
  die_error "DEPLOY_HERMES_STATE_DIR is not a usable directory"
fi
chmod 0700 "$state_dir" 2>/dev/null || true
pending_file="$state_dir/pending"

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

# A previous run that stopped between its first recreate and its final
# verification leaves this list behind. Those services are recreated again
# (started when stopped) and the run fails until all of them verify.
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

service_must_run() {
  local svc="$1"
  in_list "$svc" "${required[@]+"${required[@]}"}" ||
    in_list "$svc" "${forced[@]+"${forced[@]}"}" ||
    in_list "$svc" "${pending[@]+"${pending[@]}"}"
}

service_forced() {
  local svc="$1"
  in_list "$svc" "${forced[@]+"${forced[@]}"}" ||
    in_list "$svc" "${pending[@]+"${pending[@]}"}"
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

load_view() {
  local svc="$1"
  local cid="$2"
  local row status image tag started health cfg_hash cfg_files
  local irow iid created
  if ! row=$(docker inspect --format "$inspect_format" "$cid"); then
    die_error "${svc} verification failed: docker inspect failed"
  fi
  row=${row//$'\r'/}
  IFS='|' read -r status image tag started health cfg_hash cfg_files <<< "$row"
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
  view_health=${health:-none}
  view_cfg_hash=$cfg_hash
  view_cfg_files=$cfg_files
  view_built=$iid
  view_created_raw=$created
  view_started_epoch=""
  if [[ "$status" == "running" ]]; then
    if ! view_started_epoch=$(epoch_of_rfc3339 "$started"); then
      die_error "${svc} verification failed: container StartedAt ${started} is not a timestamp"
    fi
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
  local built started created short
  built=$(cat "$dir/built")
  started=$(cat "$dir/started_raw")
  created=$(cat "$dir/created_raw")
  short=$(short_id "$built")
  printf '%s %s created=%s started=%s\n' "$svc" "$short" "$created" "$started"
}

: > "$work/running"
: > "$work/selected"
: > "$work/stale"
selected_n=0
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
    printf '%s\n' "$svc_name" >> "$work/stale"
  else
    printf '%s\n' "$cid" > "$work/s/$svc_name/cid"
    printf '%s\n' "$svc_name" >> "$work/running"
  fi
  printf '%s\n' "$svc_name" >> "$work/selected"
  selected_n=$((selected_n + 1))
done

if (( selected_n == 0 )); then
  printf '::notice::no Hermes-profile service is running\n'
  exit 0
fi

# Check where each running container came from before building anything.
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  cid=$(cat "$work/s/$svc_name/cid")
  load_view "$svc_name" "$cid"
  check_config_files "$svc_name" "$view_cfg_files"
done < "$work/running"

build_list=()
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  if service_has_build "$svc_name"; then
    build_list+=("$svc_name")
  fi
done < "$work/selected"
if [[ ${#build_list[@]} -gt 0 ]]; then
  if ! "${compose[@]}" build "${build_list[@]}"; then
    die_error "docker compose build failed"
  fi
fi

while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  want_config_hash "$svc_name" > "$work/s/$svc_name/want_hash"
done < "$work/selected"

stale_n=0
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  stale_n=$((stale_n + 1))
done < "$work/stale"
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
  reason=""
  if (( stale_rc == 0 )); then
    reason="image or start time"
  elif [[ "$view_cfg_hash" != "$(cat "$work/s/$svc_name/want_hash")" ]]; then
    reason="compose config changed"
  elif [[ "$view_health" != "healthy" && "$view_health" != "none" ]]; then
    reason="health ${view_health}"
  elif service_forced "$svc_name"; then
    reason="forced or unfinished previous run"
  fi
  if [[ -n "$reason" ]]; then
    printf '%s\n' "$svc_name" >> "$work/stale"
    stale_n=$((stale_n + 1))
    printf '::notice::%s pre-recreate image %s (%s)\n' "$svc_name" "$view_image" "$reason"
  fi
done < "$work/running"

if (( stale_n == 0 )); then
  while IFS= read -r svc_name; do
    [[ -n "$svc_name" ]] || continue
    summary_line "$svc_name"
  done < "$work/running"
  rm -f "$pending_file"
  exit 0
fi

if [[ ! -f "$window_sh" ]]; then
  die_error "deploy window helper is missing"
fi

# >>> gateway-config
# Render (when asked) and check the gateway config before hermes is recreated,
# so a config the guard refuses (unsafe_toolset:cli) never reaches a restart.
if [[ "$render_mode" != "off" ]] && grep -qxF hermes "$work/stale"; then
  gateway_config="data/hermes/gateway/config.yaml"
  render_cmd=(python3 infra/deploy/render_hermes_config.py
    --template config/hermes/config.yaml.template
    --output "$gateway_config" --env-file .env)
  if [[ "$render_mode" == "force" ]]; then
    "${render_cmd[@]}" --force || die_error "hermes not recreated: rendering config.yaml from env failed"
  elif [[ ! -e "$gateway_config" && ! -L "$gateway_config" ]]; then
    "${render_cmd[@]}" || die_error "hermes not recreated: rendering config.yaml from env failed"
  fi
  if [[ ! -f "$gateway_config" || -L "$gateway_config" ]]; then
    die_error "hermes not recreated: data/hermes/gateway/config.yaml is not a regular file"
  fi
  hermes_uid=$(setting_value HERMES_UID 10000)
  hermes_gid=$(setting_value HERMES_GID 10000)
  if [[ "$hermes_uid" =~ ^[0-9]+$ && "$hermes_gid" =~ ^[0-9]+$ ]]; then
    chown "$hermes_uid:$hermes_gid" "$gateway_config" 2>/dev/null || true
  fi
  if ! HERMES_CONTEXT_MCP="$(setting_value HERMES_CONTEXT_MCP 0)" python3 infra/docker/hermes_config_toolsets.py     --check --template config/hermes/config.yaml.template "$gateway_config"; then
    die_error "hermes not recreated: hermes_config_toolsets.py refused config.yaml (render it with DEPLOY_HERMES_RENDER_CONFIG=force)"
  fi
fi
# <<< gateway-config

# Record what this run is about to change before the first container moves.
# The list is removed only after every service verifies (end of this script).
{
  for svc_name in "${pending[@]+"${pending[@]}"}"; do
    printf '%s\n' "$svc_name"
  done
  cat "$work/stale"
} | awk 'NF && !seen[$0]++' > "$pending_file.new"
mv -f "$pending_file.new" "$pending_file"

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
    # commit. The image id this run's build produced is the proof (checked by
    # the caller before and after the recreate), so this is informational.
    printf '::warning::%s image %s Created %s is older than reference %s (%s); accepted because the container runs the image id this build produced\n' \
      "$svc" "$tag" "$created_raw" "$reference" "$reason"
  fi
}

: > "$work/recreated"
while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  if grep -qxF "$svc_name" "$work/recreated"; then
    continue
  fi
  old_cid=$(cat "$work/s/$svc_name/cid")
  # The image id this run built, read before the container moves.
  prebuilt=""
  if [[ -s "$work/s/$svc_name/built" ]]; then
    prebuilt=$(cat "$work/s/$svc_name/built")
  fi
  svc_wait=$wait_s
  if [[ "$svc_name" == "hermes" ]]; then
    svc_wait=$gateway_wait_s
  fi
  need_s=$((stop_grace_s + svc_wait))
  if (( SECONDS + need_s > budget_s )); then
    die_error "${svc_name} not recreated: ${SECONDS}s used plus ${need_s}s needed exceeds DEPLOY_HERMES_BUDGET_S (${budget_s}); rerun to finish"
  fi
  # The whole stop + recreate + readiness must finish before the next window,
  # and any wait for that slot must still fit in the run budget.
  window_cap=1500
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
  if ! "${compose[@]}" up -d --no-deps --force-recreate --wait --wait-timeout "$svc_wait" "$svc_name"; then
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
  if [[ "$view_status" != "running" ]]; then
    die_error "${svc_name} verification failed: status ${view_status} is not running"
  fi
  if [[ "$view_health" != "healthy" && "$view_health" != "none" ]]; then
    die_error "${svc_name} verification failed: health ${view_health} is not healthy"
  fi
  if [[ "$view_image" != "$view_built" || ( -n "$prebuilt" && "$view_image" != "$prebuilt" ) ]]; then
    die_error "${svc_name} verification failed: container image ${view_image} does not match built image ${prebuilt:-$view_built}"
  fi
  if (( view_started_epoch < deploy_start )); then
    die_error "${svc_name} verification failed: container StartedAt ${view_started_raw} (${view_started_epoch}) is older than deploy start ${deploy_start}"
  fi
  if [[ "$view_cfg_hash" != "$(cat "$work/s/$svc_name/want_hash")" ]]; then
    die_error "${svc_name} verification failed: compose config hash does not match this checkout"
  fi
  verify_created "$svc_name" "$view_tag" "$view_created_epoch" "$view_created_raw"
  save_view "$work/s/$svc_name"
  printf '%s\n' "$svc_name" >> "$work/recreated"
done < "$work/stale"

while IFS= read -r svc_name; do
  [[ -n "$svc_name" ]] || continue
  if ! grep -qxF "$svc_name" "$work/running"; then
    printf '%s\n' "$svc_name" >> "$work/running"
  fi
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
  if [[ "$view_health" != "healthy" && "$view_health" != "none" ]]; then
    die_error "${svc_name} verification failed: health ${view_health} is not healthy"
  fi
  summary_line "$svc_name"
done < "$work/running"

rm -f "$pending_file"
exit 0
