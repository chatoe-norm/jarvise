#!/usr/bin/env python3
"""Ensure ``mcp_servers.jarvise-context`` exists when the context toolset is on.

Runs from ``init-hermes-plugins.sh`` after ``hermes_config_toolsets.py``. Detection
is structural: a column-0 ``mcp_servers`` mapping with a ``jarvise-context`` child.
A comment or string that merely mentions ``mcp_servers`` does not count.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

CONTEXT_TOOLSET = "mcp-jarvise-context"
CONTEXT_SERVER = "jarvise-context"
DEFAULT_TEMPLATE = Path("/opt/jarvise/hermes-config.yaml.template")

_HAS_YAML = False
try:
    import yaml

    _HAS_YAML = True
except ImportError:
    yaml = None  # type: ignore[assignment]

_SERVER_LINE = re.compile(rf"^  {re.escape(CONTEXT_SERVER)}\s*:")


def _api_server_names(data: dict[str, Any]) -> set[str]:
    platform = data.get("platform_toolsets")
    if not isinstance(platform, dict):
        return set()
    items = platform.get("api_server")
    if items is None:
        return set()
    if isinstance(items, list):
        return {str(x) for x in items}
    return set()


def _has_structural_server(data: dict[str, Any]) -> bool:
    servers = data.get("mcp_servers")
    if not isinstance(servers, dict):
        return False
    entry = servers.get(CONTEXT_SERVER)
    if not isinstance(entry, dict):
        return False
    url = entry.get("url")
    return isinstance(url, str) and url.strip() != ""


def _structural_has_server(text: str) -> bool:
    lines = text.splitlines()
    root = -1
    for index, line in enumerate(lines):
        if re.match(r"^mcp_servers\s*:", line):
            root = index
            break
    if root < 0:
        return False
    return any(_SERVER_LINE.match(line) for line in lines[root + 1 :])


def _context_wanted(data: dict[str, Any] | None, text: str) -> bool:
    if data is not None and CONTEXT_TOOLSET in _api_server_names(data):
        return True
    return CONTEXT_TOOLSET in text and "platform_toolsets" in text


def _extract_block(template_text: str) -> str:
    """Return the YAML fragment for ``mcp_servers.jarvise-context`` from the template."""
    if _HAS_YAML:
        assert yaml is not None
        loaded = yaml.safe_load(template_text)
        if isinstance(loaded, dict):
            servers = loaded.get("mcp_servers")
            if isinstance(servers, dict) and CONTEXT_SERVER in servers:
                body = {CONTEXT_SERVER: servers[CONTEXT_SERVER]}
                return yaml.safe_dump(
                    {"mcp_servers": body},
                    default_flow_style=False,
                    sort_keys=False,
                    allow_unicode=True,
                ).rstrip() + "\n"
    lines = template_text.splitlines(keepends=True)
    start = None
    for index, line in enumerate(lines):
        if re.match(r"^mcp_servers\s*:\s*$", line.rstrip("\r\n")):
            start = index
            break
    if start is None:
        raise ValueError("template_missing_mcp_servers")
    out: list[str] = []
    indent = None
    for line in lines[start + 1 :]:
        stripped = line.rstrip("\r\n")
        if stripped and not stripped.startswith((" ", "\t")) and not stripped.lstrip().startswith("#"):
            break
        if _SERVER_LINE.match(line):
            indent = len(line) - len(line.lstrip(" "))
            out.append(lines[start])
            out.append(line)
            continue
        if indent is not None:
            if not line.strip():
                out.append(line)
                continue
            current = len(line) - len(line.lstrip(" "))
            if current <= indent and line.strip():
                break
            out.append(line)
    if len(out) < 2:
        raise ValueError("template_missing_jarvise_context")
    return "".join(out).rstrip() + "\n"


def _append_block(existing: str, block: str) -> str:
    text = existing.rstrip() + "\n\n" + block.lstrip()
    return text if text.endswith("\n") else text + "\n"


def process_path(
    config_path: Path,
    *,
    template_path: Path = DEFAULT_TEMPLATE,
    write: bool = True,
) -> int:
    if not config_path.is_file():
        return 0
    if config_path.is_symlink():
        print("[hermes-context-mcp] refuse: config.yaml is a symlink", file=sys.stderr)
        return 1
    text = config_path.read_text(encoding="utf-8")
    data: dict[str, Any] | None = None
    if _HAS_YAML:
        assert yaml is not None
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            print(f"[hermes-context-mcp] refuse: yaml_parse:{exc}", file=sys.stderr)
            return 1
        if isinstance(loaded, dict):
            data = loaded
    if not _context_wanted(data, text):
        return 0
    if data is not None and _has_structural_server(data):
        return 0
    if data is None and _structural_has_server(text):
        return 0
    if not template_path.is_file():
        print("[hermes-context-mcp] refuse: template_missing", file=sys.stderr)
        return 1
    block = _extract_block(template_path.read_text(encoding="utf-8"))
    merged = _append_block(text, block)
    if _HAS_YAML:
        assert yaml is not None
        try:
            check = yaml.safe_load(merged)
        except yaml.YAMLError as exc:
            print(f"[hermes-context-mcp] refuse: merge_invalid:{exc}", file=sys.stderr)
            return 1
        if not isinstance(check, dict) or not _has_structural_server(check):
            print("[hermes-context-mcp] refuse: merge_incomplete", file=sys.stderr)
            return 1
    if not write:
        return 0
    fd, tmp_name = tempfile.mkstemp(
        prefix=".hermes-context-mcp-",
        suffix=".yaml",
        dir=str(config_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(merged)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, config_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    print("[hermes-context-mcp] merged jarvise-context mcp_servers block")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", nargs="?", default="")
    parser.add_argument("--template", default=str(DEFAULT_TEMPLATE))
    parser.add_argument("--check", action="store_true", help="Validate only; do not write")
    args = parser.parse_args(argv)
    if args.config:
        path = Path(args.config)
    else:
        path = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "config.yaml"
    return process_path(path, template_path=Path(args.template), write=not args.check)


if __name__ == "__main__":
    raise SystemExit(main())