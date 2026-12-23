"""The gateway config unit: checked before build, published no-follow and atomically, restorable."""

from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import gateway_config as gc  # noqa: E402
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


def _gw(tmp_path: Path) -> gc.GatewayConfig:
    return gc.GatewayConfig(tmp_path, bak_root=tmp_path / "bak")


def _paths(tmp_path: Path) -> tuple[Path, Path]:
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True, exist_ok=True)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    return live, run / "gateway-config.yaml"


def _valid(tmp_path: Path) -> bytes:
    out = tmp_path / "valid.yaml"
    other = tmp_path / "elsewhere-repo"
    other.mkdir(exist_ok=True)
    out.unlink(missing_ok=True)
    assert hd.render_check(_cfg(), mode="force", gateway=_gw(other), staged=out) is True
    return out.read_bytes()


@pytest.mark.parametrize("ctx", ["0", "1"])
def test_missing_renders_from_the_frozen_hermes_env(tmp_path: Path, ctx: str) -> None:
    live, staged = _paths(tmp_path)
    assert hd.render_check(_cfg(ctx=ctx), mode="missing", gateway=_gw(tmp_path), staged=staged) is True
    text = staged.read_text("utf-8")
    assert "openrouter/test-model" in text
    assert "    - web" in text and "    - no_mcp" in text
    assert not live.exists()  # nothing published yet


def test_missing_with_a_valid_live_file_checks_a_private_copy(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    live.write_bytes(_valid(tmp_path))
    assert hd.render_check(_cfg(ctx="1"), mode="missing", gateway=_gw(tmp_path), staged=staged) is False
    assert staged.read_bytes() == live.read_bytes()
    assert staged.stat().st_mode & 0o777 == 0o600


def test_force_renders_even_when_the_live_file_exists(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    live.write_bytes(_valid(tmp_path))
    assert hd.render_check(_cfg(), mode="force", gateway=_gw(tmp_path), staged=staged) is True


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
        hd.render_check(_cfg(), mode=mode, gateway=_gw(tmp_path), staged=staged)


@pytest.mark.parametrize("mode", ["off", "missing"])
def test_symlinked_live_config_is_refused(tmp_path: Path, mode: str) -> None:
    live, staged = _paths(tmp_path)
    target = tmp_path / "elsewhere.yaml"
    target.write_bytes(_valid(tmp_path))
    live.symlink_to(target)
    with pytest.raises(DeployError, match="symlink"):
        hd.render_check(_cfg(), mode=mode, gateway=_gw(tmp_path), staged=staged)
    assert not staged.exists()


def test_fifo_live_config_is_refused_without_blocking(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    os.mkfifo(live)
    with pytest.raises(DeployError, match="not a regular file"):
        hd.render_check(_cfg(), mode="off", gateway=_gw(tmp_path), staged=staged)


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
            gateway=_gw(tmp_path),
            staged=staged,
            renderer=_damaging_renderer(tmp_path, old, new),
        )
    assert not live.exists()


def test_flag_off_check_skips_validation_like_the_container(tmp_path: Path) -> None:
    live, staged = _paths(tmp_path)
    renderer = _damaging_renderer(tmp_path, "    - web\n", "")
    assert (
        hd.render_check(
            _cfg(ctx="0"), mode="missing", gateway=_gw(tmp_path), staged=staged, renderer=renderer
        )
        is True
    )


def test_render_never_reads_the_shell_or_a_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HERMES_MODEL", "shell/evil-model")
    live, staged = _paths(tmp_path)
    (tmp_path / ".env").write_text("HERMES_MODEL=dotenv/evil\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    hd.render_check(_cfg(), mode="missing", gateway=_gw(tmp_path), staged=staged)
    assert "evil" not in staged.read_text("utf-8")
    with pytest.raises(DeployError, match="rendering"):
        hd.render_check(
            _cfg(model=""), mode="force", gateway=_gw(tmp_path), staged=tmp_path / "run" / "again.yaml"
        )


# --- GatewayConfig.publish / restore ------------------------------------------


def test_publish_is_atomic_and_restore_puts_back_the_exact_prior(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    old = b"model:\n  default: old\n"
    live.write_bytes(old)
    live.chmod(0o640)
    new = _valid(tmp_path)
    gw = _gw(tmp_path)
    gw.publish(new, (os.getuid(), os.getgid()))
    assert live.read_bytes() == new
    assert live.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in live.parent.iterdir()) == ["config.yaml"]  # no temp, no backup here
    assert gw.backup_path is not None and gw.backup_path.read_bytes() == old
    assert gw.restore() is True
    assert live.read_bytes() == old
    assert live.stat().st_mode & 0o777 == 0o640


def test_restore_after_a_publish_over_nothing_removes_the_file(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    gw = _gw(tmp_path)
    gw.publish(_valid(tmp_path), (os.getuid(), os.getgid()))
    assert live.exists() and gw.prior is None
    gw.restore()
    assert not live.exists()


def test_restore_before_publish_is_a_no_op(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    live.write_bytes(b"keep\n")
    assert _gw(tmp_path).restore() is False
    assert live.read_bytes() == b"keep\n"


def test_planted_bak_symlinks_never_redirect_a_root_write(tmp_path: Path) -> None:
    """Gate repro HIGH-1 (step1-repro.py): predictable .bak-<stamp> links in the gateway dir."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: old\n")
    victim = tmp_path / "victim.env"
    victim.write_bytes(b"SECRET_DO_NOT_TOUCH\n")
    now = int(time.time())
    for d in range(-1, 6):
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now + d))
        (live.parent / f"config.yaml.bak-{stamp}").symlink_to(victim)
    bak = tmp_path / "bak"
    bak.mkdir(mode=0o700)
    for d in range(-1, 6):  # even inside the root-only dir the name is not predictable
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now + d))
        (bak / f"config.yaml.bak-{stamp}").symlink_to(victim)
    gw = _gw(tmp_path)
    gw.publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert victim.read_bytes() == b"SECRET_DO_NOT_TOUCH\n"
    assert gw.backup_path is not None and gw.backup_path.parent == bak
    assert not gw.backup_path.is_symlink() and gw.backup_path.read_bytes() == b"model: old\n"
    assert gw.backup_path.stat().st_mode & 0o777 == 0o600


def test_backup_is_created_exclusively_and_never_follows_a_link(tmp_path: Path, monkeypatch) -> None:
    """Even with a guessed name (token and stamp pinned), a planted link is refused, not written through."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: old\n")
    monkeypatch.setattr(gc.secrets, "token_hex", lambda n=8: "0" * 16)
    monkeypatch.setattr(gc.time, "strftime", lambda *a: "S")
    victim = tmp_path / "victim.env"
    victim.write_bytes(b"SECRET\n")
    bak = tmp_path / "bak"
    bak.mkdir(mode=0o700)
    (bak / ("config.yaml.bak-S-" + "0" * 16)).symlink_to(victim)
    gw = _gw(tmp_path)
    with pytest.raises(OSError):
        gw.publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert victim.read_bytes() == b"SECRET\n"
    assert live.read_bytes() == b"model: old\n"  # the config was not replaced either


def test_symlink_planted_after_the_check_is_refused_at_publish(tmp_path: Path) -> None:
    """Gate mutant C4c: the publish itself must refuse a link, not only the earlier check."""
    live, staged = _paths(tmp_path)
    live.write_bytes(_valid(tmp_path))
    assert hd.render_check(_cfg(), mode="off", gateway=_gw(tmp_path), staged=staged) is False
    victim = tmp_path / "victim.env"
    victim.write_bytes(b"SECRET\n")
    live.unlink()
    live.symlink_to(victim)
    gw = _gw(tmp_path)
    with pytest.raises(DeployError, match="symlink"):
        gw.publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert victim.read_bytes() == b"SECRET\n" and live.is_symlink()
    assert gw.armed is False and gw.restore() is False


def test_symlinked_gateway_ancestor_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "gateway").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "hermes").symlink_to(elsewhere)
    with pytest.raises(DeployError, match="symlink"):
        _gw(tmp_path).publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert not (elsewhere / "gateway" / "config.yaml").exists()
    with pytest.raises(DeployError, match="symlink"):
        _gw(tmp_path).read()


def test_error_after_the_rename_is_restorable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Gate repro MED-5 (step1-repro2.py): an OSError after os.replace (directory fsync)."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"old\n")
    real = gc.os.fsync

    def fsync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):  # the directory fsync after the rename
            raise OSError(5, "EIO")
        real(fd)

    gw = _gw(tmp_path)
    monkeypatch.setattr(gc.os, "fsync", fsync)
    with pytest.raises(OSError):
        gw.publish(b"new\n", (os.getuid(), os.getgid()))
    assert live.read_bytes() == b"new\n"  # the rename happened
    monkeypatch.setattr(gc.os, "fsync", real)
    assert gw.restore() is True
    assert live.read_bytes() == b"old\n"


def test_backups_are_pruned_to_the_newest(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    gw = gc.GatewayConfig(tmp_path, bak_root=tmp_path / "bak", keep=3)
    for i in range(6):
        live.write_bytes(f"v{i}\n".encode())
        gw.publish(f"n{i}\n".encode(), (os.getuid(), os.getgid()))
        time.sleep(0.001)
    left = sorted(p for p in (tmp_path / "bak").iterdir())
    assert len(left) == 3


def test_owner_comes_from_the_frozen_build_args() -> None:
    assert hd.hermes_owner(
        {"services": {"hermes": {"build": {"args": {"HERMES_UID": "10001", "HERMES_GID": "10002"}}}}}
    ) == (10001, 10002)
    assert hd.hermes_owner({"services": {"hermes": {}}}) == (10000, 10000)
    for bad in (
        "-1",
        "1; id",
        "x",
        "\u00b2",
        "\u0661",
        "4294967295",
        "99999999999",
    ):  # one parser (compose_guard.owners): digits only, never a skipped chown
        cfg = {"services": {"hermes": {"build": {"args": {"HERMES_UID": bad}}}}}
        with pytest.raises(hd.GuardError):
            hd.hermes_owner(cfg)


def test_paper_path_never_writes_the_gateway_config() -> None:
    for name in ("vps-deploy.sh", "fix-ownership.sh", "paper_deploy.py"):
        text = (ROOT / "infra" / "deploy" / name).read_text("utf-8")
        assert "render_hermes_config" not in text, name
        assert "--seed" not in text, name


def test_publish_refuses_a_prior_that_is_not_the_expected_one(tmp_path: Path) -> None:
    """Review LOW: an owner edit between the check and the publish must not be overwritten."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: checked\n")
    gw = _gw(tmp_path)
    live.write_bytes(b"model: edited by the owner\n")  # slips in after the check
    with pytest.raises(DeployError, match="changed since it was checked"):
        gw.publish(b"model: new\n", (os.getuid(), os.getgid()), gc.digest(b"model: checked\n"))
    assert live.read_bytes() == b"model: edited by the owner\n"
    assert not (tmp_path / "bak").exists() or not list((tmp_path / "bak").iterdir())  # no backup, no write
    assert gw.armed is False and gw.restore() is False


def test_publish_expecting_an_absent_file_refuses_a_new_one(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    gw = _gw(tmp_path)
    gw.publish(b"model: new\n", (os.getuid(), os.getgid()), None)  # absent, as expected
    assert live.read_bytes() == b"model: new\n"
    gw2 = _gw(tmp_path)
    with pytest.raises(DeployError, match="changed since"):
        gw2.publish(b"model: newer\n", (os.getuid(), os.getgid()), None)  # now it exists
    assert live.read_bytes() == b"model: new\n"


def test_publish_with_the_expected_prior_goes_through(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: old\n")
    gw = _gw(tmp_path)
    gw.publish(b"model: new\n", (os.getuid(), os.getgid()), gc.digest(b"model: old\n"))
    assert live.read_bytes() == b"model: new\n" and gw.backup_path is not None


def test_an_identical_backup_is_not_written_again(tmp_path: Path) -> None:
    live, _ = _paths(tmp_path)
    paths = []
    for _ in range(3):  # three deploys that republish the same kept bytes
        live.write_bytes(b"model: same\n")
        gw = _gw(tmp_path)
        gw.publish(b"model: same\n", (os.getuid(), os.getgid()))
        paths.append(gw.backup_path)
    assert len(set(paths)) == 1 and len(list((tmp_path / "bak").iterdir())) == 1
    live.write_bytes(b"model: other\n")  # a different prior gets its own backup
    gw = _gw(tmp_path)
    gw.publish(b"model: same\n", (os.getuid(), os.getgid()))
    assert gw.backup_path not in paths and len(list((tmp_path / "bak").iterdir())) == 2


def test_temp_file_is_exclusive_and_never_follows_a_planted_link(tmp_path: Path, monkeypatch) -> None:
    """Gate survivor H1c: even with the temp name guessed, a link there is refused, not written through."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: old\n")
    monkeypatch.setattr(gc.secrets, "token_hex", lambda n=8: "1" * 16)
    victim = tmp_path / "victim.env"
    victim.write_bytes(b"SECRET\n")
    (live.parent / (".config.yaml.new." + "1" * 16)).symlink_to(victim)
    gw = _gw(tmp_path)
    with pytest.raises(OSError):
        gw.publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert victim.read_bytes() == b"SECRET\n" and live.read_bytes() == b"model: old\n"


def test_backup_root_must_be_private_and_owned(tmp_path: Path) -> None:
    """Gate survivor H1f: a group/world accessible or linked backup root is refused."""
    live, _ = _paths(tmp_path)
    live.write_bytes(b"model: old\n")
    bak = tmp_path / "bak"
    bak.mkdir(mode=0o755)
    bak.chmod(0o755)
    with pytest.raises(DeployError, match="0700"):
        _gw(tmp_path).publish(b"model: new\n", (os.getuid(), os.getgid()))
    bak.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    bak.symlink_to(elsewhere)
    with pytest.raises(DeployError, match="0700"):
        _gw(tmp_path).publish(b"model: new\n", (os.getuid(), os.getgid()))
    assert live.read_bytes() == b"model: old\n" and not list(elsewhere.iterdir())


def test_backups_are_outside_the_agent_writable_tree() -> None:
    """Gate survivor H1g: the container-writable data/ tree must never hold the backups."""
    assert gc.BAK_ROOT == "/var/lib/jarvise/deploy/gateway-bak"
    assert not Path(gc.BAK_ROOT).is_relative_to("/opt/jarvise/data")
