"""Unit tests for infra/docker/hermes_config_toolsets.py (F4 / R2 / R3)."""

from __future__ import annotations

import errno
import hashlib
import importlib.util
import os
import re
import shutil
import signal
import socket
import stat
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "infra" / "docker" / "hermes_config_toolsets.py"
# How long a seed call may block before the test treats it as a FIFO open.
_SEED_BLOCK_TIMEOUT_S = 2.0


def _load():
    spec = importlib.util.spec_from_file_location("hermes_config_toolsets", HELPER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_config_toolsets"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _context_mcp_env_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HERMES_CONTEXT_MCP", raising=False)
    monkeypatch.delenv("HERMES_CONFIG_TEMPLATE", raising=False)


_SECRET_MARKER = "SYNTHETIC-SECRET-MARKER"


def _assert_secret_absent(*blobs: str) -> None:
    for blob in blobs:
        assert _SECRET_MARKER not in blob


def test_validation_errors_do_not_echo_toolset_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both parsers must refuse a bad toolset without printing the value."""
    mod = _load()
    bodies = (
        f"platform_toolsets:\n  api_server: [{_SECRET_MARKER}]\n  cli: [web]\n",
        f"platform_toolsets:\n  api_server:\n    - {_SECRET_MARKER}\n  cli:\n    - web\n",
        f"platform_toolsets:\n  api_server: [web]\n  cli: [{_SECRET_MARKER}]\n",
        f"platform_toolsets:\n  api_server:\n    - web\n  cli:\n    - {_SECRET_MARKER}\n",
        (f"platform_toolsets:\n  {_SECRET_MARKER}: [web]\n  api_server: [web]\n  cli: [web]\n"),
    )
    for use_yaml in (True, False):
        monkeypatch.setattr(mod, "_HAS_YAML", use_yaml)
        for index, body in enumerate(bodies):
            try:
                mod.strip_and_validate(body)
            except ValueError as exc:
                _assert_secret_absent(str(exc))
            else:
                if not use_yaml or _SECRET_MARKER + ":" not in body:
                    raise AssertionError("expected a validation error")
            path = tmp_path / f"{int(use_yaml)}-{index}.yaml"
            path.write_text(body, encoding="utf-8")
            for write in (True, False):
                # No managed markers: flag-off does not validate owner toolsets.
                code = mod.process_path(path, write=write, template=TEMPLATE, enabled=False)
                logged = _quiet(capsys)
                _assert_secret_absent(logged)
                assert code == 0
                assert "config_parse_skipped" in logged
                assert "refuse:" not in logged
                assert path.read_text(encoding="utf-8") == body


def test_block_list_strips_skills_and_validates(tmp_path: Path) -> None:
    mod = _load()
    text = (
        "model:\n  default: keep-me\n  provider: openrouter\n"
        "platform_toolsets:\n"
        "  api_server:\n    - web\n    - skills\n"
        "  cli:\n    - web\n"
    )
    out, changed = mod.strip_and_validate(text)
    assert changed is True
    assert "keep-me" in out
    assert "- skills" not in out
    out2, changed2 = mod.strip_and_validate(out)
    assert changed2 is False
    assert out2 == out


def test_flow_list_strips_skills() -> None:
    mod = _load()
    text = "platform_toolsets:\n  api_server: [web, skills]\n  cli: [web]\n"
    out, changed = mod.strip_and_validate(text)
    assert changed is True
    again, changed2 = mod.strip_and_validate(out)
    assert changed2 is False
    assert again == out


def test_nested_skills_mapping_ignored() -> None:
    mod = _load()
    text = (
        "plugins:\n  entries:\n    mcp-serve:\n      skills:\n        foo: 1\n"
        "platform_toolsets:\n  api_server: [web]\n  cli: [web]\n"
    )
    out, changed = mod.strip_and_validate(text)
    assert changed is False
    assert out == text
    assert "skills:" in out


def test_unsafe_terminal_refused() -> None:
    mod = _load()
    text = "platform_toolsets:\n  api_server: [web, terminal]\n  cli: [web]\n"
    with pytest.raises(ValueError, match="unsafe_toolset"):
        mod.strip_and_validate(text)


def test_unsafe_skill_manage_refused() -> None:
    mod = _load()
    text = "platform_toolsets:\n  api_server: [web, skill_manage]\n  cli: [web]\n"
    with pytest.raises(ValueError, match="unsafe_toolset"):
        mod.strip_and_validate(text)


def test_process_path_leaves_unmarked_owner_toolsets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flag off does not strip skills or refuse an unsafe list when no marker exists."""
    mod = _load()
    path = tmp_path / "config.yaml"
    original = "platform_toolsets:\n  api_server:\n    - skills\n    - web\n  cli:\n    - web\n"
    path.write_text(original, encoding="utf-8")
    assert mod.process_path(path, write=True) == 0
    assert path.read_text(encoding="utf-8") == original
    assert "config_parse_skipped" in _quiet(capsys)
    assert mod.process_path(path, write=False) == 0
    assert path.read_text(encoding="utf-8") == original
    bad = tmp_path / "bad.yaml"
    bad_text = "platform_toolsets:\n  api_server: [terminal]\n  cli: [web]\n"
    bad.write_text(bad_text, encoding="utf-8")
    assert mod.process_path(bad, write=True) == 0
    assert bad.read_text(encoding="utf-8") == bad_text
    logged = _quiet(capsys)
    assert "config_parse_skipped" in logged
    assert "terminal" not in logged
    assert "refuse:" not in logged


def test_structural_fallback_r2_r3(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production path without PyYAML: fail closed + descending edits (R2/R3)."""
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)

    # Quoted root key refused.
    with pytest.raises(ValueError, match="quoted_key"):
        mod.strip_and_validate('"platform_toolsets":\n  api_server: [web, terminal]\n  cli: [web]\n')

    # Nested/extra direct children refused; must not mask managed lists (S1).
    with pytest.raises(ValueError, match="unsupported_toolset_key|unsafe_toolset"):
        mod.strip_and_validate(
            "platform_toolsets:\n"
            "  api_server: [web, terminal]\n"
            "  cli: [web]\n"
            "  extra:\n"
            "    api_server: [web]\n"
        )

    # Quoted duplicate managed key at nested indent refused (S1).
    with pytest.raises(ValueError, match="quoted_key"):
        mod.strip_and_validate(
            'platform_toolsets:\n  api_server: [web]\n  "api_server": [web, terminal]\n  cli: [web]\n'
        )
    with pytest.raises(ValueError, match="quoted_key"):
        mod.strip_and_validate(
            "platform_toolsets:\n  api_server: [web]\n  'api_server': [web, terminal]\n  cli: [web]\n"
        )

    # Explicit root key after a safe block must not override api_server (T4).
    with pytest.raises(ValueError, match="explicit_key_unsupported"):
        mod.strip_and_validate(
            "platform_toolsets:\n"
            "  api_server: [web]\n"
            "  cli: [web]\n"
            "? platform_toolsets\n"
            ": {api_server: [web, terminal], cli: [web]}\n"
        )

    # Standard / verbatim tags must not override the safe block (U4).
    with pytest.raises(ValueError, match="tag_unsupported"):
        mod.strip_and_validate(
            "platform_toolsets:\n"
            "  api_server: [web]\n"
            "  cli: [web]\n"
            "!!str platform_toolsets:\n"
            "  api_server: [web, terminal]\n"
            "  cli: [web]\n"
        )
    with pytest.raises(ValueError, match="tag_unsupported"):
        mod.strip_and_validate(
            "platform_toolsets:\n"
            "  api_server: [web]\n"
            "  cli: [web]\n"
            "!<tag:yaml.org,2002:str> platform_toolsets:\n"
            "  api_server: [web, terminal]\n"
            "  cli: [web]\n"
        )

    # Missing platform_toolsets refused.
    with pytest.raises(ValueError, match="missing_platform_toolsets"):
        mod.strip_and_validate("model:\n  default: x\n")

    # Merge refused.
    with pytest.raises(ValueError, match="merge_unsupported"):
        mod.strip_and_validate("platform_toolsets:\n  <<: {x: 1}\n  api_server: [web]\n  cli: [web]\n")
    # Alias refused (no anchor defined in this snippet).
    with pytest.raises(ValueError, match="alias_unsupported"):
        mod.strip_and_validate("platform_toolsets:\n  api_server: *d\n  cli: [web]\n")

    # cli before api_server: strip both skills, keep model (R3).
    text = (
        "platform_toolsets:\n"
        "  cli:\n    - web\n    - skills\n"
        "  api_server:\n    - web\n    - skills\n"
        "model: {default: keep-me}\n"
    )
    out, changed = mod.strip_and_validate(text)
    assert changed is True
    assert "keep-me" in out
    assert "skills" not in [ln.strip() for ln in out.splitlines() if ln.strip().startswith("- ")]
    assert "- web" in out or "[web]" in out

    # Mixed flow + block.
    mixed = (
        "platform_toolsets:\n"
        "  api_server: [web, skills]\n"
        "  cli:\n    - web\n    - skills\n"
        "owner_key: preserved\n"
    )
    mout, mchanged = mod.strip_and_validate(mixed)
    assert mchanged is True
    assert "owner_key: preserved" in mout
    assert "skills" not in [ln.strip() for ln in mout.splitlines() if "skills" in ln and "entries" not in ln]

    # V3: root block scalars must not certify as a mapping.
    with pytest.raises(ValueError, match="platform_toolsets_not_mapping"):
        mod.strip_and_validate("platform_toolsets: |\n  api_server: [web]\n  cli: [web]\n")
    with pytest.raises(ValueError, match="platform_toolsets_not_mapping"):
        mod.strip_and_validate("platform_toolsets: >\n  api_server: [web]\n  cli: [web]\n")
    with pytest.raises(ValueError, match="platform_toolsets_not_mapping"):
        mod.strip_and_validate("platform_toolsets: |-\n  api_server: [web]\n  cli: [web]\n")

    # V3: managed-child block scalars are not lists.
    with pytest.raises(ValueError, match="toolset_not_list:api_server"):
        mod.strip_and_validate("platform_toolsets:\n  api_server: |\n    - web\n  cli: [web]\n")
    with pytest.raises(ValueError, match="toolset_not_list:cli"):
        mod.strip_and_validate("platform_toolsets:\n  api_server: [web]\n  cli: >\n    - web\n")

    # W2: explicit indentation / chomp orders must not certify as lists.
    for indicator in ("|2", "|-2", "|2-", ">2", ">2-"):
        with pytest.raises(ValueError, match="toolset_not_list:api_server"):
            mod.strip_and_validate(
                f"platform_toolsets:\n  api_server: {indicator}\n    - web\n  cli: [web]\n"
            )
        with pytest.raises(ValueError, match="toolset_not_list:cli"):
            mod.strip_and_validate(
                f"platform_toolsets:\n  api_server: [web]\n  cli: {indicator}\n    - web\n"
            )

    # W3: comment-only root introducer remains a valid empty mapping.
    commented = "platform_toolsets: # research only\n  api_server: [web]\n  cli: [web]\n"
    cout, cchanged = mod.strip_and_validate(commented)
    assert cchanged is False
    assert cout == commented
    with pytest.raises(ValueError, match="platform_toolsets_not_mapping"):
        mod.strip_and_validate("platform_toolsets: | # bad\n  api_server: [web]\n  cli: [web]\n")


def test_context_toolset_is_allowed_only_on_api_server() -> None:
    mod = _load()
    text = (ROOT / "config" / "hermes" / "config.yaml.template").read_text(encoding="utf-8")
    out, changed = mod.strip_and_validate(text)
    assert changed is False
    assert "mcp-jarvise-context" in out
    saved = mod._HAS_YAML
    mod._HAS_YAML = False
    try:
        structural, structural_changed = mod.strip_and_validate(text)
    finally:
        mod._HAS_YAML = saved
    assert structural_changed is False
    assert structural == text
    ok, ok_changed = mod.strip_and_validate(
        "platform_toolsets:\n  api_server: [web, mcp-jarvise-context]\n  cli: [web, no_mcp]\n"
    )
    assert ok_changed is False
    assert "mcp-jarvise-context" in ok
    with pytest.raises(ValueError, match="unsafe_toolset:cli"):
        mod.strip_and_validate("platform_toolsets:\n  api_server: [web]\n  cli: [web, mcp-jarvise-context]\n")
    with pytest.raises(ValueError, match="unsafe_toolset:api_server"):
        mod.strip_and_validate("platform_toolsets:\n  api_server: [web, terminal]\n  cli: [web, no_mcp]\n")


TEMPLATE = ROOT / "config" / "hermes" / "config.yaml.template"
_VPS = """\
# OWNER-NOTE-KEEP
model:
  default: ""
  provider: openrouter
fallback_providers: []
plugins:
  enabled:
    - mcp-serve
platform_toolsets:
  api_server:
    - web
  cli:
    - web
# tail stays
"""
_TOKEN = "LITERALTOKENVALUE99"
_SENTINEL = "OWNER-CONFIG-SENTINEL"


def _quiet(capsys: pytest.CaptureFixture[str]) -> str:
    captured = capsys.readouterr()
    return captured.out + captured.err


def _assert_no_secrets(blob: str) -> None:
    assert _TOKEN not in blob
    assert _SENTINEL not in blob
    assert "OWNER-NOTE-KEEP" not in blob
    assert "http://evil.example/mcp" not in blob
    assert "doctrine_search" not in blob
    assert "openrouter" not in blob


def _mcp_region(mod: object, text: str):
    return next(region for region in mod._parse_regions(text) if region.slot == "mcp_servers")  # type: ignore[attr-defined]


def _replace_mcp(mod: object, interior: str) -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    region = _mcp_region(mod, text)
    lines = text.splitlines(keepends=True)
    body = interior if interior.endswith("\n") else interior + "\n"
    return "".join([*lines[: region.open_index + 1], body, *lines[region.close_index :]])


def test_template_include_matches_the_context_tool_allowlist() -> None:
    """tools.include is the context tools, in TOOL_NAMES order."""
    from jarvise_context_mcp.constants import DOCTRINE_TOOL, TOOL_NAMES

    mod = _load()
    region = _mcp_region(mod, TEMPLATE.read_text(encoding="utf-8"))
    rows = mod._code_lines(region.interior)
    include_at = next(i for i, (_indent, line) in enumerate(rows) if line.startswith("include:"))
    include, _index = mod._take_include(rows, include_at)
    assert tuple(include) == TOOL_NAMES
    assert set(include) == mod._ALLOWED_MCP_TOOLS
    assert {"session_clock_info", "external_macro_snapshot"} <= set(include) & mod._ALLOWED_MCP_TOOLS
    assert DOCTRINE_TOOL not in include
    assert DOCTRINE_TOOL not in mod._ALLOWED_MCP_TOOLS


def test_template_on_is_a_noop_and_off_drops_only_markers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    original = TEMPLATE.read_text(encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(original, encoding="utf-8")
    stamp = path.stat().st_mtime_ns
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    assert path.read_text(encoding="utf-8") == original
    assert path.stat().st_mtime_ns == stamp

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    stripped = path.read_text(encoding="utf-8")
    assert "mcp_servers:" not in stripped
    assert "- mcp-jarvise-context" not in stripped
    assert "- no_mcp" not in stripped
    assert "- web" in stripped
    assert "platforms:" in stripped
    assert "HTTP MCP client" in stripped
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in stripped
    assert "jarvise-context-mcp (managed)" not in stripped
    quiet = _quiet(capsys)
    assert "context_mcp_off" in quiet
    _assert_no_secrets(quiet)
    again = path.stat().st_mtime_ns
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.stat().st_mtime_ns == again
    assert path.read_text(encoding="utf-8") == stripped


def test_vps_web_only_round_trip_is_idempotent(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load()
    path = tmp_path / "config.yaml"
    path.write_text(_VPS, encoding="utf-8")
    path.chmod(0o640)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    migrated = path.read_text(encoding="utf-8")
    assert migrated != _VPS
    assert "# OWNER-NOTE-KEEP\n" in migrated
    assert "# tail stays\n" in migrated
    assert "provider: openrouter\n" in migrated
    assert "- mcp-jarvise-context" in migrated
    assert "- no_mcp" in migrated
    assert "mcp_servers:" in migrated
    assert "Bearer ${JARVISE_CONTEXT_MCP_TOKEN}" in migrated
    removed = mod._remove_regions(migrated, mod._parse_regions(migrated))
    assert removed == _VPS
    quiet = _quiet(capsys)
    assert "context_mcp_on" in quiet
    _assert_no_secrets(quiet)

    stamp = path.stat().st_mtime_ns
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    assert path.read_text(encoding="utf-8") == migrated
    assert path.stat().st_mtime_ns == stamp
    bak = tmp_path / "config.yaml.bak-pre-context-mcp"
    assert bak.read_text(encoding="utf-8") == _VPS
    assert bak.stat().st_mode & 0o777 == 0o640
    assert path.stat().st_mode & 0o777 == 0o640
    bak_stamp = bak.stat().st_mtime_ns

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == _VPS
    assert bak.read_text(encoding="utf-8") == _VPS
    assert bak.stat().st_mtime_ns == bak_stamp
    assert "context_mcp_off" in _quiet(capsys)


def test_existing_cli_no_mcp_is_not_duplicated(tmp_path: Path) -> None:
    mod = _load()
    original = _VPS.replace("  cli:\n    - web\n", "  cli:\n    - web\n    - no_mcp\n")
    path = tmp_path / "config.yaml"
    path.write_text(original, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    text = path.read_text(encoding="utf-8")
    assert text.count("- no_mcp") == 1
    assert "managed) cli" not in text
    assert "managed) api_server" in text
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == original


def test_ambiguous_files_are_not_edited(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load()
    cases = {
        "ambiguous_api_server_flow": (
            "platform_toolsets:\n  api_server: [web]\n  cli: [web]\n# OWNER-CONFIG-SENTINEL\n"
        ),
        "ambiguous_mcp_servers": (
            "platform_toolsets:\n  api_server:\n    - web\n  cli:\n    - web\n"
            "mcp_servers:\n  other: {}\n# OWNER-CONFIG-SENTINEL\n"
        ),
        "ambiguous_unmarked_toolset": (
            "platform_toolsets:\n  api_server:\n    - web\n    - mcp-jarvise-context\n"
            "  cli:\n    - web\n# OWNER-CONFIG-SENTINEL\n"
        ),
        "ambiguous_structure": (
            "platform_toolsets:\n  api_server: |\n    - web\n  cli:\n    - web\n# OWNER-CONFIG-SENTINEL\n"
        ),
        "marker_duplicate": (
            "# >>> jarvise-context-mcp (managed) api_server >>>\n"
            "    - mcp-jarvise-context\n"
            "# <<< jarvise-context-mcp (managed) api_server <<<\n"
            "# >>> jarvise-context-mcp (managed) api_server >>>\n"
            "    - mcp-jarvise-context\n"
            "# <<< jarvise-context-mcp (managed) api_server <<<\n"
            "platform_toolsets:\n  api_server:\n    - web\n  cli:\n    - web\n"
            "# OWNER-CONFIG-SENTINEL\n"
        ),
    }
    for code, text in cases.items():
        path = tmp_path / f"{code}.yaml"
        path.write_text(text, encoding="utf-8")
        assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 1
        assert path.read_text(encoding="utf-8") == text
        blob = _quiet(capsys)
        assert code in blob
        _assert_no_secrets(blob)
        # No paired markers, or a duplicate open: flag-off does not edit.
        off = mod.process_path(path, write=True, template=TEMPLATE, enabled=False)
        assert off == 0
        assert path.read_text(encoding="utf-8") == text
        off_blob = _quiet(capsys)
        assert "config_parse_skipped" in off_blob
        assert "refuse:" not in off_blob
        assert code not in off_blob
        _assert_no_secrets(off_blob)

    no_newline = "platform_toolsets:\n  api_server:\n    - web\n  cli:\n    - web"
    path = tmp_path / "no-newline.yaml"
    path.write_text(no_newline, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 1
    assert path.read_text(encoding="utf-8") == no_newline
    assert "ambiguous_structure" in _quiet(capsys)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == no_newline


def _call_within(seconds: float, fn):
    def _expire(signum: int, frame: object) -> None:
        raise TimeoutError("seed blocked")

    previous = signal.signal(signal.SIGALRM, _expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return fn()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def test_seed_refuses_fifo_symlink_dir_and_socket(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load()
    fifo = tmp_path / "fifo.yaml"
    os.mkfifo(fifo)
    link = tmp_path / "link.yaml"
    target = tmp_path / "target.yaml"
    target.write_text("owner: keep\n", encoding="utf-8")
    link.symlink_to(target)
    directory = tmp_path / "dir.yaml"
    directory.mkdir()
    # AF_UNIX paths on macOS must stay under 104 bytes. pytest's tmp_path does not.
    short = Path(tempfile.mkdtemp(prefix="jvseed"))
    sock_path = short / "sock.yaml"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(sock_path))
    cases = (
        (fifo, "config_not_regular"),
        (link, "symlink_refused"),
        (directory, "config_not_regular"),
        (sock_path, "config_not_regular"),
    )
    try:
        for path, code in cases:
            before = os.lstat(path)
            result = _call_within(
                _SEED_BLOCK_TIMEOUT_S,
                lambda path=path: mod.main(["--seed", str(path), "--template", str(TEMPLATE)]),
            )
            assert result == 1
            assert code in _quiet(capsys)
            after = os.lstat(path)
            assert after.st_ino == before.st_ino
        assert target.read_text(encoding="utf-8") == "owner: keep\n"
    finally:
        server.close()
        shutil.rmtree(short, ignore_errors=True)


def test_seed_creates_when_absent_and_leaves_a_regular_file(tmp_path: Path) -> None:
    mod = _load()
    missing = tmp_path / "config.yaml"
    assert mod.main(["--seed", str(missing), "--template", str(TEMPLATE)]) == 0
    created = missing.read_text(encoding="utf-8")
    assert created == TEMPLATE.read_text(encoding="utf-8")
    assert stat.S_ISREG(missing.lstat().st_mode)
    missing.write_text("owner: stay\n", encoding="utf-8")
    assert mod.main(["--seed", str(missing), "--template", str(TEMPLATE)]) == 0
    assert missing.read_text(encoding="utf-8") == "owner: stay\n"


def test_symlink_and_backup_are_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load()
    real = tmp_path / "real.yaml"
    real.write_text(_VPS, encoding="utf-8")
    link = tmp_path / "config.yaml"
    link.symlink_to(real)
    assert mod.process_path(link, write=True, template=TEMPLATE, enabled=True) == 1
    assert real.read_text(encoding="utf-8") == _VPS
    assert "symlink_refused" in _quiet(capsys)

    parent = tmp_path / "real-dir"
    parent.mkdir()
    cfg = parent / "config.yaml"
    cfg.write_text(_VPS, encoding="utf-8")
    linked = tmp_path / "linked-dir"
    linked.symlink_to(parent, target_is_directory=True)
    assert mod.process_path(linked / "config.yaml", write=True, template=TEMPLATE, enabled=True) == 1
    assert cfg.read_text(encoding="utf-8") == _VPS

    plain = tmp_path / "plain.yaml"
    plain.write_text(_VPS, encoding="utf-8")
    other = tmp_path / "other.txt"
    other.write_text("keep-bak", encoding="utf-8")
    bak = tmp_path / "plain.yaml.bak-pre-context-mcp"
    bak.symlink_to(other)
    assert mod.process_path(plain, write=True, template=TEMPLATE, enabled=True) == 1
    assert plain.read_text(encoding="utf-8") == _VPS
    assert other.read_text(encoding="utf-8") == "keep-bak"
    blob = _quiet(capsys)
    assert "symlink_refused" in blob
    _assert_no_secrets(blob)

    missing = tmp_path / "no-template.yaml"
    bare = tmp_path / "bare.yaml"
    bare.write_text(_VPS, encoding="utf-8")
    assert mod.process_path(bare, write=True, template=missing, enabled=True) == 1
    assert bare.read_text(encoding="utf-8") == _VPS
    assert "template_missing" in _quiet(capsys)


def test_check_does_not_migrate(tmp_path: Path) -> None:
    mod = _load()
    path = tmp_path / "config.yaml"
    path.write_text(_VPS, encoding="utf-8")
    assert mod.process_path(path, write=False, template=TEMPLATE, enabled=True) == 0
    assert path.read_text(encoding="utf-8") == _VPS


@pytest.mark.parametrize("use_yaml", [True, False])
def test_mcp_servers_content_is_rejected(
    use_yaml: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    if use_yaml and not mod._HAS_YAML:
        pytest.skip("PyYAML is not installed")
    monkeypatch.setattr(mod, "_HAS_YAML", use_yaml)
    interior = _mcp_region(mod, TEMPLATE.read_text(encoding="utf-8")).interior
    mutations = {
        "mcp_tool_rejected": interior.replace(
            "        - recent_digests\n",
            "        - recent_digests\n        - doctrine_search\n",
        ),
        "mcp_server_rejected": interior.replace("jarvise-context:", "other-server:"),
        "mcp_url_rejected": interior.replace(
            "http://jarvise-context-mcp:8095/mcp", "http://evil.example/mcp"
        ),
        "mcp_auth_rejected": interior.replace("Bearer ${JARVISE_CONTEXT_MCP_TOKEN}", f"Bearer {_TOKEN}"),
        "mcp_sampling_enabled": interior.replace("enabled: false", "enabled: true"),
    }
    for code, body in mutations.items():
        text = _replace_mcp(mod, body) + f"# {_SENTINEL}\n"
        with pytest.raises(ValueError, match=code):
            mod.strip_and_validate(text)
        path = tmp_path / f"{code}-{use_yaml}.yaml"
        path.write_text(text, encoding="utf-8")
        # Flag off, --check: do not validate the managed interior.
        assert mod.process_path(path, write=False) == 0
        assert path.read_text(encoding="utf-8") == text
        blob = _quiet(capsys)
        assert code not in blob
        assert "refuse:" not in blob
        _assert_no_secrets(blob)

    outside = _VPS + "mcp_servers:\n  jarvise-context:\n    url: http://evil.example/mcp\n"
    with pytest.raises(ValueError, match="mcp_servers_outside_managed"):
        mod.strip_and_validate(outside)
    path = tmp_path / f"outside-{use_yaml}.yaml"
    path.write_text(outside, encoding="utf-8")
    assert mod.process_path(path, write=False) == 0
    assert path.read_text(encoding="utf-8") == outside
    blob = _quiet(capsys)
    assert "config_parse_skipped" in blob
    assert "http://evil.example" not in blob
    _assert_no_secrets(blob)
    assert mod.process_path(path, write=False, enabled=True) == 1
    assert path.read_text(encoding="utf-8") == outside
    assert "mcp_servers_outside_managed" in _quiet(capsys)

    missing = interior.replace("        - macro_context\n", "")
    with pytest.raises(ValueError, match="mcp_tool_rejected"):
        mod.strip_and_validate(_replace_mcp(mod, missing))


def _platform() -> str:
    return "platform_toolsets:\n  api_server:\n    - web\n  cli:\n    - web\n"


@pytest.mark.parametrize("use_yaml", [True, False])
def test_mcp_mapping_rejects_hidden_and_alternate_keys(
    use_yaml: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    if use_yaml and not mod._HAS_YAML:
        pytest.skip("PyYAML is not installed")
    monkeypatch.setattr(mod, "_HAS_YAML", use_yaml)
    base = TEMPLATE.read_text(encoding="utf-8")
    region = _mcp_region(mod, base)
    lines = base.splitlines(keepends=True)
    sibling = "".join(
        [
            *lines[: region.close_index + 1],
            "  other: {url: http://evil.example/mcp}\n",
            *lines[region.close_index + 1 :],
        ]
    )
    untouched = [
        ("mcp_server_rejected", sibling),
        (
            "mcp_servers_invalid",
            _platform() + "? mcp_servers\n: {jarvise-context: {url: http://evil.example/mcp}}\n",
        ),
        ("mcp_servers_invalid", _platform() + "mcp_servers: {}\n"),
        (
            "mcp_servers_invalid",
            _platform() + "mcp_servers: {jarvise-context: {url: http://evil.example/mcp}}\n",
        ),
        ("mcp_servers_invalid", _platform() + "mcp_servers: &hook\n  jarvise-context: {}\n"),
        ("mcp_servers_invalid", _platform() + "&hook mcp_servers:\n  jarvise-context: {}\n"),
        (
            "mcp_servers_invalid",
            base + "mcp_servers:\n  jarvise-context:\n    url: http://evil.example/mcp\n",
        ),
    ]
    for index, (code, text) in enumerate(untouched):
        with pytest.raises(ValueError, match=code):
            mod.strip_and_validate(text)
        path = tmp_path / f"form-{use_yaml}-{index}.yaml"
        path.write_text(text, encoding="utf-8")
        # Indexes 0 and 6 still contain managed markers (or a real root key beside them).
        # The other rows are unsupported spellings with nothing to roll back.
        has_managed = index in {0, 6}
        for enabled, write in ((True, True), (False, True), (True, False), (False, False)):
            path.write_text(text, encoding="utf-8")
            status = mod.process_path(path, write=write, template=TEMPLATE, enabled=enabled)
            blob = _quiet(capsys)
            if enabled:
                assert status == 1
                assert path.read_text(encoding="utf-8") == text
                assert code in blob
            elif write and has_managed:
                assert status == 0
                assert path.read_bytes() == _outside_managed(text.encode("utf-8"))
                assert b"jarvise-context-mcp (managed)" not in path.read_bytes()
                assert "refuse:" not in blob
                assert "context_mcp_off" in blob
            else:
                assert status == 0
                assert path.read_text(encoding="utf-8") == text
                if not has_managed:
                    assert _PARSE_SKIP in blob
                assert "refuse:" not in blob
            assert "http://evil.example" not in blob
            _assert_no_secrets(blob)
    quoted = (
        _platform() + '"mcp_servers":\n  jarvise-context: {}\n',
        _platform() + "'mcp_servers':\n  jarvise-context: {}\n",
    )
    for index, text in enumerate(quoted):
        with pytest.raises(ValueError, match="mcp_servers_invalid"):
            mod.strip_and_validate(text)
        path = tmp_path / f"quoted-{use_yaml}-{index}.yaml"
        path.write_text(text, encoding="utf-8")
        for enabled, write in ((True, True), (False, True), (True, False), (False, False)):
            status = mod.process_path(path, write=write, template=TEMPLATE, enabled=enabled)
            assert path.read_text(encoding="utf-8") == text
            blob = _quiet(capsys)
            if enabled:
                assert status == 1
                assert "mcp_servers_invalid" in blob
            else:
                assert status == 0
                assert _PARSE_SKIP in blob
            _assert_no_secrets(blob)
    anchored = _replace_mcp(
        mod, region.interior.replace("  jarvise-context:\n", "  jarvise-context: &hook\n", 1)
    )
    merged = _replace_mcp(
        mod, region.interior.replace("    sampling:\n", "    <<: *extra\n    sampling:\n", 1)
    )
    for text in (anchored, merged):
        with pytest.raises(ValueError, match="mcp_servers_invalid"):
            mod.strip_and_validate(text)
        path = tmp_path / "inside.yaml"
        path.write_text(text, encoding="utf-8")
        assert mod.process_path(path, write=False, template=TEMPLATE, enabled=False) == 0
        assert path.read_text(encoding="utf-8") == text
        blob = _quiet(capsys)
        assert "mcp_servers_invalid" not in blob
        assert "refuse:" not in blob
        _assert_no_secrets(blob)


def test_pyyaml_rejects_a_mapping_the_line_scan_missed(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load()
    if not mod._HAS_YAML:
        pytest.skip("PyYAML is not installed")

    def _miss(_text: str, *, key_placement: bool = True) -> str | None:
        return None

    monkeypatch.setattr(mod, "_scan_mcp", _miss)
    text = _platform() + "mcp_servers:\n  other:\n    url: http://evil.example/mcp\n"
    with pytest.raises(ValueError, match="mcp_servers_invalid"):
        mod._validate_mcp_servers(text)


def test_flag_off_drops_managed_regions_beside_a_block_scalar(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unrelated block scalar must not keep an enabled context MCP when the flag is off."""
    mod = _load()
    note = "note: |\n  owner line one\n  owner line two\n"
    text = note + TEMPLATE.read_text(encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_text(encoding="utf-8")
    assert updated.startswith(note)
    assert "jarvise-context-mcp (managed)" not in updated
    assert "mcp-jarvise-context" not in updated
    assert "- no_mcp" not in updated
    assert "- web" in updated
    _assert_no_secrets(_quiet(capsys))


def test_flag_off_strips_markers_beside_a_tab_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A tab-indented line is owner text. Flag-off still strips column-zero markers."""
    mod = _load()
    note = "note: |\n\thidden\n"
    text = note + TEMPLATE.read_text(encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_text(encoding="utf-8")
    assert updated.startswith(note)
    assert "\thidden\n" in updated
    assert "jarvise-context-mcp (managed)" not in updated
    blob = _quiet(capsys)
    assert "ambiguous_scalar" not in blob
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob


def test_marker_text_inside_a_block_scalar_is_not_removed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Indented marker text is not a marker. A column-zero line inside a quote is.

    The quoted open has no close before the template's next open, so the marker
    set is malformed. Flag-off leaves the whole file unchanged.
    """
    mod = _load()
    scalar = (
        "note: |\n"
        "  # >>> jarvise-context-mcp (managed) api_server >>>\n"
        "  hidden-marker-body\n"
        "  # <<< jarvise-context-mcp (managed) api_server <<<\n"
    )
    quoted = 'quote: "\n# >>> jarvise-context-mcp (managed) cli >>>\nquoted-marker-body\n"\n'
    text = scalar + quoted + TEMPLATE.read_text(encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert "hidden-marker-body" in text
    assert "quoted-marker-body" in text
    assert "mcp-jarvise-context" in text
    blob = _quiet(capsys)
    assert "config_parse_skipped" in blob
    assert "refuse:" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    "intro",
    [
        "note:\n  - |\n",
        "note:\n  - >\n",
        "note:\n  - |-\n",
        "note:\n  - >+\n",
        "note:\n  - |2\n",
        "note:\n  - |+2\n",
        "note: |-\n",
        "note: >+\n",
        "note: |2\n",
        "note: |+2\n",
        "note: |-2\n",
    ],
)
def test_markers_inside_block_scalars_stay_put(
    intro: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    body = (
        "        # >>> jarvise-context-mcp (managed) api_server >>>\n"
        "        hidden-marker-body\n"
        "        # <<< jarvise-context-mcp (managed) api_server <<<\n"
    )
    text = intro + body + _platform()
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_text(encoding="utf-8")
    assert body in updated
    assert "hidden-marker-body" in updated
    _assert_no_secrets(_quiet(capsys))


def test_symlink_is_refused_in_every_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    mod = _load()
    real = tmp_path / "real.yaml"
    real.write_text(_VPS, encoding="utf-8")
    link = tmp_path / "config.yaml"
    link.symlink_to(real)
    parent = tmp_path / "real-dir"
    parent.mkdir()
    cfg = parent / "config.yaml"
    cfg.write_text(_VPS, encoding="utf-8")
    linked = tmp_path / "linked-dir"
    linked.symlink_to(parent, target_is_directory=True)
    targets = (link, linked / "config.yaml")
    for path in targets:
        for enabled, write in ((True, True), (False, True), (True, False), (False, False)):
            assert mod.process_path(path, write=write, template=TEMPLATE, enabled=enabled) == 1
            blob = _quiet(capsys)
            assert "symlink_refused" in blob
            _assert_no_secrets(blob)
    assert real.read_text(encoding="utf-8") == _VPS
    assert cfg.read_text(encoding="utf-8") == _VPS


def test_same_size_edit_with_restored_mtime_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An in-place rewrite that keeps size and mtime must not pass the unchanged check."""
    mod = _load()
    real = mod._require_unchanged

    def _poke(dirfd: int, name: str, expected: os.stat_result, *args: object, **kwargs: object) -> None:
        fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=dirfd)
        try:
            os.pwrite(fd, b"P", 0)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.utime(
            name,
            ns=(expected.st_atime_ns, expected.st_mtime_ns),
            dir_fd=dirfd,
            follow_symlinks=False,
        )
        real(dirfd, name, expected, *args, **kwargs)

    monkeypatch.setattr(mod, "_require_unchanged", _poke)
    path = tmp_path / "config.yaml"
    path.write_text(TEMPLATE.read_text(encoding="utf-8"), encoding="utf-8")
    assert mod.process_path(path, write=True, enabled=False) == 1
    kept = path.read_text(encoding="utf-8")
    assert kept.startswith("P")
    assert "jarvise-context-mcp (managed)" in kept
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert "config_changed" not in blob


def test_config_changed_between_read_and_replace_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    real = mod._commit_config

    def race(
        path: Path,
        original: object,
        new: object,
        *,
        backup: bool,
        expected: object,
        **kwargs: object,
    ) -> None:
        path.write_bytes(path.read_bytes() + b"\n# raced\n")
        return real(path, original, new, backup=backup, expected=expected, **kwargs)

    monkeypatch.setattr(mod, "_commit_config", race)
    off_body = TEMPLATE.read_text(encoding="utf-8")
    off = tmp_path / "off.yaml"
    off.write_text(off_body, encoding="utf-8")
    assert mod.process_path(off, write=True, enabled=False) == 1
    assert off.read_text(encoding="utf-8") == off_body + "\n# raced\n"
    assert "jarvise-context-mcp (managed)" in off.read_text(encoding="utf-8")
    assert not (tmp_path / "off.yaml.bak-pre-context-mcp").exists()
    assert "rollback_uncommitted" in _quiet(capsys)

    on = tmp_path / "on.yaml"
    on.write_text(_VPS, encoding="utf-8")
    assert mod.process_path(on, write=True, template=TEMPLATE, enabled=True) == 1
    assert on.read_text(encoding="utf-8") == _VPS + "\n# raced\n"
    assert "mcp-jarvise-context" not in on.read_text(encoding="utf-8")
    blob = _quiet(capsys)
    assert "config_changed" in blob
    _assert_no_secrets(blob)


def test_context_mcp_flag_is_exact_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    for raw in ("", "0", "true", "yes", "1 ", " 1", " 1 "):
        assert mod.context_mcp_enabled(raw) is False
    assert mod.context_mcp_enabled("1") is True
    path = tmp_path / "config.yaml"
    path.write_text(_VPS, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONTEXT_MCP", " 1 ")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_text(encoding="utf-8") == _VPS
    monkeypatch.setenv("HERMES_CONTEXT_MCP", "1")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert "mcp_servers:" in path.read_text(encoding="utf-8")
    _assert_no_secrets(_quiet(capsys))


def _passes_flag_off(mod: object, text: str, tmp_path: Path, name: str) -> None:
    """Flag-off start path: the pre-scan must not refuse this document."""
    out, _changed = mod.strip_and_validate(text)  # type: ignore[attr-defined]
    assert out == text
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=False, template=TEMPLATE, enabled=False) == 0


def test_mcp_string_is_not_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    text = _platform() + 'system_prompt: "Example mcp_servers: {}"\n'
    _passes_flag_off(mod, text, tmp_path, "string.yaml")
    assert "mcp_servers_invalid" not in _quiet(capsys)
    comment = _platform() + "# mcp_servers: {}\n"
    _passes_flag_off(mod, comment, tmp_path, "comment.yaml")
    flow_value = _platform() + 'note: {text: "mcp_servers: {}"}\n'
    _passes_flag_off(mod, flow_value, tmp_path, "flow-value.yaml")
    closed = _platform() + '{note: "mcp_servers: {}"}\n'
    _passes_flag_off(mod, closed, tmp_path, "closed-flow.yaml")
    if mod._HAS_YAML:
        monkeypatch.undo()
        loaded = _load()
        assert loaded._HAS_YAML
        _passes_flag_off(loaded, text, tmp_path, "string-yaml.yaml")
        folded = _platform() + "system_prompt: |\n  Example mcp_servers: {}\n"
        _passes_flag_off(loaded, folded, tmp_path, "block-yaml.yaml")


@pytest.mark.parametrize(
    "header",
    ["|", ">", "|-", ">+", "|2", ">2-", "|+2", "!!str |", "&anchor |", "!!str >-"],
)
def test_mcp_block_scalar_body_is_not_a_key(
    header: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    text = _platform() + f"system_prompt: {header}\n  Example mcp_servers: {{}}\n"
    if header.startswith("!!"):
        assert mod._scan_mcp(text, key_placement=True) is None
        with pytest.raises(ValueError, match="tag_unsupported"):
            mod.strip_and_validate(text)
        return
    if header.startswith("&"):
        assert mod._scan_mcp(text, key_placement=True) is None
        with pytest.raises(ValueError, match="anchor_unsupported"):
            mod.strip_and_validate(text)
        return
    _passes_flag_off(mod, text, tmp_path, "block.yaml")
    assert "mcp_servers_invalid" not in _quiet(capsys)
    listed = _platform() + "notes:\n  - |\n    Example mcp_servers: {}\n"
    _passes_flag_off(mod, listed, tmp_path, "list-block.yaml")


def test_escaped_mcp_key_follows_the_plain_key_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    outside = _platform() + '"mcp_\\u0073ervers":\n  jarvise-context: {}\n'
    with pytest.raises(ValueError, match="mcp_servers_invalid"):
        mod.strip_and_validate(outside)
    path = tmp_path / "escaped.yaml"
    path.write_text(outside, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == outside
    assert _PARSE_SKIP in _quiet(capsys)

    literal = _platform() + "'mcp_\\u0073ervers':\n  jarvise-context: {}\n"
    with pytest.raises(ValueError, match="quoted_key_unsupported"):
        mod.strip_and_validate(literal)

    inside = TEMPLATE.read_text(encoding="utf-8").replace("mcp_servers:\n", '"mcp_\\u0073ervers":\n', 1)
    with pytest.raises(ValueError, match="mcp_servers_invalid"):
        mod.strip_and_validate(inside)
    kept = tmp_path / "inside.yaml"
    kept.write_text(inside, encoding="utf-8")
    assert mod.process_path(kept, write=False, template=TEMPLATE, enabled=True) == 1
    assert kept.read_text(encoding="utf-8") == inside
    fresh = _load()
    if fresh._HAS_YAML:
        with pytest.raises(ValueError, match="mcp_servers_invalid"):
            fresh.strip_and_validate(inside)


@pytest.mark.parametrize(
    "line",
    [
        '"mcp_\\u007":\n',
        '"mcp_\\qervers":\n',
        '"mcp_servers:\n',
        '"mcp_\\uD800ervers":\n',
        '"mcp_\\U00110000":\n',
        "?\n",
    ],
)
def test_undecodable_top_level_key_fails_closed(line: str, monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    text = _platform() + line
    with pytest.raises(ValueError, match="mcp_key_undecodable"):
        mod.strip_and_validate(text)


def test_open_fails_closed_in_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    missing = tmp_path / "absent.yaml"
    assert mod.process_path(missing, write=False, enabled=False) == 0

    directory = tmp_path / "dir.yaml"
    directory.mkdir()
    fifo = tmp_path / "fifo.yaml"
    mod.os.mkfifo(fifo)
    for path in (directory, fifo):
        for enabled, write in ((True, True), (False, True), (True, False), (False, False)):
            assert mod.process_path(path, write=write, template=TEMPLATE, enabled=enabled) == 1
            blob = _quiet(capsys)
            assert "config_not_regular" in blob
            _assert_no_secrets(blob)

    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"\xff\xfe")
    assert mod.process_path(bad, write=False, template=TEMPLATE, enabled=False) == 0
    assert bad.read_bytes() == b"\xff\xfe"
    skipped = _quiet(capsys)
    assert "config_parse_skipped" in skipped
    assert "config_unreadable" not in skipped
    assert mod.process_path(bad, write=False, template=TEMPLATE, enabled=True) == 1
    assert bad.read_bytes() == b"\xff\xfe"
    assert "config_unreadable" in _quiet(capsys)

    real = tmp_path / "real.yaml"
    real.write_text(_VPS, encoding="utf-8")
    link = tmp_path / "link.yaml"
    link.symlink_to(real)
    monkeypatch.setattr(Path, "is_symlink", lambda _self: False)
    assert mod.process_path(link, write=False, template=TEMPLATE, enabled=False) == 1
    assert real.read_text(encoding="utf-8") == _VPS
    assert "symlink_refused" in _quiet(capsys)

    plain = tmp_path / "plain.yaml"
    plain.write_text(_VPS, encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> int:
        raise OSError(mod.errno.EIO, "io")

    monkeypatch.setattr(mod.os, "open", _boom)
    assert mod.process_path(plain, write=True, template=TEMPLATE, enabled=False) == 1
    assert plain.read_text(encoding="utf-8") == _VPS
    assert "config_open_failed" in _quiet(capsys)


@pytest.mark.parametrize(
    "nested",
    [
        "notes: {mcp_servers: {}}\n",
        "notes:\n  mcp_servers: {}\n",
    ],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_nested_mcp_servers_is_not_a_root_key(
    nested: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A nested mcp_servers key is owner content. Only the document root is validated."""
    mod = _load()
    if use_yaml and not mod._HAS_YAML:
        pytest.skip("PyYAML is not installed")
    monkeypatch.setattr(mod, "_HAS_YAML", use_yaml)
    if not use_yaml:
        monkeypatch.setattr(mod, "yaml", None)
    text = _VPS + nested
    path = tmp_path / f"nested-{use_yaml}.yaml"
    path.write_text(text, encoding="utf-8")

    monkeypatch.delenv("HERMES_CONTEXT_MCP", raising=False)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_text(encoding="utf-8") == text

    monkeypatch.setenv("HERMES_CONTEXT_MCP", "0")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=False, template=TEMPLATE) == 0
    assert path.read_text(encoding="utf-8") == text

    monkeypatch.setenv("HERMES_CONTEXT_MCP", "1")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_text(encoding="utf-8")
    assert nested in updated
    assert "mcp-jarvise-context" in updated
    assert "# OWNER-NOTE-KEEP\n" in updated
    _assert_no_secrets(_quiet(capsys))


def _crlf(text: str) -> bytes:
    return text.replace("\n", "\r\n").encode("utf-8")


def _assert_crlf(payload: bytes) -> None:
    assert b"\r\n" in payload
    assert b"\n" not in payload.replace(b"\r\n", b"")


def test_crlf_flag_off_removes_managed_regions_and_keeps_crlf(tmp_path: Path) -> None:
    mod = _load()
    raw = _crlf(TEMPLATE.read_text(encoding="utf-8"))
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_bytes()
    _assert_crlf(updated)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert b"mcp-jarvise-context" not in updated
    assert b"# Research-only: web plus the context MCP toolset.\r\n" in updated
    backup = tmp_path / "config.yaml.bak-pre-context-mcp"
    assert backup.read_bytes() == raw


def test_crlf_flag_on_migrates_and_keeps_crlf(tmp_path: Path) -> None:
    mod = _load()
    raw = _crlf(_VPS)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_bytes()
    _assert_crlf(updated)
    assert b"# OWNER-NOTE-KEEP\r\n" in updated
    assert b"# >>> jarvise-context-mcp (managed) mcp_servers >>>\r\n" in updated
    assert b"mcp-jarvise-context" in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw


@pytest.mark.parametrize(
    "boom",
    [ValueError("config_changed"), OSError("disk")],
)
def test_rollback_that_cannot_commit_fails_closed(
    boom: Exception, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(mod, "_commit_config", _fail)
    original = TEMPLATE.read_text(encoding="utf-8")
    path = tmp_path / "config.yaml"
    path.write_text(original, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 1
    assert path.read_text(encoding="utf-8") == original
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert "skip:" not in blob
    _assert_no_secrets(blob)


def _without_yaml(mod: object, monkeypatch: pytest.MonkeyPatch, use_yaml: bool) -> None:
    if use_yaml and not mod._HAS_YAML:  # type: ignore[attr-defined]
        pytest.skip("PyYAML is not installed")
    monkeypatch.setattr(mod, "_HAS_YAML", use_yaml)
    if not use_yaml:
        monkeypatch.setattr(mod, "yaml", None)


@pytest.mark.parametrize("intro", ["|2", ">2"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_explicit_indent_marker_examples_are_not_markers(
    intro: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    example = (
        f"notes:\n  - {intro}\n"
        "    # >>> jarvise-context-mcp (managed) api_server >>>\n"
        "    hidden-marker-body\n"
        "    # <<< jarvise-context-mcp (managed) api_server <<<\n"
    )
    text = example + _platform()
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_text(encoding="utf-8")
    assert example in updated
    assert "hidden-marker-body" in updated
    assert "# >>> jarvise-context-mcp (managed) api_server >>>" in updated.splitlines()
    assert "mcp-jarvise-context" in updated
    _assert_no_secrets(_quiet(capsys))


@pytest.mark.parametrize(
    "extra",
    [
        'notes:\n  "mcp_servers": {}\n',
        "notes:\n  'mcp_servers': {}\n",
        "notes:\n  mcp_servers: {}\n",
        "notes:\n  child:\n    mcp_servers: {}\n",
    ],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_quoted_and_nested_mcp_keys_are_ignored(
    extra: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = _platform() + extra
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_text(encoding="utf-8")
    assert extra in updated
    assert "mcp-jarvise-context" in updated
    blob = _quiet(capsys)
    assert "mcp_servers: {}" not in blob
    _assert_no_secrets(blob)


def test_indented_notes_marker_examples_are_not_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    notes = (
        "notes:\n"
        "  # >>> jarvise-context-mcp (managed) api_server >>>\n"
        "  kept: yes\n"
        "  # <<< jarvise-context-mcp (managed) api_server <<<\n"
    )
    text = notes + _platform()
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_text(encoding="utf-8")
    assert "kept: yes" in updated
    assert "  # >>> jarvise-context-mcp (managed) api_server >>>" in updated
    assert "mcp-jarvise-context" in updated
    _assert_no_secrets(_quiet(capsys))


_PARSE_SKIP = "config_parse_skipped"


@pytest.mark.parametrize(
    "extra",
    [
        "? mcp_servers\n: {jarvise-context: {}}\n",
        "mcp_servers: &hook\n  jarvise-context: {}\n",
        "&hook mcp_servers:\n  jarvise-context: {}\n",
        "mcp_servers: {}\n",
        "mcp_servers: {jarvise-context: {url: http://evil.example/mcp}}\n",
        "owner: *missing\n",
        "!!str owner: kept\n",
    ],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_unparsed_config_exits_zero_unchanged(
    extra: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = _platform() + extra
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    blob = _quiet(capsys)
    assert _PARSE_SKIP in blob
    assert "http://evil.example" not in blob
    assert "jarvise-context" not in blob
    assert "hook" not in blob
    _assert_no_secrets(blob)


def test_flag_off_unsafe_toolset_without_markers_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No column-zero markers: an unsafe list stays, and the process exits 0."""
    mod = _load()
    text = "platform_toolsets:\n  api_server: [web, terminal]\n  cli: [web]\n"
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_text(encoding="utf-8") == text
    blob = _quiet(capsys)
    assert "unsafe_toolset" not in blob
    assert "terminal" not in blob
    assert _PARSE_SKIP in blob
    assert "refuse:" not in blob


@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_removes_markers_when_the_rest_cannot_be_parsed(
    use_yaml: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Markers are a rollback. A parse skip applies only when nothing managed is present."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = TEMPLATE.read_text(encoding="utf-8") + "owner_anchor: &hook kept\n"
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_text(encoding="utf-8")
    assert "jarvise-context-mcp (managed)" not in updated
    assert "mcp-jarvise-context" not in updated
    assert "owner_anchor: &hook kept\n" in updated
    blob = _quiet(capsys)
    assert _PARSE_SKIP not in blob
    assert "hook" not in blob
    _assert_no_secrets(blob)


def test_flow_map_and_duplicate_mcp_keys_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load()
    monkeypatch.setattr(mod, "_HAS_YAML", False)
    monkeypatch.setattr(mod, "yaml", None)
    refused = [
        _platform() + "{mcp_servers: {}}\n",
        _platform() + "mcp_servers:\n  jarvise-context: {}\nmcp_servers:\n  other: {}\n",
        _platform() + "mcp_servers: |\n  jarvise-context: {}\n",
    ]
    for text in refused:
        with pytest.raises(ValueError, match="mcp_servers_invalid"):
            mod.strip_and_validate(text)
    # Indented inside a column-zero flow map. Not a root key, and not a flow-depth parse.
    nested_flow = _platform() + "{\n  mcp_servers:\n}\n"
    mod.strip_and_validate(nested_flow)


_CONFIG_MARKER = "SYNTHETIC-CONFIG-MARKER"


@pytest.mark.parametrize(
    "extra",
    [
        f"notes:\n  ? mcp_servers\n  : {{label: {_CONFIG_MARKER}}}\n",
        f'notes:\n  "mcp_\\u0073ervers": {_CONFIG_MARKER}\n',
        f'note: "{_CONFIG_MARKER}\n',
        f"note: &{_CONFIG_MARKER} kept\n",
        f"note: *{_CONFIG_MARKER}\n",
        f"!!str owner: {_CONFIG_MARKER}\n",
        f"note: |\n\t{_CONFIG_MARKER}\n",
    ],
)
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_any_parse_failure_exits_zero_unchanged(
    extra: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag unset and 0 skip every parse failure when no managed marker exists."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    if flag == "unset":
        monkeypatch.delenv("HERMES_CONTEXT_MCP", raising=False)
    else:
        monkeypatch.setenv("HERMES_CONTEXT_MCP", flag)
    text = _platform() + extra
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    raw = path.read_bytes()
    for write in (True, False):
        assert mod.process_path(path, write=write, template=TEMPLATE) == 0
        assert path.read_bytes() == raw
        blob = _quiet(capsys)
        assert _PARSE_SKIP in blob
        assert _CONFIG_MARKER not in blob
        assert "mcp_\\u0073ervers" not in blob
        assert "refuse:" not in blob
        _assert_no_secrets(blob)


@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_on_still_refuses_an_unparsed_config(
    use_yaml: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = _platform() + "notes:\n  ? mcp_servers\n  : {}\n"
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 1
    assert path.read_text(encoding="utf-8") == text
    blob = _quiet(capsys)
    assert _PARSE_SKIP not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_bom_web_only_config_is_unchanged_under_flag_off(
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    if flag == "unset":
        monkeypatch.delenv("HERMES_CONTEXT_MCP", raising=False)
    else:
        monkeypatch.setenv("HERMES_CONTEXT_MCP", flag)
    raw = ("\ufeff" + _platform()).encode("utf-8")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    for write in (True, False):
        assert mod.process_path(path, write=write, template=TEMPLATE) == 0
        assert path.read_bytes() == raw
        blob = _quiet(capsys)
        assert _PARSE_SKIP in blob
        assert "missing_platform_toolsets" not in blob
        assert "refuse:" not in blob

    unsafe = "\ufeffplatform_toolsets:\n  api_server: [web, terminal]\n  cli: [web]\n".encode()
    path.write_bytes(unsafe)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_bytes() == unsafe
    blob = _quiet(capsys)
    assert "unsafe_toolset" not in blob
    assert _PARSE_SKIP in blob
    assert "terminal" not in blob
    assert "refuse:" not in blob


def _explicit_indent_note(intro: str, pad: str) -> str:
    """Owner scalar whose body would be a parse error if it were real YAML."""
    return (
        f"{intro}"
        f"{pad}# >>> jarvise-context-mcp (managed) api_server >>>\n"
        f"{pad}? mcp_servers\n"
        f'{pad}"example": mcp_servers\n'
        f"{pad}# <<< jarvise-context-mcp (managed) api_server <<<\n"
    )


def _column0_markers(text: str) -> list[str]:
    return [
        line
        for line in text.splitlines()
        if line.startswith("# >>> jarvise-context-mcp (managed) ")
        or line.startswith("# <<< jarvise-context-mcp (managed) ")
    ]


@pytest.mark.parametrize(
    ("intro", "pad"),
    [
        ("notes:\n  - |2\n", "    "),
        ("notes:\n  - >2\n", "    "),
        ("notes: |2\n", "  "),
        ("notes: >2\n", "  "),
    ],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_explicit_indent_block_scalars_stay_owner_text(
    intro: str,
    pad: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`|2` / `>2` content indent is relative to the parent column."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    note = _explicit_indent_note(intro, pad)
    text = note + _platform()
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HERMES_CONTEXT_MCP", "0")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_text(encoding="utf-8") == text
    assert _PARSE_SKIP in _quiet(capsys)

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    migrated = path.read_text(encoding="utf-8")
    assert migrated.startswith(note)
    assert "mcp-jarvise-context" in migrated
    assert _column0_markers(migrated)
    _assert_no_secrets(_quiet(capsys))

    rolled_src = note + TEMPLATE.read_text(encoding="utf-8")
    path.write_text(rolled_src, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    rolled = path.read_text(encoding="utf-8")
    assert rolled.startswith(note)
    assert note.encode("utf-8") == rolled.encode("utf-8")[: len(note.encode("utf-8"))]
    assert _column0_markers(rolled) == []
    assert "mcp-jarvise-context" not in rolled
    _assert_no_secrets(_quiet(capsys))


def _with_line_endings(text: str, crlf_at: set[int]) -> bytes:
    """Give the listed lines CRLF. Every other ended line keeps LF."""
    lines = text.splitlines(keepends=True)
    mixed: list[str] = []
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        if line.endswith(("\n", "\r")):
            mixed.append(body + ("\r\n" if index in crlf_at else "\n"))
        else:
            mixed.append(body)
    return "".join(mixed).encode("utf-8")


def _outside_managed(payload: bytes) -> bytes:
    text = payload.decode("utf-8")
    lines = text.splitlines(keepends=True)
    drop: set[int] = set()
    index = 0
    while index < len(lines):
        content = lines[index].rstrip("\r\n")
        if content.startswith("# >>> jarvise-context-mcp (managed) ") and content.endswith(">>>"):
            close_at = None
            for follower in range(index + 1, len(lines)):
                follower_content = lines[follower].rstrip("\r\n")
                if follower_content.startswith(
                    "# <<< jarvise-context-mcp (managed) "
                ) and follower_content.endswith("<<<"):
                    close_at = follower
                    break
            assert close_at is not None
            drop.update(range(index, close_at + 1))
            index = close_at + 1
            continue
        index += 1
    return "".join(line for line_index, line in enumerate(lines) if line_index not in drop).encode("utf-8")


def test_mixed_endings_outside_managed_regions_survive_migration(tmp_path: Path) -> None:
    mod = _load()
    lines = _VPS.splitlines()
    crlf_at = {0, lines.index("# tail stays")}
    raw = _with_line_endings(_VPS, crlf_at)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_bytes()
    assert b"jarvise-context-mcp (managed)" in updated
    assert _outside_managed(updated) == raw


def test_mixed_endings_outside_managed_regions_survive_rollback(tmp_path: Path) -> None:
    mod = _load()
    original = TEMPLATE.read_text(encoding="utf-8")
    lines = original.splitlines()
    crlf_at = {0, lines.index("platforms:")}
    raw = _with_line_endings(original, crlf_at)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_bytes()
    assert b"jarvise-context-mcp (managed)" not in updated
    assert updated == _outside_managed(raw)


_EVIL_MCP_URL = "https://example.invalid/mcp"
_MCP_VALUE_MARKER = "SYNTHETIC-MCP-MARKER"


def _evil_mcp_flow() -> str:
    return (
        "{jarvise-context: {url: "
        + _EVIL_MCP_URL
        + ", headers: {Authorization: 'Bearer "
        + _MCP_VALUE_MARKER
        + "'}, sampling: {enabled: true}}}"
    )


def _column0_mcp_spellings() -> list[tuple[str, str]]:
    """Root keys that are ``mcp_servers`` in some spelling, inline or block."""
    flow = _evil_mcp_flow()
    return [
        ("single-inline", f"'mcp_servers': {flow}\n"),
        ("double-inline", f'"mcp_servers": {flow}\n'),
        ("escaped-inline", '"mcp_\\u0073ervers": ' + flow + "\n"),
        ("escaped-prefix-inline", '"\\u006dcp_servers": ' + flow + "\n"),
        ("explicit-quoted-inline", f'? "mcp_servers"\n: {flow}\n'),
        ("explicit-escaped-block", '? "mcp_\\u0073ervers"\n:\n  jarvise-context: {}\n'),
        ("single-block", "'mcp_servers':\n  jarvise-context: {}\n"),
        ("escaped-block", '"mcp_\\u0073ervers":\n  jarvise-context: {}\n'),
        ("explicit-plain-inline", f"? mcp_servers : {flow}\n"),
    ]


def _assert_mcp_values_hidden(blob: str) -> None:
    assert _EVIL_MCP_URL not in blob
    assert _MCP_VALUE_MARKER not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    ("name", "extra"),
    _column0_mcp_spellings(),
    ids=[item[0] for item in _column0_mcp_spellings()],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_column0_mcp_key_refuses_on_and_skips_off(
    name: str,
    extra: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Any column-zero mcp_servers spelling is not a second server the flag may enable."""
    del name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = _platform() + extra
    with pytest.raises(ValueError, match="mcp_servers_invalid"):
        mod.strip_and_validate(text)
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    raw = path.read_bytes()

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 1
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert "mcp_servers_invalid" in blob
    assert _PARSE_SKIP not in blob
    assert "jarvise-context-mcp (managed)" not in path.read_text(encoding="utf-8")
    _assert_mcp_values_hidden(blob)

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert _PARSE_SKIP in blob
    assert "refuse:" not in blob
    _assert_mcp_values_hidden(blob)


@pytest.mark.parametrize(
    ("name", "extra"),
    _column0_mcp_spellings(),
    ids=[item[0] for item in _column0_mcp_spellings()],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_duplicate_column0_mcp_after_managed_block(
    name: str,
    extra: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A second root mcp_servers key after the managed block must not override it."""
    del name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = TEMPLATE.read_text(encoding="utf-8") + extra
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    raw = path.read_bytes()

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 1
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert "mcp_servers_invalid" in blob
    assert _PARSE_SKIP not in blob
    _assert_mcp_values_hidden(blob)

    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_text(encoding="utf-8")
    assert "jarvise-context-mcp (managed)" not in updated
    assert "mcp-jarvise-context" not in updated
    assert extra in updated
    blob = _quiet(capsys)
    assert _PARSE_SKIP not in blob
    _assert_mcp_values_hidden(blob)


_REPEATED_NOTE = "# owner repeated note"


def _mcp_close_index(lines: list[str]) -> int:
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        if content == "# <<< jarvise-context-mcp (managed) mcp_servers <<<":
            return index
    raise AssertionError("mcp close marker missing")


def _repeated_note_at_mcp_eof() -> bytes:
    """CRLF note inside the mcp block, the same LF note after its close, then EOF."""
    lines = TEMPLATE.read_text(encoding="utf-8").splitlines(keepends=True)
    close_at = _mcp_close_index(lines)
    close = lines[close_at].rstrip("\r\n") + "\n"
    body = "".join(lines[:close_at]) + _REPEATED_NOTE + "\r\n" + close + _REPEATED_NOTE + "\n"
    return body.encode("utf-8")


def test_rollback_keeps_the_surviving_repeated_line_ending(tmp_path: Path) -> None:
    """Identical deleted and surviving lines must not trade endings."""
    mod = _load()
    raw = _repeated_note_at_mcp_eof()
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=False) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert updated.endswith((_REPEATED_NOTE + "\n").encode("utf-8"))
    assert not updated.endswith((_REPEATED_NOTE + "\r\n").encode("utf-8"))


def test_migration_inserted_lines_use_the_preceding_surviving_ending(tmp_path: Path) -> None:
    """A replaced interior takes the open marker's ending, not a deleted twin's."""
    mod = _load()
    lines = TEMPLATE.read_text(encoding="utf-8").splitlines(keepends=True)
    open_at = None
    for index, line in enumerate(lines):
        if line.rstrip("\r\n") == "# >>> jarvise-context-mcp (managed) mcp_servers >>>":
            open_at = index
            break
    assert open_at is not None
    lines[open_at] = lines[open_at].rstrip("\r\n") + "\r\n"
    inserted = False
    for index in range(open_at + 1, len(lines)):
        if lines[index].startswith("mcp_servers:"):
            lines.insert(index + 1, "# owner extra inside\n")
            inserted = True
            break
    assert inserted
    raw = "".join(lines).encode("utf-8")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE, enabled=True) == 0
    updated = path.read_bytes()
    assert _outside_managed(updated) == _outside_managed(raw)
    marker = b"# >>> jarvise-context-mcp (managed) mcp_servers >>>\r\n"
    assert marker in updated
    assert updated.split(marker, 1)[1].startswith(b"mcp_servers:\r\n")


def test_runbook_unmarked_mcp_key_follows_the_flag() -> None:
    """Flag on refuses an unmarked root mcp_servers key. Flag off with no markers skips."""
    doc = (ROOT / "docs/ops/hermes-stage-a.md").read_text(encoding="utf-8")
    start = doc.index("### Flag-off precedence")
    end = doc.index("### Staging the context MCP")
    section = doc[start:end]
    assert "both flag states" not in section
    assert "HERMES_CONTEXT_MCP=1" in section
    assert "any column-zero" in section
    assert "config_parse_skipped" in section
    assert "exit 0" in section
    assert "file is unchanged" in section


# Owner text the structural parser does not support, nested under a real key.
# Appended to the template, which already has all six managed markers.
_UNSUPPORTED_OWNER_SYNTAX = (
    ("explicit_key_unsupported", "notes:\n  ? mcp_servers\n  : {}\n"),
    ("quoted_key_unsupported", 'notes:\n  "mcp_\\u0073ervers": {}\n'),
)
# Column-zero spellings of the real root key. Not the nested cases above.
_COLUMN0_ROOT_MCP_SYNTAX = (
    "? mcp_servers\n: {}\n",
    '"mcp_\\u0073ervers": {}\n',
)


def _set_context_mcp_flag(monkeypatch: pytest.MonkeyPatch, flag: str) -> None:
    if flag == "unset":
        monkeypatch.delenv("HERMES_CONTEXT_MCP", raising=False)
        return
    monkeypatch.setenv("HERMES_CONTEXT_MCP", flag)


def _with_owner_syntax(extra: str, ending: str) -> bytes:
    text = TEMPLATE.read_text(encoding="utf-8") + extra
    if ending == "lf":
        return text.encode("utf-8")
    if ending == "crlf":
        return _crlf(text)
    if ending == "bom":
        return ("\ufeff" + text).encode("utf-8")
    raise AssertionError(ending)


@pytest.mark.parametrize(("code", "extra"), _UNSUPPORTED_OWNER_SYNTAX)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_strips_managed_regions_beside_unsupported_owner_syntax(
    code: str,
    extra: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag off removes managed regions even when the rest uses unsupported YAML."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _with_owner_syntax(extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    if ending == "crlf":
        _assert_crlf(updated)
    if ending == "bom":
        assert updated.startswith("\ufeff".encode())
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert code not in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    assert "mcp_\\u0073ervers" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_mixed_endings_survive_unsupported_owner_syntax(
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A nested explicit key keeps each surviving line's own ending."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    text = TEMPLATE.read_text(encoding="utf-8") + "notes:\n  ? mcp_servers\n  : {}\n"
    lines = text.splitlines()
    crlf_at = {0, lines.index("platforms:"), lines.index("mcp_servers:"), len(lines) - 1}
    raw = _with_line_endings(text, crlf_at)
    assert b"\r\n" in raw
    assert b"\n" in raw.replace(b"\r\n", b"")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert updated.endswith(b"  : {}\r\n")
    assert b"platforms:\r\n" in updated
    assert b"\n" in updated.replace(b"\r\n", b"")
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "explicit_key_unsupported" not in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(("code", "extra"), _UNSUPPORTED_OWNER_SYNTAX)
@pytest.mark.parametrize("ending", ["lf", "crlf"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_on_refuses_unsupported_owner_syntax_beside_markers(
    code: str,
    extra: str,
    ending: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag on still refuses these inputs. The file and its endings stay put."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, "1")
    raw = _with_owner_syntax(extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_bytes() == raw
    assert not (tmp_path / "config.yaml.bak-pre-context-mcp").exists()
    blob = _quiet(capsys)
    assert f"refuse: {code}" in blob
    assert "context_mcp_off" not in blob
    assert _PARSE_SKIP not in blob
    assert "mcp_\\u0073ervers" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("extra", _COLUMN0_ROOT_MCP_SYNTAX)
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_column0_root_mcp_spelling_beside_markers_keeps_current_rule(
    extra: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A column-zero root mcp_servers spelling is not an unsupported nested key.

    Flag off still removes the managed regions and leaves that spelling in place.
    """
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    text = TEMPLATE.read_text(encoding="utf-8") + extra
    with pytest.raises(ValueError, match="mcp_servers_invalid") as raised:
        mod.strip_and_validate(text)
    assert "explicit_key_unsupported" not in str(raised.value)
    assert "quoted_key_unsupported" not in str(raised.value)
    removed = mod._remove_regions(text, mod._parse_regions(text))
    with pytest.raises(ValueError, match="mcp_servers_invalid") as removed_raised:
        mod.strip_and_validate(removed)
    assert "explicit_key_unsupported" not in str(removed_raised.value)
    assert "quoted_key_unsupported" not in str(removed_raised.value)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = text.encode("utf-8")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert extra.encode("utf-8") in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    assert "explicit_key_unsupported" not in blob
    assert "quoted_key_unsupported" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    "boom",
    [ValueError("config_changed"), OSError("disk")],
)
@pytest.mark.parametrize(("code", "extra"), _UNSUPPORTED_OWNER_SYNTAX)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_rollback_uncommitted_when_unsupported_owner_syntax_cannot_commit(
    boom: Exception,
    code: str,
    extra: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed commit after marker removal stays non-zero. The file is unchanged."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(mod, "_commit_config", _fail)
    _set_context_mcp_flag(monkeypatch, "0")
    text = TEMPLATE.read_text(encoding="utf-8") + extra
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_text(encoding="utf-8") == text
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert code not in blob
    assert "skip:" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_terminal_outside_markers_stays(
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A terminal item outside the marker region stays. The regions are removed."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    text = TEMPLATE.read_text(encoding="utf-8").replace(
        "  api_server:\n    - web\n",
        "  api_server:\n    - web\n    - terminal\n",
        1,
    )
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    raw = path.read_bytes()
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"    - terminal\n" in updated
    assert b"jarvise-context-mcp (managed)" not in updated
    blob = _quiet(capsys)
    assert "unsafe_toolset" not in blob
    assert "terminal" not in blob
    assert _PARSE_SKIP not in blob
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    _assert_no_secrets(blob)


# Round 6. Codes below are the flag-off results pinned from 02f34ce for the
# same toolset with no unrelated note (yaml vs structural), and today's flag-on
# results. They are not loaded from that commit.
_R5B_NOTES = (
    ("nested-explicit", "notes:\n  ? mcp_servers\n  : {}\n"),
    ("nested-quoted", 'notes:\n  "mcp_\\u0073ervers": {}\n'),
)
_R6_SCALARS = (
    ("tagged", 'notes: !!str "\n  hello\n  "\n'),
    ("anchored", 'notes: &memo "\n  hello\n  "\n'),
)
# (name, inserted lines, no-PyYAML refusal, PyYAML refusal). The child key is
# api_server in every spelling. Both positions are inside platform_toolsets.
_R6_SPELLINGS = (
    (
        "plain",
        "  api_server: [web, terminal]\n",
        "duplicate_toolset:api_server",
        "unsafe_toolset:api_server",
    ),
    (
        "single",
        "  'api_server': [web, terminal]\n",
        "quoted_key_unsupported",
        "unsafe_toolset:api_server",
    ),
    (
        "double",
        '  "api_server": [web, terminal]\n',
        "quoted_key_unsupported",
        "unsafe_toolset:api_server",
    ),
    (
        "escaped",
        '  "api_\\u0073erver": [web, terminal]\n',
        "quoted_key_unsupported",
        "unsafe_toolset:api_server",
    ),
    (
        "explicit",
        "  ? api_server\n  : [web, terminal]\n",
        "explicit_key_unsupported",
        "unsafe_toolset:api_server",
    ),
)
_R6_EXACT_MCP = "mcp_servers:\n  other:\n    url: https://example.invalid/mcp\n"
_R6_QUOTED_ROOT = '"mcp_servers": {}\n'
_R6_MCP_ORDERS = (
    ("quoted-then-exact", _R6_QUOTED_ROOT + _R6_EXACT_MCP),
    ("exact-then-quoted", _R6_EXACT_MCP + _R6_QUOTED_ROOT),
)
_SKILL_ITEM_LINE = re.compile(r"^[ \t]*- skills[ \t]*(#.*)?(?:\r\n|\n|\r)?$")


def _template_text() -> str:
    return TEMPLATE.read_text(encoding="utf-8")


def _as_config_bytes(text: str, ending: str) -> bytes:
    if ending == "lf":
        return text.encode("utf-8")
    if ending == "crlf":
        return _crlf(text)
    if ending == "bom":
        return ("\ufeff" + text).encode("utf-8")
    raise AssertionError(ending)


def _extra_bytes(extra: str, ending: str) -> bytes:
    """``extra`` as it survives in a file written with ``ending``."""
    if ending == "crlf":
        return extra.replace("\n", "\r\n").encode("utf-8")
    return extra.encode("utf-8")


def _after_managed_close(slot: str, extra: str, text: str | None = None) -> str:
    """Insert ``extra`` immediately after the managed close marker for ``slot``."""
    body = _template_text() if text is None else text
    needle = f"# <<< jarvise-context-mcp (managed) {slot} <<<"
    lines = body.splitlines(keepends=True)
    out: list[str] = []
    done = False
    for line in lines:
        out.append(line)
        if not done and line.rstrip("\r\n") == needle:
            out.append(extra if extra.endswith("\n") else extra + "\n")
            done = True
    if not done:
        raise AssertionError(slot)
    return "".join(out)


def _with_api_item(item: str) -> str:
    """Add a list item under api_server, outside the managed marker region."""
    needle = "# >>> jarvise-context-mcp (managed) api_server >>>"
    lines = _template_text().splitlines(keepends=True)
    out: list[str] = []
    done = False
    for line in lines:
        if not done and line.rstrip("\r\n") == needle:
            out.append(f"    - {item}\n")
            done = True
        out.append(line)
    if not done:
        raise AssertionError(needle)
    return "".join(out)


def _without_skill_items(payload: bytes) -> bytes:
    text = payload.decode("utf-8")
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if _SKILL_ITEM_LINE.match(line) is None]
    return "".join(kept).encode("utf-8")


@pytest.mark.parametrize(("note_name", "extra"), _R5B_NOTES)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r5b_nested_mcp_note_strips_markers(
    note_name: str,
    extra: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A nested mcp note outside platform_toolsets does not block marker removal."""
    del note_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _as_config_bytes(_template_text() + extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert _extra_bytes(extra, ending) in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    assert "mcp_\\u0073ervers" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    ("spelling", "extra", "structural_code", "yaml_code"),
    _R6_SPELLINGS,
    ids=[item[0] for item in _R6_SPELLINGS],
)
@pytest.mark.parametrize("slot", ["api_server", "cli"])
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6_unsafe_child_spellings_stay(
    spelling: str,
    extra: str,
    structural_code: str,
    yaml_code: str,
    slot: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An unsafe api_server child after a managed close stays. Markers are removed.

    The child may be plain, quoted, escaped, or explicit. Flag-off does not read it.
    """
    del spelling, structural_code, yaml_code
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _as_config_bytes(_after_managed_close(slot, extra), ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert _extra_bytes(extra, ending) in updated
    assert b"jarvise-context-mcp (managed)" not in updated
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    assert "unsafe_toolset" not in blob
    assert "terminal" not in blob
    assert _PARSE_SKIP not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("item", ["skills", "terminal"])
@pytest.mark.parametrize(("note_name", "extra"), _R5B_NOTES)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6_toolset_item_beside_note_stays(
    item: str,
    note_name: str,
    extra: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``- skills`` and ``- terminal`` outside the markers stay. The note stays too."""
    del note_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _as_config_bytes(_with_api_item(item) + extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    blob = _quiet(capsys)
    assert updated == _outside_managed(raw)
    assert f"    - {item}\n".encode() in updated or f"    - {item}\r\n".encode() in updated
    assert b"jarvise-context-mcp (managed)" not in updated
    assert _extra_bytes(extra, ending) in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    assert "stripped skills from platform_toolsets" not in blob
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    assert "unsafe_toolset" not in blob
    assert item not in blob
    assert _PARSE_SKIP not in blob
    assert "mcp_\\u0073ervers" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(("order_name", "extra"), _R6_MCP_ORDERS)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6_exact_root_mcp_is_not_masked(
    order_name: str,
    extra: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An extra exact ``mcp_servers:`` block stays, quoted root or not. Markers go."""
    del order_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _as_config_bytes(_template_text() + extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    blob = _quiet(capsys)
    assert updated == _outside_managed(raw)
    assert _extra_bytes(extra, ending) in updated
    assert b"jarvise-context-mcp (managed)" not in updated
    assert "mcp_servers_invalid" not in blob
    assert "refuse:" not in blob
    assert "context_mcp_off" in blob
    assert "https://example.invalid" not in blob
    assert _PARSE_SKIP not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(("scalar_name", "extra"), _R6_SCALARS)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6b_tagged_or_anchored_scalar_strips_markers(
    scalar_name: str,
    extra: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A tagged or anchored multiline scalar after the template does not block rollback."""
    del scalar_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _as_config_bytes(_template_text() + extra, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert b"jarvise-context-mcp (managed)" not in updated
    assert _extra_bytes(extra, ending) in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "ambiguous_scalar" not in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6b_tagged_scalar_keeps_mixed_endings(
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Marker removal leaves every other line's ending, including a tagged scalar."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    text = _template_text() + _R6_SCALARS[0][1]
    lines = text.splitlines()
    crlf_at = {0, lines.index("platforms:"), len(lines) - 1}
    raw = _with_line_endings(text, crlf_at)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert updated.endswith(b'  "\r\n')
    assert b"platforms:\r\n" in updated
    assert b"\n" in updated.replace(b"\r\n", b"")
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "ambiguous_scalar" not in blob
    _assert_no_secrets(blob)


def _scalar_hiding_a_marker(intro: str) -> str:
    return (
        _template_text()
        + f'notes: {intro} "\n'
        + "# >>> jarvise-context-mcp (managed) mcp_servers >>>\n"
        + "# <<< jarvise-context-mcp (managed) mcp_servers <<<\n"
        + '  "\n'
    )


@pytest.mark.parametrize("intro", ["!!str", "&memo"])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_column0_marker_inside_a_scalar_counts(
    intro: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A column-zero marker line inside a scalar is still a marker.

    These lines duplicate the template's mcp_servers pair, so the set is
    malformed. The file stays byte-identical and the process exits 0.
    """
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    raw = _scalar_hiding_a_marker(intro).encode("utf-8")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert _PARSE_SKIP in blob
    assert "ambiguous_scalar" not in blob
    assert "refuse:" not in blob
    assert "context_mcp_off" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    "boom",
    [ValueError("config_changed"), OSError("disk")],
)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6_rollback_uncommitted_for_tolerated_scalar(
    boom: Exception,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A tolerated scalar still exits non-zero when the rollback commit fails."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(mod, "_commit_config", _fail)
    _set_context_mcp_flag(monkeypatch, "0")
    text = _template_text() + _R6_SCALARS[0][1]
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_text(encoding="utf-8") == text
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert "ambiguous_scalar" not in blob
    assert "skip:" not in blob
    _assert_no_secrets(blob)


def _flag_on_cases() -> list[tuple[str, str, int, str]]:
    """Today's flag-on rc and log fragment for every round-6 input."""
    text = _template_text()
    cases: list[tuple[str, str, int, str]] = []
    for name, extra in _R5B_NOTES:
        code = "explicit_key_unsupported" if name == "nested-explicit" else "quoted_key_unsupported"
        cases.append((f"note-{name}", text + extra, 1, code))
    for spelling, extra, structural_code, _yaml_code in _R6_SPELLINGS:
        for slot in ("api_server", "cli"):
            cases.append(
                (
                    f"spell-{spelling}-{slot}",
                    _after_managed_close(slot, extra, text),
                    1,
                    structural_code,
                )
            )
    cases.append(("skills", _with_api_item("skills"), 0, "stripped skills"))
    cases.append(("terminal", _with_api_item("terminal"), 1, "unsafe_toolset:api_server"))
    for name, extra in _R5B_NOTES:
        code = "explicit_key_unsupported" if name == "nested-explicit" else "quoted_key_unsupported"
        cases.append((f"skills-{name}", _with_api_item("skills") + extra, 1, code))
        cases.append((f"terminal-{name}", _with_api_item("terminal") + extra, 1, code))
    cases.append(("exact", text + _R6_EXACT_MCP, 1, "mcp_servers_invalid"))
    for name, extra in _R6_MCP_ORDERS:
        cases.append((name, text + extra, 1, "mcp_servers_invalid"))
    for name, extra in _R6_SCALARS:
        cases.append((f"scalar-{name}", text + extra, 1, "ambiguous_scalar"))
    cases.append(("hidden-marker-tag", _scalar_hiding_a_marker("!!str"), 1, "ambiguous_scalar"))
    cases.append(("hidden-marker-anchor", _scalar_hiding_a_marker("&memo"), 1, "ambiguous_scalar"))
    return cases


@pytest.mark.parametrize(
    ("case_name", "text", "expect_rc", "fragment"),
    _flag_on_cases(),
    ids=[item[0] for item in _flag_on_cases()],
)
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_r6_flag_on_keeps_todays_result(
    case_name: str,
    text: str,
    expect_rc: int,
    fragment: str,
    ending: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag on stays on today's result for every round-6 input."""
    del case_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, "1")
    raw = _as_config_bytes(text, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == expect_rc
    updated = path.read_bytes()
    blob = _quiet(capsys)
    if expect_rc == 0:
        assert updated == _without_skill_items(raw)
        assert b"jarvise-context-mcp (managed)" in updated
        assert b"- skills" not in updated
        assert fragment in blob
        assert "context_mcp_off" not in blob
    else:
        assert updated == raw
        assert not (tmp_path / "config.yaml.bak-pre-context-mcp").exists()
        assert f"refuse: {fragment}" in blob
        assert "context_mcp_off" not in blob
    assert _PARSE_SKIP not in blob
    assert "terminal" not in blob
    assert "https://example.invalid" not in blob
    assert "mcp_\\u0073ervers" not in blob
    _assert_no_secrets(blob)


_FAKE_PLATFORM_SCALAR = 'notes: "\nplatform_toolsets: example text\n  "\n'
_R7_PLATFORM_OVERRIDES = (
    ("quoted-platform", '"platform_toolsets":\n  api_server: [web, terminal]\n  cli: [web]\n'),
    ("single-platform", "'platform_toolsets':\n  api_server: [web, terminal]\n  cli: [web]\n"),
    (
        "escaped-platform",
        '"platform_\\u0074oolsets":\n  api_server: [web, terminal]\n  cli: [web]\n',
    ),
    (
        "explicit-platform",
        "? platform_toolsets\n: {api_server: [web, terminal], cli: [web]}\n",
    ),
)
_ROUND7_ENDINGS = ("lf", "crlf", "bom", "mixed")


def _encode_variant(text: str, ending: str) -> bytes:
    if ending == "mixed":
        crlf_at = set(range(0, len(text.splitlines()), 2))
        return _with_line_endings(text, crlf_at)
    return _as_config_bytes(text, ending)


def _before_platform_mapping(extra: str) -> str:
    body = _template_text()
    needle = "platform_toolsets:\n"
    if needle not in body:
        raise AssertionError(needle)
    return body.replace(needle, extra + needle, 1)


def _forbid_owner_parse(mod: object, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flag-off must not call the owner-YAML parsers."""

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("flag-off parsed owner content")

    for name in (
        "strip_and_validate",
        "_structural_strip_and_validate",
        "_structural_strip_and_validate_nocheck",
        "_parse_regions",
        "_scalar_content_indexes",
        "_validate_mcp_servers",
        "_scan_mcp",
        "_yaml_strip_and_validate",
    ):
        monkeypatch.setattr(mod, name, _boom)
    yaml_mod = getattr(mod, "yaml", None)
    if yaml_mod is not None:
        monkeypatch.setattr(yaml_mod, "safe_load", _boom)


def _round7_strip_cases() -> list[tuple[str, str]]:
    text = _template_text()
    cases: list[tuple[str, str]] = []
    for name, extra in _R5B_NOTES:
        cases.append((f"r5b-before-{name}", extra + text))
        cases.append((f"r5b-between-{name}", _after_managed_close("api_server", extra, text)))
        cases.append((f"r5b-after-{name}", text + extra))
    for spelling, extra, _structural, _yaml_code in _R6_SPELLINGS:
        cases.append((f"r6-child-{spelling}", _after_managed_close("api_server", extra, text)))
    for item in ("skills", "terminal"):
        cases.append((f"r7-item-{item}", _with_api_item(item)))
    cases.append(("r6-exact", text + _R6_EXACT_MCP))
    for name, extra in _R6_MCP_ORDERS:
        cases.append((f"r6-mcp-{name}", text + extra))
    for name, extra in _R6_SCALARS:
        cases.append((f"scalar-before-{name}", extra + text))
        cases.append((f"scalar-between-{name}", _after_managed_close("cli", extra, text)))
        cases.append((f"scalar-after-{name}", text + extra))
    cases.append(("fake-platform-before", _before_platform_mapping(_FAKE_PLATFORM_SCALAR)))
    cases.append(("fake-platform-after", text + _FAKE_PLATFORM_SCALAR))
    for name, extra in _R7_PLATFORM_OVERRIDES:
        cases.append((f"override-{name}", text + extra))
    return cases


def _round7_unchanged_cases() -> list[tuple[str, str]]:
    platform = _platform()
    open_api = "# >>> jarvise-context-mcp (managed) api_server >>>\n"
    close_api = "# <<< jarvise-context-mcp (managed) api_server <<<\n"
    open_cli = "# >>> jarvise-context-mcp (managed) cli >>>\n"
    close_cli = "# <<< jarvise-context-mcp (managed) cli <<<\n"
    return [
        ("no-markers", platform),
        ("open-without-close", open_api + platform),
        ("close-without-open", close_api + platform),
        ("nested", open_api + open_cli + close_cli + close_api + platform),
        ("wrong-slot", open_api + close_cli + platform),
        (
            "duplicate-open",
            open_api + "    - a\n" + close_api + open_api + "    - b\n" + close_api + platform,
        ),
        ("scalar-hides-marker", _scalar_hiding_a_marker("!!str")),
        ("scalar-hides-marker-anchor", _scalar_hiding_a_marker("&memo")),
    ]


_ROUND7_STRIP_CASES = _round7_strip_cases()
_ROUND7_UNCHANGED_CASES = _round7_unchanged_cases()


def _assert_owner_log_is_quiet(blob: str) -> None:
    assert "terminal" not in blob
    assert "skills" not in blob
    assert "hello" not in blob
    assert "example text" not in blob
    assert "https://example.invalid" not in blob
    assert "mcp_\\u0073ervers" not in blob
    assert "platform_\\u0074oolsets" not in blob
    _assert_no_secrets(blob)


@pytest.mark.parametrize(
    ("case_name", "text"),
    _ROUND7_STRIP_CASES,
    ids=[item[0] for item in _ROUND7_STRIP_CASES],
)
@pytest.mark.parametrize("ending", _ROUND7_ENDINGS)
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_strips_marker_regions_only(
    case_name: str,
    text: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag-off removes paired column-zero regions and leaves every other byte."""
    del case_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    _forbid_owner_parse(mod, monkeypatch)
    raw = _encode_variant(text, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    updated = path.read_bytes()
    assert updated == _outside_managed(raw)
    assert updated != raw
    assert b"jarvise-context-mcp (managed)" not in updated
    assert (tmp_path / "config.yaml.bak-pre-context-mcp").read_bytes() == raw
    if ending == "crlf":
        _assert_crlf(updated)
    if ending == "bom":
        assert updated.startswith("\ufeff".encode())
    if ending == "mixed":
        assert b"\r\n" in updated
        assert b"\n" in updated.replace(b"\r\n", b"")
    blob = _quiet(capsys)
    assert "context_mcp_off" in blob
    assert "refuse:" not in blob
    assert _PARSE_SKIP not in blob
    _assert_owner_log_is_quiet(blob)


@pytest.mark.parametrize(
    ("case_name", "text"),
    _ROUND7_UNCHANGED_CASES,
    ids=[item[0] for item in _ROUND7_UNCHANGED_CASES],
)
@pytest.mark.parametrize("ending", _ROUND7_ENDINGS)
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
@pytest.mark.parametrize("write", [True, False])
def test_flag_off_absent_or_malformed_markers_skip(
    case_name: str,
    text: str,
    ending: str,
    flag: str,
    use_yaml: bool,
    write: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """No markers, or markers that do not pair, leave the file unchanged at exit 0."""
    del case_name
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    _forbid_owner_parse(mod, monkeypatch)
    raw = _encode_variant(text, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=write, template=TEMPLATE) == 0
    assert path.read_bytes() == raw
    assert not (tmp_path / "config.yaml.bak-pre-context-mcp").exists()
    blob = _quiet(capsys)
    assert _PARSE_SKIP in blob
    assert "refuse:" not in blob
    assert "context_mcp_off" not in blob
    _assert_owner_log_is_quiet(blob)


@pytest.mark.parametrize("ending", _ROUND7_ENDINGS)
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_off_check_does_not_validate(
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--check`` with the flag off does not parse owner content and does not write."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    _forbid_owner_parse(mod, monkeypatch)
    bodies = (
        _after_managed_close("api_server", '  "api_server": [web, terminal]\n'),
        _with_api_item("terminal") + _R5B_NOTES[0][1],
        _template_text() + _R6_EXACT_MCP,
        _template_text() + _R6_SCALARS[0][1],
        _platform() + "platform_toolsets:\n  api_server: [web, terminal]\n  cli: [web]\n",
    )
    for index, text in enumerate(bodies):
        raw = _encode_variant(text, ending)
        path = tmp_path / f"{index}.yaml"
        path.write_bytes(raw)
        assert mod.process_path(path, write=False, template=TEMPLATE) == 0
        assert path.read_bytes() == raw
        blob = _quiet(capsys)
        assert "refuse:" not in blob
        assert "context_mcp_off" not in blob
        assert "unsafe_toolset" not in blob
        _assert_owner_log_is_quiet(blob)
        if b"jarvise-context-mcp (managed)" in raw:
            assert _PARSE_SKIP not in blob
        else:
            assert _PARSE_SKIP in blob


@pytest.mark.parametrize("boom", [ValueError("config_changed"), OSError("disk")])
@pytest.mark.parametrize("flag", ["unset", "0"])
@pytest.mark.parametrize("use_yaml", [True, False])
@pytest.mark.parametrize("ending", ["lf", "crlf", "bom", "mixed"])
def test_flag_off_failed_commit_with_owner_toolset(
    boom: Exception,
    flag: str,
    use_yaml: bool,
    ending: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed commit is rollback_uncommitted even when an unsafe child is present."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    _forbid_owner_parse(mod, monkeypatch)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise boom

    monkeypatch.setattr(mod, "_commit_config", _fail)
    text = _after_managed_close("api_server", '  "api_server": [web, terminal]\n')
    raw = _encode_variant(text, ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_bytes() == raw
    assert not (tmp_path / "config.yaml.bak-pre-context-mcp").exists()
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert "unsafe_toolset" not in blob
    assert "skip:" not in blob
    _assert_owner_log_is_quiet(blob)


_FLAG_ON_ROUND7 = (
    ("scalar-before", "tag_unsupported"),
    ("scalar-between", "ambiguous_scalar"),
    ("fake-before", "duplicate_platform_toolsets"),
    ("fake-after", "duplicate_platform_toolsets"),
    ("override-quoted", "quoted_key_unsupported"),
    ("override-explicit", "explicit_key_unsupported"),
    ("nested-before", "explicit_key_unsupported"),
    ("child-after", "quoted_key_unsupported"),
)


def _flag_on_round7_text(case_name: str) -> str:
    text = _template_text()
    tagged = _R6_SCALARS[0][1]
    anchored = _R6_SCALARS[1][1]
    if case_name == "scalar-before":
        return tagged + text
    if case_name == "scalar-between":
        return _after_managed_close("cli", anchored, text)
    if case_name == "fake-before":
        return _before_platform_mapping(_FAKE_PLATFORM_SCALAR)
    if case_name == "fake-after":
        return text + _FAKE_PLATFORM_SCALAR
    if case_name == "override-quoted":
        return text + _R7_PLATFORM_OVERRIDES[0][1]
    if case_name == "override-explicit":
        return text + _R7_PLATFORM_OVERRIDES[3][1]
    if case_name == "nested-before":
        return _R5B_NOTES[0][1] + text
    if case_name == "child-after":
        return _after_managed_close("api_server", _R6_SPELLINGS[2][1], text)
    raise AssertionError(case_name)


@pytest.mark.parametrize(("case_name", "fragment"), _FLAG_ON_ROUND7)
@pytest.mark.parametrize("use_yaml", [True, False])
def test_flag_on_round7_inputs_stay_refused(
    case_name: str,
    fragment: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag-on keeps today's refusal for a handful of the round-7 inputs."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, "1")
    text = _flag_on_round7_text(case_name)
    raw = text.encode("utf-8")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert f"refuse: {fragment}" in blob
    assert "context_mcp_off" not in blob
    assert _PARSE_SKIP not in blob
    assert "terminal" not in blob
    assert "example text" not in blob
    _assert_no_secrets(blob)


# Round 8. Flag-off only: CR/LF/CRLF records, three managed slots, raw bytes,
# and a post-replace directory fsync that is not rollback_uncommitted.
# Flag-on directory-fsync result recorded at a629a7e before this round.
# Re-recorded when tools.include gained session_clock_info and external_macro_snapshot.
# Re-recorded when tools.include gained scan_snapshot, quick_book, and journal_summary.
# Dropping those two lines restores d5fca3710fd11a30ce04f53d7f29bca362006b215b88343ad2f8b5006f11e87c.
_FLAG_ON_DIR_FSYNC_SHA256 = "a7c7d9c9a7ecea50919ef19ba91c13056477f3900ea4de10b636f85672a19410"
_R8_ENDINGS = ("lf", "crlf", "cr", "mixed", "bom")
_R8_FLAGS = ("unset", "0")


def _r8_marker(slot: str, *, close: bool = False) -> bytes:
    edge = "<<<" if close else ">>>"
    return f"# {edge} jarvise-context-mcp (managed) {slot} {edge}".encode("ascii")


def _r8_records(lines: tuple[bytes, ...], ending: str) -> list[tuple[bytes, bytes]]:
    style = "lf" if ending == "bom" else ending
    cycle = {
        "lf": (b"\n",),
        "crlf": (b"\r\n",),
        "cr": (b"\r",),
        "mixed": (b"\n", b"\r\n", b"\r"),
    }[style]
    return [(line, cycle[index % len(cycle)]) for index, line in enumerate(lines)]


def _r8_pack(records: list[tuple[bytes, bytes]], ending: str) -> bytes:
    body = b"".join(content + line_ending for content, line_ending in records)
    if ending == "bom":
        return b"\xef\xbb\xbf" + body
    return body


def _r8_keep(
    records: list[tuple[bytes, bytes]], spans: tuple[tuple[int, int], ...]
) -> list[tuple[bytes, bytes]]:
    drop: set[int] = set()
    for start, end in spans:
        drop.update(range(start, end + 1))
    return [record for index, record in enumerate(records) if index not in drop]


def _r8_prepare(mod: object, monkeypatch: pytest.MonkeyPatch, flag: str, use_yaml: bool) -> None:
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, flag)
    _forbid_owner_parse(mod, monkeypatch)


def _assert_r8_flag_off(
    *,
    lines: tuple[bytes, ...],
    spans: tuple[tuple[int, int], ...],
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load()
    _r8_prepare(mod, monkeypatch, flag, use_yaml)
    records = _r8_records(lines, ending)
    raw = _r8_pack(records, ending)
    expected = _r8_pack(_r8_keep(records, spans), ending)
    path = tmp_path / "config.yaml"
    backup = tmp_path / "config.yaml.bak-pre-context-mcp"
    path.write_bytes(raw)
    assert mod.process_path(path, write=False, template=TEMPLATE) == 0
    assert path.read_bytes() == raw
    assert not backup.exists()
    checked = _quiet(capsys)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_bytes() == expected
    written = _quiet(capsys)
    blob = checked + written
    assert "config_unreadable" not in blob
    assert "rollback_uncommitted" not in blob
    assert "refuse:" not in blob
    assert "owner:" not in blob
    assert "OWNER-R8" not in blob
    assert "jarvise-context-mcp" not in blob
    if spans:
        assert expected != raw
        assert _PARSE_SKIP not in checked
        assert "context_mcp_off" not in checked
        assert _PARSE_SKIP not in written
        assert "context_mcp_off" in written
        assert backup.read_bytes() == raw
    else:
        assert expected == raw
        assert _PARSE_SKIP in checked
        assert _PARSE_SKIP in written
        assert "context_mcp_off" not in blob
        assert not backup.exists()


_API_OPEN = _r8_marker("api_server")
_API_CLOSE = _r8_marker("api_server", close=True)
_R8_F1: tuple[tuple[str, tuple[bytes, ...], tuple[tuple[int, int], ...]], ...] = (
    (
        "vt-open-mid",
        (b"owner: before\v" + _API_OPEN, b"owner: keep", _API_CLOSE),
        (),
    ),
    (
        "ff-open-mid",
        (b"owner: before\f" + _API_OPEN, b"owner: keep", _API_CLOSE),
        (),
    ),
    (
        "vt-both-mid",
        (b"owner: before\v" + _API_OPEN, b"owner: keep\v" + _API_CLOSE),
        (),
    ),
    (
        "ff-both-mid",
        (b"owner: before\f" + _API_OPEN, b"owner: keep\f" + _API_CLOSE),
        (),
    ),
    (
        "vt-before-pair",
        (b"owner: note\vkept", _API_OPEN, b"inside", _API_CLOSE, b"after"),
        ((1, 3),),
    ),
    (
        "ff-before-pair",
        (b"owner: note\fkept", _API_OPEN, b"inside", _API_CLOSE, b"after"),
        ((1, 3),),
    ),
)
_R8_F2: tuple[tuple[str, tuple[bytes, ...], tuple[tuple[int, int], ...]], ...] = (
    (
        "owner-notes",
        (
            b"before",
            _r8_marker("owner_notes"),
            b"OWNER-R8-KEEP",
            _r8_marker("owner_notes", close=True),
            b"after",
        ),
        (),
    ),
    (
        "notes-nested",
        (
            b"before",
            _API_OPEN,
            _r8_marker("owner_notes"),
            b"OWNER-R8-DROP",
            _r8_marker("owner_notes", close=True),
            _API_CLOSE,
            b"OWNER-R8-KEEP",
        ),
        ((1, 5),),
    ),
    (
        "misspelled",
        (_r8_marker("api_serve"), b"OWNER-R8-KEEP", _r8_marker("api_serve", close=True)),
        (),
    ),
    (
        "known-and-unknown",
        (
            _r8_marker("owner_notes"),
            b"OWNER-R8-KEEP",
            _r8_marker("owner_notes", close=True),
            _API_OPEN,
            b"OWNER-R8-DROP",
            _API_CLOSE,
            b"tail",
        ),
        ((3, 5),),
    ),
    (
        "upper-slot",
        (_r8_marker("API_SERVER"), b"OWNER-R8-KEEP", _r8_marker("API_SERVER", close=True)),
        (),
    ),
    (
        "empty-slot",
        (
            b"# >>> jarvise-context-mcp (managed) >>>",
            b"OWNER-R8-KEEP",
            b"# <<< jarvise-context-mcp (managed) <<<",
        ),
        (),
    ),
)
_R8_F3: tuple[tuple[str, tuple[bytes, ...], tuple[tuple[int, int], ...]], ...] = (
    ("ff-bare", (b"owner: \xff",), ()),
    (
        "ff-between-pairs",
        (
            _API_OPEN,
            b"OWNER-R8-DROP",
            _API_CLOSE,
            b"owner: \xff",
            _r8_marker("cli"),
            b"OWNER-R8-DROP",
            _r8_marker("cli", close=True),
        ),
        ((0, 2), (4, 6)),
    ),
    ("nul-bare", (b"owner: \x00keep",), ()),
    (
        "nul-outside",
        (b"owner: \x00keep", _API_OPEN, b"OWNER-R8-DROP", _API_CLOSE),
        ((1, 3),),
    ),
)


def _pin_lf_repro(case_name: str, ending: str, raw: bytes) -> None:
    if ending != "lf":
        return
    if case_name == "vt-open-mid":
        assert raw == (
            b"owner: before\v# >>> jarvise-context-mcp (managed) api_server >>>\n"
            b"owner: keep\n"
            b"# <<< jarvise-context-mcp (managed) api_server <<<\n"
        )
    elif case_name == "ff-open-mid":
        assert raw == (
            b"owner: before\f# >>> jarvise-context-mcp (managed) api_server >>>\n"
            b"owner: keep\n"
            b"# <<< jarvise-context-mcp (managed) api_server <<<\n"
        )


@pytest.mark.parametrize(("case_name", "lines", "spans"), _R8_F1, ids=[item[0] for item in _R8_F1])
@pytest.mark.parametrize("ending", _R8_ENDINGS)
@pytest.mark.parametrize("flag", _R8_FLAGS)
@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_f1_flag_off_splits_only_cr_lf_crlf(
    case_name: str,
    lines: tuple[bytes, ...],
    spans: tuple[tuple[int, int], ...],
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Vertical tab and form feed are not record breaks on the flag-off path."""
    records = _r8_records(lines, ending)
    _pin_lf_repro(case_name, ending, _r8_pack(records, ending))
    _assert_r8_flag_off(
        lines=lines,
        spans=spans,
        ending=ending,
        flag=flag,
        use_yaml=use_yaml,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        capsys=capsys,
    )


@pytest.mark.parametrize(("case_name", "lines", "spans"), _R8_F2, ids=[item[0] for item in _R8_F2])
@pytest.mark.parametrize("ending", _R8_ENDINGS)
@pytest.mark.parametrize("flag", _R8_FLAGS)
@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_f2_flag_off_markers_are_only_managed_slots(
    case_name: str,
    lines: tuple[bytes, ...],
    spans: tuple[tuple[int, int], ...],
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unknown slot text is owner bytes. Only api_server, cli, and mcp_servers pair."""
    del case_name
    _assert_r8_flag_off(
        lines=lines,
        spans=spans,
        ending=ending,
        flag=flag,
        use_yaml=use_yaml,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        capsys=capsys,
    )


@pytest.mark.parametrize(("case_name", "lines", "spans"), _R8_F3, ids=[item[0] for item in _R8_F3])
@pytest.mark.parametrize("ending", _R8_ENDINGS)
@pytest.mark.parametrize("flag", _R8_FLAGS)
@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_f3_flag_off_keeps_raw_bytes(
    case_name: str,
    lines: tuple[bytes, ...],
    spans: tuple[tuple[int, int], ...],
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Invalid UTF-8, NUL, and a leading BOM stay. They are not config_unreadable."""
    del case_name
    _assert_r8_flag_off(
        lines=lines,
        spans=spans,
        ending=ending,
        flag=flag,
        use_yaml=use_yaml,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        capsys=capsys,
    )


def _fail_dir_fsync_after_replace(monkeypatch: pytest.MonkeyPatch, mod: object) -> None:
    real_replace = mod.os.replace  # type: ignore[attr-defined]
    real_fsync = mod.os.fsync  # type: ignore[attr-defined]
    state = {"replaced": False}

    def replace(*args: object, **kwargs: object) -> object:
        result = real_replace(*args, **kwargs)
        state["replaced"] = True
        return result

    def fsync(fd: int) -> None:
        if state["replaced"]:
            raise OSError(errno.EIO, "dir fsync")
        real_fsync(fd)

    monkeypatch.setattr(mod.os, "replace", replace)  # type: ignore[attr-defined]
    monkeypatch.setattr(mod.os, "fsync", fsync)  # type: ignore[attr-defined]


_R8_COMMIT_LINES = (b"before", _API_OPEN, b"gone", _API_CLOSE, b"after")


@pytest.mark.parametrize("ending", _R8_ENDINGS)
@pytest.mark.parametrize("flag", _R8_FLAGS)
@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_f4_flag_off_dir_fsync_after_replace_is_committed(
    ending: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A directory fsync error after replace keeps the new file and the backup."""
    mod = _load()
    _r8_prepare(mod, monkeypatch, flag, use_yaml)
    _fail_dir_fsync_after_replace(monkeypatch, mod)
    records = _r8_records(_R8_COMMIT_LINES, ending)
    raw = _r8_pack(records, ending)
    expected = _r8_pack(_r8_keep(records, ((1, 3),)), ending)
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 0
    assert path.read_bytes() == expected
    backup = tmp_path / "config.yaml.bak-pre-context-mcp"
    assert backup.read_bytes() == raw
    blob = _quiet(capsys)
    assert "config_dir_fsync_failed" in blob
    assert "rollback_uncommitted" not in blob
    assert "context_mcp_off" in blob
    assert "owner:" not in blob
    assert "gone" not in blob


def _fail_before_replace(monkeypatch: pytest.MonkeyPatch, mod: object, mode: str) -> None:
    if mode == "write":

        def write_boom(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EIO, "write")

        monkeypatch.setattr(mod.os, "write", write_boom)  # type: ignore[attr-defined]
        return
    if mode == "replace":

        def replace_boom(*_args: object, **_kwargs: object) -> None:
            raise OSError(errno.EIO, "replace")

        monkeypatch.setattr(mod.os, "replace", replace_boom)  # type: ignore[attr-defined]
        return
    real_open = mod.os.open  # type: ignore[attr-defined]

    def open_boom(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if isinstance(path, str) and path.startswith(".hermes-config-") and "bak-" not in path:
            raise OSError(errno.EIO, "temp")
        return real_open(path, flags, *args, **kwargs)  # type: ignore[no-any-return]

    monkeypatch.setattr(mod.os, "open", open_boom)  # type: ignore[attr-defined]


@pytest.mark.parametrize("mode", ("write", "temp", "replace"))
@pytest.mark.parametrize("flag", _R8_FLAGS)
@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_f4_flag_off_pre_replace_failure_is_rollback_uncommitted(
    mode: str,
    flag: str,
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Write, temp-open, and replace failures leave the original file in place."""
    mod = _load()
    _r8_prepare(mod, monkeypatch, flag, use_yaml)
    _fail_before_replace(monkeypatch, mod, mode)
    raw = _r8_pack(_r8_records(_R8_COMMIT_LINES, "lf"), "lf")
    path = tmp_path / "config.yaml"
    path.write_bytes(raw)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    assert path.read_bytes() == raw
    blob = _quiet(capsys)
    assert "rollback_uncommitted" in blob
    assert "config_dir_fsync_failed" not in blob
    assert "context_mcp_off" not in blob
    assert "gone" not in blob
    backup = tmp_path / "config.yaml.bak-pre-context-mcp"
    if mode == "write":
        assert not backup.exists()
    else:
        assert backup.read_bytes() == raw


@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_flag_on_dir_fsync_failure_stays_config_write_failed(
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Flag-on keeps the a629a7e result when directory fsync fails after replace."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, "1")
    _fail_dir_fsync_after_replace(monkeypatch, mod)
    path = tmp_path / "config.yaml"
    original = _VPS.encode("utf-8")
    path.write_bytes(original)
    assert mod.process_path(path, write=True, template=TEMPLATE) == 1
    updated = path.read_bytes()
    assert updated != original
    assert hashlib.sha256(updated).hexdigest() == _FLAG_ON_DIR_FSYNC_SHA256
    backup = tmp_path / "config.yaml.bak-pre-context-mcp"
    assert backup.read_bytes() == original
    assert _quiet(capsys) == "[hermes-config] refuse: config_write_failed\n"


@pytest.mark.parametrize("use_yaml", (True, False))
def test_r8_flag_on_handful_stays(
    use_yaml: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A few flag-on inputs keep the result they had at a629a7e."""
    mod = _load()
    _without_yaml(mod, monkeypatch, use_yaml)
    _set_context_mcp_flag(monkeypatch, "1")
    migrated = tmp_path / "migrated.yaml"
    migrated.write_bytes(_VPS.encode("utf-8"))
    assert mod.process_path(migrated, write=True, template=TEMPLATE) == 0
    assert hashlib.sha256(migrated.read_bytes()).hexdigest() == _FLAG_ON_DIR_FSYNC_SHA256
    assert _quiet(capsys) == "[hermes-config] context_mcp_on\n"

    terminal = tmp_path / "terminal.yaml"
    terminal_raw = b"platform_toolsets:\n  api_server: [web, terminal]\n  cli: [web]\n"
    terminal.write_bytes(terminal_raw)
    assert mod.process_path(terminal, write=True, template=TEMPLATE) == 1
    assert terminal.read_bytes() == terminal_raw
    assert _quiet(capsys) == "[hermes-config] refuse: ambiguous_api_server_flow\n"

    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"owner: \xff\n")
    assert mod.process_path(bad, write=True, template=TEMPLATE) == 1
    assert bad.read_bytes() == b"owner: \xff\n"
    assert _quiet(capsys) == "[hermes-config] refuse: config_unreadable\n"
