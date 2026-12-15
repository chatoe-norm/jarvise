"""Reviewer profile checks mirrored from Hermes v0.23.4.

``hermes_cli`` is not installed in the Jarvise venv, and the vendored tree at
``hermes-src-v0.23.4-ref`` does not include ``hermes_cli.tools_config``. When
that module imports, :func:`enabled_api_server_toolsets` uses
``_get_platform_tools``. Otherwise it mirrors the v0.23.4 rules from commit
``8fc0374447313e276f6b9a2764bfc750190c966a``:

* an explicit ``platform_toolsets.api_server`` list is authoritative, including
  ``[]`` (no MCP merge, issue #82010);
* a missing or non-list key expands ``hermes-api-server``
  (``_core_without("text_to_speech", "clarify", "computer_use", kanban=False)``)
  into the 14 configurable toolsets that are not default-off.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from jarvise_intel.review_settings import DEFAULT_REVIEW_MODEL

# F2: the profile's named provider sends this as max_tokens on every reviewer
# model call. agent.max_turns 1 is one turn, not one call. Read in the v0.23.4
# source and probed on the production image (round 7):
# - the turn loop makes at most one call (max_iterations 1, api_max_retries 1,
#   auto_recovery_cycles 0, model.streaming false; with streaming on a failed
#   stream was also re-sent as a non-stream call);
# - a length stop ends the turn without an answer, so Hermes asks for a summary
#   (agent/turn_finalizer.py:131-164), and an empty summary is retried once
#   (agent/chat_completion_helpers.py:2237-2250).
# So a run makes at most 3 calls (length, empty summary, its retry). Hermes has
# no setting that turns the summary off. Round 8 (owner option c): the request
# body is capped at 32 KiB (review_settings.MAX_REVIEW_BODY_BYTES). Round 9: the
# output is capped at 11,700 tokens per call and each call may resend every
# earlier answer, so the 3-call worst case is 0.98289 USD at gpt-6.2-sol
# prices, 1.7% under the 1 USD reserve (worst_case_run_usd).
# See docs/ops/hermes-reviewer.md "Worst case per run".
REVIEWER_OUTPUT_TOKEN_CAP = 11_700
REVIEWER_MAX_TURNS = 1
REVIEWER_API_MAX_RETRIES = 1
REVIEWER_AUTO_RECOVERY_CYCLES = 0
REVIEWER_MAX_MODEL_CALLS_PER_RUN = 3
# Probe: 3,041 bytes of messages for a 6-byte input (system prompt, SOUL,
# instructions, framing). Five times that covers prompt growth.
REVIEWER_PROMPT_OVERHEAD_BYTES = 16_384
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
# Round 7 HIGH: sha256 of config/hermes/profiles/reviewer/config.yaml, the exact
# bytes the cap probe passed on the source and the production image
# (docs/ops/evidence/hermes-cap-probe-v0.23.4.json and -image.json,
# "profile_sha256", "pass": true; tests check both). hermes-ingest runs a review
# only when the file Hermes serves has these bytes. Changing the profile means
# re-running the probe and updating this pin and the evidence together.
REVIEWER_PROFILE_SHA256 = "6fa673a3b52a6b83f7a0687a78441e3b2b15ecaf15240d3b430a1a55bb4abb4d"
_SERVED_PROFILE_MAX_BYTES = 1 << 20

# Sorted names produced by the composite expansion above. Count is 14.
API_SERVER_DEFAULT_TOOLSETS: tuple[str, ...] = (
    "browser",
    "code_execution",
    "connections",
    "cronjob",
    "delegation",
    "file",
    "image_gen",
    "memory",
    "session_search",
    "skills",
    "terminal",
    "todo",
    "vision",
    "web",
)

_MEMORY_HEADERS = {
    "memory": "MEMORY (your personal notes)",
    "user": "USER PROFILE (who the user is)",
}

LOADER_MIRROR = "mirror"
LOADER_HERMES = "hermes_cli"


def loader_backend() -> str:
    try:
        import hermes_cli.tools_config  # noqa: F401
    except ImportError:
        return LOADER_MIRROR
    return LOADER_HERMES


def load_profile_config(path: Path) -> dict[str, Any]:
    """Load one profile ``config.yaml`` the way the Hermes loader reads a mapping."""
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        return {}
    return loaded


def served_profile_problems(path: Path) -> list[str]:
    """Why the reviewer profile Hermes serves at *path* is not the probed one ([] if it is).

    Round 7 HIGH: *path* is the served file itself, HERMES_HOME/profiles/reviewer/config.yaml,
    bind-mounted read-only into hermes-ingest (never the checkout copy, never .env).
    The installer replaces that file atomically, which leaves an older bind mount
    on the unlinked inode, so a link count of 0 is a stale view and fails. The
    bytes must match REVIEWER_PROFILE_SHA256 and the profile must pass profile_problems.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return ["served_profile_unreadable"]
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return ["served_profile_not_a_file"]
        if info.st_nlink < 1:
            return ["served_profile_stale_mount"]
        chunks: list[bytes] = []
        size = 0
        while size <= _SERVED_PROFILE_MAX_BYTES and (chunk := os.read(fd, 65536)):
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
    except OSError:
        return ["served_profile_unreadable"]
    finally:
        os.close(fd)
    problems: list[str] = []
    if len(data) > _SERVED_PROFILE_MAX_BYTES or hashlib.sha256(data).hexdigest() != REVIEWER_PROFILE_SHA256:
        problems.append("served_profile_not_probed")
    try:
        config = yaml.safe_load(data.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        return [*problems, "served_profile_unparsable"]
    if not isinstance(config, dict):
        return [*problems, "served_profile_not_a_mapping"]
    return [*problems, *profile_problems(config)]


def enabled_toolset_names(payload: Mapping[str, Any]) -> list[str]:
    """Names with ``enabled`` true in the pinned v0.23.4 GET /v1/toolsets body.

    The body is ``{"object":"list","platform":"api_server","data":[{...}]}``.
    An empty list is the wrong shape and raises. E2 on the VPS uses this rule.
    """
    if payload.get("object") != "list" or payload.get("platform") != "api_server":
        raise ValueError("toolsets_shape")
    data = payload.get("data")
    if not isinstance(data, list):
        raise ValueError("toolsets_shape")
    names: list[str] = []
    for item in data:
        if not isinstance(item, Mapping) or not isinstance(item.get("enabled"), bool):
            raise ValueError("toolsets_shape")
        if item.get("enabled") is True:
            name = item.get("name")
            names.append(str(name) if isinstance(name, str) else "")
    return names


def enabled_api_server_toolsets(config: Mapping[str, Any]) -> list[str]:
    """Enabled ``api_server`` toolset names. Explicit ``[]`` stays empty."""
    if loader_backend() == LOADER_HERMES:
        from hermes_cli.tools_config import _get_platform_tools

        names = _get_platform_tools(dict(config), "api_server", include_default_mcp_servers=False)
        return sorted(str(name) for name in names)
    return _mirror_toolsets(config)


def profile_problems(config: Mapping[str, Any]) -> list[str]:
    """Closed-profile failures. Empty means the reviewer profile is safe to serve."""
    problems: list[str] = []
    platform = config.get("platform_toolsets")
    api_server = platform.get("api_server") if isinstance(platform, dict) else None
    if not isinstance(api_server, list):
        problems.append("api_server_key")
    if enabled_api_server_toolsets(config):
        problems.append("tools")
    memory_on, user_on = memory_flags(config)
    if memory_on or user_on:
        problems.append("memory")
    if config.get("fallback_providers") != []:
        problems.append("fallback_providers")
    model = config.get("model")
    default_model = model.get("default") if isinstance(model, dict) else None
    if default_model != DEFAULT_REVIEW_MODEL:
        problems.append("model")
    problems.extend(run_cap_problems(config))
    return problems


def run_cap_problems(config: Mapping[str, Any]) -> list[str]:
    """F2: one turn per run, every call capped on OpenRouter, no extra paid lanes."""
    problems: list[str] = []
    agent = config.get("agent")
    turns = agent.get("max_turns") if isinstance(agent, dict) else None
    if isinstance(turns, bool) or turns != REVIEWER_MAX_TURNS:
        problems.append("max_turns")
    model = config.get("model")
    name = model.get("provider") if isinstance(model, dict) else None
    providers = config.get("providers")
    entry = providers.get(name) if isinstance(providers, dict) and isinstance(name, str) else None
    if not isinstance(entry, dict) or str(entry.get("base_url") or "").rstrip("/") != OPENROUTER_BASE_URL:
        problems.append("output_cap")
        return problems
    body = entry.get("extra_body")
    cap = body.get("max_tokens") if isinstance(body, dict) else None
    if isinstance(cap, bool) or not isinstance(cap, int) or not 1 <= cap <= REVIEWER_OUTPUT_TOKEN_CAP:
        problems.append("output_cap")
    problems.extend(_call_count_problems(config))
    return problems


def _call_count_problems(config: Mapping[str, Any]) -> list[str]:
    """F2: retries and auxiliary lanes that add paid calls past the probed bound."""
    problems: list[str] = []
    agent = config.get("agent")
    agent = agent if isinstance(agent, dict) else {}
    for key, want in (
        ("api_max_retries", REVIEWER_API_MAX_RETRIES),
        ("auto_recovery_cycles", REVIEWER_AUTO_RECOVERY_CYCLES),
    ):
        value = agent.get(key)
        if isinstance(value, bool) or value != want:
            problems.append(key)
    # Round 7: a failed stream was re-sent as a non-stream call, and a length
    # stop then added a continuation (3 calls on the production image). With
    # streaming off a run makes at most REVIEWER_MAX_MODEL_CALLS_PER_RUN calls.
    model = config.get("model")
    model = model if isinstance(model, dict) else {}
    if model.get("streaming") is not False:
        problems.append("model_streaming")
    # LOW 11: the two extra-turn guards the profile turns off.
    for key in ("intent_ack_continuation", "stall_guards"):
        if agent.get(key) is not False:
            problems.append(key)
    aux = config.get("auxiliary")
    aux = aux if isinstance(aux, dict) else {}
    if aux.get("free_only") is not True:
        problems.append("auxiliary_free_only")
    for lane in ("title_generation", "background_review"):
        section = aux.get(lane)
        if not isinstance(section, dict) or section.get("enabled") is not False:
            problems.append(f"auxiliary_{lane}")
    return problems


def worst_case_run_tokens(body_bytes: int) -> tuple[int, int]:
    """F2: the most input and output tokens one run can report, every byte a token.

    Each of the REVIEWER_MAX_MODEL_CALLS_PER_RUN calls sends the body plus
    REVIEWER_PROMPT_OVERHEAD_BYTES and returns at most the output cap. Round 9:
    call n may also resend all n - 1 earlier answers, so the resent output is
    C * (C - 1) / 2 caps (call 2 resends one, call 3 resends two).
    """
    calls = REVIEWER_MAX_MODEL_CALLS_PER_RUN
    prompt = body_bytes + REVIEWER_PROMPT_OVERHEAD_BYTES
    resent = calls * (calls - 1) // 2 * REVIEWER_OUTPUT_TOKEN_CAP
    return calls * prompt + resent, calls * REVIEWER_OUTPUT_TOKEN_CAP


def worst_case_run_usd(body_bytes: int, input_per_mtok: float, output_per_mtok: float) -> float:
    """F2: the most one run can bill (worst_case_run_tokens at these prices)."""
    input_tokens, output_tokens = worst_case_run_tokens(body_bytes)
    return (input_tokens * input_per_mtok + output_tokens * output_per_mtok) / 1_000_000


def memory_flags(config: Mapping[str, Any]) -> tuple[bool, bool]:
    """``(memory_enabled, user_profile_enabled)``. A missing flag defaults to on."""
    section = config.get("memory")
    if not isinstance(section, dict):
        section = {}
    return (
        _flag(section, "memory_enabled"),
        _flag(section, "user_profile_enabled"),
    )


def system_prompt(
    config: Mapping[str, Any],
    soul: str,
    *,
    memory_entries: list[str] | None = None,
    user_entries: list[str] | None = None,
) -> str:
    """SOUL plus a memory-store block only when that store is enabled and non-empty.

    Matches ``agent_init`` (no ``MemoryStore`` when both flags are false) and
    ``MemoryStore._render_block`` headers from Hermes v0.23.4.
    """
    parts = [soul.strip()]
    memory_on, user_on = memory_flags(config)
    if memory_on and memory_entries:
        parts.append(_memory_block("memory", memory_entries))
    if user_on and user_entries:
        parts.append(_memory_block("user", user_entries))
    return "\n\n".join(part for part in parts if part)


def served_profile_names(home: Path) -> tuple[str, ...]:
    """``default`` plus each ``profiles/<name>`` directory that has ``config.yaml``.

    Hermes v0.23.4 multiplexes once a second profile directory exists. This is
    the directory rule ``profiles_to_serve`` uses; the live roster is still
    published by the gateway process.
    """
    names = ["default"]
    root = home / "profiles"
    if not root.is_dir():
        return tuple(names)
    for child in sorted(root.iterdir()):
        if not child.is_dir() or child.name in names or child.name.startswith("."):
            continue
        config = child / "config.yaml"
        if config.is_file() and not config.is_symlink():
            names.append(child.name)
    return tuple(names)


def _mirror_toolsets(config: Mapping[str, Any]) -> list[str]:
    platform = config.get("platform_toolsets")
    if isinstance(platform, dict) and "api_server" in platform:
        raw = platform.get("api_server")
        if isinstance(raw, list):
            names = [str(item) for item in raw]
            if not names:
                return []
            configured = _configured_mcp_servers(config)
            enabled_servers = _enabled_mcp_servers(config)
            enabled: set[str] = set()
            for name in names:
                if name in configured and name not in enabled_servers:
                    continue
                enabled.add(name)
            return sorted(enabled)
    return list(API_SERVER_DEFAULT_TOOLSETS)


def _mcp_server_map(config: Mapping[str, Any]) -> dict[str, Any]:
    raw = config.get("mcp_servers")
    if not isinstance(raw, dict):
        return {}
    return {str(name): spec for name, spec in raw.items() if isinstance(spec, dict)}


def _configured_mcp_servers(config: Mapping[str, Any]) -> set[str]:
    return set(_mcp_server_map(config))


def _enabled_mcp_servers(config: Mapping[str, Any]) -> set[str]:
    return {name for name, spec in _mcp_server_map(config).items() if spec.get("enabled") is not False}


def _flag(section: Mapping[str, Any], name: str) -> bool:
    if name not in section:
        return True
    value = section.get(name)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
        if token in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _memory_block(target: str, entries: list[str]) -> str:
    content = "\n§\n".join(entries)
    title = _MEMORY_HEADERS[target]
    sep = "═" * 46
    return f"{sep}\n{title} [1%]\n{sep}\n{content}"
