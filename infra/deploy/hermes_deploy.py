#!/usr/bin/env python3
"""The Hermes step of a deploy (stdlib only; never prints env values).

Render (invariant 6): the gateway config.yaml the hermes container will run is
decided and checked before anything is built or moved.
  HERMES_MODEL / HERMES_PROVIDER / HERMES_CONTEXT_MCP come from the frozen
  effective config (services.hermes.environment), never from a dotenv parse.
  DEPLOY_HERMES_RENDER_CONFIG: missing renders when the live file is absent,
  force always renders, off never renders. A render goes to a run-local staged
  file (render_hermes_config.py); otherwise the live file itself is the
  candidate and must exist, be a regular file and not be blank. The candidate
  is checked with hermes_config_toolsets.py --check under the container's own
  HERMES_CONTEXT_MCP (exactly "1" validates; any other value skips validation,
  as in the container). A refusal stops the run before the build.
Publish: only inside the admitted span, just before hermes is recreated, the
staged file replaces the live one atomically (same-directory temp file,
fsync, rename), after a .bak-<UTC> copy for manual rollback. restore() puts
back the exact prior bytes and mode, or removes the file when there was none,
when the hermes up or its settle fails. This is the only writer of the live
gateway config during a deploy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from compose_guard import effective_env  # noqa: E402
from deploy_containers import DeployError  # noqa: E402

ROOT = HERE.parents[1]
GATEWAY_CONFIG = Path("data/hermes/gateway/config.yaml")
TEMPLATE = Path("config/hermes/config.yaml.template")
RENDER_MODES = ("missing", "force", "off")


def hermes_env(config: dict) -> dict[str, str]:
    svc = (config.get("services") or {}).get("hermes")
    if not isinstance(svc, dict):
        raise DeployError("the frozen config has no hermes service")
    return effective_env(svc)


def hermes_owner(config: dict) -> tuple[int, int]:
    args = (((config.get("services") or {}).get("hermes") or {}).get("build") or {}).get("args") or {}
    try:
        return int(args.get("HERMES_UID") or 10000), int(args.get("HERMES_GID") or 10000)
    except (TypeError, ValueError) as exc:
        raise DeployError("hermes build args HERMES_UID/HERMES_GID are not numbers") from exc


def _child_env(extra: dict[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HERMES_MODEL", "HERMES_PROVIDER", "HERMES_CONTEXT_MCP")
    }
    env.update({k: v for k, v in extra.items() if v != ""})
    return env


def render_check(
    config: dict,
    *,
    mode: str,
    live: Path,
    staged: Path,
    root: Path = ROOT,
    renderer: list[str] | None = None,
    runner=None,
) -> Path | None:
    """Return the staged file to publish (None: keep the live file). Raises DeployError to refuse."""
    if mode not in RENDER_MODES:
        raise DeployError("DEPLOY_HERMES_RENDER_CONFIG must be missing, force or off")
    run = runner or (
        lambda cmd, env: subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)
    )
    env = hermes_env(config)
    if live.is_symlink():
        raise DeployError("hermes not recreated: data/hermes/gateway/config.yaml is a symlink")
    render = mode == "force" or (mode == "missing" and not os.path.lexists(live))
    if render:
        cmd = renderer or [sys.executable, str(root / "infra/deploy/render_hermes_config.py")]
        cmd = [*cmd, "--template", str(root / TEMPLATE), "--output", str(staged), "--env-file", os.devnull]
        done = run(
            cmd,
            _child_env(
                {
                    "HERMES_MODEL": env.get("HERMES_MODEL", ""),
                    "HERMES_PROVIDER": env.get("HERMES_PROVIDER", ""),
                }
            ),
        )
        if done.returncode != 0 or not staged.is_file():
            raise DeployError(
                "hermes not recreated: rendering config.yaml from the effective hermes config failed"
            )
        candidate = staged
    else:
        if not os.path.lexists(live):
            raise DeployError(
                "hermes not recreated: data/hermes/gateway/config.yaml is missing (DEPLOY_HERMES_RENDER_CONFIG=off)"
            )
        if not live.is_file():
            raise DeployError("hermes not recreated: data/hermes/gateway/config.yaml is not a regular file")
        candidate = live
    if not candidate.read_bytes().strip():
        raise DeployError("hermes not recreated: config.yaml is blank")
    check = [
        sys.executable,
        str(root / "infra/docker/hermes_config_toolsets.py"),
        "--check",
        "--template",
        str(root / TEMPLATE),
        str(candidate),
    ]
    done = run(check, _child_env({"HERMES_CONTEXT_MCP": env.get("HERMES_CONTEXT_MCP", "")}))
    if done.returncode != 0:
        raise DeployError(
            "hermes not recreated: hermes_config_toolsets.py refused config.yaml (render it with DEPLOY_HERMES_RENDER_CONFIG=force)"
        )
    return staged if render else None


@dataclass(frozen=True)
class Prior:
    existed: bool
    saved: Path | None
    mode: int = 0o600
    uid: int = -1
    gid: int = -1


def _atomic_write(target: Path, data: bytes, mode: int, uid: int, gid: int) -> None:
    tmp = target.parent / f".{target.name}.new.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        if os.geteuid() == 0 and uid >= 0:
            os.chown(tmp, uid, gid)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dfd = os.open(target.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def publish(staged: Path, live: Path, run_dir: Path, owner: tuple[int, int]) -> Prior:
    if live.is_symlink():
        raise DeployError("data/hermes/gateway/config.yaml is a symlink")
    live.parent.mkdir(parents=True, exist_ok=True)
    prior = Prior(False, None)
    if os.path.lexists(live):
        st = os.lstat(live)
        saved = run_dir / "prior-config.yaml"
        saved.write_bytes(live.read_bytes())
        saved.chmod(0o600)
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        shutil.copy2(live, live.with_name(f"{live.name}.bak-{stamp}"))
        prior = Prior(True, saved, st.st_mode & 0o7777, st.st_uid, st.st_gid)
    _atomic_write(live, staged.read_bytes(), 0o600, *owner)
    return prior


def restore(prior: Prior, live: Path) -> None:
    if prior.existed and prior.saved is not None:
        _atomic_write(live, prior.saved.read_bytes(), prior.mode, prior.uid, prior.gid)
    else:
        live.unlink(missing_ok=True)
