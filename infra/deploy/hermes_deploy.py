#!/usr/bin/env python3
"""The Hermes step of a deploy (stdlib only; never prints env values).

  hermes_deploy.py prepare --run-dir D --render-mode M --budget S
      Freeze the effective config with --profile hermes (D/hermes.json), guard
      option 1 on it, pick the targets, refuse containers from a foreign
      compose file, render+check the gateway config, write D/plan.json and the
      services to build (D/build). Exit 2 refused by the guard, 1 any other refusal.
  hermes_deploy.py apply --run-dir D --settle S
      One admitted span for every target; per target: guard, (hermes: publish
      the config), 'up -d --no-deps --force-recreate --no-build', settle.

Targets, in order: hermes-firecrawl-proxy; jarvise-context-mcp only when the
frozen services.hermes.environment.HERMES_CONTEXT_MCP is exactly "1" (the
container's own predicate); hermes; hermes-dashboard-proxy only when it is
already running (it shares the jarvise-hermes:local image). Every target is
force-recreated on every run (a first create works the same), so there is no
stale detection and no marker: a rerun redoes the work and can only go green
on fresh, settled containers. hermes-egress and hermes-ingest are neither
built nor recreated (owner ruling Q2; known stale-code gap, see the runbook).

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

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import compose_guard  # noqa: E402
import deploy_window  # noqa: E402
from compose_guard import GuardError, effective_env  # noqa: E402
from deploy_containers import (  # noqa: E402
    DeployError,
    Obs,
    Runner,
    observe,
    ps_rows,
    run_cmd,
    settle,
    verify_same,
)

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


# --- targets, need, and the recreate+settle loop ------------------------------

TARGETS = ("hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes", "hermes-dashboard-proxy")
WAIT_S = {"hermes": 300}  # readiness wait; the gateway healthcheck start_period is 180s
DEFAULT_WAIT_S = 120
UP_EXTRA_S = 60  # create + start after the old container's stop grace
RESERVE_S = 60  # config restore + the final checks
DEFAULT_GRACE_S = 10  # Compose's default stop_grace_period
_DURATION = re.compile(r"(\d+(?:\.\d+)?)(h|ms|m|s|us|ns)")


def grace_s(config: dict, service: str) -> int:
    raw = ((config.get("services") or {}).get(service) or {}).get("stop_grace_period")
    if raw is None or raw == "":
        return DEFAULT_GRACE_S
    if isinstance(raw, (int, float)):
        return int(raw + 0.999)
    text = str(raw).strip()
    parts = _DURATION.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        raise DeployError(f"{service}: stop_grace_period {text!r} is not a duration")
    scale = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "us": 1e-6, "ns": 1e-9}
    return int(sum(float(n) * scale[u] for n, u in parts) + 0.999)


def targets(config: dict, running: set[str]) -> list[str]:
    services = config.get("services") or {}
    out = ["hermes-firecrawl-proxy"]
    if hermes_env(config).get("HERMES_CONTEXT_MCP") == "1":
        out.append("jarvise-context-mcp")
    out.append("hermes")
    if "hermes-dashboard-proxy" in running:
        out.append("hermes-dashboard-proxy")
    for svc in out:
        if svc not in services:
            raise DeployError(f"{svc} is missing from the frozen hermes config")
    return out


def step_need(config: dict, service: str, settle_s: int) -> int:
    return grace_s(config, service) + UP_EXTRA_S + WAIT_S.get(service, DEFAULT_WAIT_S) + settle_s


def need_s(config: dict, plan_targets: list[str], settle_s: int) -> int:
    return sum(step_need(config, s, settle_s) for s in plan_targets) + RESERVE_S


def config_files_ok(label: str, repo: Path, run_roots: list[Path]) -> bool:
    if not label:
        return False
    allowed = {str(repo / "docker-compose.yml"), str(repo / "docker-compose.prod.yml")}
    for item in label.split(","):
        p = Path(item)
        frozen = (
            p.name in ("hermes.json", "paper.json")
            and p.parent.name.startswith("run.")
            and p.parent.parent in run_roots
        )
        if item not in allowed and not frozen:
            return False
    return True


def prepare(
    run_dir: Path,
    render_mode: str,
    *,
    repo: Path,
    run_roots: list[Path],
    runner: Runner = run_cmd,
    renderer: list[str] | None = None,
    render_runner=None,
) -> dict:
    frozen = run_dir / "hermes.json"
    config = compose_guard.freeze(frozen, ["hermes"], runner)
    refused = compose_guard.refused_flags(config, compose_guard.capture_baseline(runner))
    if refused:
        raise GuardError(f"live trading flags are not allowed for this deploy: {' '.join(refused)}")
    rows = ps_rows(runner)
    running = {r.service for r in rows if r.state == "running" and not r.oneoff}
    plan_targets = targets(config, running)
    for r in rows:
        if (
            r.service in plan_targets
            and not r.oneoff
            and not config_files_ok(r.config_files, repo, run_roots)
        ):
            raise DeployError(
                f"{r.service}: container was created from a compose file outside this checkout;"
                " owner cutover required (docs/ops/hermes-stage-a.md)"
            )
    staged = render_check(
        config,
        mode=render_mode,
        live=repo / GATEWAY_CONFIG,
        staged=run_dir / "gateway-config.yaml",
        renderer=renderer,
        runner=render_runner,
    )
    services = config["services"]
    plan = {
        "targets": plan_targets,
        "publish": staged is not None,
        "images": {s: compose_guard.service_image(config, s) for s in plan_targets},
        "build": [s for s in plan_targets if services[s].get("build")],
        "mono_start": time.monotonic(),
    }
    (run_dir / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    (run_dir / "build").write_text("".join(f"{s}\n" for s in plan["build"]), encoding="utf-8")
    return plan


def image_id(runner: Runner, tag: str, timeout: float = 60) -> str:
    done = runner(["docker", "image", "inspect", "--format", "{{.Id}}", tag], timeout)
    out = done.stdout.strip()
    if done.returncode != 0 or not out.startswith("sha256:") or "\n" in out:
        raise DeployError(f"image {tag} could not be inspected after the build")
    return out


@dataclass
class Apply:
    run_dir: Path
    repo: Path
    settle_s: int = 30
    budget_s: int = 1800
    runner: Runner = run_cmd
    mono: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    admit: Callable[[int, float], float] | None = None  # (need, deadline) -> span end
    log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True)
    poll: float = 3.0

    def cap(self, end: float, want: float) -> float:
        left = end - RESERVE_S - self.mono()
        if left <= 0:
            raise DeployError("the admitted span is used up; the next run recreates the rest")
        return min(want, left)


def apply(a: Apply) -> int:
    plan = json.loads((a.run_dir / "plan.json").read_text(encoding="utf-8"))
    frozen = a.run_dir / "hermes.json"
    config = compose_guard.load_frozen(frozen)
    compose = compose_guard.frozen_args(frozen, ["hermes"], str(a.repo))
    live = a.repo / GATEWAY_CONFIG
    deadline = float(plan["mono_start"]) + a.budget_s
    prior: Prior | None = None
    try:
        built = {s: image_id(a.runner, plan["images"][s]) for s in plan["targets"]}
        need = need_s(config, plan["targets"], a.settle_s)
        admit = a.admit or (
            lambda n, d: deploy_window.wait(n, deadline=d, max_wait=deploy_window.MAX_WAIT_DEFAULT_S)
        )
        end = admit(need, deadline)
    except deploy_window.WindowError as exc:
        a.log(f"::error::hermes not recreated: {exc}")
        return 2
    except (DeployError, GuardError) as exc:
        a.log(f"::error::{exc}")
        return 1
    settled: dict[str, Obs] = {}
    current = ""
    try:
        for svc in plan["targets"]:
            current = svc
            refused = compose_guard.refused_flags(config, compose_guard.capture_baseline(a.runner))
            if refused:
                raise GuardError(f"live trading flags are not allowed for this deploy: {' '.join(refused)}")
            before = frozenset(o.id for o in observe(a.runner, svc))
            if svc == "hermes" and plan["publish"]:
                prior = publish(a.run_dir / "gateway-config.yaml", live, a.run_dir, hermes_owner(config))
            up = [*compose, "up", "-d", "--no-deps", "--force-recreate", "--no-build", svc]
            done = a.runner(up, a.cap(end, grace_s(config, svc) + UP_EXTRA_S))
            if done.returncode != 0:
                raise DeployError(
                    f"{svc} recreate failed (exit {done.returncode}); the next run recreates it again"
                )
            wait = WAIT_S.get(svc, DEFAULT_WAIT_S)
            settled[svc] = settle(
                svc,
                lambda svc=svc: observe(a.runner, svc),
                wait_s=max(0.0, a.cap(end, wait + a.settle_s) - a.settle_s),
                settle_s=a.settle_s,
                fresh_from=before,
                image=built[svc],
                clock=a.mono,
                sleep=a.sleep,
                poll=a.poll,
            )
    except (DeployError, GuardError) as exc:
        a.log(f"::error::{exc}")
        if prior is not None and current == "hermes":  # its up or settle failed
            restore(prior, live)
            a.log("::warning::restored the previous data/hermes/gateway/config.yaml")
        return 2 if isinstance(exc, GuardError) else 1
    # Whole-run check: a target that settled early must still be the same healthy
    # container after the last one settled (a later recreate can knock out a dependant).
    try:
        for svc in plan["targets"]:
            verify_same(svc, settled[svc], observe(a.runner, svc))
    except DeployError as exc:
        a.log(f"::error::whole-run check after the last settle: {exc}; the next run recreates every target")
        return 1
    for svc in plan["targets"]:
        o = settled[svc]
        print(f"{svc} image {o.image[7:19]} container {o.id[:12]} started {o.started}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "apply"))
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--render-mode", default="missing")
    parser.add_argument("--budget", type=int, default=1800)
    parser.add_argument("--settle", type=int, default=30)
    parser.add_argument("--state-dir", default="")
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir)
    repo = Path.cwd()
    if args.command == "prepare":
        roots = [Path(compose_guard.RUN_ROOT)] + ([Path(args.state_dir)] if args.state_dir else [])
        try:
            plan = prepare(run_dir, args.render_mode, repo=repo, run_roots=roots)
        except GuardError as exc:
            print(f"::error::deploy refused: {exc}", file=sys.stderr)
            return 2
        except (DeployError, OSError) as exc:
            print(f"::error::{exc if isinstance(exc, DeployError) else type(exc).__name__}", file=sys.stderr)
            return 1
        print(f"::notice::hermes targets: {' '.join(plan['targets'])}", file=sys.stderr)
        return 0
    return apply(Apply(run_dir, repo, settle_s=args.settle, budget_s=args.budget))


if __name__ == "__main__":
    raise SystemExit(main())
