"""hermes_deploy.py render/publish: the gateway config is checked before build and published atomically."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import hermes_deploy as hd  # noqa: E402
from deploy_containers import DeployError  # noqa: E402


def _cfg(model: str = "openrouter/test-model", ctx: str = "0", provider: str = "") -> dict:
    env = {
        "HERMES_MODEL": model,
        "HERMES_CONTEXT_MCP": ctx,
        "HERMES_PROVIDER": provider,
        "OPENROUTER_API_KEY": "sk-x",
    }
    return {"services": {"hermes": {"environment": env}}}


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    run = tmp_path / "run"
    run.mkdir()
    return live, run / "gateway-config.yaml"


def _valid(tmp_path: Path) -> bytes:
    out = tmp_path / "valid.yaml"
    assert hd.render_check(_cfg(), mode="force", live=tmp_path / "absent.yaml", staged=out) == out
    return out.read_bytes()


@pytest.mark.parametrize("ctx", ["0", "1"])
def test_missing_renders_from_the_frozen_hermes_env(tmp_path: Path, ctx: str) -> None:
    live, staged = _paths(tmp_path)
    assert hd.render_check(_cfg(ctx=ctx), mode="missing", live=live, staged=staged) == staged
    text = staged.read_text("utf-8")
    assert "openrouter/test-model" in text
    assert "    - web" in text and "    - no_mcp" in text
    assert not live.exists()  # nothing published yet


def test_missing_with_a_valid_live_file_keeps_it(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    live.write_bytes(_valid(tmp_path))
    assert hd.render_check(_cfg(ctx="1"), mode="missing", live=live, staged=staged) is None
    assert not staged.exists()


def test_force_renders_even_when_the_live_file_exists(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    live.write_bytes(_valid(tmp_path))
    assert hd.render_check(_cfg(), mode="force", live=live, staged=staged) == staged


@pytest.mark.parametrize(
    ("mode", "content"),
    [("off", None), ("off", b""), ("off", b"  \n\n"), ("missing", b"\n"), ("bogus", b"x")],
)
def test_missing_or_blank_preserved_config_is_refused(
    tmp_path: Path, mode: str, content: bytes | None
) -> None:
    live, staged = _paths(tmp_path)
    if content is not None:
        live.write_bytes(content)
    with pytest.raises(DeployError):
        hd.render_check(_cfg(), mode=mode, live=live, staged=staged)


def test_symlinked_live_config_is_refused(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    target = tmp_path / "elsewhere.yaml"
    target.write_bytes(_valid(tmp_path))
    live.symlink_to(target)
    with pytest.raises(DeployError, match="symlink"):
        hd.render_check(_cfg(), mode="off", live=live, staged=staged)


def _damaging_renderer(tmp_path: Path, old: str, new: str) -> list[str]:
    script = tmp_path / "render.py"
    script.write_text(
        "import subprocess, sys\n"
        f"subprocess.run([sys.executable, {str(ROOT / 'infra/deploy/render_hermes_config.py')!r}, *sys.argv[1:]], check=True)\n"
        "out = sys.argv[sys.argv.index('--output') + 1]\n"
        "text = open(out).read()\n"
        f"open(out, 'w').write(text.replace({old!r}, {new!r}, 1))\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("    - web\n", ""),
        ("    - no_mcp\n", "    - terminal\n"),
        ("# <<< jarvise-context-mcp (managed) cli <<<\n", ""),
    ],
)
def test_damaged_render_is_refused_before_publication_when_the_flag_is_on(
    tmp_path: Path, old: str, new: str
) -> None:
    live, staged = _paths(tmp_path)
    with pytest.raises(DeployError, match="refused"):
        hd.render_check(
            _cfg(ctx="1"),
            mode="missing",
            live=live,
            staged=staged,
            renderer=_damaging_renderer(tmp_path, old, new),
        )
    assert not live.exists()


def test_flag_off_check_skips_validation_like_the_container(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    renderer = _damaging_renderer(tmp_path, "    - web\n", "")
    assert (
        hd.render_check(_cfg(ctx="0"), mode="missing", live=live, staged=staged, renderer=renderer) == staged
    )


def test_render_never_reads_the_shell_or_a_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_MODEL", "shell/evil-model")
    live, staged = _paths(tmp_path)
    (tmp_path / ".env").write_text("HERMES_MODEL=dotenv/evil\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    hd.render_check(_cfg(), mode="missing", live=live, staged=staged)
    assert "evil" not in staged.read_text("utf-8")
    with pytest.raises(DeployError, match="rendering"):
        hd.render_check(_cfg(model=""), mode="force", live=live, staged=tmp_path / "run" / "again.yaml")


def test_publish_is_atomic_and_restore_puts_back_the_exact_prior(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    old = b"model:\n  default: old\n"
    live.write_bytes(old)
    live.chmod(0o640)
    staged.write_bytes(_valid(tmp_path))
    prior = hd.publish(staged, live, staged.parent, (os.getuid(), os.getgid()))
    assert live.read_bytes() == staged.read_bytes()
    assert live.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in live.parent.iterdir() if p.name.startswith(".")] == []
    assert any(p.name.startswith("config.yaml.bak-") for p in live.parent.iterdir())
    hd.restore(prior, live)
    assert live.read_bytes() == old
    assert live.stat().st_mode & 0o777 == 0o640


def test_restore_after_a_publish_over_nothing_removes_the_file(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    staged.write_bytes(_valid(tmp_path))
    prior = hd.publish(staged, live, staged.parent, (os.getuid(), os.getgid()))
    assert live.exists() and not prior.existed
    hd.restore(prior, live)
    assert not live.exists()


def test_owner_comes_from_the_frozen_build_args() -> None:
    assert hd.hermes_owner(
        {"services": {"hermes": {"build": {"args": {"HERMES_UID": "10001", "HERMES_GID": "10002"}}}}}
    ) == (
        10001,
        10002,
    )
    assert hd.hermes_owner({"services": {"hermes": {}}}) == (10000, 10000)


def test_paper_path_never_writes_the_gateway_config() -> None:
    for name in ("vps-deploy.sh", "fix-ownership.sh", "paper_deploy.py"):
        text = (ROOT / "infra" / "deploy" / name).read_text("utf-8")
        assert "render_hermes_config" not in text, name
        assert "--seed" not in text, name
