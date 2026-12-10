"""Tests for infra/docker/hermes_context_mcp.py structural merge."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "infra" / "docker" / "hermes_context_mcp.py"
TEMPLATE = ROOT / "config" / "hermes" / "config.yaml.template"


def _load():
    spec = importlib.util.spec_from_file_location("hermes_context_mcp", HELPER)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["hermes_context_mcp"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_comment_only_mcp_servers_text_does_not_block_merge(tmp_path: Path) -> None:
    mod = _load()
    config = tmp_path / "config.yaml"
    config.write_text(
        "# mcp_servers is documented here only\n"
        "platform_toolsets:\n"
        "  api_server: [web, mcp-jarvise-context]\n"
        "  cli: [web, no_mcp]\n",
        encoding="utf-8",
    )
    assert mod.process_path(config, template_path=TEMPLATE, write=True) == 0
    text = config.read_text(encoding="utf-8")
    assert "jarvise-context:" in text
    assert "http://jarvise-context-mcp:8095/mcp" in text


def test_structural_server_skips_merge(tmp_path: Path) -> None:
    mod = _load()
    config = tmp_path / "config.yaml"
    config.write_text(
        "platform_toolsets:\n"
        "  api_server: [web, mcp-jarvise-context]\n"
        "  cli: [web, no_mcp]\n"
        "mcp_servers:\n"
        "  jarvise-context:\n"
        "    url: http://example.test/mcp\n",
        encoding="utf-8",
    )
    before = config.read_text(encoding="utf-8")
    assert mod.process_path(config, template_path=TEMPLATE, write=True) == 0
    assert config.read_text(encoding="utf-8") == before


def test_web_only_toolset_does_not_merge(tmp_path: Path) -> None:
    mod = _load()
    config = tmp_path / "config.yaml"
    config.write_text("platform_toolsets:\n  api_server: [web]\n  cli: [web]\n", encoding="utf-8")
    before = config.read_text(encoding="utf-8")
    assert mod.process_path(config, template_path=TEMPLATE, write=True) == 0
    assert config.read_text(encoding="utf-8") == before
