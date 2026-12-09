#!/usr/bin/env python3
"""Insert or remove the managed Hermes research-MCP block.

The file's own imports are the standard library. ``on`` then loads
``ruamel.yaml`` (preferred; ``YAML(typ="safe", pure=True)`` with
``allow_duplicate_keys`` false) or PyYAML. The pinned Hermes venv has
``ruamel.yaml`` and no PyYAML. The dev venv is the other way around.
Neither library means ``on`` refuses and ``off`` leaves the file unchanged.

``HERMES_RESEARCH_MCP`` comes from the process environment, then
``$HERMES_HOME/.env``. A missing, empty, or whitespace-only value is unset.
The mode is ``off`` unless it is exactly ``on`` after trim and casefold.
Any other non-empty value is off, with a warning, and the process exits 0.

The helper edits only the region between a column-0
``# BEGIN jarvise-managed research-mcp`` line and a column-0
``# END jarvise-managed research-mcp`` line. Trailing space, tab, and CR on
those lines are ignored. One BEGIN and one END, with BEGIN first, is the
only unambiguous region. It does not merge into an owner mapping.

``off`` removes that region only when the file is a regular file without a
UTF-8 BOM and without a column-0 ``...`` document-end marker, a YAML library
is available, the original parse has top-level ``mcp_servers``, and a
duplicate-key-rejecting parse proves the removal drops only that key. A
comment-only region stays. No library, an import error, a symlink, a merge
key (block or nested flow), a recursive alias, a parser warning, or any other
parse error leaves the bytes untouched, warns, and exits 0. ``off`` does not
open the definition. Parser errors and warnings are never printed.

``on`` replaces an unambiguous region, or appends one when the file has no
markers and no column-0 ``mcp_servers`` text (including ``"mcp_servers"``,
``'mcp_servers'``, ``mcp_servers :``, and ``? mcp_servers``). The old text
and the candidate must both parse as mappings under the duplicate-key-safe
loader. Anything else refuses: one stderr line, the file untouched, exit 1.

The Arena header is ``Bearer ${HERMES_ARENA_API_KEY}`` and is rendered only
when that name is non-empty in either source. An explicit empty or
whitespace-only value in ``$HERMES_HOME/.env`` wins, and the header is
omitted. The secret is never written and never printed.
"""

from __future__ import annotations

import errno
import importlib
import io
import json
import os
import re
import stat
import sys
import tempfile
import warnings
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BEGIN_MARK = "# BEGIN jarvise-managed research-mcp"
END_MARK = "# END jarvise-managed research-mcp"
PAD_MARK = "# jarvise-managed research-mcp newline-pad"
DEFAULT_DEFINITION = Path("/opt/jarvise/research-mcp.json")
MODE_ENV = "HERMES_RESEARCH_MCP"
ARENA_ENV = "HERMES_ARENA_API_KEY"
_DOTENV_KEYS = frozenset({MODE_ENV, ARENA_ENV})
_MAX_DEFINITION_BYTES = 1_048_576
_BOM = b"\xef\xbb\xbf"
_BEGIN = BEGIN_MARK.encode("ascii")
_END = END_MARK.encode("ascii")
_PAD = PAD_MARK.encode("ascii")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_DOC_END_RE = re.compile(rb"^\.\.\.[ \t]*(?:#.*)?$")
_SERVER_KEYS = frozenset({"name", "url", "resources", "prompts", "tools", "denied_tools", "auth_env"})
_TOP_KEYS = frozenset({"servers"})


def _stdout(message: str) -> None:
    print(message, flush=True)


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _refuse(reason: str) -> int:
    _stderr(f"[hermes-research-mcp] refuse: {reason}")
    return 1


def _nonempty(value: str | None) -> bool:
    return value is not None and value.strip() != ""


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


def _unescape_double(body: str) -> str:
    """Unescape ``\\`` and ``\\"`` inside a double-quoted dotenv body."""
    out: list[str] = []
    index = 0
    limit = len(body)
    while index < limit:
        ch = body[index]
        if ch == "\\" and index + 1 < limit and body[index + 1] in {'"', "\\"}:
            out.append(body[index + 1])
            index += 2
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def _unescape_single(body: str) -> str:
    """Unescape ``\\'`` and ``\\\\`` inside a single-quoted dotenv body."""
    out: list[str] = []
    index = 0
    limit = len(body)
    while index < limit:
        ch = body[index]
        if ch == "\\" and index + 1 < limit and body[index + 1] in {"'", "\\"}:
            out.append(body[index + 1])
            index += 2
            continue
        out.append(ch)
        index += 1
    return "".join(out)


def _find_quote_end(buf: str, quote: str) -> int | None:
    """Index of the closing quote, or None while the value is still open.

    Double quotes escape ``\\"`` and ``\\\\``. Single quotes follow
    python-dotenv: ``\\'`` and ``\\\\`` do not close the value.
    """
    index = 0
    limit = len(buf)
    if quote == '"':
        escapes = {'"', "\\"}
    elif quote == "'":
        escapes = {"'", "\\"}
    else:
        escapes = set()
    while index < limit:
        ch = buf[index]
        if escapes and ch == "\\" and index + 1 < limit and buf[index + 1] in escapes:
            index += 2
            continue
        if ch == quote:
            return index
        index += 1
    return None


def _read_dotenv_value(raw: str, lines: list[str], start: int) -> tuple[str | None, int, bool]:
    """Parse a value that may continue while its quotes stay open.

    Returns ``(value, lines_consumed, ok)``. ``ok`` is false when the quotes
    never close or trailing junk follows the closer. Ignored keys still
    consume those lines so a later assignment is not read from inside them.
    """
    text = raw.strip()
    if not text:
        return "", 1, True
    if text[0] not in {'"', "'"}:
        comment = re.search(r"[ \t]#", text)
        if comment is not None:
            text = text[: comment.start()].rstrip()
        return text, 1, True
    quote = text[0]
    buf = text[1:]
    consumed = 1
    line_index = start
    while True:
        end = _find_quote_end(buf, quote)
        if end is not None:
            body = buf[:end]
            rest = buf[end + 1 :].strip()
            if rest and not rest.startswith("#"):
                return None, consumed, False
            if quote == '"':
                body = _unescape_double(body)
            elif quote == "'":
                body = _unescape_single(body)
            return body, consumed, True
        line_index += 1
        if line_index >= len(lines):
            return None, consumed, False
        buf = buf + "\n" + lines[line_index]
        consumed += 1


def _dotenv_assignments(text: str) -> dict[str, str]:
    """Last-wins values for the two research names.

    An explicit empty value is stored as ``""`` so the Arena file can win
    over the process environment. A malformed line does not clear an earlier
    value. Quote state crosses physical lines for every key, not only the
    two names this function keeps.
    """
    found: dict[str, str] = {}
    lines = text.splitlines()
    index = 0
    limit = len(lines)
    while index < limit:
        stripped = lines[index].strip()
        if not stripped or stripped.startswith("#"):
            index += 1
            continue
        text_line = stripped
        if (
            text_line.startswith("export")
            and len(text_line) > len("export")
            and text_line[len("export")].isspace()
        ):
            text_line = text_line[len("export") :].lstrip()
        if "=" not in text_line:
            index += 1
            continue
        key, raw_value = text_line.split("=", 1)
        key = key.strip()
        value, consumed, ok = _read_dotenv_value(raw_value, lines, index)
        index += consumed
        if not ok or value is None or key not in _DOTENV_KEYS:
            continue
        found[key] = "" if value.strip() == "" else value
    return found


def _read_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _home_dotenv(home: Path) -> dict[str, str]:
    """Read the two research names from ``$HERMES_HOME/.env``.

    A symlink is not followed. Missing, unreadable, or undecodable files are
    unset. An explicit empty value is kept so it can suppress the Arena header.
    Values are never logged.
    """
    path = home / ".env"
    if path.is_symlink():
        return {}
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return {}
        raw = _read_fd(fd)
    finally:
        os.close(fd)
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        return {}
    if text.startswith("\ufeff"):
        text = text[1:]
    return _dotenv_assignments(text)


def _mode_raw(file_env: Mapping[str, str]) -> str | None:
    """Process value, then the file. Whitespace-only counts as unset."""
    process = os.environ.get(MODE_ENV)
    if _nonempty(process):
        return process
    file_value = file_env.get(MODE_ENV)
    if _nonempty(file_value):
        return file_value
    return None


def _header_env(file_env: Mapping[str, str]) -> dict[str, str]:
    """Render the Arena header when a non-empty key is present.

    An explicit empty value in ``$HERMES_HOME/.env`` is authoritative: the
    header is omitted even when the process environment holds a key. The
    mapping stores a placeholder, never the secret.
    """
    if ARENA_ENV in file_env and not _nonempty(file_env.get(ARENA_ENV)):
        return {}
    process = os.environ.get(ARENA_ENV)
    if _nonempty(process) or _nonempty(file_env.get(ARENA_ENV)):
        return {ARENA_ENV: "1"}
    return {}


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


def _line_text(line: bytes) -> bytes:
    if line.endswith(b"\n"):
        line = line[:-1]
    if line.endswith(b"\r"):
        line = line[:-1]
    return line


def _marker_kind(line: bytes) -> str | None:
    body = _line_text(line).rstrip(b" \t")
    if body == _BEGIN:
        return "begin"
    if body == _END:
        return "end"
    return None


def _marker_region(lines: list[bytes]) -> tuple[tuple[int, int] | None, bool]:
    """Return ``(region, saw_marker)``. Region is set only when unambiguous."""
    begins: list[int] = []
    ends: list[int] = []
    for index, line in enumerate(lines):
        kind = _marker_kind(line)
        if kind == "begin":
            begins.append(index)
        elif kind == "end":
            ends.append(index)
    saw = bool(begins or ends)
    if len(begins) == 1 and len(ends) == 1 and begins[0] < ends[0]:
        return (begins[0], ends[0]), saw
    return None, saw


def _has_doc_end(lines: list[bytes]) -> bool:
    return any(_DOC_END_RE.fullmatch(_line_text(line)) for line in lines)


def _column0_mcp_servers(line: bytes) -> bool:
    """True when this line is an ``mcp_servers`` key at column 0.

    The check is textual. Quoted keys and an explicit ``? mcp_servers`` key
    count. No other YAML structure is read.
    """
    body = _line_text(line)
    if body.startswith(b"mcp_servers"):
        return True
    if body.startswith(b'"mcp_servers"') or body.startswith(b"'mcp_servers'"):
        return True
    if not body.startswith(b"?"):
        return False
    rest = body[1:]
    if not rest[:1].isspace():
        return False
    rest = rest.lstrip(b" \t")
    return (
        rest.startswith(b"mcp_servers")
        or rest.startswith(b'"mcp_servers"')
        or rest.startswith(b"'mcp_servers'")
    )


def _owner_mcp_outside(lines: list[bytes], region: tuple[int, int] | None) -> bool:
    start = end = None
    if region is not None:
        start, end = region
    for index, line in enumerate(lines):
        if start is not None and end is not None and start <= index <= end:
            continue
        if _column0_mcp_servers(line):
            return True
    return False


def _region_has_pad(lines: list[bytes], region: tuple[int, int]) -> bool:
    start, end = region
    for line in lines[start : end + 1]:
        if _line_text(line).rstrip(b" \t") == _PAD:
            return True
    return False


def _file_newline(data: bytes) -> bytes:
    """Newline convention already used by ``data``. CRLF wins when present."""
    if b"\r\n" in data:
        return b"\r\n"
    return b"\n"


def _block_newline(line: bytes) -> bytes:
    return b"\r\n" if line.endswith(b"\r\n") else b"\n"


def _join_outside(lines: list[bytes], region: tuple[int, int], block: bytes | None) -> bytes:
    """Replace or delete ``region``. A pad comment drops one inserted newline."""
    start, end = region
    prefix = b"".join(lines[:start])
    suffix = b"".join(lines[end + 1 :])
    if block is None and not suffix and _region_has_pad(lines, region):
        newline = _block_newline(lines[start])
        if prefix.endswith(newline):
            prefix = prefix[: -len(newline)]
    if block:
        return prefix + block + suffix
    return prefix + suffix


def _append_block(data: bytes, block: bytes) -> bytes:
    if data and not data.endswith(b"\n"):
        return data + _file_newline(data) + block
    return data + block


def _read_regular(path: Path) -> tuple[bytes, os.stat_result]:
    """Read a regular file without following a symlink."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(errno.EINVAL, "config.yaml is not a regular file")
        return _read_fd(fd), info
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes, info: os.stat_result) -> None:
    """Replace ``path`` via a temp file in the same directory. Unlink the temp on failure.

    Mode is always verified. Ownership is verified when this process is root,
    and when a non-root chown reports success. The parent directory is fsynced
    after the replace. A sync failure after ``os.replace`` raises
    ``_DurabilityError``; the new bytes are already in place. Any earlier
    failure leaves the destination untouched.
    """
    current = os.lstat(path)
    if stat.S_ISLNK(current.st_mode) or not stat.S_ISREG(current.st_mode):
        raise OSError(errno.ELOOP, "config.yaml is not a regular file")
    mode = stat.S_IMODE(info.st_mode)
    fd, tmp_name = tempfile.mkstemp(prefix=".research-mcp-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        if stat.S_IMODE(os.lstat(tmp_path).st_mode) != mode:
            raise OSError(errno.EPERM, "mode was not applied")
        if os.geteuid() == 0:
            os.chown(tmp_path, info.st_uid, info.st_gid)
            owned = os.lstat(tmp_path)
            if owned.st_uid != info.st_uid or owned.st_gid != info.st_gid:
                raise OSError(errno.EPERM, "ownership was not applied")
        else:
            try:
                os.chown(tmp_path, info.st_uid, info.st_gid)
            except OSError:
                pass
            else:
                owned = os.lstat(tmp_path)
                if owned.st_uid != info.st_uid or owned.st_gid != info.st_gid:
                    raise OSError(errno.EPERM, "ownership was not applied")
        os.replace(tmp_path, path)
        replaced = True
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError as exc:
            detail = exc.strerror or "directory sync failed"
            raise _DurabilityError(detail) from exc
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


def render_block(servers: list[dict[str, Any]], env: Mapping[str, str], *, pad: bool = False) -> str:
    """YAML mapping for the managed block, including the marker lines.

    ``resources`` and ``prompts`` sit under ``tools``, beside ``include``.
    ``pad`` records that the helper inserted a newline before the block so
    a later ``off`` can restore a file that had no trailing newline.
    """
    lines = [BEGIN_MARK]
    if pad:
        lines.append(PAD_MARK)
    lines.append("mcp_servers:")
    for server in servers:
        name = server["name"]
        lines.append(f"  {name}:")
        lines.append(f"    url: {_double_quote(server['url'])}")
        lines.append("    tools:")
        lines.append(f"      include: {_flow(server['tools']['include'])}")
        lines.append("      resources: false")
        lines.append("      prompts: false")
        auth_env = server.get("auth_env")
        if isinstance(auth_env, str) and auth_env and str(env.get(auth_env, "")).strip():
            lines.append("    headers:")
            lines.append("      Authorization: " + _double_quote("Bearer ${" + auth_env + "}"))
    lines.append(END_MARK)
    return "\n".join(lines) + "\n"


def _block_bytes(servers: list[dict[str, Any]], env: Mapping[str, str], data: bytes, *, pad: bool) -> bytes:
    raw = render_block(servers, env, pad=pad).encode("utf-8")
    newline = _file_newline(data)
    if newline != b"\n":
        raw = raw.replace(b"\n", newline)
    return raw


def _expected_mcp(servers: list[dict[str, Any]], env: Mapping[str, str]) -> dict[str, Any]:
    mapping: dict[str, Any] = {}
    for server in servers:
        entry: dict[str, Any] = {
            "url": server["url"],
            "tools": {
                "include": list(server["tools"]["include"]),
                "resources": False,
                "prompts": False,
            },
        }
        auth_env = server.get("auth_env")
        if isinstance(auth_env, str) and auth_env and str(env.get(auth_env, "")).strip():
            entry["headers"] = {"Authorization": "Bearer ${" + auth_env + "}"}
        mapping[str(server["name"])] = entry
    return mapping


class _NoYamlParser(Exception):
    """Neither ruamel.yaml nor PyYAML could be imported."""


class _YamlParseError(Exception):
    """The text is not one mapping under the duplicate-key-safe loader."""


class _DurabilityError(Exception):
    """``os.replace`` succeeded and the parent-directory sync did not.

    The destination bytes are already the new file. Callers warn and exit 0.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _YamlImportError(Exception):
    """A YAML package raised during import. The original text is discarded."""


_YAML_REJECT = "YAML safety check rejected config.yaml"
_MERGE_TAG = "tag:yaml.org,2002:merge"


def _import_yaml_module(name: str) -> Any | None:
    """Import one YAML module.

    ``None`` means the module is missing (``ImportError``, including a
    ``None`` entry in ``sys.modules``). Any other exception becomes
    ``_YamlImportError`` with no chained cause and no parser text.
    """
    try:
        module = importlib.import_module(name)
    except ImportError:
        return None
    except Exception:
        raise _YamlImportError() from None
    if module is None:
        return None
    return module


def _yaml_parser() -> tuple[str, Any | None]:
    """Return ``(reason, module)``.

    ``reason`` is ``ruamel``, ``pyyaml``, ``missing``, or ``import_failed``.
    The first import error stops the search so a broken package is not
    treated as a working fallback.
    """
    try:
        ruamel_yaml = _import_yaml_module("ruamel.yaml")
    except _YamlImportError:
        return "import_failed", None
    if ruamel_yaml is not None:
        return "ruamel", ruamel_yaml
    try:
        pyyaml = _import_yaml_module("yaml")
    except _YamlImportError:
        return "import_failed", None
    if pyyaml is not None:
        return "pyyaml", pyyaml
    return "missing", None


def _yaml_parser_available() -> bool:
    reason, _module = _yaml_parser()
    return reason in {"ruamel", "pyyaml"}


def _mask_quotes_and_comments(text: str) -> str:
    """Blank quoted scalars and comments so a merge-key scan ignores them."""
    out: list[str] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "#":
            while index < length and text[index] != "\n":
                out.append(" ")
                index += 1
            continue
        if char in {'"', "'"}:
            quote = char
            out.append(" ")
            index += 1
            while index < length:
                current = text[index]
                if quote == '"' and current == "\\":
                    out.append(" ")
                    index += 1
                    if index < length:
                        out.append(" ")
                        index += 1
                    continue
                if quote == "'" and current == "'" and index + 1 < length and text[index + 1] == "'":
                    out.append(" ")
                    out.append(" ")
                    index += 2
                    continue
                out.append(" ")
                index += 1
                if current == quote:
                    break
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _source_has_merge_key(text: str) -> bool:
    """True when ``text`` uses a YAML merge key outside quotes and comments.

    The token is ``<<`` followed by optional spaces or tabs and ``:``, at any
    column, in a block mapping or inside a flow mapping. An explicit key
    ``? <<`` on its own line counts too. Quoted scalars and comments are
    already blanked, so ``<<:`` inside them is ignored.
    """
    masked = _mask_quotes_and_comments(text)
    index = 0
    length = len(masked)
    while index < length:
        found = masked.find("<<", index)
        if found < 0:
            break
        cursor = found + 2
        while cursor < length and masked[cursor] in " \t":
            cursor += 1
        if cursor < length and masked[cursor] == ":":
            return True
        index = found + 2
    for line in masked.splitlines():
        stripped = line.strip()
        if stripped.startswith("?") and stripped[1:].strip() == "<<":
            return True
    return False


def _node_has_merge_tag(node: object, seen: set[int] | None = None) -> bool:
    """True when ``node`` or a nested key uses ``tag:yaml.org,2002:merge``."""
    if node is None:
        return False
    if seen is None:
        seen = set()
    ident = id(node)
    if ident in seen:
        return False
    seen.add(ident)
    if getattr(node, "tag", None) == _MERGE_TAG:
        return True
    value = getattr(node, "value", None)
    if isinstance(value, list):
        for item in value:
            if isinstance(item, tuple):
                for part in item:
                    if _node_has_merge_tag(part, seen):
                        return True
            elif _node_has_merge_tag(item, seen):
                return True
    return False


def _compose_document(compose: Any, text: str) -> object:
    """Run a loader ``compose`` on ``text``.

    Some loaders want a stream. A ``TypeError`` retries with ``io.StringIO``.
    Parser failures propagate to :func:`_guarded_load`.
    """
    try:
        return compose(text)
    except TypeError:
        return compose(io.StringIO(text))


def _plain_data(value: object, stack: set[int] | None = None) -> object:
    """Copy loader data into plain containers.

    Container identity is tracked on the current path so a recursive alias
    (``metadata: &loop [*loop]``) is a rejection instead of a deep walk.
    A shared anchor that is not a cycle is copied twice. Keys other than
    strings, a ``<<`` key, and values that are not plain scalars are rejected.
    """
    if stack is None:
        stack = set()
    if isinstance(value, dict):
        ident = id(value)
        if ident in stack:
            raise _YamlParseError(_YAML_REJECT) from None
        stack.add(ident)
        try:
            copied: dict[str, object] = {}
            for key, item in value.items():
                if not isinstance(key, str) or key == "<<":
                    raise _YamlParseError(_YAML_REJECT) from None
                copied[key] = _plain_data(item, stack)
            return copied
        finally:
            stack.discard(ident)
    if isinstance(value, list):
        ident = id(value)
        if ident in stack:
            raise _YamlParseError(_YAML_REJECT) from None
        stack.add(ident)
        try:
            return [_plain_data(item, stack) for item in value]
        finally:
            stack.discard(ident)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise _YamlParseError(_YAML_REJECT) from None


def _guarded_load(load: Any) -> object:
    """Run one YAML ``load`` and drop every warning and exception it produces.

    ``warnings.catch_warnings(record=True)`` with ``simplefilter("always")``
    records ruamel ``ReusedAnchorWarning``, any ``YAMLWarning`` subclass, and
    every other warning. The recorded text is discarded. Exceptions, including
    ``RecursionError``, are replaced with a fixed rejection and are not chained.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            loaded = load()
        except Exception:
            raise _YamlParseError(_YAML_REJECT) from None
    if caught:
        raise _YamlParseError(_YAML_REJECT) from None
    return loaded


def _load_ruamel(module: Any, text: str) -> object:
    """Load with ruamel.yaml 0.18's pure safe constructor.

    ``typ="safe"`` without ``pure=True`` can select the libyaml loader, which
    keeps the last duplicate key. The pure constructor raises
    ``DuplicateKeyError`` when ``allow_duplicate_keys`` is false. ``None`` on
    that flag only warns, so false is set explicitly. The load itself sits
    inside :func:`_guarded_load`.
    """
    yaml_cls = getattr(module, "YAML", None)
    if not callable(yaml_cls):
        raise _YamlParseError(_YAML_REJECT) from None
    try:
        loader = yaml_cls(typ="safe", pure=True)
    except TypeError:
        loader = yaml_cls(typ="safe")
    except Exception:
        raise _YamlParseError(_YAML_REJECT) from None
    try:
        loader.allow_duplicate_keys = False
    except Exception:
        pass
    compose = getattr(loader, "compose", None)
    if callable(compose):
        node = _guarded_load(lambda: _compose_document(compose, text))
        if _node_has_merge_tag(node):
            raise _YamlParseError(_YAML_REJECT) from None
    return _guarded_load(lambda: loader.load(text))


def _load_pyyaml(module: Any, text: str) -> object:
    """Load with PyYAML's SafeLoader, rejecting duplicate keys and merge keys.

    A key tagged ``tag:yaml.org,2002:merge`` (an unquoted ``<<``) is rejected
    before ``flatten_mapping`` can apply it. Duplicate keys are rejected after
    that. The load sits inside :func:`_guarded_load`, so a parser mark never
    leaves this function.
    """
    mapping_node = module.nodes.MappingNode

    class _RejectingSafeLoader(module.SafeLoader):
        def construct_mapping(self, node: Any, deep: bool = False) -> dict[Any, Any]:
            if not isinstance(node, mapping_node):
                raise _YamlParseError(_YAML_REJECT) from None
            for key_node, _value_node in node.value:
                if getattr(key_node, "tag", None) == _MERGE_TAG:
                    raise _YamlParseError(_YAML_REJECT) from None
            self.flatten_mapping(node)
            mapping: dict[Any, Any] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    hash(key)
                except TypeError:
                    raise _YamlParseError(_YAML_REJECT) from None
                if key in mapping:
                    raise _YamlParseError(_YAML_REJECT) from None
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping

    return _guarded_load(lambda: module.load(text, Loader=_RejectingSafeLoader))


def _load_document(data: bytes) -> object:
    """Parse ``data``. Prefer ruamel.yaml, then PyYAML.

    Raises ``_NoYamlParser`` when neither library imports, and
    ``_YamlParseError`` when the text is not one safe document. A merge key in
    the source is rejected before either loader runs, so both backends agree.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise _YamlParseError(_YAML_REJECT) from None
    if _source_has_merge_key(text):
        raise _YamlParseError(_YAML_REJECT) from None
    reason, module = _yaml_parser()
    if reason == "ruamel":
        return _load_ruamel(module, text)
    if reason == "pyyaml":
        return _load_pyyaml(module, text)
    raise _NoYamlParser() from None


def _parse_mapping(data: bytes) -> dict[Any, Any]:
    """Return a mapping. An empty document is ``{}``.

    Cycles, unexpected types, parser warnings, and ``RecursionError`` become
    the same content-free ``_YamlParseError``.
    """
    try:
        document = _load_document(data)
        if document is None:
            return {}
        if not isinstance(document, dict):
            raise _YamlParseError(_YAML_REJECT) from None
        plain = _plain_data(document)
    except _NoYamlParser:
        raise
    except _YamlParseError:
        raise
    except Exception:
        raise _YamlParseError(_YAML_REJECT) from None
    if not isinstance(plain, dict):
        raise _YamlParseError(_YAML_REJECT) from None
    return plain


def _without_mcp(document: Mapping[Any, Any]) -> dict[Any, Any]:
    return {key: value for key, value in document.items() if key != "mcp_servers"}


def _without_region(data: bytes) -> bytes:
    lines = _split_lines(data)
    region, _saw = _marker_region(lines)
    if region is None:
        return data
    return _join_outside(lines, region, None)


def _safety_rejects(old: bytes, new: bytes, servers: list[dict[str, Any]], env: Mapping[str, str]) -> bool:
    """True when ``on`` must not write ``new``.

    The old text and the candidate must parse as mappings. The candidate's
    ``mcp_servers`` must be the shipped block. Every other top-level key from
    the old parse must survive unchanged. The old text with the marked region
    removed must not still contain ``mcp_servers`` (escaped and explicit keys).
    No parser is a rejection; callers that need the distinct message check
    ``_yaml_parser_available`` first.
    """
    try:
        previous = _parse_mapping(old)
        loaded = _parse_mapping(new)
        remainder = _parse_mapping(_without_region(old))
        if loaded.get("mcp_servers") != _expected_mcp(servers, env):
            return True
        if _without_mcp(previous) != _without_mcp(loaded):
            return True
        return "mcp_servers" in remainder
    except Exception:
        return True


def _removal_proven(before: bytes, after: bytes) -> bool:
    """True when ``off`` may delete the marked region.

    A YAML library must parse both sides with duplicate keys rejected, see
    top-level ``mcp_servers`` in the original, see none afterwards, and see
    every other top-level key unchanged. A comment-only region is not proof.
    No library, a warning, a cycle, or any other failure is not proof.
    """
    try:
        parsed_before = _parse_mapping(before)
        parsed_after = _parse_mapping(after)
        if "mcp_servers" not in parsed_before:
            return False
        if "mcp_servers" in parsed_after:
            return False
        return _without_mcp(parsed_before) == parsed_after
    except Exception:
        return False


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
        if set(include) & set(denied):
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


def _load_definition(path: Path) -> list[dict[str, Any]]:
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


def _definition_error(exc: ValueError) -> int:
    reason = str(exc)
    if reason == "missing":
        return _refuse("definition file is missing")
    if reason == "unreadable":
        return _refuse("definition file is unreadable")
    if reason == "too large":
        return _refuse("definition file is oversized")
    return _refuse(f"definition file is malformed ({reason})")


def _commit(path: Path, data: bytes, new: bytes, info: os.stat_result) -> None:
    if new != data:
        atomic_write(path, new, info)


def _off_done(*, ambiguous: bool, removed: bool) -> int:
    if ambiguous:
        _stderr(
            "[hermes-research-mcp] warning: managed-block markers are ambiguous; config.yaml left unchanged"
        )
    _stdout("[hermes-research-mcp] off: removed" if removed else "[hermes-research-mcp] off")
    return 0


def _off_warn_unchanged(detail: str) -> int:
    _stderr(f"[hermes-research-mcp] warning: could not update config.yaml ({detail}); left unchanged")
    return _off_done(ambiguous=False, removed=False)


def _warn_durability(detail: str) -> None:
    _stderr(
        f"[hermes-research-mcp] warning: config.yaml was updated but the directory sync failed ({detail})"
    )


def _apply_off(path: Path) -> int:
    try:
        listed = os.lstat(path)
    except OSError as exc:
        return _off_warn_unchanged(exc.strerror or "os error")
    if stat.S_ISLNK(listed.st_mode):
        _stderr("[hermes-research-mcp] warning: config.yaml is a symlink; research MCP not applied")
        return _off_done(ambiguous=False, removed=False)
    if not stat.S_ISREG(listed.st_mode):
        return _off_done(ambiguous=False, removed=False)
    try:
        data, info = _read_regular(path)
    except OSError as exc:
        return _off_warn_unchanged(exc.strerror or "os error")
    lines = _split_lines(data)
    region, saw = _marker_region(lines)
    if region is None:
        return _off_done(ambiguous=saw, removed=False)
    if data.startswith(_BOM) or _has_doc_end(lines):
        return _off_done(ambiguous=False, removed=False)
    new = _join_outside(lines, region, None)
    if not _removal_proven(data, new):
        if _yaml_parser_available():
            detail = _YAML_REJECT
        else:
            detail = "no YAML parser available"
        _stderr(f"[hermes-research-mcp] warning: {detail}; config.yaml left unchanged")
        return _off_done(ambiguous=False, removed=False)
    try:
        _commit(path, data, new, info)
    except _DurabilityError as exc:
        _warn_durability(exc.detail)
        return _off_done(ambiguous=False, removed=True)
    except OSError as exc:
        return _off_warn_unchanged(exc.strerror or "os error")
    return _off_done(ambiguous=False, removed=True)


def _apply_on(path: Path, definition_path: Path, header_env: Mapping[str, str]) -> int:
    try:
        listed = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return _refuse("config.yaml is missing")
        return _refuse("config.yaml is unreadable")
    if stat.S_ISLNK(listed.st_mode):
        return _refuse("config.yaml is a symlink; research MCP not applied")
    if not stat.S_ISREG(listed.st_mode):
        return _refuse("config.yaml is unreadable")
    try:
        data, info = _read_regular(path)
    except OSError:
        return _refuse("config.yaml is unreadable")
    if data.startswith(_BOM):
        return _refuse("config.yaml has a UTF-8 BOM")
    lines = _split_lines(data)
    if _has_doc_end(lines):
        return _refuse("config.yaml has a column-0 document-end marker")
    region, saw = _marker_region(lines)
    if saw and region is None:
        return _refuse("managed-block markers are ambiguous")
    if _owner_mcp_outside(lines, region):
        return _refuse(
            "config.yaml has an owner mcp_servers key; move it or add the research servers by hand"
        )
    try:
        servers = _load_definition(definition_path)
    except ValueError as exc:
        return _definition_error(exc)
    if region is None:
        pad = bool(data) and not data.endswith(b"\n")
        new = _append_block(data, _block_bytes(servers, header_env, data, pad=pad))
    else:
        pad = _region_has_pad(lines, region)
        new = _join_outside(lines, region, _block_bytes(servers, header_env, data, pad=pad))
    if not _yaml_parser_available():
        return _refuse("no YAML parser available (ruamel.yaml / PyYAML); research MCP not applied")
    if _safety_rejects(data, new, servers, header_env):
        return _refuse(_YAML_REJECT)
    try:
        _commit(path, data, new, info)
    except _DurabilityError as exc:
        _warn_durability(exc.detail)
    _stdout(f"[hermes-research-mcp] on: {len(servers)} servers")
    return 0


def apply(home: Path, definition: Path | None = None) -> int:
    """Apply the managed block under ``home``.

    ``definition`` defaults to ``/opt/jarvise/research-mcp.json``. Tests pass
    an explicit path. The process environment cannot point this elsewhere.
    ``off`` does not open that path.
    """
    definition_path = DEFAULT_DEFINITION if definition is None else definition
    mode = "off"
    try:
        file_env = _home_dotenv(home)
        mode, unknown = _parse_mode(_mode_raw(file_env))
        if unknown:
            _stderr("[hermes-research-mcp] warning: HERMES_RESEARCH_MCP must be on or off; treating as off")
        path = home / "config.yaml"
        if mode == "off":
            return _apply_off(path)
        return _apply_on(path, definition_path, _header_env(file_env))
    except _DurabilityError as exc:
        _warn_durability(exc.detail)
        if mode == "off":
            _stdout("[hermes-research-mcp] off: removed")
        else:
            _stdout("[hermes-research-mcp] on")
        return 0
    except OSError as exc:
        detail = exc.strerror or "os error"
        if mode == "off":
            return _off_warn_unchanged(detail)
        _stderr(f"[hermes-research-mcp] refuse: could not update config.yaml ({detail})")
        return 1


def main() -> int:
    return apply(_home())


if __name__ == "__main__":
    raise SystemExit(main())
