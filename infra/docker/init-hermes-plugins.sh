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
# rewrite) and a missing vendor PIN (that exit is earlier). `hermes plugins
# enable` may rewrite the file, so the helper runs again after that command
# and on the already-enabled exit. The interpreter is HERMES_RESEARCH_MCP_PYTHON
# when that path passes the launch probe, otherwise /opt/hermes/.venv/bin/python
# when that probe passes (ruamel.yaml lives there), otherwise python3 when
# that probe passes. A candidate must be an executable file. The probe is
# `python -c 'import sys; sys.exit(0 if sys.version_info[0]==3 and sys.version_info>=(3,9) else 1)'`
# and a second `-c` that compiles the helper and prints hermes-py-ok. Exit 0
# with no token (for example /usr/bin/true) is not accepted. A missing,
# non-executable, or unusable override warns and falls back. If no interpreter
# passes the probe, warn and continue unless the switch is exactly on; then
# refuse start. That on/off decision matches hermes_research_mcp.py _mode_raw
# and _parse_mode: a process value whose trim is non-empty wins, including
# over $HERMES_HOME/.env; a missing or blank process value falls through to
# the file; trim surrounding POSIX whitespace (not internal spaces) and
# ASCII-casefold with LC_ALL=C; only exact "on" is on. The .env mirror reads
# only HERMES_RESEARCH_MCP, last-wins, with the helper's export prefix,
# inline [ \t]# comments, single-line and multiline single/double quotes,
# \" \\ and \' \\ escapes, and trailing junk after a closer dropping that
# assignment. A symlink .env is not followed. An unreadable file is unset.
# When iconv exists, a file that is not UTF-8 is unset; without iconv that
# check is skipped. Unicode casefold (for example ß) is not mirrored. The
# shell does not print the value and does not warn on an unknown token.
# A missing helper warns and continues. After a successful probe, any
# non-zero helper exit refuses start. A symlink config.yaml, including a
# dangling link, refuses start before the PIN lookup, the vendor restore,
# seeding, chown, validation, plugins enable, or the helper. The same check
# runs again immediately before plugins enable and immediately before every
# research-helper invocation.
refuse_config_symlink() {
  echo "[hermes-init] refuse: config.yaml is a symlink; replace it with a regular file" >&2
  exit 1
}

# Before the PIN lookup, the vendor restore, and any log or copy.
if [ -L "${HERMES_HOME}/config.yaml" ]; then
  refuse_config_symlink
fi

# Trim leading and trailing POSIX whitespace. Internal spaces stay.
hm_trim() {
  s=$1
  while :; do
    case "$s" in
      [[:space:]]*) s=${s#?} ;;
      *) break ;;
    esac
  done
  while :; do
    case "$s" in
      *[[:space:]]) s=${s%?} ;;
      *) break ;;
    esac
  done
  printf '%s' "$s"
}

hm_rstrip() {
  s=$1
  while :; do
    case "$s" in
      *[[:space:]]) s=${s%?} ;;
      *) break ;;
    esac
  done
  printf '%s' "$s"
}

hm_fold() {
  printf '%s' "$1" | LC_ALL=C tr '[:upper:]' '[:lower:]'
}

# Drop a trailing unquoted " #" or tab-"#" comment, then trailing whitespace.
hm_strip_inline_comment() {
  s=$1
  out=""
  prev=""
  tab=$(printf '\t')
  while [ -n "$s" ]; do
    ch=${s%"${s#?}"}
    s=${s#?}
    if [ "$ch" = "#" ] && { [ "$prev" = " " ] || [ "$prev" = "$tab" ]; }; then
      out=${out%?}
      hm_rstrip "$out"
      return 0
    fi
    out="${out}${ch}"
    prev=$ch
  done
  hm_rstrip "$out"
}

# Index of the closing quote. Escaped \" \\ or \' \\ do not close.
hm_find_quote_end() {
  buf=$1
  quote=$2
  prefix=""
  hm_q_found=0
  hm_q_body=""
  hm_q_rest=""
  while [ -n "$buf" ]; do
    ch=${buf%"${buf#?}"}
    buf=${buf#?}
    if [ "$ch" = "\\" ] && [ -n "$buf" ]; then
      nxt=${buf%"${buf#?}"}
      escaped=0
      if [ "$quote" = '"' ]; then
        case "$nxt" in
          '"' | "\\") escaped=1 ;;
        esac
      elif [ "$quote" = "'" ]; then
        case "$nxt" in
          "'" | "\\") escaped=1 ;;
        esac
      fi
      if [ "$escaped" -eq 1 ]; then
        prefix="${prefix}${ch}${nxt}"
        buf=${buf#?}
        continue
      fi
    fi
    if [ "$ch" = "$quote" ]; then
      hm_q_found=1
      hm_q_body=$prefix
      hm_q_rest=$buf
      return 0
    fi
    prefix="${prefix}${ch}"
  done
}

hm_unescape() {
  in=$1
  quote=$2
  out=""
  while [ -n "$in" ]; do
    ch=${in%"${in#?}"}
    in=${in#?}
    if [ "$ch" = "\\" ] && [ -n "$in" ]; then
      nxt=${in%"${in#?}"}
      take=0
      if [ "$quote" = '"' ]; then
        case "$nxt" in
          '"' | "\\") take=1 ;;
        esac
      elif [ "$quote" = "'" ]; then
        case "$nxt" in
          "'" | "\\") take=1 ;;
        esac
      fi
      if [ "$take" -eq 1 ]; then
        out="${out}${nxt}"
        in=${in#?}
        continue
      fi
    fi
    out="${out}${ch}"
  done
  hm_unescaped=$out
}

# Parse one dotenv value. May consume following lines from hm_rest while
# quotes stay open, so an assignment inside another value is not a setting.
hm_parse_value() {
  raw=$1
  text=$(hm_trim "$raw")
  hm_parse_ok=1
  hm_parse_value=""
  if [ -z "$text" ]; then
    return 0
  fi
  first=${text%"${text#?}"}
  if [ "$first" != '"' ] && [ "$first" != "'" ]; then
    hm_parse_value=$(hm_strip_inline_comment "$text")
    return 0
  fi
  quote=$first
  buf=${text#?}
  while :; do
    hm_find_quote_end "$buf" "$quote"
    if [ "$hm_q_found" -eq 1 ]; then
      after=$(hm_trim "$hm_q_rest")
      if [ -n "$after" ]; then
        case "$after" in
          \#*) ;;
          *)
            hm_parse_ok=0
            return 0
            ;;
        esac
      fi
      hm_unescape "$hm_q_body" "$quote"
      hm_parse_value=$hm_unescaped
      return 0
    fi
    if [ -z "$hm_rest" ]; then
      hm_parse_ok=0
      return 0
    fi
    case "$hm_rest" in
      *"$hm_nl"*)
        next=${hm_rest%%"$hm_nl"*}
        hm_rest=${hm_rest#*"$hm_nl"}
        ;;
      *)
        next=$hm_rest
        hm_rest=""
        ;;
    esac
    buf="${buf}${hm_nl}${next}"
  done
}

# Last-wins HERMES_RESEARCH_MCP from a regular .env. Sets hm_dotenv_present
# and hm_dotenv_value. Does not print the value.
hm_load_dotenv_mode() {
  file=$1
  hm_dotenv_present=0
  hm_dotenv_value=""
  if [ -z "$file" ] || [ -L "$file" ] || [ ! -f "$file" ] || [ ! -r "$file" ]; then
    return 0
  fi
  if command -v iconv >/dev/null 2>&1; then
    if ! iconv -f UTF-8 -t UTF-8 "$file" >/dev/null 2>&1; then
      return 0
    fi
  fi
  # A command substitution would strip this newline and the splitter would loop.
  hm_nl='
'
  data=$(cat "$file" 2>/dev/null) || return 0
  bom=$(printf '\357\273\277')
  case "$data" in
    "$bom"*) data=${data#"$bom"} ;;
  esac
  have=0
  value=""
  hm_rest=$data
  while :; do
    if [ -z "$hm_rest" ]; then
      break
    fi
    case "$hm_rest" in
      *"$hm_nl"*)
        line=${hm_rest%%"$hm_nl"*}
        hm_rest=${hm_rest#*"$hm_nl"}
        ;;
      *)
        line=$hm_rest
        hm_rest=""
        ;;
    esac
    stripped=$(hm_trim "$line")
    if [ -z "$stripped" ]; then
      continue
    fi
    case "$stripped" in
      \#*) continue ;;
    esac
    text_line=$stripped
    case "$text_line" in
      export[[:space:]]*)
        text_line=$(hm_trim "${text_line#export}")
        ;;
    esac
    case "$text_line" in
      *=*) ;;
      *) continue ;;
    esac
    key=${text_line%%=*}
    raw=${text_line#*=}
    key=$(hm_trim "$key")
    hm_parse_value "$raw"
    if [ "$hm_parse_ok" -eq 1 ] && [ "$key" = "HERMES_RESEARCH_MCP" ]; then
      have=1
      blank=$(hm_trim "$hm_parse_value")
      if [ -z "$blank" ]; then
        value=""
      else
        value=$hm_parse_value
      fi
    fi
  done
  if [ "$have" -eq 1 ]; then
    hm_dotenv_present=1
    hm_dotenv_value=$value
  fi
}

# 0 when the launch decision is on. Mirrors _mode_raw then _parse_mode.
research_switch_on() {
  hm_raw=""
  hm_use=0
  if [ "${HERMES_RESEARCH_MCP+x}" = "x" ]; then
    hm_trimmed=$(hm_trim "$HERMES_RESEARCH_MCP")
    if [ -n "$hm_trimmed" ]; then
      hm_use=1
      hm_raw=$hm_trimmed
    fi
  fi
  if [ "$hm_use" -eq 0 ]; then
    hm_load_dotenv_mode "${HERMES_HOME}/.env"
    hm_raw=""
    if [ "$hm_dotenv_present" -eq 1 ]; then
      hm_trimmed=$(hm_trim "$hm_dotenv_value")
      if [ -n "$hm_trimmed" ]; then
        hm_raw=$hm_trimmed
      fi
    fi
  fi
  hm_folded=$(hm_fold "$hm_raw")
  [ "$hm_folded" = "on" ]
}

interpreter_runs() {
  candidate=$1
  helper=$2
  if [ -z "${candidate}" ] || [ ! -f "${candidate}" ] || [ ! -x "${candidate}" ]; then
    return 1
  fi
  if [ -z "${helper}" ] || [ ! -f "${helper}" ]; then
    return 1
  fi
  if ! "${candidate}" -c 'import sys; sys.exit(0 if sys.version_info[0]==3 and sys.version_info>=(3,9) else 1)' >/dev/null 2>&1; then
    return 1
  fi
  sentinel=$(
    "${candidate}" -c 'import sys; p=sys.argv[1]; compile(open(p, "rb").read(), p, "exec"); sys.stdout.write("hermes-py-ok\n")' "${helper}" 2>/dev/null
  ) || return 1
  [ "${sentinel}" = "hermes-py-ok" ]
}

research_python() {
  helper=$1
  override="${HERMES_RESEARCH_MCP_PYTHON:-}"
  if [ -n "${override}" ]; then
    if interpreter_runs "${override}" "${helper}"; then
      printf '%s\n' "${override}"
      return 0
    fi
    echo "[hermes-init] warning: HERMES_RESEARCH_MCP_PYTHON is missing or not executable; falling back" >&2
  fi
  if interpreter_runs /opt/hermes/.venv/bin/python "${helper}"; then
    printf '%s\n' /opt/hermes/.venv/bin/python
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    resolved=$(command -v python3)
    if interpreter_runs "${resolved}" "${helper}"; then
      printf '%s\n' "${resolved}"
      return 0
    fi
  fi
  return 1
}

apply_research_mcp() {
  research_helper="${HERMES_RESEARCH_MCP_HELPER:-/opt/jarvise/hermes_research_mcp.py}"
  if [ ! -f "${research_helper}" ]; then
    echo "[hermes-init] warning: research mcp helper missing at ${research_helper}; skipping" >&2
    return 0
  fi
  export HERMES_HOME
  if ! interpreter="$(research_python "${research_helper}")"; then
    echo "[hermes-init] warning: research mcp helper could not be launched; research MCP block was not applied" >&2
    if research_switch_on; then
      echo "[hermes-init] refuse: research mcp helper could not be launched" >&2
      exit 1
    fi
    return 0
  fi
  if [ -L "${HERMES_HOME}/config.yaml" ]; then
    refuse_config_symlink
  fi
  if ! "${interpreter}" "${research_helper}"; then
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

# Re-check after the vendor tree step, before config seeding.
if [ -L "${HERMES_HOME}/config.yaml" ]; then
  refuse_config_symlink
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
  # Re-check immediately before the validator write. A rejected config stays
  # unwritten. Do not run the research helper after that rejection.
  if [ -L "${HERMES_HOME}/config.yaml" ]; then
    refuse_config_symlink
  fi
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
# -h does not dereference. Re-check -L immediately before config.yaml: a
# regular file can be replaced by a symlink between the earlier check and here.
if [ "$(id -u)" = 0 ] && id hermes >/dev/null 2>&1; then
  chown -h -R hermes:hermes "${HERMES_HOME}/plugins" "${HERMES_HOME}/installs" 2>/dev/null || true
  if [ -L "${HERMES_HOME}/config.yaml" ]; then
    refuse_config_symlink
  fi
  chown -h hermes:hermes "${HERMES_HOME}/config.yaml" 2>/dev/null || true
fi

if run_as_hermes hermes mcp-serve --help >/dev/null 2>&1; then
  echo "[hermes-init] mcp-serve already enabled (probe as hermes)"
  apply_research_mcp
  exit 0
fi

# Re-check immediately before plugins enable. The help probe can replace a
# regular config.yaml with a symlink after the earlier checks.
if [ -L "${HERMES_HOME}/config.yaml" ]; then
  refuse_config_symlink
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
  if [ -L "${HERMES_HOME}/config.yaml" ]; then
    refuse_config_symlink
  fi
  chown -h hermes:hermes "${HERMES_HOME}/config.yaml" 2>/dev/null || true
fi
if ! run_as_hermes hermes mcp-serve --help >/dev/null 2>&1; then
  echo "[hermes-init] mcp-serve enable failed" >&2
  apply_research_mcp
  exit 1
fi
echo "[hermes-init] mcp-serve enabled"
apply_research_mcp
