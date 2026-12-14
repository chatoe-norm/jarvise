"""render_hermes_config.py writes a config the toolset guard accepts."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDER = ROOT / "infra" / "deploy" / "render_hermes_config.py"
GUARD = ROOT / "infra" / "docker" / "hermes_config_toolsets.py"
TEMPLATE = ROOT / "config" / "hermes" / "config.yaml.template"
CLI = (
    "  cli:\n"
    "    - web\n"
    "# >>> jarvise-context-mcp (managed) cli >>>\n"
    "    - no_mcp\n"
    "# <<< jarvise-context-mcp (managed) cli <<<\n"
)


def _env(**extra: str) -> dict[str, str]:
    drop = ("HERMES_MODEL", "HERMES_PROVIDER", "HERMES_CONTEXT_MCP")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(extra)
    return env


def _render(out: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(RENDER), "--output", str(out), *args],
        env=_env(**env),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _guard(path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GUARD), "--check", "--template", str(TEMPLATE), str(path)],
        env=_env(HERMES_CONTEXT_MCP="1"),
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def test_rendered_config_uses_openrouter_and_passes_the_guard(tmp_path: Path) -> None:
    out = tmp_path / "gateway" / "config.yaml"
    proc = _render(out, HERMES_MODEL="x-ai/grok-4.7")
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding="utf-8")
    assert '\n  default: "x-ai/grok-4.7" # from HERMES_MODEL\n  provider: "openrouter"\n' in text
    assert CLI in text
    assert out.stat().st_mode & 0o777 == 0o600
    guard = _guard(out)
    assert guard.returncode == 0, guard.stdout + guard.stderr
    assert "refuse" not in guard.stderr


def test_guard_refuses_cli_empty_outside_the_managed_block(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    assert _render(out, HERMES_MODEL="x-ai/grok-4.7").returncode == 0
    text = out.read_text(encoding="utf-8")
    out.write_text(text.replace("  cli:\n    - web\n", "  cli:\n", 1), encoding="utf-8")
    guard = _guard(out)
    assert guard.returncode != 0
    assert "unsafe_toolset:cli" in guard.stderr


def test_model_comes_from_the_env_file_when_not_in_env(tmp_path: Path) -> None:
    envfile = tmp_path / ".env"
    envfile.write_text("OPENROUTER_API_KEY=sk-secret-value\nHERMES_MODEL=x-ai/grok-file\n", encoding="utf-8")
    out = tmp_path / "config.yaml"
    proc = _render(out, "--env-file", str(envfile))
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding="utf-8")
    assert 'default: "x-ai/grok-file"' in text
    assert "sk-secret-value" not in proc.stdout + proc.stderr + text


def test_unset_or_bad_model_and_other_provider_are_refused(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    unset = _render(out)
    assert unset.returncode == 1
    assert "HERMES_MODEL" in unset.stderr
    bad = _render(out, HERMES_MODEL='x" injected: 1')
    assert bad.returncode == 1
    assert "HERMES_MODEL" in bad.stderr
    assert "injected" not in bad.stderr
    other = _render(out, HERMES_MODEL="x-ai/grok-4.7", HERMES_PROVIDER="anthropic")
    assert other.returncode == 1
    assert "HERMES_PROVIDER" in other.stderr
    assert not out.exists()


def test_existing_output_needs_force_and_is_backed_up(tmp_path: Path) -> None:
    out = tmp_path / "config.yaml"
    out.write_text("old: 1\n", encoding="utf-8")
    keep = _render(out, HERMES_MODEL="x-ai/grok-4.7")
    assert keep.returncode == 1
    assert out.read_text(encoding="utf-8") == "old: 1\n"
    forced = _render(out, "--force", HERMES_MODEL="x-ai/grok-4.7")
    assert forced.returncode == 0, forced.stderr
    backups = list(tmp_path.glob("config.yaml.bak-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "old: 1\n"
    link = tmp_path / "link.yaml"
    link.symlink_to(out)
    assert _render(link, "--force", HERMES_MODEL="x-ai/grok-4.7").returncode == 1
