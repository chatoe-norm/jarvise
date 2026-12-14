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

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from jarvise_intel.review_settings import DEFAULT_REVIEW_MODEL

# F2: the profile's named provider sends this as max_tokens on every reviewer
# model call, and agent.max_turns 1 allows one call per run. At catalog prices
# (2.5 / 15 USD per 1M) a 64 KiB input plus this output is about 0.41 USD,
# under the 1 USD default REVIEWER_MAX_COST_PER_RUN_USD.
REVIEWER_OUTPUT_TOKEN_CAP = 16_384
REVIEWER_MAX_TURNS = 1
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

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
    """F2: one model call per run, each with a bounded output, on OpenRouter."""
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
    return problems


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
