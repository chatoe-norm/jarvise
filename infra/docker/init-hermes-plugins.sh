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

# Research MCP is the last writer of config.yaml before each exit after the
# file exists, except a Stage A validator rejection (that exit does not
# rewrite). `hermes plugins enable` rewrites the file with a YAML dump and
# drops the managed-block markers, so a helper run before that command is
# undone and a later off cannot see the block. One function, called
# immediately before the other exits, is enough. An earlier run is not.
# A missing helper is an old image with this newer bind-mounted init script.
# Warn and continue only when config.yaml has neither the managed marker nor
# a shipped research host. Otherwise a reverted image would keep those tools
# active. The helper is a plain command, so a non-zero status still aborts.
apply_research_mcp() {
  research_helper="${HERMES_RESEARCH_MCP_HELPER:-/opt/jarvise/hermes_research_mcp.py}"
  if [ ! -f "${research_helper}" ]; then
    config="${HERMES_HOME}/config.yaml"
    if [ -f "${config}" ] && grep -F -q \
      -e 'jarvise-managed research-mcp' \
      -e 'getbotornot.com' \
      -e 'cryptostruct.com' \
      -e 'tradingstrategies.work' \
      "${config}"; then
      echo "[hermes-init] refusing start: research mcp helper missing and config.yaml still references research MCP" >&2
      exit 1
    fi
    echo "[hermes-init] warning: research mcp helper missing at ${research_helper}; skipping" >&2
    return 0
  fi
  export HERMES_HOME
  python3 "${research_helper}"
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

# A symlink is refused before chown, validation, or any rewrite of the target.
if [ -L "${HERMES_HOME}/config.yaml" ]; then
  echo "[hermes-init] refusing symlinked config.yaml" >&2
  exit 1
fi

if [ ! -f "${HERMES_HOME}/config.yaml" ]; then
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
else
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
if [ "$(id -u)" = 0 ] && id hermes >/dev/null 2>&1; then
  chown -R hermes:hermes "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs" 2>/dev/null || true
  chown hermes:hermes "${HERMES_HOME}/config.yaml" 2>/dev/null || true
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
  chown -R hermes:hermes "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs" "${HERMES_HOME}/config.yaml" 2>/dev/null || true
fi
if ! run_as_hermes hermes mcp-serve --help >/dev/null 2>&1; then
  echo "[hermes-init] mcp-serve enable failed" >&2
  apply_research_mcp
  exit 1
fi
echo "[hermes-init] mcp-serve enabled"
apply_research_mcp
