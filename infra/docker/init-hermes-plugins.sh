#!/bin/sh
# Idempotent: restore vendored mcp-serve into HERMES_HOME and enable it.
# Never clones GitHub. Installed tree hash vs read-only vendor decides re-copy (F5).
# MCP probes and plugins enable run as uid hermes. Existing config.yaml is validated
# structurally via hermes_config_toolsets.py — model/provider/credentials are never
# overwritten when already valid.
set -eu

HERMES_HOME="${HERMES_HOME:-/opt/data}"
VENDOR="${HERMES_PLUGIN_VENDOR:-/opt/jarvise/hermes-plugins/mcp-serve}"
TARGET="${HERMES_HOME}/plugins/mcp-serve"
PIN_VENDOR="${VENDOR}/PIN"
CONFIG_HELPER="${HERMES_CONFIG_HELPER:-/opt/jarvise/hermes_config_toolsets.py}"
CONFIG_IS_LINK=0

# Research MCP is the last writer of config.yaml before each exit after the
# file exists, except a Stage A validator rejection (that exit does not
# rewrite) and a missing vendor PIN (that exit is earlier). `hermes plugins
# enable` may rewrite the file, so the helper runs again after that command
# and on the already-enabled exit. The interpreter is HERMES_RESEARCH_MCP_PYTHON
# when that path is an executable file, otherwise /opt/hermes/.venv/bin/python
# when that file is executable (ruamel.yaml lives there), otherwise python3.
# A missing or non-executable override warns and falls back. If no interpreter
# can be launched, warn and continue: the block is not applied. A missing
# helper warns and continues. A helper that runs and exits non-zero refuses
# start. A symlink is never seeded, never chowned, and never rewritten. A
# symlink with a target is still passed to the Stage A helper in --check
# mode, and the research helper still runs (off warns, on refuses).
research_python() {
  override="${HERMES_RESEARCH_MCP_PYTHON:-}"
  if [ -n "${override}" ]; then
    if [ -f "${override}" ] && [ -x "${override}" ]; then
      printf '%s\n' "${override}"
      return 0
    fi
    echo "[hermes-init] warning: HERMES_RESEARCH_MCP_PYTHON is missing or not executable; falling back" >&2
  fi
  if [ -f /opt/hermes/.venv/bin/python ] && [ -x /opt/hermes/.venv/bin/python ]; then
    printf '%s\n' /opt/hermes/.venv/bin/python
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    resolved=$(command -v python3)
    if [ -n "${resolved}" ] && [ -f "${resolved}" ] && [ -x "${resolved}" ]; then
      printf '%s\n' "${resolved}"
      return 0
    fi
  fi
  return 1
}

research_not_launched() {
  echo "[hermes-init] warning: research mcp helper could not be launched; research MCP block was not applied" >&2
  folded=$(printf '%s' "${HERMES_RESEARCH_MCP:-}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')
  if [ "${folded}" = "on" ]; then
    echo "[hermes-init] warning: HERMES_RESEARCH_MCP=on and the research MCP block was not applied" >&2
  fi
}

apply_research_mcp() {
  research_helper="${HERMES_RESEARCH_MCP_HELPER:-/opt/jarvise/hermes_research_mcp.py}"
  if [ ! -f "${research_helper}" ]; then
    echo "[hermes-init] warning: research mcp helper missing at ${research_helper}; skipping" >&2
    return 0
  fi
  export HERMES_HOME
  if ! interpreter="$(research_python)"; then
    research_not_launched
    return 0
  fi
  research_rc=0
  "${interpreter}" "${research_helper}" || research_rc=$?
  if [ "${research_rc}" -eq 126 ] || [ "${research_rc}" -eq 127 ]; then
    research_not_launched
    return 0
  fi
  if [ "${research_rc}" -ne 0 ]; then
    echo "[hermes-init] research mcp helper failed; refusing start" >&2
    exit 1
  fi
}

if [ ! -f "${PIN_VENDOR}" ]; then
  echo "[hermes-init] missing vendored PIN at ${PIN_VENDOR}" >&2
  exit 1
fi

tree_hash() {
  # Stable content fingerprint of the plugin tree (paths + file digests).
  (cd "$1" && find . -type f ! -name '*.pyc' | LC_ALL=C sort | while IFS= read -r f; do
    sha256sum "$f" 2>/dev/null || shasum -a 256 "$f"
  done | sha256sum | awk '{print $1}')
}

VENDOR_HASH="$(tree_hash "${VENDOR}")"
NEED_COPY=1
if [ -d "${TARGET}" ]; then
  # Compare installed tree to vendor — not a writable stamp (F5).
  CURRENT="$(tree_hash "${TARGET}")"
  if [ "${CURRENT}" = "${VENDOR_HASH}" ]; then
    NEED_COPY=0
  fi
fi

if [ "${NEED_COPY}" = 1 ]; then
  echo "[hermes-init] restoring mcp-serve from read-only vendor (hash ${VENDOR_HASH})"
  mkdir -p "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs"
  rm -rf "${TARGET}"
  cp -a "${VENDOR}" "${TARGET}"
fi

if [ -L "${HERMES_HOME}/config.yaml" ]; then
  # Including a dangling link. cp and a redirect would create the target,
  # and chown without -h would change the target. Do not follow it.
  CONFIG_IS_LINK=1
  echo "[hermes-init] warning: config.yaml is a symlink; leaving it untouched" >&2
fi

if [ "${CONFIG_IS_LINK}" -eq 0 ] && [ ! -f "${HERMES_HOME}/config.yaml" ]; then
  if [ -f /opt/jarvise/hermes-config.yaml.template ]; then
    cp /opt/jarvise/hermes-config.yaml.template "${HERMES_HOME}/config.yaml"
  else
    printf '%s\n' \
      'model:' \
      '  default: ""' \
      '  provider: ""' \
      'fallback_providers: []' \
      'platform_toolsets:' \
      '  api_server: [web]' \
      '  cli: [web]' \
      'plugins:' \
      '  enabled:' \
      '    - mcp-serve' \
      >"${HERMES_HOME}/config.yaml"
  fi
elif [ "${CONFIG_IS_LINK}" -eq 0 ]; then
  if [ ! -f "${CONFIG_HELPER}" ]; then
    echo "[hermes-init] missing config helper at ${CONFIG_HELPER}" >&2
    apply_research_mcp
    exit 1
  fi
  export HERMES_HOME
  # A rejected config stays unwritten. Do not run the research helper: it
  # must not rewrite a file the Stage A validator already refused.
  if ! python3 "${CONFIG_HELPER}" "${HERMES_HOME}/config.yaml"; then
    exit 1
  fi
elif [ -e "${HERMES_HOME}/config.yaml" ]; then
  # Symlink with a target. Hermes will read through the link. Validate that
  # text in check-only mode. Do not seed, chown, or rewrite through the link.
  if [ ! -f "${CONFIG_HELPER}" ]; then
    echo "[hermes-init] missing config helper at ${CONFIG_HELPER}" >&2
    exit 1
  fi
  export HERMES_HOME
  if ! python3 "${CONFIG_HELPER}" --check "${HERMES_HOME}/config.yaml"; then
    exit 1
  fi
else
  echo "[hermes-init] warning: config.yaml is a dangling symlink" >&2
fi

mkdir -p "${HERMES_HOME}/installs"

run_as_hermes() {
  if [ "$(id -u)" = 0 ] && id hermes >/dev/null 2>&1; then
    if command -v s6-setuidgid >/dev/null 2>&1; then
      s6-setuidgid hermes env HERMES_HOME="${HERMES_HOME}" "$@"
    else
      su -s /bin/sh hermes -c "HERMES_HOME='${HERMES_HOME}' $(printf '%q ' "$@")"
    fi
  else
    HERMES_HOME="${HERMES_HOME}" "$@"
  fi
}

# Ensure hermes owns the plugin tree before probes (writable-home enable path).
# -h does not dereference. Re-check -L immediately before config.yaml: a
# regular file can be replaced by a symlink between the earlier check and here.
if [ "$(id -u)" = 0 ] && id hermes >/dev/null 2>&1; then
  chown -h -R hermes:hermes "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs" 2>/dev/null || true
  if [ ! -L "${HERMES_HOME}/config.yaml" ]; then
    chown -h hermes:hermes "${HERMES_HOME}/config.yaml" 2>/dev/null || true
  fi
fi

if run_as_hermes hermes mcp-serve --help >/dev/null 2>&1; then
  echo "[hermes-init] mcp-serve already enabled (probe as hermes)"
  apply_research_mcp
  exit 0
fi

echo "[hermes-init] enabling mcp-serve (no tool override)"
# Prefer enable as hermes after chown (F5). A non-zero enable can already
# have rewritten config.yaml; the helper still runs before this exit.
if ! run_as_hermes hermes plugins enable mcp-serve --no-allow-tool-override </dev/null; then
  echo "[hermes-init] mcp-serve enable failed" >&2
  apply_research_mcp
  exit 1
fi
if [ "$(id -u)" = 0 ] && id hermes >/dev/null 2>&1; then
  chown -h -R hermes:hermes "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs" 2>/dev/null || true
  if [ ! -L "${HERMES_HOME}/config.yaml" ]; then
    chown -h hermes:hermes "${HERMES_HOME}/config.yaml" 2>/dev/null || true
  fi
fi
if ! run_as_hermes hermes mcp-serve --help >/dev/null 2>&1; then
  echo "[hermes-init] mcp-serve enable failed" >&2
  apply_research_mcp
  exit 1
fi
echo "[hermes-init] mcp-serve enabled"
apply_research_mcp
