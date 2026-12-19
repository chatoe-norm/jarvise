#!/usr/bin/env python3
"""Validate Hermes platform_toolsets and migrate the context-MCP blocks.

``HERMES_CONTEXT_MCP=1`` copies marker-bounded regions out of the template
into an existing ``config.yaml``, then validates. Prefers ``yaml.safe_load``
when PyYAML is installed (CI / local tests). Without PyYAML (pinned Hermes
image), a fail-closed structural parser handles only column-0
``platform_toolsets`` with direct ``api_server`` / ``cli`` children. Quoted
keys, merges, anchors/aliases, and missing managed keys refuse start. Nested
``api_server`` under another key cannot mask the direct unsafe list. That
validation does not run when the flag is off.

Any other flag value removes paired managed marker regions and leaves every
other byte untouched. It does not parse or validate owner YAML. Flag-off
splits records only on CR, LF, and CRLF, and reads, compares, backs up, and
writes the raw file bytes. A leading UTF-8 BOM is kept. Bytes that are not
UTF-8 are not ``config_unreadable``. A marker counts only as an exact
column-zero line whose slot is ``api_server``, ``cli``, or ``mcp_servers``.
Any other slot text is owner bytes. An indented copy is not a marker. A
column-zero copy of one of those three slots inside an owner scalar cannot
be told apart without parsing, so it counts as a marker. Flag-on still uses
the scalar scan and does not treat that line as a marker when the scan can
see it.

The unchanged check and the backup use the raw file bytes. Parsing on the
flag-on path sees LF only, and a leading UTF-8 BOM is dropped from that
parse view. The raw bytes, including the BOM, stay for the unchanged check,
the backup, and write-back. A write keeps each surviving line's own ending
from the raw bytes. Inserted lines use the ending of the preceding surviving
line, or the file's dominant ending when that line has none.

Flag off, with no column-zero managed marker, or with marker lines that do
not pair (open without close, close without open, nested, a close slot that
is not the open slot, or a duplicate open): log ``config_parse_skipped`` and
exit 0 without writing. The log is that fixed code and does not include
config text. When the lines pair, remove those regions. If that write fails
before the replace, exit non-zero with ``rollback_uncommitted`` and do not
replace the file. A directory fsync failure after the replace has succeeded
is logged as ``config_dir_fsync_failed``; the new file and the backup stay,
and the exit is 0. ``--check`` with the flag off does not validate and does
not write. ``--seed`` is unchanged.

Every mode, including flag-off and ``--check``, opens ``config.yaml`` with
``O_NOFOLLOW`` and refuses a symlink, a non-regular file, or an open error.
The fstat of that descriptor is the baseline for the unchanged check.

``--seed`` creates the file only when ``lstat`` reports it absent, using
``O_CREAT|O_EXCL|O_NOFOLLOW``. An existing FIFO, symlink, directory, or
socket is refused and is never opened for reading.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ALLOWED_TOOLSETS = frozenset({"web"})
# api_server may stay {web} (already-seeded configs) or add the context MCP toolset.
# cli may stay {web} or add no_mcp, the Hermes sentinel that keeps an enabled MCP
# server off a platform list that did not name it.
CONTEXT_TOOLSET = "mcp-jarvise-context"
_PLATFORM_ALLOWED = {
    "api_server": frozenset({"web", CONTEXT_TOOLSET}),
    "cli": frozenset({"web", "no_mcp"}),
}
MANAGED_KEYS = ("api_server", "cli")
_MANAGED_SLOTS = ("api_server", "cli", "mcp_servers")
_ALLOWED_MCP_TOOLS = frozenset(
    {
        "universe_active",
        "market_snapshot",
        "market_safety_state",
        "derivatives_context",
        "macro_context",
        "session_clock_info",
        "external_macro_snapshot",
        "recent_digests",
        "scan_snapshot",
        "quick_book",
        "journal_summary",
    }
)
_MCP_URL = "http://jarvise-context-mcp:8095/mcp"
_MCP_AUTH = "Bearer ${JARVISE_CONTEXT_MCP_TOKEN}"
# Column zero only. An indented copy is owner text, not a managed region.
_OPEN_RE = re.compile(r"^# >>> jarvise-context-mcp \(managed\) (?P<slot>[a-z_]+) >>>[ \t]*$")
_CLOSE_RE = re.compile(r"^# <<< jarvise-context-mcp \(managed\) (?P<slot>[a-z_]+) <<<[ \t]*$")
_MCP_ROOT_LINE = re.compile(r"^mcp_servers:[ \t]*$")
_PARSE_SKIP_CODE = "config_parse_skipped"
_ROLLBACK_UNCOMMITTED = "rollback_uncommitted"
_DIR_FSYNC_FAILED = "config_dir_fsync_failed"
_UTF8_BOM = b"\xef\xbb\xbf"
# Flag-off only. Flag-on keeps ``_OPEN_RE`` / ``_CLOSE_RE`` (any ``[a-z_]+`` slot).
_MANAGED_SLOT_BYTES = b"|".join(re.escape(slot.encode("ascii")) for slot in _MANAGED_SLOTS)
_OPEN_RE_BYTES = re.compile(
    rb"^# >>> jarvise-context-mcp \(managed\) (?P<slot>" + _MANAGED_SLOT_BYTES + rb") >>>[ \t]*$"
)
_CLOSE_RE_BYTES = re.compile(
    rb"^# <<< jarvise-context-mcp \(managed\) (?P<slot>" + _MANAGED_SLOT_BYTES + rb") <<<[ \t]*$"
)

_HAS_YAML = False
try:
    import yaml

    _HAS_YAML = True
except ImportError:
    yaml = None  # type: ignore[assignment]


def _toolset_names_ok(key: str, names: set[str]) -> bool:
    allowed = _PLATFORM_ALLOWED.get(key)
    if allowed is None:
        return False
    return ALLOWED_TOOLSETS <= names and names <= allowed


def _as_list(value: Any) -> list[Any] | None:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    return None


def _platform_reason(code: str, key: str) -> str:
    """Reason code plus a known platform name. Never includes a config value."""
    if key in MANAGED_KEYS:
        return f"{code}:{key}"
    return code


def _require_toolsets(platform: dict[str, Any]) -> tuple[dict[str, list[Any]], bool]:
    """Return cleaned managed lists and whether skills was stripped."""
    changed = False
    cleaned_map: dict[str, list[Any]] = {}
    for key in MANAGED_KEYS:
        if key not in platform:
            raise ValueError(f"missing_toolset:{key}")
        items = _as_list(platform.get(key))
        if items is None:
            raise ValueError(f"toolset_not_list:{key}")
        cleaned = [x for x in items if x != "skills"]
        if cleaned != items:
            changed = True
        names = {str(x) for x in cleaned}
        if not _toolset_names_ok(key, names):
            raise ValueError(_platform_reason("unsafe_toolset", key))
        cleaned_map[key] = cleaned
        platform[key] = cleaned
    return cleaned_map, changed


def _strip_validate_mapping(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    platform = data.get("platform_toolsets")
    if platform is None:
        raise ValueError("missing_platform_toolsets")
    if not isinstance(platform, dict):
        raise ValueError("platform_toolsets_not_mapping")
    _cleaned, changed = _require_toolsets(platform)
    return data, changed


def _parse_flow_list(raw: str) -> list[str] | None:
    inner = raw.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        return None
    body = inner[1:-1].strip()
    if not body:
        return []
    return [part.strip().strip("'\"") for part in body.split(",") if part.strip()]


def _quoted_key_name(line: str) -> str | None:
    """Plain quoted key on this line, or None. Escapes are not decoded."""
    match = re.match(r"""^[ \t]*(["'])([^"'\\\n]*)\1[ \t]*:""", line)
    if match is None:
        return None
    return match.group(2)


def _quoted_mcp_plain_line(line: str) -> bool:
    """Column-zero quoted key that decodes to ``mcp_servers``.

    Inline and block values both count. A decode failure on a column-zero
    quoted key is ``mcp_key_undecodable``. Other quoted keys stay the caller's
    problem.
    """
    indent = len(line) - len(line.lstrip(" "))
    content = line[indent:]
    if indent != 0 or content[:1] not in {'"', "'"}:
        return False
    quote = content[0]
    try:
        body, after = _read_quoted(content, quote)
        name = _decode_double_quoted(body) if quote == '"' else _decode_single_quoted(body)
    except ValueError:
        raise ValueError("mcp_key_undecodable") from None
    after = after.lstrip(" ")
    if not after.startswith(":"):
        return False
    return name == _MCP_KEY


def _reject_unsupported_syntax(text: str) -> None:
    """Fail closed on YAML features the structural parser does not understand."""
    # Quoted keys at any indentation (S1: nested "api_server" must not bypass).
    # A column-zero quoted/escaped ``mcp_servers`` key is the real key: the
    # pre-scan already applied the managed-marker rule to it. Lines inside a
    # block or quoted scalar are owner text, not keys.
    hidden = _scalar_content_indexes(text)
    for index, line in enumerate(text.splitlines()):
        if index in hidden:
            continue
        # A quoted ``mcp_servers`` key is not a platform_toolsets override.
        # Column zero is handled by the root-key check; indented copies are ignored.
        if _quoted_key_name(line) == _MCP_KEY:
            continue
        if re.match(r"^[ \t]*[\"'][^\"'\n]+[\"'][ \t]*:", line):
            raise ValueError("quoted_key_unsupported")
    # Anchors / aliases (not inside comments). A managed close-marker comment
    # contains "<<<"; that is not a YAML merge.
    for index, line in enumerate(text.splitlines()):
        if index in hidden or line.lstrip().startswith("#"):
            continue
        stripped = line.split("#", 1)[0]
        if "<<" in stripped:
            raise ValueError("merge_unsupported")
        if re.search(r"(^|[\s\[\{,])&[A-Za-z0-9_-]+", stripped):
            raise ValueError("anchor_unsupported")
        if re.search(r"(^|[\s\[\{,])\*[A-Za-z0-9_-]+", stripped):
            raise ValueError("alias_unsupported")
        # Explicit keys (? key / following :) anywhere — including after the
        # first platform_toolsets block (T4). Tags likewise.
        code = stripped.rstrip()
        if not code:
            continue
        if re.match(r"^[ \t]*\?", code):
            # ``? mcp_servers`` is an mcp spelling, not a platform_toolsets override.
            if re.match(r"^[ \t]*\?\s+mcp_servers\b", code):
                continue
            raise ValueError("explicit_key_unsupported")
        if re.match(r"^[ \t]*:[ \t]", code) or re.match(r"^[ \t]*:$", code):
            raise ValueError("explicit_key_unsupported")
        # Tags: !!str, !foo, !<tag:yaml.org,...>, and leading ! on a key line (U4).
        if (
            re.match(r"^[ \t]*!", code)
            or "!!" in code
            or "!<" in code
            or re.search(r"(^|[\s,\[\{])![A-Za-z_]", code)
        ):
            raise ValueError("tag_unsupported")


_DIRECT_KEY = re.compile(r"^(\s+)([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$")
_DIRECT_BAD_KEY = re.compile(r"^(\s+)([\"'].+)$")


def _strip_unquoted_inline_comment(text: str) -> str:
    """Drop an unquoted trailing ``#...`` comment from a value fragment (W3)."""
    in_single = False
    in_double = False
    for i, ch in enumerate(text):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return text[:i].rstrip()
    return text.rstrip()


def _platform_toolsets_root_rest(line: str) -> str:
    """Return the value text after ``platform_toolsets:`` on the root line."""
    match = re.match(r"^platform_toolsets\s*:(.*)$", line.rstrip("\r\n"))
    if match is None:
        return ""
    return match.group(1).strip()


def _reject_non_mapping_platform_root(line: str) -> None:
    """Root value must be an empty block-mapping introducer (V3/W3).

    Comment-only text after the colon is allowed; any real scalar is not.
    """
    rest = _strip_unquoted_inline_comment(_platform_toolsets_root_rest(line)).strip()
    if rest:
        raise ValueError("platform_toolsets_not_mapping")


def _managed_child_flow_or_block(key: str, rest: str) -> list[str] | None:
    """Whitelist managed-child values: flow list or empty block-list introducer (W2).

    Returns the flow-list items, or None when dash items must follow.
    Every other nonempty value (``|2``, ``>2-``, plain scalars, …) fails closed.
    """
    cleaned = _strip_unquoted_inline_comment(rest).strip()
    if not cleaned:
        return None
    flow = _parse_flow_list(cleaned)
    if flow is not None:
        return flow
    raise ValueError(f"toolset_not_list:{key}")


def _structural_strip_and_validate(text: str) -> tuple[str, bool]:
    """Fail-closed structural pass when PyYAML is unavailable (Hermes image)."""
    _reject_unsupported_syntax(text)
    lines = text.splitlines(keepends=True)

    starts = [i for i, line in enumerate(lines) if re.match(r"^platform_toolsets\s*:", line)]
    if not starts:
        raise ValueError("missing_platform_toolsets")
    if len(starts) > 1:
        raise ValueError("duplicate_platform_toolsets")
    start = starts[0]
    _reject_non_mapping_platform_root(lines[start])

    end = len(lines)
    for j in range(start + 1, len(lines)):
        if (
            lines[j].strip()
            and not lines[j].startswith((" ", "\t"))
            and not lines[j].lstrip().startswith("#")
        ):
            end = j
            break

    # First non-comment child indent under platform_toolsets defines the direct level.
    direct_indent: int | None = None
    for j in range(start + 1, end):
        if not lines[j].strip() or lines[j].lstrip().startswith("#"):
            continue
        direct_indent = len(lines[j]) - len(lines[j].lstrip(" "))
        break
    if direct_indent is None:
        raise ValueError("empty_platform_toolsets")

    key_info: dict[str, dict[str, Any]] = {}
    i = start + 1
    while i < end:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        # Nested mappings deeper than direct children are ignored for managed keys
        # (they cannot replace column-direct api_server/cli).
        if indent > direct_indent:
            i += 1
            continue
        if indent < direct_indent:
            break
        # Refuse quoted / explicit unsupported key forms at the managed indent (S1).
        if _DIRECT_BAD_KEY.match(line):
            raise ValueError("quoted_key_unsupported")
        m = _DIRECT_KEY.match(line)
        if not m:
            raise ValueError("unsupported_platform_toolsets_entry")
        key, rest = m.group(2), m.group(3).strip()
        if key not in MANAGED_KEYS:
            # Non-managed direct children (e.g. owner notes) are not silently
            # treated as toolset overrides — refuse ambiguous siblings.
            raise ValueError("unsupported_toolset_key")
        if key in key_info:
            raise ValueError(f"duplicate_toolset:{key}")
        flow = _managed_child_flow_or_block(key, rest)
        if flow is not None:
            key_info[key] = {
                "mode": "flow",
                "index": i,
                "indent": m.group(1),
                "items": flow,
                "item_indexes": [],
            }
            i += 1
            continue
        items: list[str] = []
        item_indexes: list[int] = []
        k = i + 1
        while k < end:
            item_line = lines[k]
            if not item_line.strip() or item_line.lstrip().startswith("#"):
                k += 1
                continue
            im = re.match(r"^(\s+)-\s+(\S+)\s*(#.*)?$", item_line)
            if not im or len(im.group(1)) <= indent:
                break
            items.append(im.group(2))
            item_indexes.append(k)
            k += 1
        key_info[key] = {
            "mode": "block",
            "index": i,
            "indent": m.group(1),
            "items": items,
            "item_indexes": item_indexes,
        }
        i = k

    for key in MANAGED_KEYS:
        if key not in key_info:
            raise ValueError(f"missing_toolset:{key}")
        items = list(key_info[key]["items"])
        cleaned = [x for x in items if x != "skills"]
        names = set(cleaned)
        if not _toolset_names_ok(key, names):
            raise ValueError(_platform_reason("unsafe_toolset", key))
        key_info[key]["cleaned"] = cleaned
        key_info[key]["changed"] = cleaned != items

    if not any(key_info[k]["changed"] for k in MANAGED_KEYS):
        return text, False

    # Collect deletion/rewrite ops by descending source offsets (R3).
    ops: list[tuple[int, str, dict[str, Any]]] = []
    for key in MANAGED_KEYS:
        info = key_info[key]
        if not info["changed"]:
            continue
        ops.append((info["index"], key, info))
    ops.sort(key=lambda t: t[0], reverse=True)

    out_lines = list(lines)
    for _idx, _key, info in ops:
        cleaned: list[str] = info["cleaned"]
        if info["mode"] == "flow":
            rendered = ", ".join(cleaned)
            out_lines[info["index"]] = f"{info['indent']}{_key}: [{rendered}]\n"
        else:
            drop = {
                line_i
                for line_i, val in zip(info["item_indexes"], info["items"], strict=True)
                if val == "skills"
            }
            for line_i in sorted(drop, reverse=True):
                del out_lines[line_i]

    out = "".join(out_lines)
    # Re-validate before returning (refuse to write a broken rewrite).
    again, changed_again = _structural_strip_and_validate_nocheck(out)
    if changed_again:
        raise ValueError("rewrite_still_dirty")
    # Ensure both keys are still an allowed set that contains web.
    _ = again
    return out, True


def _structural_strip_and_validate_nocheck(text: str) -> tuple[str, bool]:
    """Second-pass validate that does not rewrite (detect residual skills)."""
    _reject_unsupported_syntax(text)
    lines = text.splitlines(keepends=True)
    starts = [i for i, line in enumerate(lines) if re.match(r"^platform_toolsets\s*:", line)]
    if not starts:
        raise ValueError("missing_platform_toolsets")
    start = starts[0]
    _reject_non_mapping_platform_root(lines[start])
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if (
            lines[j].strip()
            and not lines[j].startswith((" ", "\t"))
            and not lines[j].lstrip().startswith("#")
        ):
            end = j
            break
    direct_indent: int | None = None
    for j in range(start + 1, end):
        if not lines[j].strip() or lines[j].lstrip().startswith("#"):
            continue
        direct_indent = len(lines[j]) - len(lines[j].lstrip(" "))
        break
    if direct_indent is None:
        raise ValueError("empty_platform_toolsets")
    found: dict[str, list[str]] = {}
    i = start + 1
    while i < end:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent > direct_indent:
            i += 1
            continue
        if indent < direct_indent:
            break
        if _DIRECT_BAD_KEY.match(line):
            raise ValueError("quoted_key_unsupported")
        m = _DIRECT_KEY.match(line)
        if not m:
            raise ValueError("unsupported_platform_toolsets_entry")
        key, rest = m.group(2), m.group(3).strip()
        if key not in MANAGED_KEYS:
            raise ValueError("unsupported_toolset_key")
        if key in found:
            raise ValueError(f"duplicate_toolset:{key}")
        flow = _managed_child_flow_or_block(key, rest)
        if flow is not None:
            found[key] = flow
            i += 1
            continue
        items = []
        k = i + 1
        while k < end:
            item_line = lines[k]
            if not item_line.strip() or item_line.lstrip().startswith("#"):
                k += 1
                continue
            im = re.match(r"^(\s+)-\s+(\S+)\s*(#.*)?$", item_line)
            if not im or len(im.group(1)) <= indent:
                break
            items.append(im.group(2))
            k += 1
        found[key] = items
        i = k
    for key in MANAGED_KEYS:
        if key not in found:
            raise ValueError(f"missing_toolset:{key}")
        names = {str(x) for x in found[key] if x != "skills"}
        if "skills" in found[key]:
            return text, True
        if not _toolset_names_ok(key, names):
            raise ValueError(_platform_reason("unsafe_toolset", key))
    return text, False


@dataclass(frozen=True)
class _Region:
    slot: str
    open_index: int
    close_index: int
    interior: str


@dataclass(frozen=True)
class _ToolsetSite:
    form: str
    web_index: int | None
    items: tuple[str, ...]
    indent: str


def context_mcp_enabled(raw: str | None = None) -> bool:
    """True only when the flag is exactly ``1`` (no trim; ``" 1 "`` is off)."""
    if raw is None:
        raw = os.environ.get("HERMES_CONTEXT_MCP", "")
    return raw == "1"


def _emit(kind: str, code: str) -> None:
    print(f"[hermes-config] {kind}: {code}", file=sys.stderr)


def _scalar_content_indexes(text: str) -> set[int]:
    """Line indexes that sit inside a block or quoted scalar.

    Marker comments on those lines are scalar text, not managed regions.
    A tab indent inside a scalar, or a quote that never closes, is
    ``ambiguous_scalar``: the bounds are not known.
    """
    lines = text.splitlines()
    hidden: set[int] = set()
    index = 0
    block_min: int | None = None
    detect_block = False
    open_quote: str | None = None
    while index < len(lines):
        line = lines[index]
        if detect_block or block_min is not None:
            if not line.strip():
                hidden.add(index)
                index += 1
                continue
            indent = len(line) - len(line.lstrip(" "))
            if "\t" in line[: len(line) - len(line.lstrip(" \t"))]:
                raise ValueError("ambiguous_scalar")
            if detect_block and block_min is None:
                if indent == 0:
                    detect_block = False
                else:
                    block_min = indent
                    detect_block = False
                    hidden.add(index)
                    index += 1
                    continue
            if block_min is not None and indent >= block_min:
                hidden.add(index)
                index += 1
                continue
            block_min = None
            detect_block = False
        if open_quote is not None:
            hidden.add(index)
            open_quote, _tail = _quote_closes(line, open_quote)
            index += 1
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        open_quote, block_min, detect_block = _inspect_mcp_line(line, index, [])
        index += 1
    if open_quote is not None:
        raise ValueError("ambiguous_scalar")
    return hidden


def _parse_regions(text: str) -> list[_Region]:
    """Pair column-zero managed marker lines.

    A column-zero marker inside a block scalar is impossible in valid YAML:
    block-scalar bodies are indented, so an indented example is never a
    marker and this does not use block-indent to decide. A multi-line quoted
    scalar can contain a column-zero line; those lines are scalar text.
    A tabbed scalar, or an unclosed quote next to a column-zero marker line,
    is ``ambiguous_scalar`` and is not edited.
    """
    lines = text.splitlines(keepends=True)
    try:
        hidden = _scalar_content_indexes(text)
    except ValueError as exc:
        if str(exc) == "ambiguous_scalar":
            raise
        marker_line = any(
            _OPEN_RE.match(line.rstrip("\r\n")) or _CLOSE_RE.match(line.rstrip("\r\n")) for line in lines
        )
        if marker_line:
            raise ValueError("ambiguous_scalar") from None
        hidden = set()
    regions: list[_Region] = []
    index = 0
    while index < len(lines):
        if index in hidden:
            index += 1
            continue
        opened = _OPEN_RE.match(lines[index].rstrip("\r\n"))
        if opened:
            slot = opened.group("slot")
            close_at: int | None = None
            for follower in range(index + 1, len(lines)):
                if follower in hidden:
                    continue
                if _OPEN_RE.match(lines[follower].rstrip("\r\n")):
                    raise ValueError("marker_unbalanced")
                closed = _CLOSE_RE.match(lines[follower].rstrip("\r\n"))
                if closed:
                    if closed.group("slot") != slot:
                        raise ValueError("marker_unbalanced")
                    close_at = follower
                    break
            if close_at is None:
                raise ValueError("marker_unbalanced")
            regions.append(_Region(slot, index, close_at, "".join(lines[index + 1 : close_at])))
            index = close_at + 1
            continue
        if _CLOSE_RE.match(lines[index].rstrip("\r\n")):
            raise ValueError("marker_unbalanced")
        index += 1
    slots = [region.slot for region in regions]
    if len(slots) != len(set(slots)):
        raise ValueError("marker_duplicate")
    return regions


def _list_item(interior: str) -> str | None:
    lines = [line for line in interior.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if len(lines) != 1:
        return None
    match = re.match(r"^[ \t]*-\s+(\S+)\s*$", lines[0])
    if match is None:
        return None
    return match.group(1)


def _same_block(left: str, right: str) -> bool:
    return left.strip("\n") == right.strip("\n")


def _has_tab_indent(text: str) -> bool:
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        prefix = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in prefix:
            return True
    return False


def _code_outside_quotes(code: str) -> str:
    """Drop quoted spans so a string cannot look like an ``mcp_servers`` key."""
    parts: list[str] = []
    index = 0
    while index < len(code):
        if code[index] in "\"'":
            quote = code[index]
            index += 1
            while index < len(code):
                if quote == '"' and code[index] == "\\":
                    index += 2
                    continue
                if code[index] == quote:
                    index += 1
                    break
                index += 1
            parts.append("''")
            continue
        parts.append(code[index])
        index += 1
    return "".join(parts)


def _quoted_root_mcp_error(line: str) -> str | None:
    """Column-zero quoted key that decodes to ``mcp_servers``, else None.

    Escapes are decoded, so a key need not contain the literal letters
    ``mcp_``. A decode failure is reported only when the raw key looks like
    that name; other quoted keys stay the caller's problem.
    """
    if not line or line[0] not in "\"'":
        return None
    looks = re.match(r"""["'](?:mcp_|\\)""", line) is not None
    try:
        is_mcp = _quoted_mcp_plain_line(line)
    except ValueError as exc:
        if looks:
            return str(exc)
        return None
    if is_mcp:
        return "mcp_servers_invalid"
    return None


def _explicit_root_name(code: str) -> str | None:
    """Name of a column-zero explicit key (``? ...``), or None."""
    if not re.match(r"^\?\s+\S", code):
        return None
    rest = code[1:].strip()
    if rest[:1] in {'"', "'"}:
        looks = re.match(r"""["'](?:mcp_|\\)""", rest) is not None
        try:
            body, _after = _read_quoted(rest, rest[0])
            if rest[0] == '"':
                name = _decode_double_quoted(body)
            else:
                name = _decode_single_quoted(body)
        except ValueError:
            if looks:
                raise ValueError("mcp_key_undecodable") from None
            return None
        return name
    token = rest.split()[0]
    if token.endswith(":"):
        token = token[:-1]
    return token


def _root_mcp_spelling_error(line: str) -> str | None:
    """Column-zero line whose key is ``mcp_servers`` but is not the exact block key.

    Plain, single-quoted, double-quoted (including escapes), and explicit
    ``? `` forms count, with an inline value or a block value. Indented lines
    and comments are not this check. Exact ``mcp_servers:`` is the managed
    block key and is not an error here. Quoted text that is not itself the
    key line is ignored.
    """
    if not line or line[0] in " \t#":
        return None
    if _MCP_ROOT_LINE.match(line):
        return None
    quoted = _quoted_root_mcp_error(line)
    if quoted is not None:
        return quoted
    code = line.split("#", 1)[0].rstrip()
    try:
        explicit = _explicit_root_name(code)
    except ValueError as exc:
        return str(exc)
    if explicit == _MCP_KEY:
        return "mcp_servers_invalid"
    if re.match(r"mcp_servers\b", code):
        return "mcp_servers_invalid"
    bare = _code_outside_quotes(code)
    if "mcp_servers" in bare and (bare.startswith(("&", "*", "!")) or bare.startswith("{")):
        return "mcp_servers_invalid"
    if re.match(r"""\{\s*["']mcp_servers["']\s*:""", code):
        return "mcp_servers_invalid"
    return None


def _column0_mcp_indexes(lines: list[str], hidden: set[int]) -> list[int]:
    return [index for index, line in enumerate(lines) if index not in hidden and _MCP_ROOT_LINE.match(line)]


def _mcp_servers_outside(text: str, regions: list[_Region]) -> bool:
    """True when a column-zero ``mcp_servers:`` key sits outside the managed markers."""
    covered: set[int] = set()
    for region in regions:
        if region.slot == "mcp_servers":
            covered.update(range(region.open_index, region.close_index + 1))
    try:
        hidden = _scalar_content_indexes(text)
    except ValueError:
        hidden = set()
    return any(index not in covered for index in _column0_mcp_indexes(text.splitlines(), hidden))


def _platforms_index(lines: list[str]) -> int | None:
    found = [index for index, line in enumerate(lines) if re.match(r"^platforms\s*:", line.rstrip("\r\n"))]
    if len(found) > 1:
        raise ValueError("ambiguous_structure")
    if not found:
        return None
    return found[0]


def _classify_platform(text: str) -> dict[str, _ToolsetSite] | None:
    lines = text.splitlines()
    starts = [index for index, line in enumerate(lines) if re.match(r"^platform_toolsets\s*:", line)]
    if len(starts) != 1:
        return None
    start = starts[0]
    if _strip_unquoted_inline_comment(_platform_toolsets_root_rest(lines[start])).strip():
        return None
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.startswith((" ", "\t")) and not line.lstrip().startswith("#"):
            end = index
            break
    direct_indent: int | None = None
    for index in range(start + 1, end):
        if not lines[index].strip() or lines[index].lstrip().startswith("#"):
            continue
        direct_indent = len(lines[index]) - len(lines[index].lstrip(" "))
        break
    if direct_indent is None:
        return None
    sites: dict[str, _ToolsetSite] = {}
    index = start + 1
    while index < end:
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            index += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent > direct_indent:
            index += 1
            continue
        if indent < direct_indent:
            break
        if _DIRECT_BAD_KEY.match(line):
            return None
        match = _DIRECT_KEY.match(line)
        if match is None:
            return None
        key = match.group(2)
        if key not in MANAGED_KEYS or key in sites:
            return None
        rest = _strip_unquoted_inline_comment(match.group(3)).strip()
        if rest:
            flow = _parse_flow_list(rest)
            if flow is None:
                sites[key] = _ToolsetSite("odd", None, (), "")
            else:
                sites[key] = _ToolsetSite("flow", None, tuple(flow), "")
            index += 1
            continue
        items: list[str] = []
        item_indexes: list[int] = []
        item_indent = ""
        follower = index + 1
        while follower < end:
            item_line = lines[follower]
            if not item_line.strip() or item_line.lstrip().startswith("#"):
                follower += 1
                continue
            item_match = re.match(r"^(\s+)-\s+(\S+)\s*(#.*)?$", item_line)
            if item_match is None or len(item_match.group(1)) <= indent:
                break
            items.append(item_match.group(2))
            item_indexes.append(follower)
            item_indent = item_match.group(1)
            follower += 1
        web_indexes = [item_at for item_at, name in zip(item_indexes, items, strict=True) if name == "web"]
        web_index = web_indexes[0] if len(web_indexes) == 1 else None
        sites[key] = _ToolsetSite("block", web_index, tuple(items), item_indent)
        index = follower
    if set(sites) != set(MANAGED_KEYS):
        return None
    return sites


def _template_regions(text: str) -> dict[str, _Region]:
    regions = {region.slot: region for region in _parse_regions(text)}
    if set(regions) != set(_MANAGED_SLOTS):
        raise ValueError("template_region_missing")
    if _list_item(regions["api_server"].interior) is None or _list_item(regions["cli"].interior) is None:
        raise ValueError("template_region_invalid")
    if not regions["mcp_servers"].interior.lstrip("\n").startswith("mcp_servers:"):
        raise ValueError("template_region_invalid")
    return regions


def _remove_region_parts(parts: list[tuple[str, str]], regions: list[_Region]) -> list[tuple[str, str]]:
    """Drop managed lines. Each kept record is the original line."""
    drop: set[int] = set()
    for region in regions:
        drop.update(range(region.open_index, region.close_index + 1))
    return [part for index, part in enumerate(parts) if index not in drop]


def _remove_regions(text: str, regions: list[_Region]) -> str:
    return _join_ended(_remove_region_parts(_split_ended(text), regions))


def _marker_list_lines(slot: str, item: str, indent: str) -> list[str]:
    # Markers stay at column zero so an indented example cannot match them.
    # The list item keeps the surrounding list's indent.
    return [
        f"# >>> jarvise-context-mcp (managed) {slot} >>>\n",
        f"{indent}- {item}\n",
        f"# <<< jarvise-context-mcp (managed) {slot} <<<\n",
    ]


def _marker_block_lines(slot: str, interior: str) -> list[str]:
    body = interior if interior.endswith("\n") or not interior else interior + "\n"
    return [
        f"# >>> jarvise-context-mcp (managed) {slot} >>>\n",
        body,
        f"# <<< jarvise-context-mcp (managed) {slot} <<<\n",
    ]


def _insert_blockers(
    text: str,
    template_regions: dict[str, _Region] | None,
    file_regions: dict[str, _Region],
) -> str | None:
    sites = _classify_platform(text)
    if sites is None:
        return "ambiguous_structure"
    if sites["api_server"].form == "flow":
        return "ambiguous_api_server_flow"
    if sites["cli"].form == "flow":
        return "ambiguous_cli_flow"
    if sites["api_server"].form != "block" or sites["cli"].form != "block":
        return "ambiguous_structure"
    if "api_server" not in file_regions and sites["api_server"].web_index is None:
        return "ambiguous_structure"
    if "cli" not in file_regions and sites["cli"].web_index is None:
        return "ambiguous_structure"
    if "api_server" not in file_regions and CONTEXT_TOOLSET in sites["api_server"].items:
        return "ambiguous_unmarked_toolset"
    if template_regions is None:
        return None
    api_item = _list_item(template_regions["api_server"].interior)
    cli_item = _list_item(template_regions["cli"].interior)
    if api_item is None or cli_item is None:
        return "template_region_invalid"
    if "api_server" not in file_regions and api_item in sites["api_server"].items:
        return "ambiguous_unmarked_toolset"
    if "cli" not in file_regions and cli_item not in sites["cli"].items and sites["cli"].web_index is None:
        return "ambiguous_structure"
    if "mcp_servers" not in file_regions:
        if not text.endswith("\n"):
            return "ambiguous_structure"
        try:
            _platforms_index(text.splitlines(keepends=True))
        except ValueError:
            return "ambiguous_structure"
    return None


def _regions_match(file_regions: dict[str, _Region], template_regions: dict[str, _Region]) -> bool:
    if set(file_regions) != set(template_regions):
        return False
    for slot, source in template_regions.items():
        current = file_regions[slot]
        if slot == "mcp_servers":
            if not _same_block(current.interior, source.interior):
                return False
            continue
        left = _list_item(current.interior)
        right = _list_item(source.interior)
        if left is None or left != right:
            return False
    return True


def _replacement_interior(
    region: _Region, template_regions: dict[str, _Region], open_line: str
) -> list[str] | None:
    source = template_regions[region.slot]
    if region.slot == "mcp_servers":
        if _same_block(region.interior, source.interior):
            return None
        body = source.interior if source.interior.endswith("\n") else source.interior + "\n"
        return [body]
    item = _list_item(source.interior)
    if item is None:
        raise ValueError("template_region_invalid")
    if _list_item(region.interior) == item:
        return None
    indent = ""
    for line in region.interior.splitlines():
        item_indent = re.match(r"^([ \t]+)-\s+\S+", line)
        if item_indent:
            indent = item_indent.group(1)
            break
    if not indent:
        indent_match = re.match(r"^([ \t]*)", open_line)
        indent = indent_match.group(1) if indent_match else ""
    return [f"{indent}- {item}\n"]


def _chunk_parts(chunk: str, ending: str) -> list[tuple[str, str]]:
    """Split inserted text. Every ended line shares the surviving predecessor's ending."""
    rows: list[tuple[str, str]] = []
    for content, row_ending in _split_ended(chunk):
        rows.append((content, ending if row_ending else ""))
    return rows


def _apply_parts(
    parts: list[tuple[str, str]],
    template_regions: dict[str, _Region],
    file_regions: dict[str, _Region],
) -> list[tuple[str, str]]:
    text = _lf_from_parts(parts)
    lines = text.splitlines(keepends=True)
    sites = _classify_platform(text)
    api_item = _list_item(template_regions["api_server"].interior)
    cli_item = _list_item(template_regions["cli"].interior)
    if api_item is None or cli_item is None:
        raise ValueError("template_region_invalid")
    insert_after: dict[int, list[str]] = {}
    insert_before: dict[int, list[str]] = {}
    append: list[str] = []
    if "api_server" not in file_regions:
        if sites is None or sites["api_server"].web_index is None:
            raise ValueError("ambiguous_structure")
        insert_after[sites["api_server"].web_index] = _marker_list_lines(
            "api_server", api_item, sites["api_server"].indent
        )
    if "cli" not in file_regions and (sites is None or cli_item not in sites["cli"].items):
        if sites is None or sites["cli"].web_index is None:
            raise ValueError("ambiguous_structure")
        insert_after[sites["cli"].web_index] = _marker_list_lines("cli", cli_item, sites["cli"].indent)
    if "mcp_servers" not in file_regions:
        block = _marker_block_lines("mcp_servers", template_regions["mcp_servers"].interior)
        at = _platforms_index(lines)
        if at is None:
            append = block
        else:
            insert_before[at] = block
    dominant = _dominant_ending(parts)
    opens = {region.open_index: region for region in file_regions.values()}
    out: list[tuple[str, str]] = []
    index = 0
    while index < len(parts):
        if index in insert_before:
            before = dominant if index == 0 else (parts[index - 1][1] or dominant)
            out.extend(_chunk_parts("".join(insert_before[index]), before))
        region = opens.get(index)
        if region is not None:
            out.append(parts[index])
            replacement = _replacement_interior(region, template_regions, lines[index])
            if replacement is None:
                out.extend(parts[region.open_index + 1 : region.close_index])
            else:
                out.extend(_chunk_parts("".join(replacement), parts[index][1] or dominant))
            out.append(parts[region.close_index])
            index = region.close_index + 1
            continue
        out.append(parts[index])
        if index in insert_after:
            out.extend(_chunk_parts("".join(insert_after[index]), parts[index][1] or dominant))
        index += 1
    if append:
        tail = (parts[-1][1] or dominant) if parts else dominant
        out.extend(_chunk_parts("".join(append), tail))
    return out


def _apply(text: str, template_regions: dict[str, _Region], file_regions: dict[str, _Region]) -> str:
    return _join_ended(_apply_parts(_split_ended(text), template_regions, file_regions))


def migrate_text(text: str, template: str | None, *, enabled: bool) -> tuple[str, bool, str]:
    """Return ``(text, changed, reason)``. Raises ``ValueError`` with a reason code."""
    if "\r" in text:
        try:
            _parse_regions(text)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        raise ValueError("ambiguous_structure")
    updated, changed, reason = _migrate_parts(_split_ended(text), template, enabled=enabled)
    return _join_ended(updated), changed, reason


def _migrate_parts(
    parts: list[tuple[str, str]], template: str | None, *, enabled: bool
) -> tuple[list[tuple[str, str]], bool, str]:
    """Edit line records. Callers that still have ``\\r`` in one string use :func:`migrate_text`."""
    text = _lf_from_parts(parts)
    try:
        found = _parse_regions(text)
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    file_regions = {region.slot: region for region in found}
    if _has_tab_indent(text):
        raise ValueError("ambiguous_structure")
    if _mcp_servers_outside(text, found):
        raise ValueError("ambiguous_mcp_servers")
    if not enabled:
        if file_regions:
            return _remove_region_parts(parts, found), True, "context_mcp_off"
        blocked = _insert_blockers(text, None, file_regions)
        if blocked:
            raise ValueError(blocked)
        return parts, False, ""
    if template is None:
        raise ValueError("template_missing")
    template_regions = _template_regions(template)
    if _regions_match(file_regions, template_regions):
        return parts, False, ""
    if set(file_regions) != set(_MANAGED_SLOTS):
        blocked = _insert_blockers(text, template_regions, file_regions)
        if blocked:
            raise ValueError(blocked)
    updated = _apply_parts(parts, template_regions, file_regions)
    if updated == parts:
        return parts, False, ""
    return updated, True, "context_mcp_on"


def _code_lines(body: str) -> list[tuple[int, str]]:
    rows: list[tuple[int, str]] = []
    for line in body.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        prefix = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in prefix:
            raise ValueError("mcp_servers_invalid")
        code = _strip_unquoted_inline_comment(line).rstrip()
        if not code.strip():
            continue
        if "<<" in code or re.search(r"[|>]|[&*!\"'?]", code):
            raise ValueError("mcp_servers_invalid")
        rows.append((len(prefix), code.strip()))
    return rows


def _take_include(rows: list[tuple[int, str]], index: int) -> tuple[list[str], int]:
    if index >= len(rows) or rows[index][0] != 6 or not rows[index][1].startswith("include:"):
        raise ValueError("mcp_tool_rejected")
    rest = rows[index][1][len("include:") :].strip()
    index += 1
    if rest:
        flow = _parse_flow_list(rest)
        if flow is None:
            raise ValueError("mcp_tool_rejected")
        return flow, index
    items: list[str] = []
    while index < len(rows) and rows[index][0] > 6:
        indent, text = rows[index]
        if indent != 8 or not text.startswith("- "):
            raise ValueError("mcp_tool_rejected")
        items.append(text[2:].strip())
        index += 1
    return items, index


def _reject_tools(include: list[str]) -> None:
    if len(include) != len(set(include)) or set(include) != _ALLOWED_MCP_TOOLS:
        raise ValueError("mcp_tool_rejected")


def _validate_mcp_structural(body: str) -> None:
    rows = _code_lines(body)
    if not rows or rows[0] != (0, "mcp_servers:"):
        raise ValueError("mcp_servers_invalid")
    if len(rows) < 2 or rows[1][0] != 2 or not rows[1][1].endswith(":"):
        raise ValueError("mcp_servers_invalid")
    if rows[1][1][:-1].strip() != "jarvise-context":
        raise ValueError("mcp_server_rejected")
    seen: set[str] = set()
    include: list[str] = []
    index = 2
    while index < len(rows):
        indent, text = rows[index]
        if indent == 2:
            raise ValueError("mcp_server_rejected")
        if indent != 4:
            raise ValueError("mcp_servers_invalid")
        if text.startswith("url:"):
            if "url" in seen or text[len("url:") :].strip() != _MCP_URL:
                raise ValueError("mcp_url_rejected" if "url" not in seen else "mcp_servers_invalid")
            seen.add("url")
            index += 1
            continue
        if text.startswith("enabled:"):
            if text[len("enabled:") :].strip() not in {"true", "false"}:
                raise ValueError("mcp_servers_invalid")
            seen.add("enabled")
            index += 1
            continue
        if text == "headers:":
            index += 1
            if index >= len(rows) or rows[index][0] != 6 or not rows[index][1].startswith("Authorization:"):
                raise ValueError("mcp_auth_rejected")
            if rows[index][1][len("Authorization:") :].strip() != _MCP_AUTH:
                raise ValueError("mcp_auth_rejected")
            index += 1
            if index < len(rows) and rows[index][0] == 6:
                raise ValueError("mcp_auth_rejected")
            seen.add("headers")
            continue
        if text == "tools:":
            index += 1
            include, index = _take_include(rows, index)
            seen.add("tools")
            continue
        if text == "sampling:":
            index += 1
            if index >= len(rows) or rows[index][0] != 6 or not rows[index][1].startswith("enabled:"):
                raise ValueError("mcp_sampling_enabled")
            if rows[index][1][len("enabled:") :].strip() != "false":
                raise ValueError("mcp_sampling_enabled")
            index += 1
            seen.add("sampling")
            continue
        raise ValueError("mcp_servers_invalid")
    if not {"url", "headers", "tools", "sampling"} <= seen:
        raise ValueError("mcp_servers_invalid")
    _reject_tools(include)


def _validate_server_mapping(servers: Any) -> None:
    if not isinstance(servers, dict) or set(servers) != {"jarvise-context"}:
        raise ValueError("mcp_server_rejected")
    server = servers["jarvise-context"]
    if not isinstance(server, dict):
        raise ValueError("mcp_servers_invalid")
    allowed = {"url", "enabled", "headers", "tools", "sampling"}
    if set(server) - allowed or not {"url", "headers", "tools", "sampling"} <= set(server):
        raise ValueError("mcp_servers_invalid")
    if server.get("url") != _MCP_URL:
        raise ValueError("mcp_url_rejected")
    if "enabled" in server and not isinstance(server["enabled"], bool):
        raise ValueError("mcp_servers_invalid")
    headers = server.get("headers")
    if not isinstance(headers, dict) or set(headers) != {"Authorization"}:
        raise ValueError("mcp_auth_rejected")
    if headers.get("Authorization") != _MCP_AUTH:
        raise ValueError("mcp_auth_rejected")
    tools = server.get("tools")
    if not isinstance(tools, dict) or set(tools) != {"include"} or not isinstance(tools.get("include"), list):
        raise ValueError("mcp_tool_rejected")
    include = [item for item in tools["include"] if isinstance(item, str)]
    if len(include) != len(tools["include"]):
        raise ValueError("mcp_tool_rejected")
    _reject_tools(include)
    sampling = server.get("sampling")
    if not isinstance(sampling, dict) or set(sampling) != {"enabled"} or sampling.get("enabled") is not False:
        raise ValueError("mcp_sampling_enabled")


def _validate_mcp_yaml(body: str) -> None:
    assert yaml is not None
    try:
        data = yaml.safe_load(body)
    except yaml.YAMLError:
        raise ValueError("mcp_servers_invalid") from None
    if not isinstance(data, dict) or set(data) != {"mcp_servers"}:
        raise ValueError("mcp_servers_invalid")
    _validate_server_mapping(data["mcp_servers"])


def _line_code(line: str) -> str | None:
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    code = _strip_unquoted_inline_comment(line).rstrip()
    if not code.strip():
        return None
    return code


_MCP_KEY = "mcp_servers"
_DOUBLE_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\u0085",
    "_": "\u00a0",
    "L": "\u2028",
    "P": "\u2029",
}
_BLOCK_VALUE = re.compile(r"^(?:(?:![^\s]+|&[A-Za-z0-9_-]+)\s+)*[|>](?:[+-][1-9]?|[1-9][+-]?)?$")
_FLOW_MCP_KEY = re.compile(r"(?<![A-Za-z0-9_])mcp_servers(?![A-Za-z0-9_])[ \t]*:")


def _decode_double_quoted(body: str) -> str:
    """Decode one YAML double-quoted scalar body. Fail closed on a bad escape."""
    out: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 >= len(body):
            raise ValueError("mcp_key_undecodable")
        esc = body[index + 1]
        if esc in _DOUBLE_ESCAPES:
            out.append(_DOUBLE_ESCAPES[esc])
            index += 2
            continue
        width = {"x": 2, "u": 4, "U": 8}.get(esc)
        if width is None:
            raise ValueError("mcp_key_undecodable")
        hexpart = body[index + 2 : index + 2 + width]
        if len(hexpart) != width or any(item not in "0123456789abcdefABCDEF" for item in hexpart):
            raise ValueError("mcp_key_undecodable")
        code = int(hexpart, 16)
        if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
            raise ValueError("mcp_key_undecodable")
        out.append(chr(code))
        index += 2 + width
    return "".join(out)


def _decode_single_quoted(body: str) -> str:
    """YAML single quotes escape a quote by doubling it. Backslashes stay literal."""
    return body.replace("''", "'")


def _flow_unclosed(text: str) -> bool:
    """True when ``{`` / ``[`` depth is not zero outside quotes (or goes negative)."""
    depth = 0
    in_single = False
    in_double = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_double:
            if char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char == '"':
                in_double = False
            index += 1
            continue
        if in_single:
            if char == "'" and index + 1 < len(text) and text[index + 1] == "'":
                index += 2
                continue
            if char == "'":
                in_single = False
            index += 1
            continue
        if char == '"':
            in_double = True
        elif char == "'":
            in_single = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth < 0:
                return True
        index += 1
    return depth != 0


def _flow_hides_mcp_key(text: str) -> bool:
    """True when a flow fragment has an ``mcp_servers`` key outside quotes."""
    in_single = False
    in_double = False
    index = 0
    while index < len(text):
        char = text[index]
        if in_double:
            if char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char == '"':
                in_double = False
            index += 1
            continue
        if in_single:
            if char == "'" and index + 1 < len(text) and text[index + 1] == "'":
                index += 2
                continue
            if char == "'":
                in_single = False
            index += 1
            continue
        if char == '"':
            in_double = True
            index += 1
            continue
        if char == "'":
            in_single = True
            index += 1
            continue
        if _FLOW_MCP_KEY.match(text, index):
            return True
        index += 1
    return False


def _block_content_indent(header: str, key_indent: int) -> int | None:
    """Absolute content indent, or None when the first body line decides it."""
    token = header.split()[-1]
    digit = re.search(r"[1-9]", token)
    if digit is None:
        return None
    return key_indent + int(digit.group(0))


def _read_quoted(content: str, quote: str) -> tuple[str, str]:
    """Return ``(body, rest)`` for a quoted scalar that starts at ``content[0]``."""
    if not content.startswith(quote):
        raise ValueError("mcp_key_undecodable")
    index = 1
    while index < len(content):
        char = content[index]
        if quote == "'" and char == "'":
            if index + 1 < len(content) and content[index + 1] == "'":
                index += 2
                continue
            body = content[1:index]
            return body, content[index + 1 :]
        if quote == '"' and char == "\\":
            if index + 1 >= len(content):
                raise ValueError("mcp_key_undecodable")
            index += 2
            continue
        if quote == '"' and char == '"':
            return content[1:index], content[index + 1 :]
        index += 1
    raise ValueError("mcp_key_undecodable")


def _quote_closes(line: str, quote: str) -> tuple[str | None, str]:
    """Walk one line of an open quoted scalar. Return ``(still_open, tail)``."""
    index = 0
    while index < len(line):
        char = line[index]
        if quote == "'" and char == "'":
            if index + 1 < len(line) and line[index + 1] == "'":
                index += 2
                continue
            return None, line[index + 1 :]
        if quote == '"' and char == "\\":
            if index + 1 >= len(line):
                return quote, ""
            index += 2
            continue
        if char == quote:
            return None, line[index + 1 :]
        index += 1
    return quote, ""


def _mark_mcp(forms: list[tuple[int, str]], index: int, *, plain: bool) -> None:
    forms.append((index, "plain" if plain else "forbidden"))


def _inspect_mcp_line(
    line: str, index: int, forms: list[tuple[int, str]]
) -> tuple[str | None, int | None, bool]:
    """Return ``(open_quote, block_min, detect_block)`` after this physical line."""
    indent = len(line) - len(line.lstrip(" \t"))
    content = line[indent:]
    # Explicit block-scalar indent is relative to the parent column. For a
    # sequence item that parent is the '-' column, not the column after '- '.
    block_base = indent
    if content.startswith("- "):
        content = content[2:].lstrip(" ")
        indent = len(line) - len(content)
    elif content == "-":
        return None, None, False
    header = _strip_unquoted_inline_comment(content).strip()
    if _BLOCK_VALUE.fullmatch(header):
        explicit = _block_content_indent(header, block_base)
        if explicit is None:
            return None, None, True
        return None, explicit, False
    if content.startswith("{"):
        # An indented flow map is a value. A column-zero flow map that does not
        # close on this line can hide the key on a later line, so it is refused
        # even when this line's text does not show the key.
        hides = _flow_hides_mcp_key(content)
        if indent == 0 and (hides or _flow_unclosed(content)):
            _mark_mcp(forms, index, plain=False)
        return None, None, False
    if content.startswith("?"):
        if indent == 0:
            _inspect_explicit_key(content, index, forms)
        return None, None, False
    if content[:1] in {'"', "'"}:
        return _inspect_quoted_key(content, indent, index, forms)
    if content.startswith("&"):
        return _inspect_anchored_key(content, indent, index, forms)
    return _inspect_plain_key(content, indent, index, forms)


def _inspect_explicit_key(content: str, index: int, forms: list[tuple[int, str]]) -> None:
    rest = content[1:].strip()
    if not rest:
        raise ValueError("mcp_key_undecodable")
    if rest[:1] in {'"', "'"}:
        try:
            body, _after = _read_quoted(rest, rest[0])
            name = _decode_double_quoted(body) if rest[0] == '"' else _decode_single_quoted(body)
        except ValueError:
            raise ValueError("mcp_key_undecodable") from None
    else:
        name = rest.split()[0]
    if name == _MCP_KEY:
        _mark_mcp(forms, index, plain=False)


def _inspect_quoted_key(
    content: str, indent: int, index: int, forms: list[tuple[int, str]]
) -> tuple[str | None, int | None, bool]:
    quote = content[0]
    try:
        body, after = _read_quoted(content, quote)
    except ValueError:
        if indent == 0:
            raise
        return quote, None, False
    name = _decode_double_quoted(body) if quote == '"' else _decode_single_quoted(body)
    after = after.lstrip(" ")
    if after.startswith(":"):
        value = _strip_unquoted_inline_comment(after[1:]).strip()
        if indent == 0 and name == _MCP_KEY:
            _mark_mcp(forms, index, plain=_is_block_introducer(value))
        return _value_state(value, indent)
    return None, None, False


def _inspect_anchored_key(
    content: str, indent: int, index: int, forms: list[tuple[int, str]]
) -> tuple[str | None, int | None, bool]:
    match = re.match(r"&[A-Za-z0-9_-]+[ \t]+(.*)$", content)
    if match is None:
        return None, None, False
    rest = match.group(1)
    if rest[:1] in {'"', "'"}:
        before = len(forms)
        state = _inspect_quoted_key(rest, indent, index, forms)
        if len(forms) > before and forms[-1][1] == "plain":
            forms[-1] = (forms[-1][0], "forbidden")
        return state
    key_match = re.match(r"(\S+)\s*:(.*)$", rest)
    if key_match is None:
        return None, None, False
    name = key_match.group(1)
    value = _strip_unquoted_inline_comment(key_match.group(2)).strip()
    if indent == 0 and name == _MCP_KEY:
        _mark_mcp(forms, index, plain=False)
    return _value_state(value, indent)


def _inspect_plain_key(
    content: str, indent: int, index: int, forms: list[tuple[int, str]]
) -> tuple[str | None, int | None, bool]:
    match = re.match(r"([A-Za-z0-9_][A-Za-z0-9_-]*)[ \t]*:(.*)$", content)
    if match is None:
        return None, None, False
    name = match.group(1)
    value = _strip_unquoted_inline_comment(match.group(2)).strip()
    if indent == 0 and name == _MCP_KEY:
        code = _strip_unquoted_inline_comment(content)
        plain = _is_block_introducer(value) and not re.search(r"[&*]|<<", code)
        _mark_mcp(forms, index, plain=plain)
    return _value_state(value, indent)


def _is_block_introducer(value: str) -> bool:
    """True when the key opens a nested block mapping (nothing after the colon)."""
    return value == ""


def _value_state(value: str, indent: int) -> tuple[str | None, int | None, bool]:
    """Quote or block-scalar state opened by a key's value. Body text is not a key."""
    if not value:
        return None, None, False
    # A flow value belongs to this key, not to the document root. A column-zero
    # flow map is handled before key parsing and is still validated.
    if value[:1] in {'"', "'"}:
        try:
            _body, after = _read_quoted(value, value[0])
        except ValueError:
            return value[0], None, False
        return _value_state(after.strip(), indent)
    if _BLOCK_VALUE.fullmatch(value):
        explicit = _block_content_indent(value, indent)
        if explicit is None:
            return None, None, True
        return None, explicit, False
    return None, None, False


def _next_top_level(lines: list[str], start: int) -> int:
    """Exclusive end of a block mapping: next column-zero code line."""
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] not in " \t":
            return index
    return len(lines)


def _scan_mcp(text: str, *, key_placement: bool) -> str | None:
    """Return the managed column-zero ``mcp_servers:`` block, or None when absent.

    The only accepted root key is an exact ``mcp_servers:`` line inside the
    managed markers. Any other column-zero spelling (plain inline, quoted,
    escaped, or explicit ``? ``) raises ``mcp_servers_invalid``. Indented
    copies are not root keys. ``key_placement`` raises when the exact plain
    key sits outside the managed markers.
    """
    try:
        regions = _parse_regions(text)
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    lines = text.splitlines()
    try:
        hidden = _scalar_content_indexes(text)
    except ValueError as exc:
        raise ValueError(str(exc)) from None
    for index, line in enumerate(lines):
        if index in hidden:
            continue
        spelling = _root_mcp_spelling_error(line)
        if spelling is not None:
            raise ValueError(spelling)
    indexes = _column0_mcp_indexes(lines, hidden)
    if len(indexes) > 1:
        raise ValueError("mcp_servers_invalid")
    if not indexes:
        return None
    start = indexes[0]
    region = next((item for item in regions if item.slot == "mcp_servers"), None)
    inside = region is not None and region.open_index < start < region.close_index
    if not inside:
        if key_placement:
            raise ValueError("mcp_servers_outside_managed")
        return None
    assert region is not None
    end = _next_top_level(lines, start)
    for index in range(region.close_index + 1, end):
        if _line_code(lines[index]) is not None:
            raise ValueError("mcp_server_rejected")
    body = "\n".join(lines[start:end])
    return body + ("\n" if body else "")


def _validate_document_mcp(text: str, *, accepted_plain: bool) -> None:
    """When PyYAML is installed, the parsed top-level mapping must match too."""
    if not _HAS_YAML:
        return
    assert yaml is not None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        if accepted_plain:
            raise ValueError("mcp_servers_invalid") from None
        return
    present = isinstance(data, dict) and "mcp_servers" in data
    if not accepted_plain:
        if present:
            raise ValueError("mcp_servers_invalid")
        return
    if not present:
        raise ValueError("mcp_servers_invalid")
    _validate_server_mapping(data["mcp_servers"])


def _validate_mcp_servers(text: str) -> None:
    body = _scan_mcp(text, key_placement=True)
    if body is not None:
        _validate_mcp_structural(body)
        if _HAS_YAML:
            _validate_mcp_yaml(body)
    if _HAS_YAML:
        _validate_document_mcp(text, accepted_plain=body is not None)


def _yaml_strip_and_validate(text: str) -> tuple[str, bool]:
    assert yaml is not None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ValueError("yaml_parse") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("yaml_not_mapping")
    data, changed = _strip_validate_mapping(data)
    if not changed:
        return text, False
    out = yaml.safe_dump(data, default_flow_style=False, sort_keys=False, allow_unicode=True)
    reloaded = yaml.safe_load(out)
    if not isinstance(reloaded, dict):
        raise ValueError("rewrite_invalid")
    _strip_validate_mapping(reloaded)
    return out, True


def strip_and_validate(text: str) -> tuple[str, bool]:
    """Return (output_yaml, changed). Raises ValueError on unsafe/unparseable config."""
    _validate_mcp_servers(text)
    if _HAS_YAML and "jarvise-context-mcp (managed)" not in text:
        return _yaml_strip_and_validate(text)
    out, changed = _structural_strip_and_validate(text)
    if changed:
        _validate_mcp_servers(out)
    return out, changed


def _refuse_open(exc: OSError, target: Path) -> ValueError:
    """Map an ``O_NOFOLLOW`` failure to a reason code. The open did not follow."""
    if exc.errno == errno.ELOOP:
        return ValueError("symlink_refused")
    if exc.errno == errno.ENOENT:
        return ValueError("config_missing")
    if exc.errno == errno.ENOTDIR:
        # macOS reports a symlink directory as ENOTDIR when O_DIRECTORY|O_NOFOLLOW
        # refuses to follow it. lstat only classifies the error; it is not the check.
        try:
            mode = os.lstat(target).st_mode
        except OSError:
            return ValueError("config_open_failed")
        if stat.S_ISLNK(mode):
            return ValueError("symlink_refused")
    return ValueError("config_open_failed")


def _normalize_newlines(text: str) -> str:
    """Line endings only. A BOM is not a line ending."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _parse_view(text: str) -> str:
    """LF text for parsing. A leading UTF-8 BOM stays in the raw bytes."""
    normalized = _normalize_newlines(text)
    if normalized.startswith("\ufeff"):
        return normalized[1:]
    return normalized


def _split_ended(text: str) -> list[tuple[str, str]]:
    """``(content, ending)`` pairs. Ending is ``\\r\\n``, ``\\n``, ``\\r``, or empty."""
    if text == "":
        return []
    parts: list[tuple[str, str]] = []
    for line in text.splitlines(keepends=True):
        if line.endswith("\r\n"):
            parts.append((line[:-2], "\r\n"))
        elif line.endswith("\n"):
            parts.append((line[:-1], "\n"))
        elif line.endswith("\r"):
            parts.append((line[:-1], "\r"))
        else:
            parts.append((line, ""))
    return parts


def _dominant_ending(parts: list[tuple[str, str]]) -> str:
    """Most common line ending. Ties keep the ending that appears first."""
    counts: dict[str, int] = {}
    first: dict[str, int] = {}
    for index, (_content, ending) in enumerate(parts):
        if not ending:
            continue
        counts[ending] = counts.get(ending, 0) + 1
        first.setdefault(ending, index)
    if not counts:
        return "\n"
    return max(counts, key=lambda ending: (counts[ending], -first[ending]))


def _join_ended(parts: list[tuple[str, str]]) -> str:
    return "".join(content + ending for content, ending in parts)


def _lf_from_parts(parts: list[tuple[str, str]]) -> str:
    """Parse view of line records. A non-empty ending becomes ``\\n``."""
    return "".join(content + ("\n" if ending else "") for content, ending in parts)


def _split_document(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Leading BOM, then ``(content, ending)`` records from the raw bytes."""
    bom = "\ufeff" if text.startswith("\ufeff") else ""
    return bom, _split_ended(text[len(bom) :])


def _skills_item_line(content: str) -> bool:
    return re.match(r"^-\s+skills\s*(#.*)?$", content.strip()) is not None


def _parts_after_validate(parts: list[tuple[str, str]], validated: str) -> list[tuple[str, str]]:
    """Keep surviving endings when validation rewrites skills lines.

    A full document dump (every line new) uses the file's dominant ending.
    """
    if _lf_from_parts(parts) == validated:
        return parts
    dominant = _dominant_ending(parts)
    rows = _split_ended(validated)
    if len(rows) == len(parts):
        aligned: list[tuple[str, str]] = []
        for (content, row_ending), (_old, old_ending) in zip(rows, parts, strict=True):
            if row_ending:
                aligned.append((content, old_ending or dominant))
            else:
                aligned.append((content, ""))
        return aligned
    kept: list[tuple[str, str]] = []
    index = 0
    for content, row_ending in rows:
        while index < len(parts) and parts[index][0] != content:
            if not _skills_item_line(parts[index][0]):
                return [(line, dominant if line_ending else "") for line, line_ending in rows]
            index += 1
        if index >= len(parts):
            return [(line, dominant if line_ending else "") for line, line_ending in rows]
        ending = "" if not row_ending else (parts[index][1] or dominant)
        kept.append((content, ending))
        index += 1
    while index < len(parts):
        if not _skills_item_line(parts[index][0]):
            return [(line, dominant if line_ending else "") for line, line_ending in rows]
        index += 1
    return kept


def _read_nofollow(path: Path) -> tuple[str, os.stat_result]:
    """Read a regular file. The open is the symlink check.

    ``O_NOFOLLOW`` applies to the parent directory and to the final component,
    so a swap to a symlink after a name check cannot be followed. The returned
    stat is ``fstat`` of the same descriptor and is the unchanged-check baseline.
    Newlines are preserved so the backup and the unchanged check use the raw
    bytes. Callers normalize a parse view separately.
    """
    try:
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _refuse_open(exc, path.parent) from None
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        except OSError as exc:
            raise _refuse_open(exc, path) from None
        try:
            seen = os.fstat(fd)
            if not stat.S_ISREG(seen.st_mode):
                raise ValueError("config_not_regular")
            try:
                with os.fdopen(fd, "r", encoding="utf-8", newline="") as handle:
                    fd = -1
                    text = handle.read()
            except UnicodeDecodeError:
                raise ValueError("config_unreadable") from None
            except OSError:
                raise ValueError("config_open_failed") from None
        finally:
            if fd >= 0:
                os.close(fd)
    finally:
        os.close(dirfd)
    return text, seen


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short_write")
        view = view[written:]


def _open_private(dirfd: int, name: str, mode: int) -> int:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    return os.open(name, flags, mode, dir_fd=dirfd)


def _finish_new_file(dirfd: int, fd: int, tmp: str, payload: bytes, mode: int, st: os.stat_result) -> None:
    try:
        os.fchmod(fd, mode)
        try:
            os.fchown(fd, st.st_uid, st.st_gid)
        except OSError:
            pass
        _write_all(fd, payload)
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp, dir_fd=dirfd)
        except OSError:
            pass
        raise
    os.close(fd)


def _backup_once(dirfd: int, name: str, payload: bytes, mode: int, st: os.stat_result) -> None:
    try:
        existing = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if stat.S_ISLNK(existing.st_mode):
            raise ValueError("symlink_refused")
        return
    tmp = f".hermes-config-bak-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    fd = _open_private(dirfd, tmp, mode)
    _finish_new_file(dirfd, fd, tmp, payload, mode, st)
    try:
        os.link(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
    except FileExistsError:
        pass
    finally:
        try:
            os.unlink(tmp, dir_fd=dirfd)
        except OSError:
            pass


def _read_regular(dirfd: int, name: str, limit: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, dir_fd=dirfd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not_regular")
        return os.read(fd, limit)
    finally:
        os.close(fd)


def _require_unchanged(dirfd: int, name: str, expected: os.stat_result, original: bytes) -> None:
    """Refuse when the path no longer matches the fd that was read.

    ``expected`` is the ``fstat`` of that descriptor, not a later ``stat`` of the path.
    Compared immediately before the replace: device, inode, size, mtime, ctime, and a hash.
    """
    try:
        current = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    except OSError:
        raise ValueError("config_changed") from None
    if stat.S_ISLNK(current.st_mode):
        raise ValueError("symlink_refused")
    if (
        current.st_dev != expected.st_dev
        or current.st_ino != expected.st_ino
        or current.st_size != expected.st_size
        or current.st_mtime_ns != expected.st_mtime_ns
        or current.st_ctime_ns != expected.st_ctime_ns
    ):
        raise ValueError("config_changed")
    try:
        current_bytes = _read_regular(dirfd, name, len(original) + 1)
    except OSError:
        raise ValueError("config_changed") from None
    if hashlib.sha256(current_bytes).digest() != hashlib.sha256(original).digest():
        raise ValueError("config_changed")


def _replace_file(
    dirfd: int,
    name: str,
    payload: bytes,
    mode: int,
    st: os.stat_result,
    expected: os.stat_result,
    original: bytes,
) -> None:
    tmp = f".hermes-config-{os.getpid()}-{secrets.token_hex(6)}.tmp"
    fd = _open_private(dirfd, tmp, mode)
    _finish_new_file(dirfd, fd, tmp, payload, mode, st)
    try:
        _require_unchanged(dirfd, name, expected, original)
        os.replace(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
    except Exception:
        try:
            os.unlink(tmp, dir_fd=dirfd)
        except OSError:
            pass
        raise


def _commit_config(
    path: Path,
    original: str | bytes,
    new: str | bytes,
    *,
    backup: bool,
    expected: os.stat_result,
    post_replace_ok: bool = False,
) -> str | None:
    """Replace ``path``. The default raises if directory fsync fails after replace.

    ``post_replace_ok`` is for the flag-off rollback only. Flag-on leaves it
    false, so a directory fsync error is still ``config_write_failed``.
    A string payload is encoded as UTF-8, which is the flag-on path. Bytes
    are written unchanged.
    """
    try:
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _refuse_open(exc, path.parent) from None
    replaced = False
    try:
        st = os.stat(path.name, dir_fd=dirfd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError("symlink_refused")
        original_bytes = original.encode("utf-8") if isinstance(original, str) else original
        new_bytes = new.encode("utf-8") if isinstance(new, str) else new
        _require_unchanged(dirfd, path.name, expected, original_bytes)
        mode = stat.S_IMODE(st.st_mode)
        if backup:
            _backup_once(dirfd, path.name + ".bak-pre-context-mcp", original_bytes, mode, st)
        _replace_file(dirfd, path.name, new_bytes, mode, st, expected, original_bytes)
        replaced = True
        try:
            os.fsync(dirfd)
        except OSError:
            if not post_replace_ok or not replaced:
                raise
            return _DIR_FSYNC_FAILED
    finally:
        os.close(dirfd)
    return None


_SEED_FILE_MODE = 0o644
_SEED_SKELETON = (
    "model:\n"
    '  default: ""\n'
    '  provider: ""\n'
    "fallback_providers: []\n"
    "platform_toolsets:\n"
    "  api_server: [web]\n"
    "  cli: [web]\n"
    "plugins:\n"
    "  enabled:\n"
    "    - mcp-serve\n"
)


def _classify_entry(path: Path) -> str:
    """``absent`` or ``regular`` from ``lstat`` only. Non-regular entries raise."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return "absent"
        raise ValueError("config_open_failed") from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symlink_refused")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("config_not_regular")
    return "regular"


def _seed_bytes(template: Path | None) -> bytes:
    text = _load_template(_template_file(template))
    if text is None:
        return _SEED_SKELETON.encode("utf-8")
    return text.encode("utf-8")


def _create_exclusive(path: Path, payload: bytes) -> None:
    """Create ``path`` with ``O_CREAT|O_EXCL|O_NOFOLLOW``. Never opens an existing entry."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
    try:
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _refuse_open(exc, path.parent) from None
    try:
        try:
            fd = os.open(path.name, flags, _SEED_FILE_MODE, dir_fd=dirfd)
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise _refuse_open(exc, path) from None
            if _classify_entry(path) == "regular":
                return
            raise ValueError("config_open_failed") from None
        try:
            _write_all(fd, payload)
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)


def seed_path(path: Path, *, template: Path | None = None) -> int:
    """Create a missing config. Leave a regular file alone. Refuse anything else."""
    try:
        if _classify_entry(path) == "absent":
            _create_exclusive(path, _seed_bytes(template))
    except ValueError as exc:
        _emit("refuse", str(exc))
        return 1
    return 0


def _template_file(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit
    raw = (os.environ.get("HERMES_CONFIG_TEMPLATE") or "").strip()
    if raw:
        return Path(raw)
    return Path("/opt/jarvise/hermes-config.yaml.template")


def _load_template(path: Path) -> str | None:
    try:
        text, _seen = _read_nofollow(path)
    except ValueError as exc:
        if str(exc) == "config_missing":
            return None
        raise
    return _normalize_newlines(text)


def _commit_parsed(
    path: Path,
    raw_text: str,
    parsed_out: str,
    *,
    seen: os.stat_result,
    backup: bool,
    rolling_back: bool,
    enabled: bool,
) -> int:
    """Write ``parsed_out`` as given. Equal parse views do not write.

    ``parsed_out`` already carries the endings to keep, and a leading BOM
    when the source file had one.
    """
    if _parse_view(parsed_out) == _parse_view(raw_text):
        return 0
    try:
        _commit_config(path, raw_text, parsed_out, backup=backup, expected=seen)
    except ValueError as exc:
        # (a) A rollback that does not land must not exit 0 while MCP stays on.
        if rolling_back:
            _emit("refuse", _ROLLBACK_UNCOMMITTED)
            return 1
        code = str(exc)
        if code == "config_changed" and not enabled:
            _emit("skip", code)
            return 0
        _emit("refuse", code)
        return 1
    except OSError:
        if rolling_back:
            _emit("refuse", _ROLLBACK_UNCOMMITTED)
            return 1
        _emit("refuse", "config_write_failed")
        return 1
    return 0


def _split_flag_off_records(body: bytes) -> list[tuple[bytes, bytes]]:
    """``(content, ending)`` records. Endings are only CRLF, LF, and CR."""
    parts: list[tuple[bytes, bytes]] = []
    start = 0
    index = 0
    size = len(body)
    while index < size:
        byte = body[index]
        if byte == 0x0D:
            ending = b"\r\n" if index + 1 < size and body[index + 1] == 0x0A else b"\r"
            parts.append((body[start:index], ending))
            index += len(ending)
            start = index
            continue
        if byte == 0x0A:
            parts.append((body[start:index], b"\n"))
            index += 1
            start = index
            continue
        index += 1
    if start < size:
        parts.append((body[start:], b""))
    return parts


def _split_flag_off_document(payload: bytes) -> tuple[bytes, list[tuple[bytes, bytes]]]:
    """Leading UTF-8 BOM, then flag-off records. Owner bytes are not decoded."""
    bom = _UTF8_BOM if payload.startswith(_UTF8_BOM) else b""
    return bom, _split_flag_off_records(payload[len(bom) :])


def _join_flag_off(bom: bytes, parts: list[tuple[bytes, bytes]]) -> bytes:
    return bom + b"".join(content + ending for content, ending in parts)


def _drop_flag_off_regions(
    parts: list[tuple[bytes, bytes]], regions: list[_Region]
) -> list[tuple[bytes, bytes]]:
    drop: set[int] = set()
    for region in regions:
        drop.update(range(region.open_index, region.close_index + 1))
    return [part for index, part in enumerate(parts) if index not in drop]


def _pair_column0_regions(parts: list[tuple[bytes, bytes]]) -> list[_Region] | None:
    """Pair exact column-zero marker lines for the three managed slots.

    ``None`` means there is no managed marker line, or the lines do not pair:
    an open without a close, a close without an open, nested markers, a close
    whose slot is not the open slot, or a second open of a slot that already
    closed. Slot names outside ``_MANAGED_SLOTS`` are not markers. A
    column-zero line counts even when it sits inside owner text a YAML parser
    would call a scalar. This function does not parse that text and does not
    decode it.
    """
    regions: list[_Region] = []
    open_index: int | None = None
    open_slot: str | None = None
    seen: set[str] = set()
    saw = False
    for index, (content, _ending) in enumerate(parts):
        opened = _OPEN_RE_BYTES.match(content)
        if opened is not None:
            saw = True
            slot = opened.group("slot").decode("ascii")
            if open_index is not None or slot in seen:
                return None
            open_index = index
            open_slot = slot
            continue
        closed = _CLOSE_RE_BYTES.match(content)
        if closed is not None:
            saw = True
            slot = closed.group("slot").decode("ascii")
            if open_index is None or slot != open_slot:
                return None
            regions.append(_Region(slot, open_index, index, ""))
            seen.add(slot)
            open_index = None
            open_slot = None
    if not saw or open_index is not None:
        return None
    return regions


def _read_nofollow_bytes(path: Path) -> tuple[bytes, os.stat_result]:
    """Read a regular file as raw bytes. The open is the symlink check.

    Same refusal codes as ``_read_nofollow`` for open, symlink, and
    non-regular files. Invalid UTF-8 stays in the payload.
    """
    try:
        dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise _refuse_open(exc, path.parent) from None
    try:
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        except OSError as exc:
            raise _refuse_open(exc, path) from None
        try:
            seen = os.fstat(fd)
            if not stat.S_ISREG(seen.st_mode):
                raise ValueError("config_not_regular")
            try:
                with os.fdopen(fd, "rb") as handle:
                    fd = -1
                    payload = handle.read()
            except OSError:
                raise ValueError("config_open_failed") from None
        finally:
            if fd >= 0:
                os.close(fd)
    finally:
        os.close(dirfd)
    return payload, seen


def _commit_flag_off(path: Path, original: bytes, new: bytes, seen: os.stat_result) -> int:
    """Commit a flag-off rollback. Post-replace fsync failure is not a rollback."""
    if original == new:
        return 0
    try:
        notice = _commit_config(path, original, new, backup=True, expected=seen, post_replace_ok=True)
    except ValueError:
        _emit("refuse", _ROLLBACK_UNCOMMITTED)
        return 1
    except OSError:
        _emit("refuse", _ROLLBACK_UNCOMMITTED)
        return 1
    if notice:
        _emit("note", notice)
    return 0


def _rollback_managed(
    path: Path,
    raw: bytes,
    regions: list[_Region],
    seen: os.stat_result,
) -> int:
    """Remove paired marker regions. Bytes outside them are not parsed."""
    bom, parts = _split_flag_off_document(raw)
    updated = _join_flag_off(bom, _drop_flag_off_regions(parts, regions))
    status = _commit_flag_off(path, raw, updated, seen)
    if status == 0 and updated != raw:
        print("[hermes-config] context_mcp_off")
    return status


def _process_flag_off(
    path: Path,
    raw: bytes,
    seen: os.stat_result,
    *,
    write: bool,
) -> int:
    """Flag off: strip paired column-zero marker regions, or leave the file."""
    _bom, parts = _split_flag_off_document(raw)
    regions = _pair_column0_regions(parts)
    if regions is None:
        _emit("skip", _PARSE_SKIP_CODE)
        return 0
    if not write:
        return 0
    return _rollback_managed(path, raw, regions, seen)


def _run_flag_off(path: Path, *, write: bool) -> int:
    """Flag-off entry. Does not use the flag-on text reader."""
    try:
        raw, seen = _read_nofollow_bytes(path)
    except ValueError as exc:
        code = str(exc)
        if code == "config_missing":
            return 0
        _emit("refuse", code)
        return 1
    return _process_flag_off(path, raw, seen, write=write)


def process_path(
    path: Path,
    *,
    write: bool = True,
    template: Path | None = None,
    enabled: bool | None = None,
) -> int:
    enabled_flag = context_mcp_enabled() if enabled is None else enabled
    if not enabled_flag:
        return _run_flag_off(path, write=write)
    try:
        raw_text, seen = _read_nofollow(path)
    except ValueError as exc:
        code = str(exc)
        if code == "config_missing":
            return 0
        # Flag-on still refuses. A skipped open would start Hermes
        # on a file this process never read.
        _emit("refuse", code)
        return 1
    # Flag on. Pair markers with the scalar scan, then validate. Flag-off
    # returned above and does not reach this parser.
    bom, parts = _split_document(raw_text)
    parse = _lf_from_parts(parts)
    try:
        _parse_regions(parse)
    except ValueError as exc:
        _emit("refuse", str(exc))
        return 1
    if not write:
        try:
            strip_and_validate(parse)
        except ValueError as exc:
            _emit("refuse", str(exc))
            return 1
        return 0
    template_text: str | None = None
    if enabled_flag:
        try:
            # Duplicate keys and unsupported root spellings refuse before migrate.
            # A single exact key outside the markers is migrate's ambiguous_mcp_servers.
            _scan_mcp(parse, key_placement=False)
        except ValueError as exc:
            _emit("refuse", str(exc))
            return 1
        try:
            template_text = _load_template(_template_file(template))
        except ValueError as exc:
            _emit("refuse", str(exc))
            return 1
        if template_text is None:
            _emit("refuse", "template_missing")
            return 1
    try:
        migrated_parts, migrated_changed, reason = _migrate_parts(parts, template_text, enabled=enabled_flag)
    except ValueError as exc:
        _emit("refuse", str(exc))
        return 1
    migrated = _lf_from_parts(migrated_parts)
    try:
        out, skills_changed = strip_and_validate(migrated)
    except ValueError as exc:
        _emit("refuse", str(exc))
        return 1
    ended = bom + _join_ended(_parts_after_validate(migrated_parts, out))
    status = _commit_parsed(
        path,
        raw_text,
        ended,
        seen=seen,
        backup=migrated_changed,
        rolling_back=False,
        enabled=enabled_flag,
    )
    if status != 0:
        return status
    if _normalize_newlines(out) == parse:
        return 0
    if skills_changed:
        print("[hermes-config] stripped skills from platform_toolsets")
    if migrated_changed and reason:
        print(f"[hermes-config] {reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "config",
        nargs="?",
        default="",
        help="Path to config.yaml (default: $HERMES_HOME/config.yaml)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate only; do not write",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Create the config only when lstat says it is absent",
    )
    parser.add_argument(
        "--template",
        default="",
        help="Template used when HERMES_CONTEXT_MCP=1 (default: $HERMES_CONFIG_TEMPLATE)",
    )
    args = parser.parse_args(argv)
    if args.config:
        path = Path(args.config)
    else:
        path = Path(os.environ.get("HERMES_HOME", "/opt/data")) / "config.yaml"
    template = Path(args.template) if args.template else None
    if args.seed:
        return seed_path(path, template=template)
    return process_path(path, write=not args.check, template=template)


if __name__ == "__main__":
    raise SystemExit(main())
