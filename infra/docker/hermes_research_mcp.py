#!/usr/bin/env python3
"""Insert or remove the managed Hermes research-MCP block.

Stdlib only. The pinned Hermes image has no PyYAML, and this file must run
with plain ``python3`` and with ``/opt/hermes/.venv/bin/python``.

``HERMES_RESEARCH_MCP`` and ``HERMES_ARENA_API_KEY`` come from the process
environment, then ``$HERMES_HOME/.env``. A missing name and an empty string
are unset, so the file is used. A non-empty process value wins. The mode is
``off`` unless it is exactly ``on`` (trim, then casefold). Any other
non-empty value is off, with a warning, exit 0. ``off`` never opens the
definition file. ``on`` renders ``mcp_servers`` from the JSON definition into
``$HERMES_HOME/config.yaml`` between marker comments. A column-0
``mcp_servers:`` key outside that block is left untouched. A non-empty Arena
key writes ``Bearer ${HERMES_ARENA_API_KEY}`` only. The secret is never
written and never printed. The dotenv reader keeps only those two names.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BEGIN_MARK = "# BEGIN jarvise-managed research-mcp"
END_MARK = "# END jarvise-managed research-mcp"
DEFAULT_DEFINITION = Path("/opt/jarvise/research-mcp.json")
DEFINITION_ENV = "HERMES_RESEARCH_MCP_DEFINITION"
MODE_ENV = "HERMES_RESEARCH_MCP"
ARENA_ENV = "HERMES_ARENA_API_KEY"
_DOTENV_KEYS = frozenset({MODE_ENV, ARENA_ENV})
_MAX_DEFINITION_BYTES = 1_048_576

_BEGIN = BEGIN_MARK.encode("ascii")
_END = END_MARK.encode("ascii")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_OWNER_KEY_RE = re.compile(rb"^mcp_servers[ \t]*:")
_SERVER_KEYS = frozenset({"name", "url", "resources", "prompts", "tools", "denied_tools", "auth_env"})
_TOP_KEYS = frozenset({"servers"})


def _stdout(message: str) -> None:
    print(message, flush=True)


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _parse_mode(raw: str | None) -> tuple[str, bool]:
    """Return ``(on|off, unknown)``. Blank is off and is not unknown."""
    if raw is None or raw.strip() == "":
        return "off", False
    value = raw.strip().casefold()
    if value == "on":
        return "on", False
    if value == "off":
        return "off", False
    return "off", True


def _home() -> Path:
    raw = os.environ.get("HERMES_HOME", "")
    text = raw.strip()
    if not text:
        text = "/opt/data"
    return Path(text)


def _dotenv_value(raw: str) -> str | None:
    """Return a dotenv value, or None when the line is malformed.

    Matching single or double quotes are removed. An inline comment
    (whitespace, then ``#``) is removed only from an unquoted value.
    """
    text = raw.strip()
    if not text:
        return ""
    if text[0] not in {'"', "'"}:
        comment = re.search(r"[ \t]#", text)
        if comment is not None:
            text = text[: comment.start()].rstrip()
        return text
    quote = text[0]
    end = text.find(quote, 1)
    if end < 0:
        return None
    rest = text[end + 1 :].strip()
    if rest and not rest.startswith("#"):
        return None
    return text[1:end]


def _parse_dotenv_line(line: str) -> tuple[str, str] | None:
    """Parse one ``KEY=VALUE`` line. Other keys and malformed lines are dropped."""
    text = line.strip()
    if not text or text.startswith("#"):
        return None
    if text.startswith("export") and len(text) > len("export") and text[len("export")].isspace():
        text = text[len("export") :].lstrip()
    if "=" not in text:
        return None
    key, raw = text.split("=", 1)
    key = key.strip()
    if key not in _DOTENV_KEYS:
        return None
    value = _dotenv_value(raw)
    if value is None:
        return None
    return key, value


def _home_dotenv(home: Path) -> dict[str, str]:
    """Read only the two research names from ``$HERMES_HOME/.env``.

    Missing, unreadable, or undecodable files are unset. Values are never logged.
    """
    path = home / ".env"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    if text.startswith("\ufeff"):
        text = text[1:]
    found: dict[str, str] = {}
    for line in text.splitlines():
        parsed = _parse_dotenv_line(line)
        if parsed is None:
            continue
        key, value = parsed
        if value == "":
            found.pop(key, None)
        else:
            found[key] = value
    return found


def _resolve_research_env(home: Path) -> dict[str, str]:
    """Process environment first. An empty string falls through to the file."""
    file_env = _home_dotenv(home)
    resolved: dict[str, str] = {}
    for name in (MODE_ENV, ARENA_ENV):
        process = os.environ.get(name)
        if process is not None and process != "":
            resolved[name] = process
            continue
        file_value = file_env.get(name, "")
        if file_value != "":
            resolved[name] = file_value
    return resolved


def _definition_path() -> Path:
    raw = os.environ.get(DEFINITION_ENV)
    if raw is None or raw.strip() == "":
        return DEFAULT_DEFINITION
    return Path(raw.strip())


def _split_lines(data: bytes) -> list[bytes]:
    if not data:
        return []
    lines: list[bytes] = []
    start = 0
    index = 0
    limit = len(data)
    while index < limit:
        if data[index] == 0x0A:
            index += 1
            lines.append(data[start:index])
            start = index
            continue
        index += 1
    if start < limit:
        lines.append(data[start:])
    return lines


def _line_body(line: bytes) -> bytes:
    if line.endswith(b"\r\n"):
        return line[:-2]
    if line.endswith(b"\n") or line.endswith(b"\r"):
        return line[:-1]
    return line


def _scan(data: bytes) -> tuple[list[bytes], list[tuple[int, int]] | None]:
    """Return lines and managed regions, or None when markers are unbalanced."""
    lines = _split_lines(data)
    regions: list[tuple[int, int]] = []
    index = 0
    while index < len(lines):
        body = _line_body(lines[index])
        if body == _END:
            return lines, None
        if body != _BEGIN:
            index += 1
            continue
        end = index + 1
        found = False
        while end < len(lines):
            end_body = _line_body(lines[end])
            if end_body == _BEGIN:
                return lines, None
            if end_body == _END:
                found = True
                break
            end += 1
        if not found:
            return lines, None
        regions.append((index, end))
        index = end + 1
    return lines, regions


def _has_owner_key(lines: list[bytes], regions: list[tuple[int, int]]) -> bool:
    covered: set[int] = set()
    for start, end in regions:
        covered.update(range(start, end + 1))
    for index, line in enumerate(lines):
        if index in covered:
            continue
        if _OWNER_KEY_RE.match(_line_body(line)):
            return True
    return False


def _splice(lines: list[bytes], regions: list[tuple[int, int]], block: bytes | None) -> bytes:
    """Replace the first managed region (or append) and drop any later ones."""
    drop: set[int] = set()
    replace_at: int | None = None
    replace_until = 0
    if regions:
        replace_at, replace_until = regions[0]
        for start, end in regions[1:]:
            drop.update(range(start, end + 1))
    out = bytearray()
    index = 0
    while index < len(lines):
        if replace_at is not None and index == replace_at:
            if block:
                out += block
            index = replace_until + 1
            continue
        if index in drop:
            index += 1
            continue
        out += lines[index]
        index += 1
    if replace_at is None and block:
        if out and not out.endswith(b"\n"):
            out += b"\n"
        out += block
    return bytes(out)


def atomic_write(path: Path, data: bytes) -> None:
    """Replace ``path`` via a temp file in the same directory. Unlink the temp on failure."""
    info = path.stat()
    fd, tmp_name = tempfile.mkstemp(prefix=".research-mcp-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, stat.S_IMODE(info.st_mode))
        try:
            os.chown(tmp_path, info.st_uid, info.st_gid)
        except OSError:
            pass
        os.replace(tmp_path, path)
        replaced = True
    finally:
        if not replaced:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _double_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def _flow(items: list[str]) -> str:
    return "[" + ", ".join(_double_quote(item) for item in items) + "]"


def render_block(servers: list[dict[str, Any]], env: Mapping[str, str]) -> str:
    """YAML mapping for the managed block, including the marker lines."""
    lines = [BEGIN_MARK, "mcp_servers:"]
    for server in servers:
        name = server["name"]
        lines.append(f"  {name}:")
        lines.append(f"    url: {_double_quote(server['url'])}")
        lines.append("    resources: false")
        lines.append("    prompts: false")
        lines.append("    tools:")
        lines.append(f"      include: {_flow(server['tools']['include'])}")
        auth_env = server.get("auth_env")
        if isinstance(auth_env, str) and auth_env and env.get(auth_env, "").strip():
            lines.append("    headers:")
            quoted = _double_quote("Bearer ${" + auth_env + "}")
            lines.append("      Authorization: " + quoted)
    lines.append(END_MARK)
    return "\n".join(lines) + "\n"


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key}")
        obj[key] = value
    return obj


def _tool_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be a list")
    names: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or _TOOL_RE.fullmatch(item) is None:
            raise ValueError(f"{label} has an unsafe tool name")
        if item in seen:
            raise ValueError(f"{label} repeats {item}")
        seen.add(item)
        names.append(item)
    return names


def _check_url(url: object) -> str:
    if not isinstance(url, str) or url.strip() != url or any(ord(ch) < 32 or ch in '"\\' for ch in url):
        raise ValueError("url must be an https URL")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("url must use https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not include credentials")
    if parts.query or parts.fragment:
        raise ValueError("url must not include a query or fragment")
    if parts.port not in (None, 443):
        raise ValueError("url port must be 443")
    return url


def _validate(data: object) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise ValueError("definition must be an object")
    extra = set(data) - _TOP_KEYS
    if extra or "servers" not in data:
        raise ValueError("definition must contain only servers")
    servers = data["servers"]
    if not isinstance(servers, list) or not servers:
        raise ValueError("servers must be a non-empty list")
    names: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for server in servers:
        if not isinstance(server, dict):
            raise ValueError("server must be an object")
        unknown = set(server) - _SERVER_KEYS
        if unknown:
            raise ValueError("server has an unknown field")
        name = server.get("name")
        if not isinstance(name, str) or _NAME_RE.fullmatch(name) is None:
            raise ValueError("server name is unsafe")
        if name in names:
            raise ValueError(f"duplicate server {name}")
        names.add(name)
        if server.get("resources") is not False or server.get("prompts") is not False:
            raise ValueError(f"{name} must set resources and prompts to false")
        tools = server.get("tools")
        if not isinstance(tools, dict) or set(tools) != {"include"}:
            raise ValueError(f"{name} tools must be an include allowlist")
        include = _tool_list(tools.get("include"), f"{name} tools.include")
        if not include:
            raise ValueError(f"{name} tools.include is empty")
        if "denied_tools" not in server:
            raise ValueError(f"{name} is missing denied_tools")
        denied = _tool_list(server.get("denied_tools"), f"{name} denied_tools")
        overlap = sorted(set(include) & set(denied))
        if overlap:
            raise ValueError(f"{name} include lists a denied tool")
        auth_env = server.get("auth_env")
        if auth_env is not None and (not isinstance(auth_env, str) or _ENV_RE.fullmatch(auth_env) is None):
            raise ValueError(f"{name} auth_env is unsafe")
        item: dict[str, Any] = {
            "name": name,
            "url": _check_url(server.get("url")),
            "resources": False,
            "prompts": False,
            "tools": {"include": include},
            "denied_tools": denied,
        }
        if isinstance(auth_env, str):
            item["auth_env"] = auth_env
        cleaned.append(item)
    return cleaned


def _load_definition() -> list[dict[str, Any]]:
    path = _definition_path()
    if not path.is_file():
        raise ValueError("missing")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("unreadable") from exc
    if len(raw) > _MAX_DEFINITION_BYTES:
        raise ValueError("too large")
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise ValueError("not utf-8") from exc
    try:
        parsed = json.loads(text, object_pairs_hook=_pairs)
    except json.JSONDecodeError as exc:
        raise ValueError("invalid JSON") from exc
    return _validate(parsed)


def _warn_skip(reason: str, stdout: str) -> int:
    _stderr(f"[hermes-research-mcp] warning: {reason}")
    _stdout(stdout)
    return 0


def _apply_off(path: Path) -> int:
    if not path.is_file():
        _stdout("[hermes-research-mcp] off")
        return 0
    data = path.read_bytes()
    lines, regions = _scan(data)
    if regions is None:
        return _warn_skip(
            "managed research-mcp markers are unbalanced; leaving config.yaml unchanged",
            "[hermes-research-mcp] skip: unbalanced managed block",
        )
    if _has_owner_key(lines, regions):
        return _warn_skip(
            "config.yaml has a column-0 mcp_servers key outside the managed block; leaving it unchanged",
            "[hermes-research-mcp] skip: owner mcp_servers",
        )
    if not regions:
        _stdout("[hermes-research-mcp] off")
        return 0
    new = _splice(lines, regions, None)
    if new != data:
        atomic_write(path, new)
    _stdout("[hermes-research-mcp] off: removed")
    return 0


def _apply_on(path: Path, env: Mapping[str, str]) -> int:
    if not path.is_file():
        return _warn_skip(
            "config.yaml is missing; research MCP stays off",
            "[hermes-research-mcp] skip: config.yaml missing",
        )
    data = path.read_bytes()
    lines, regions = _scan(data)
    if regions is None:
        return _warn_skip(
            "managed research-mcp markers are unbalanced; leaving config.yaml unchanged",
            "[hermes-research-mcp] skip: unbalanced managed block",
        )
    if _has_owner_key(lines, regions):
        return _warn_skip(
            "config.yaml has a column-0 mcp_servers key outside the managed block; leaving it unchanged",
            "[hermes-research-mcp] skip: owner mcp_servers",
        )
    try:
        servers = _load_definition()
    except ValueError as exc:
        reason = str(exc)
        if reason == "missing":
            _stderr("[hermes-research-mcp] refuse: definition file is missing")
        else:
            _stderr(f"[hermes-research-mcp] refuse: definition file is malformed ({reason})")
        return 1
    block = render_block(servers, env).encode("utf-8")
    new = _splice(lines, regions, block)
    if new != data:
        atomic_write(path, new)
    _stdout(f"[hermes-research-mcp] on: {len(servers)} servers")
    return 0


def main() -> int:
    home = _home()
    resolved = _resolve_research_env(home)
    mode, unknown = _parse_mode(resolved.get(MODE_ENV))
    if unknown:
        _stderr("[hermes-research-mcp] warning: HERMES_RESEARCH_MCP must be on or off; treating as off")
    path = home / "config.yaml"
    try:
        if mode == "off":
            return _apply_off(path)
        return _apply_on(path, resolved)
    except OSError as exc:
        _stderr(f"[hermes-research-mcp] refuse: could not update config.yaml ({exc.strerror})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
