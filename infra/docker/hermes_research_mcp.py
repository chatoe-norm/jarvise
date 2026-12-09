#!/usr/bin/env python3
"""Insert or remove the managed Hermes research-MCP block.

Stdlib only. The pinned Hermes image has no PyYAML, and this file must run
with plain ``python3`` and with ``/opt/hermes/.venv/bin/python``.

``HERMES_RESEARCH_MCP`` comes from the process environment, then
``$HERMES_HOME/.env``. A missing name, an empty string, and a whitespace-only
string are unset, so the next source is used. The mode is ``off`` unless it
is exactly ``on`` (trim, then casefold). Any other non-empty value is off,
with a warning, exit 0.

The Arena header is rendered when ``HERMES_ARENA_API_KEY`` is non-empty in
either source, unless ``$HERMES_HOME/.env`` sets that name to an empty
value (that file then wins, and the header is omitted). The value written
is ``Bearer ${HERMES_ARENA_API_KEY}`` only. The secret is never written and
never printed. The dotenv reader keeps only those two names. Quote state
spans lines, including for ignored names, so an assignment inside another
value is not a setting. Inside single quotes, ``\\'`` and ``\\\\`` are
escapes, matching python-dotenv, so ``\\'`` does not end the value.

``on`` renders ``mcp_servers`` from ``/opt/jarvise/research-mcp.json`` into
``$HERMES_HOME/config.yaml`` between marker comments. ``resources: false``
and ``prompts: false`` are nested under each server's ``tools`` mapping.
There is no environment override for the definition path.

``off`` removes an intact marked region even when an owner ``mcp_servers``
key also exists. ``on`` refuses, and writes nothing, when an owner key and
a managed block both exist. An unmarked column-0 ``mcp_servers`` mapping is
a stale remnant when the whole mapping, blank lines included, is only
shipped names with the shipped urls. A column-0 key ends that mapping,
including a dotted key such as ``owner.note:`` and a quoted key, only when
it sits outside an open flow collection (``{`` / ``[``) and outside a
quoted scalar. Those can continue on later lines, including at column 0.
A column-0 key inside them is not a sibling. If a bracket or quote never
closes, the boundary is uncertain: the file is preserved and nothing is
written (exit 0). A column-0 comment or any other non-key column-0 line
that is followed by indented lines makes the span ambiguous. That span
references a managed research server only when a server entry's parsed
``url:`` host is one of the shipped research hosts. Comment lines, sibling
keys, and other text do not count. A managed url in that ambiguous span
exits 1 and deletes nothing. Otherwise the mapping is the owner's: nothing
is deleted. A quoted column-0 ``mcp_servers`` key is an owner key. ``off``
removes a stale remnant and ``on`` replaces it. A column-0
``mcp_servers:``, ``mcp_servers: {}``, ``mcp_servers: null``, or
``mcp_servers: ~`` with no indented children is an empty remnant: ``on``
replaces it and ``off`` leaves it.

A symlink, a leading UTF-8 BOM, or a last YAML document that ends with a
column-0 ``...`` (optional comment on that line, or only comments and blank
lines after it) is refused only when a write is needed. ``off`` with
nothing to remove exits 0. Unbalanced markers are not written and exit 1
in both modes. A failed atomic replace, including chown while root, exits 1.
"""

from __future__ import annotations

import errno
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
MODE_ENV = "HERMES_RESEARCH_MCP"
ARENA_ENV = "HERMES_ARENA_API_KEY"
_DOTENV_KEYS = frozenset({MODE_ENV, ARENA_ENV})
_MAX_DEFINITION_BYTES = 1_048_576
_BOM = b"\xef\xbb\xbf"

_BEGIN = BEGIN_MARK.encode("ascii")
_END = END_MARK.encode("ascii")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TOOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_OWNER_KEY_RE = re.compile(rb"""^(?:mcp_servers|"mcp_servers"|'mcp_servers')[ \t]*:""")
_BLOCK_HEADER_RE = re.compile(rb"^mcp_servers[ \t]*:[ \t]*$")
_EMPTY_VALUE_RE = re.compile(rb"^mcp_servers[ \t]*:[ \t]*(\{\}|null|~)[ \t]*$")
_TOP_KEY_RE = re.compile(
    rb"^(?:"
    rb"[A-Za-z_][A-Za-z0-9_.-]*"
    rb'|"(?:\\.|[^"\\])*"'
    rb"|'(?:''|[^'])*'"
    rb")[ \t]*:(?:[ \t].*)?$"
)
_MANAGED_HOSTS = ("getbotornot.com", "cryptostruct.com", "tradingstrategies.work")
_BLOCK_SCALAR_RE = re.compile(rb"^[|>](?:[+-][1-9]?|[1-9][+-]?)?[ \t]*(?:#.*)?$")
_DOC_END_RE = re.compile(rb"^\.\.\.[ \t]*(?:#.*)?$")
_SERVER_KEYS = frozenset({"name", "url", "resources", "prompts", "tools", "denied_tools", "auth_env"})
_TOP_KEYS = frozenset({"servers"})
_OWNER_REASON = "config.yaml has a column-0 mcp_servers key outside the managed block; leaving it unchanged"
_OWNER_STDOUT = "[hermes-research-mcp] skip: owner mcp_servers"
_STALE_REASON = "stale unmarked mcp_servers remnant matches the shipped research servers"


def _stdout(message: str) -> None:
    print(message, flush=True)


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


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
        if value.strip() == "":
            found[key] = ""
        else:
            found[key] = value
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
    """Read only the two research names from ``$HERMES_HOME/.env``.

    A symlink is not followed. Missing, unreadable, or undecodable files are
    unset. An empty or whitespace-only value is kept as ``""`` (last wins)
    so an explicit empty Arena key in this file can suppress the header.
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
    header is omitted even when the process environment holds a key. Hermes
    would otherwise send ``Bearer `` with nothing after the space. Remove
    that line from the file instead of leaving it empty. The mapping stores
    a placeholder, never the secret.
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


def _ends_with_document_marker(data: bytes) -> bool:
    """True when the last YAML document ends on a column-0 ``...``.

    Optional whitespace and an optional ``#`` comment may follow the marker
    on the same line (``... # comment``). Comment-only lines and blank lines
    after the marker do not hide it. An indented ``...`` is not a document end.
    """
    lines = _split_lines(data)
    start = 0
    for index, line in enumerate(lines):
        if _line_body(line) == b"---":
            start = index + 1
    last = b""
    for line in lines[start:]:
        body = _line_body(line)
        stripped = body.strip()
        if not stripped or stripped.startswith(b"#"):
            continue
        last = body
    return _DOC_END_RE.match(last) is not None


def _outside_headers(lines: list[bytes], regions: list[tuple[int, int]]) -> list[int]:
    covered: set[int] = set()
    for start, end in regions:
        covered.update(range(start, end + 1))
    found: list[int] = []
    for index, line in enumerate(lines):
        if index in covered:
            continue
        if _OWNER_KEY_RE.match(_line_body(line)):
            found.append(index)
    return found


def _byte_at(body: bytes, index: int) -> bytes:
    return body[index : index + 1]


def _space_indent(body: bytes) -> int | None:
    """Leading space count, or None when a tab mixes into that indent."""
    index = 0
    limit = len(body)
    while index < limit and _byte_at(body, index) == b" ":
        index += 1
    if index < limit and _byte_at(body, index) == b"\t":
        return None
    return index


def _close_double(text: bytes, index: int) -> int | None:
    limit = len(text)
    while index < limit:
        if _byte_at(text, index) == b"\\" and index + 1 < limit:
            index += 2
            continue
        if _byte_at(text, index) == b'"':
            return index + 1
        index += 1
    return None


def _close_single(text: bytes, index: int) -> int | None:
    limit = len(text)
    while index < limit:
        if _byte_at(text, index) == b"'":
            if index + 1 < limit and _byte_at(text, index + 1) == b"'":
                index += 2
                continue
            return index + 1
        index += 1
    return None


def _plain_key_end(text: bytes) -> int | None:
    if not text or not (text[:1].isalpha() or text[:1] == b"_"):
        return None
    index = 1
    while index < len(text) and (text[index : index + 1].isalnum() or _byte_at(text, index) in b"_.-"):
        index += 1
    return index


def _value_offset(text: bytes) -> int | None:
    """Index of the value in a one-line block key, or the length when it is empty."""
    if text[:1] == b'"':
        end = _close_double(text, 1)
    elif text[:1] == b"'":
        end = _close_single(text, 1)
    else:
        end = _plain_key_end(text)
    if end is None:
        return None
    index = end
    limit = len(text)
    while index < limit and _byte_at(text, index) in b" \t":
        index += 1
    if index >= limit or _byte_at(text, index) != b":":
        return None
    index += 1
    while index < limit and _byte_at(text, index) in b" \t":
        index += 1
    return index


def _block_value_index(body: bytes) -> int | None:
    offset = len(body) - len(body.lstrip(b" \t"))
    relative = _value_offset(body[offset:])
    if relative is None:
        return None
    return offset + relative


def _is_sequence_entry(stripped: bytes) -> bool:
    if not stripped.startswith(b"-"):
        return False
    if len(stripped) == 1:
        return True
    return _byte_at(stripped, 1) in b" \t#[{'\"|>&!*"


class _StructCursor:
    """Flow collections, quotes, and block scalars while a mapping is open.

    A column-0 key is a root sibling only when none of those are open.
    ``feed_block`` reads a line that belongs to the mapping. ``consume``
    reads a later line while a flow, quote, or block scalar is still open.
    """

    def __init__(self) -> None:
        self.quote: bytes | None = None
        self.flow: list[bytes] = []
        self.block_floor: int | None = None
        self.expect_node = False
        self.uncertain = False

    def structurally_open(self) -> bool:
        return self.quote is not None or bool(self.flow)

    def feed_block(self, body: bytes) -> bool:
        if self.uncertain:
            return False
        stripped = body.lstrip(b" \t")
        if not stripped or stripped.startswith(b"#"):
            return True
        if _is_sequence_entry(stripped):
            self.expect_node = False
            self._feed_node_at(body, body.find(b"-") + 1)
            return not self.uncertain
        if _TOP_KEY_RE.match(stripped) is not None:
            value_at = _block_value_index(body)
            if value_at is None:
                self.uncertain = True
                return False
            self.expect_node = False
            if value_at >= len(body) or _byte_at(body, value_at) == b"#":
                self.expect_node = True
                return True
            self._feed_node_at(body, value_at)
            return not self.uncertain
        if self.expect_node:
            self.expect_node = False
            self._feed_node_at(body, len(body) - len(stripped))
            return not self.uncertain
        return True

    def consume(self, body: bytes) -> str:
        """Return ``inside``, ``redo``, or ``uncertain``. ``redo`` re-reads this line."""
        if self.uncertain:
            return "uncertain"
        if self.quote is not None or self.flow:
            self._feed_from(body, 0)
            if self.uncertain:
                return "uncertain"
            return "inside"
        if self.block_floor is None:
            return "inside"
        if body.strip() == b"":
            return "inside"
        indent = _space_indent(body)
        if indent is None:
            self.uncertain = True
            return "uncertain"
        if indent > self.block_floor:
            return "inside"
        self.block_floor = None
        return "redo"

    def _feed_node_at(self, body: bytes, index: int) -> None:
        index = self._skip_properties(body, index)
        if self.uncertain:
            return
        if index >= len(body) or _byte_at(body, index) == b"#":
            self.expect_node = True
            return
        ch = _byte_at(body, index)
        if ch in (b'"', b"'"):
            self.quote = ch
            index = self._consume_quote(body, index + 1)
            if self.quote is not None or self.uncertain:
                return
            if self.flow:
                self._feed_from(body, index)
                return
            self._allow_trail(body, index)
            return
        if ch == b"{":
            self.flow.append(b"}")
            self._feed_from(body, index + 1)
            return
        if ch == b"[":
            self.flow.append(b"]")
            self._feed_from(body, index + 1)
            return
        if ch in (b"|", b">"):
            self._try_block_scalar(body, index)
            return
        self._consume_plain(body, index)

    def _skip_properties(self, body: bytes, index: int) -> int:
        limit = len(body)
        while index < limit:
            while index < limit and _byte_at(body, index) in b" \t":
                index += 1
            if index >= limit:
                return index
            ch = _byte_at(body, index)
            if ch in (b"&", b"*"):
                index += 1
                if index >= limit or _byte_at(body, index) in b" \t#":
                    self.uncertain = True
                    return index
                while index < limit and _byte_at(body, index) not in b" \t#[]{}'\"|>&!*":
                    index += 1
                continue
            if ch == b"!":
                index += 1
                if index < limit and _byte_at(body, index) == b"!":
                    index += 1
                if index < limit and _byte_at(body, index) == b"<":
                    end = body.find(b">", index)
                    if end < 0:
                        self.uncertain = True
                        return limit
                    index = end + 1
                    continue
                while index < limit and _byte_at(body, index) not in b" \t#[{'\"|>":
                    index += 1
                continue
            return index
        return index

    def _consume_quote(self, body: bytes, index: int) -> int:
        limit = len(body)
        if self.quote == b'"':
            while index < limit:
                if _byte_at(body, index) == b"\\" and index + 1 < limit:
                    index += 2
                    continue
                if _byte_at(body, index) == b'"':
                    self.quote = None
                    return index + 1
                index += 1
            return index
        while index < limit:
            if _byte_at(body, index) == b"'":
                if index + 1 < limit and _byte_at(body, index + 1) == b"'":
                    index += 2
                    continue
                self.quote = None
                return index + 1
            index += 1
        return index

    def _feed_from(self, body: bytes, index: int) -> None:
        limit = len(body)
        while index < limit and not self.uncertain:
            if self.quote is not None:
                index = self._consume_quote(body, index)
                if self.quote is not None:
                    return
                continue
            if not self.flow:
                self._allow_trail(body, index)
                return
            index = self._flow_step(body, index)

    def _flow_step(self, body: bytes, index: int) -> int:
        limit = len(body)
        while index < limit and _byte_at(body, index) in b" \t":
            index += 1
        if index >= limit:
            return index
        ch = _byte_at(body, index)
        if ch == b"#":
            return limit
        if ch in (b'"', b"'"):
            self.quote = ch
            return index + 1
        if ch == b"{":
            self.flow.append(b"}")
            return index + 1
        if ch == b"[":
            self.flow.append(b"]")
            return index + 1
        if ch in (b"}", b"]"):
            if not self.flow or self.flow[-1] != ch:
                self.uncertain = True
                return limit
            self.flow.pop()
            return index + 1
        if ch in (b",", b":"):
            return index + 1
        index += 1
        while index < limit and _byte_at(body, index) not in b" \t[]{}'\",:":
            index += 1
        return index

    def _allow_trail(self, body: bytes, index: int) -> None:
        limit = len(body)
        while index < limit and _byte_at(body, index) in b" \t":
            index += 1
        if index < limit and _byte_at(body, index) != b"#":
            self.uncertain = True

    def _consume_plain(self, body: bytes, index: int) -> None:
        limit = len(body)
        while index < limit:
            if _byte_at(body, index) == b"#" and index > 0 and _byte_at(body, index - 1) in b" \t":
                return
            index += 1

    def _try_block_scalar(self, body: bytes, index: int) -> None:
        if self.flow or _BLOCK_SCALAR_RE.match(body[index:]) is None:
            self.uncertain = True
            return
        indent = _space_indent(body)
        if indent is None:
            self.uncertain = True
            return
        self.block_floor = indent


def _followed_by_indented(lines: list[bytes], index: int) -> bool:
    """True when an indented line appears before the next column-0 key."""
    look = index + 1
    while look < len(lines):
        look_body = _line_body(lines[look])
        if look_body.strip() == b"":
            look += 1
            continue
        if look_body[:1] in (b" ", b"\t"):
            return True
        if _TOP_KEY_RE.match(look_body) is not None:
            return False
        look += 1
    return False


def _mapping_span(lines: list[bytes], start: int) -> tuple[int, bool, bool]:
    """Return ``(end, interrupted, uncertain)`` for a column-0 mapping.

    Blank lines stay inside the mapping. A later column-0 YAML key ends it,
    including a dotted name such as ``owner.note:`` and a quoted key, unless
    that line is still inside a flow collection or a quoted scalar. A
    column-0 comment or any other non-key column-0 line interrupts it when
    an indented line follows before the next key. Unbalanced flow or quotes
    make the end uncertain.
    """
    cursor = _StructCursor()
    if not cursor.feed_block(_line_body(lines[start])):
        return start, False, True
    end = start
    index = start + 1
    while index < len(lines):
        body = _line_body(lines[index])
        if cursor.structurally_open() or cursor.block_floor is not None:
            kind = cursor.consume(body)
            if kind == "uncertain":
                return end, False, True
            if kind == "redo":
                continue
            end = index
            index += 1
            continue
        if body.strip() == b"":
            index += 1
            continue
        if body[:1] in (b" ", b"\t"):
            if not cursor.feed_block(body):
                return end, False, True
            end = index
            index += 1
            continue
        if _TOP_KEY_RE.match(body) is not None:
            return end, False, False
        if _followed_by_indented(lines, index):
            return end, True, False
        return end, False, False
    if cursor.structurally_open():
        return end, False, True
    return end, False, False


def _yaml_scalar(raw: str) -> str | None:
    if not raw or raw[0] in {">", "|"}:
        return None
    if raw[0] == '"':
        if len(raw) < 2 or raw[-1] != '"':
            return None
        return _unescape_double(raw[1:-1])
    if raw[0] == "'":
        if len(raw) < 2 or raw[-1] != "'":
            return None
        return raw[1:-1].replace("''", "'")
    comment = re.search(r"[ \t]#", raw)
    if comment is not None:
        raw = raw[: comment.start()].rstrip()
    if not raw or raw in {"null", "~", "true", "false"}:
        return None
    return raw


def _section_url(lines: list[bytes], key_index: int, end: int, key_indent: int) -> str | None:
    found: str | None = None
    index = key_index + 1
    while index <= end:
        body = _line_body(lines[index])
        stripped = body.strip()
        if stripped == b"":
            index += 1
            continue
        if body[:1] == b"\t":
            return None
        indent = len(body) - len(body.lstrip(b" "))
        if indent <= key_indent:
            break
        try:
            text = stripped.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if text.startswith("url:"):
            value = _yaml_scalar(text.split(":", 1)[1].strip())
            if value is None or found is not None:
                return None
            found = value
        index += 1
    return found


def _parse_server_urls(lines: list[bytes], start: int, end: int) -> dict[str, str] | None:
    """Server name to url for a block-style mapping, or None if the shape is not one."""
    child_indent: int | None = None
    for index in range(start + 1, end + 1):
        body = _line_body(lines[index])
        if body.strip() == b"":
            continue
        if body[:1] != b" ":
            return None
        child_indent = len(body) - len(body.lstrip(b" "))
        if child_indent <= 0:
            return None
        break
    if child_indent is None:
        return None
    servers: dict[str, str] = {}
    index = start + 1
    while index <= end:
        body = _line_body(lines[index])
        stripped = body.strip()
        if stripped == b"":
            index += 1
            continue
        if body[:1] == b"\t":
            return None
        indent = len(body) - len(body.lstrip(b" "))
        if indent != child_indent:
            index += 1
            continue
        try:
            text = stripped.decode("utf-8")
        except UnicodeDecodeError:
            return None
        if text.startswith("-") or ":" not in text:
            return None
        key, rest = text.split(":", 1)
        if _NAME_RE.fullmatch(key) is None or rest.strip() != "" or key in servers:
            return None
        url = _section_url(lines, index, end, indent)
        if url is None:
            return None
        servers[key] = url
        index += 1
    if not servers:
        return None
    return servers


def _ambiguous_region_end(lines: list[bytes], start: int) -> tuple[int, bool]:
    """Inclusive end of an unresolved span, and whether that end is uncertain.

    Stops before the next column-0 key that is not inside a flow collection
    or a quoted scalar. A key inside those continuations stays in the span.
    """
    cursor = _StructCursor()
    if not cursor.feed_block(_line_body(lines[start])):
        return start, True
    end = start
    index = start + 1
    while index < len(lines):
        body = _line_body(lines[index])
        if cursor.structurally_open() or cursor.block_floor is not None:
            kind = cursor.consume(body)
            if kind == "uncertain":
                return end, True
            if kind == "redo":
                continue
            end = index
            index += 1
            continue
        if body.strip() == b"":
            end = index
            index += 1
            continue
        if body[:1] in (b" ", b"\t"):
            if not cursor.feed_block(body):
                return end, True
            end = index
            index += 1
            continue
        if _TOP_KEY_RE.match(body) is not None:
            return index - 1, False
        if not cursor.feed_block(body):
            return end, True
        end = index
        index += 1
    if cursor.structurally_open():
        return end, True
    if not lines:
        return start, False
    return len(lines) - 1, False


def _child_indent(lines: list[bytes], start: int, end: int) -> int | None:
    for index in range(start + 1, end + 1):
        body = _line_body(lines[index])
        stripped = body.strip()
        if not stripped or stripped.startswith(b"#"):
            continue
        if body[:1] != b" ":
            return None
        indent = len(body) - len(body.lstrip(b" "))
        if indent <= 0:
            return None
        return indent
    return None


def _nested_url_value(body: bytes, child_indent: int) -> str | None:
    """Parsed ``url:`` scalar nested under a server entry, ignoring comments."""
    if body[:1] == b"\t":
        return None
    stripped = body.strip()
    if not stripped or stripped.startswith(b"#"):
        return None
    indent = len(body) - len(body.lstrip(b" "))
    if indent <= child_indent:
        return None
    try:
        text = stripped.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not text.startswith("url:"):
        return None
    return _yaml_scalar(text.split(":", 1)[1].strip())


def _host_is_managed(url: str) -> bool:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    folded = host.casefold().rstrip(".")
    return any(folded == name or folded.endswith("." + name) for name in _MANAGED_HOSTS)


def _references_managed_endpoint(lines: list[bytes], start: int, end: int) -> bool:
    """True when a server entry's parsed ``url:`` host is a shipped research host.

    Comment lines, text inside flow collections or quotes, sibling keys, and
    any other text are ignored. A missing or unreadable endpoint is not a hit.
    """
    child = _child_indent(lines, start, end)
    if child is None:
        return False
    cursor = _StructCursor()
    if not cursor.feed_block(_line_body(lines[start])):
        return False
    index = start + 1
    while index <= end:
        body = _line_body(lines[index])
        if cursor.structurally_open() or cursor.block_floor is not None:
            kind = cursor.consume(body)
            if kind == "uncertain":
                return False
            if kind == "redo":
                continue
            index += 1
            continue
        value = _nested_url_value(body, child)
        if value is not None and _host_is_managed(value):
            return True
        if body.strip() and not cursor.feed_block(body):
            return False
        index += 1
    return False


def _inspect_mcp_block(lines: list[bytes], start: int) -> tuple[int, int, str, dict[str, str] | None]:
    """Return ``(start, end, kind, urls)``.

    ``kind`` is ``empty`` (no children), ``map`` (server urls), ``owner``,
    ``uncertain``, or ``ambiguous``. An interrupted mapping whose parsed
    server url points at a shipped research host is ``ambiguous`` and is not
    deleted. An open flow or quote that never closes is ``uncertain`` and is
    not deleted. Any other interruption is ``owner``.
    """
    body = _line_body(lines[start])
    end, interrupted, uncertain = _mapping_span(lines, start)
    if _OWNER_KEY_RE.match(body) is None:
        return start, end, "owner", None
    if uncertain:
        return start, end, "uncertain", None
    if interrupted:
        region_end, region_uncertain = _ambiguous_region_end(lines, start)
        if region_uncertain:
            return start, end, "uncertain", None
        if _references_managed_endpoint(lines, start, region_end):
            return start, region_end, "ambiguous", None
        return start, end, "owner", None
    bare_or_empty = _EMPTY_VALUE_RE.match(body) is not None or _BLOCK_HEADER_RE.match(body) is not None
    if end == start and bare_or_empty:
        return start, start, "empty", None
    if _BLOCK_HEADER_RE.match(body) is None:
        return start, end, "owner", None
    urls = _parse_server_urls(lines, start, end)
    if urls is None:
        return start, end, "owner", None
    return start, end, "map", urls


def _is_stale_map(urls: dict[str, str], shipped: dict[str, str]) -> bool:
    """True when every name is a shipped server and each url equals the shipped url.

    A subset matches. An extra name or a different url does not. Nested keys
    under those servers are ignored by the caller.
    """
    if not urls or not shipped or not set(urls).issubset(shipped):
        return False
    return all(urls[name] == shipped[name] for name in urls)


def _classify_outside(
    lines: list[bytes],
    headers: list[int],
    shipped: dict[str, str] | None,
) -> tuple[list[tuple[int, int]], list[tuple[int, int]], list[tuple[int, int]]]:
    """Split outside headers into owner, stale, and empty spans."""
    owners: list[tuple[int, int]] = []
    stales: list[tuple[int, int]] = []
    empties: list[tuple[int, int]] = []
    for index in headers:
        start, end, kind, urls = _inspect_mcp_block(lines, index)
        if kind == "empty":
            empties.append((start, end))
        elif kind == "map" and shipped is not None and urls is not None and _is_stale_map(urls, shipped):
            stales.append((start, end))
        else:
            owners.append((start, end))
    return owners, stales, empties


def _file_newline(data: bytes) -> bytes:
    """Newline convention already used by ``data``. CRLF wins when present."""
    if b"\r\n" in data:
        return b"\r\n"
    return b"\n"


def _block_bytes(servers: list[dict[str, Any]], env: Mapping[str, str], data: bytes) -> bytes:
    """Managed block encoded with the file's newline convention."""
    raw = render_block(servers, env).encode("utf-8")
    newline = _file_newline(data)
    if newline == b"\r\n":
        raw = raw.replace(b"\n", b"\r\n")
    return raw


def _join(
    lines: list[bytes],
    edits: list[tuple[int, int, bytes | None]],
    append: bytes | None,
    newline: bytes = b"\n",
) -> bytes:
    """Apply inclusive line edits. ``append`` is used only when ``edits`` is empty."""
    if not edits:
        out = bytearray()
        for line in lines:
            out += line
        if append:
            if out and not out.endswith(b"\n"):
                out += newline
            out += append
        return bytes(out)
    out = bytearray()
    index = 0
    for start, end, block in sorted(edits):
        if start < index or end < start or end >= len(lines):
            raise OSError(errno.EINVAL, "managed block spans overlap")
        while index < start:
            out += lines[index]
            index += 1
        if block:
            out += block
        index = end + 1
    while index < len(lines):
        out += lines[index]
        index += 1
    return bytes(out)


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
    after the replace.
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
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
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
    """YAML mapping for the managed block, including the marker lines.

    ``resources`` and ``prompts`` sit under ``tools``, beside ``include``.
    Hermes reads those two flags there and defaults both to on.
    """
    lines = [BEGIN_MARK, "mcp_servers:"]
    for server in servers:
        name = server["name"]
        lines.append(f"  {name}:")
        lines.append(f"    url: {_double_quote(server['url'])}")
        lines.append("    tools:")
        lines.append(f"      include: {_flow(server['tools']['include'])}")
        lines.append("      resources: false")
        lines.append("      prompts: false")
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


def _warn_skip(reason: str, stdout: str) -> int:
    _stderr(f"[hermes-research-mcp] warning: {reason}")
    _stdout(stdout)
    return 0


def _refuse_file(reason: str) -> int:
    _stderr(f"[hermes-research-mcp] warning: {reason}")
    return 1


def _refuse_ambiguous() -> int:
    """Refuse start. An unclear span whose server url is managed must not stay active."""
    _stderr(
        "[hermes-research-mcp] refuse: ambiguous mcp_servers layout references a managed "
        "research server; leaving config.yaml unchanged"
    )
    return 1


def _refuse_coexist() -> int:
    """Refuse start. A duplicate key would keep whichever ``mcp_servers`` mapping YAML loads last."""
    _stderr(
        "[hermes-research-mcp] refuse: owner mcp_servers and a managed research-mcp block "
        "both exist; leaving both unchanged for repair"
    )
    return 1


def _unbalanced() -> int:
    """Refuse start. A missing or duplicate marker can leave a stale allowlist active."""
    reason = "managed research-mcp markers are unbalanced; leaving config.yaml unchanged"
    _stderr(f"[hermes-research-mcp] refuse: {reason}")
    return 1


def _shape_refusal(is_link: bool, data: bytes) -> int | None:
    """Refuse a write that would touch a symlink, a BOM, or a document-end marker."""
    if is_link:
        return _refuse_file("config.yaml is a symlink; refusing to write")
    if data.startswith(_BOM):
        return _refuse_file("config.yaml starts with a UTF-8 BOM; refusing to write")
    if _ends_with_document_marker(data):
        return _refuse_file("config.yaml ends with a YAML document-end marker; refusing to write")
    return None


def _definition_error(exc: ValueError) -> int:
    reason = str(exc)
    if reason == "missing":
        _stderr("[hermes-research-mcp] refuse: definition file is missing")
    else:
        _stderr(f"[hermes-research-mcp] refuse: definition file is malformed ({reason})")
    return 1


def _commit(path: Path, data: bytes, new: bytes, info: os.stat_result) -> None:
    if new != data:
        atomic_write(path, new, info)


def _marked_edits(regions: list[tuple[int, int]], block: bytes | None) -> list[tuple[int, int, bytes | None]]:
    if not regions:
        return []
    edits: list[tuple[int, int, bytes | None]] = [(regions[0][0], regions[0][1], block)]
    edits.extend((start, end, None) for start, end in regions[1:])
    return edits


def _write_off(
    path: Path,
    data: bytes,
    info: os.stat_result,
    lines: list[bytes],
    regions: list[tuple[int, int]],
    owners: list[tuple[int, int]],
    stales: list[tuple[int, int]],
) -> int:
    if not regions and not stales:
        if owners:
            return _warn_skip(_OWNER_REASON, _OWNER_STDOUT)
        _stdout("[hermes-research-mcp] off")
        return 0
    edits = _marked_edits(regions, None)
    edits.extend((start, end, None) for start, end in stales)
    _commit(path, data, _join(lines, edits, None, _file_newline(data)), info)
    if stales:
        _stderr(f"[hermes-research-mcp] warning: {_STALE_REASON}; removing it")
    elif owners:
        _stderr(
            "[hermes-research-mcp] warning: owner mcp_servers key left in place; "
            "removed the managed block only"
        )
    _stdout("[hermes-research-mcp] off: removed")
    return 0


def _write_on(
    path: Path,
    data: bytes,
    info: os.stat_result,
    lines: list[bytes],
    regions: list[tuple[int, int]],
    stales: list[tuple[int, int]],
    empties: list[tuple[int, int]],
    block: bytes,
    count: int,
) -> int:
    targets = [*stales, *empties]
    newline = _file_newline(data)
    if regions:
        edits = _marked_edits(regions, block)
        edits.extend((start, end, None) for start, end in targets)
        new = _join(lines, edits, None, newline)
    elif targets:
        edits = [(targets[0][0], targets[0][1], block)]
        edits.extend((start, end, None) for start, end in targets[1:])
        new = _join(lines, edits, None, newline)
    else:
        new = _join(lines, [], block, newline)
    _commit(path, data, new, info)
    if stales:
        _stderr(f"[hermes-research-mcp] warning: {_STALE_REASON}; replacing it")
    _stdout(f"[hermes-research-mcp] on: {count} servers")
    return 0


def _edit(path: Path, definition_path: Path, mode: str, header_env: Mapping[str, str]) -> int:
    try:
        listed = os.lstat(path)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise
        if mode == "off":
            _stdout("[hermes-research-mcp] off")
            return 0
        return _warn_skip(
            "config.yaml is missing; research MCP stays off",
            "[hermes-research-mcp] skip: config.yaml missing",
        )
    is_link = stat.S_ISLNK(listed.st_mode)
    info: os.stat_result | None
    if is_link:
        try:
            data = path.read_bytes()
        except OSError:
            return _refuse_file("config.yaml is a symlink; refusing to write")
        info = None
    elif not stat.S_ISREG(listed.st_mode):
        raise OSError(errno.EINVAL, "config.yaml is not a regular file")
    else:
        try:
            data, info = _read_regular(path)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                return _refuse_file("config.yaml is a symlink; refusing to write")
            raise
    lines, regions = _scan(data)
    if regions is None:
        refused = _shape_refusal(is_link, data)
        if refused is not None:
            return refused
        return _unbalanced()
    headers = _outside_headers(lines, regions)
    inspected = [_inspect_mcp_block(lines, index) for index in headers]
    if any(item[2] == "uncertain" for item in inspected):
        return _warn_skip(
            "mcp_servers boundary is uncertain; leaving config.yaml unchanged",
            _OWNER_STDOUT,
        )
    if any(item[2] == "ambiguous" for item in inspected):
        return _refuse_ambiguous()
    needs_definition = mode == "on" or any(item[2] == "map" for item in inspected)
    servers: list[dict[str, Any]] | None = None
    shipped: dict[str, str] | None = None
    if needs_definition:
        try:
            servers = _load_definition(definition_path)
        except ValueError as exc:
            if mode == "on":
                refused = _shape_refusal(is_link, data)
                if refused is not None:
                    return refused
                return _definition_error(exc)
            _stderr(
                "[hermes-research-mcp] warning: definition file is unreadable; "
                "unmarked mcp_servers left unchanged"
            )
        else:
            shipped = {server["name"]: server["url"] for server in servers}
    owners, stales, empties = _classify_outside(lines, headers, shipped)
    if mode == "off":
        if not regions and not stales:
            if owners:
                return _warn_skip(_OWNER_REASON, _OWNER_STDOUT)
            _stdout("[hermes-research-mcp] off")
            return 0
        refused = _shape_refusal(is_link, data)
        if refused is not None:
            return refused
        if info is None:
            return _refuse_file("config.yaml is a symlink; refusing to write")
        return _write_off(path, data, info, lines, regions, owners, stales)
    if owners and regions:
        return _refuse_coexist()
    if owners:
        return _warn_skip(_OWNER_REASON, _OWNER_STDOUT)
    refused = _shape_refusal(is_link, data)
    if refused is not None:
        return refused
    if servers is None or info is None:
        if info is None:
            return _refuse_file("config.yaml is a symlink; refusing to write")
        return _definition_error(ValueError("missing"))
    block = _block_bytes(servers, header_env, data)
    return _write_on(path, data, info, lines, regions, stales, empties, block, len(servers))


def apply(home: Path, definition: Path | None = None) -> int:
    """Apply the managed block under ``home``.

    ``definition`` defaults to ``/opt/jarvise/research-mcp.json``. Tests pass
    an explicit path. The process environment cannot point this elsewhere.
    """
    definition_path = DEFAULT_DEFINITION if definition is None else definition
    try:
        file_env = _home_dotenv(home)
        mode, unknown = _parse_mode(_mode_raw(file_env))
        if unknown:
            _stderr("[hermes-research-mcp] warning: HERMES_RESEARCH_MCP must be on or off; treating as off")
        return _edit(home / "config.yaml", definition_path, mode, _header_env(file_env))
    except OSError as exc:
        detail = exc.strerror or "os error"
        _stderr(f"[hermes-research-mcp] refuse: could not update config.yaml ({detail})")
        return 1


def main() -> int:
    return apply(_home())


if __name__ == "__main__":
    raise SystemExit(main())
