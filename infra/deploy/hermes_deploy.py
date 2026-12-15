#!/usr/bin/env python3
"""The Hermes step of a deploy (stdlib only; never prints env values).

  hermes_deploy.py prepare --run-dir D --render-mode M
      On the deploy's one frozen config (D/config.json, compose_guard.py
      freeze): guard option 1, pick the targets, refuse containers from a
      foreign compose file, render+check the gateway config, write D/plan.json
      and the targets to build (D/build). Exit 2 refused by the guard, 1 any
      other refusal.
  hermes_deploy.py apply --run-dir D --settle S --deadline MONO
      One admitted span (ending before the one deploy deadline) for every
      target, each mutation through deploy_containers.Span.mutate (the
      budget is rechecked before each target, before its publish); per target: guard, (hermes: publish
      the config), 'up -d --no-deps --force-recreate --no-build', settle.

Targets, in order: hermes-firecrawl-proxy; jarvise-context-mcp only when the
frozen services.hermes.environment.HERMES_CONTEXT_MCP is exactly "1" (the
container's own predicate); hermes; hermes-dashboard-proxy only when it is
already running (it shares the jarvise-hermes:local image). A target whose
containers are all stopped (exited/created/dead/paused) was stopped on purpose
and stays stopped (notice); a stopped hermes skips the whole Hermes step, the
gateway config included. A target with no container is created (first
deploy). Every other target is force-recreated on every run, so there is no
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
Check and publish act on one object (gateway_config.GatewayConfig): the
candidate's bytes are copied into the private run directory and checked
there. Just before hermes is recreated (inside the admitted span, after the
guard) exactly those checked bytes are published; when the live file was kept
and has changed since the check, its current bytes are checked again first and
a refusal stops before the up. Every read and write is no-follow through a
directory fd; the backup goes to a root-only directory outside the gateway
tree. restore() puts back the exact prior bytes and mode, or removes the file
when there was none, when the publish, the hermes up or its settle fails. This
is the only writer of the live gateway config during a deploy.
"""

from __future__ import annotations

import argparse
import json
import os
import re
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
    Span,
    _stderr,
    observe,
    ps_rows,
    run_cmd,
    save_settled,
    settle,
    signals_held,
    stop_signals,
    verify_same,
)
from gateway_config import ANY, GatewayConfig  # noqa: E402
from gateway_config import digest as gc_digest  # noqa: E402

ROOT = HERE.parents[1]
TEMPLATE = Path("config/hermes/config.yaml.template")
RENDER_MODES = ("missing", "force", "off")
FROZEN = "config.json"  # the deploy's one frozen config inside its run directory


def hermes_env(config: dict) -> dict[str, str]:
    svc = (config.get("services") or {}).get("hermes")
    if not isinstance(svc, dict):
        raise DeployError("the frozen config has no hermes service")
    return effective_env(svc)


def hermes_owner(config: dict) -> tuple[int, int]:
    """HERMES_UID/GID from the frozen build args (digits only; one parser: compose_guard.owners)."""
    _, _, uid, gid = compose_guard.owners(config)
    return uid, gid


def _child_env(extra: dict[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HERMES_MODEL", "HERMES_PROVIDER", "HERMES_CONTEXT_MCP")
    }
    env.update({k: v for k, v in extra.items() if v != ""})
    return env


def _default_run(cmd: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120)


def write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)


def check_file(config: dict, path: Path, *, root: Path = ROOT, runner=None) -> None:
    """hermes_config_toolsets.py --check on PATH under the container's own HERMES_CONTEXT_MCP."""
    if not path.read_bytes().strip():
        raise DeployError("hermes not recreated: config.yaml is blank")
    check = [
        sys.executable,
        str(root / "infra/docker/hermes_config_toolsets.py"),
        "--check",
        "--template",
        str(root / TEMPLATE),
        str(path),
    ]
    env = hermes_env(config)
    done = (runner or _default_run)(
        check, _child_env({"HERMES_CONTEXT_MCP": env.get("HERMES_CONTEXT_MCP", "")})
    )
    if done.returncode != 0:
        raise DeployError(
            "hermes not recreated: hermes_config_toolsets.py refused config.yaml (render it with DEPLOY_HERMES_RENDER_CONFIG=force)"
        )


def render_check(
    config: dict,
    *,
    mode: str,
    gateway: GatewayConfig,
    staged: Path,
    root: Path = ROOT,
    renderer: list[str] | None = None,
    runner=None,
) -> bool:
    """Leave the checked candidate in STAGED; True when it is a render, False when it is the live file."""
    if mode not in RENDER_MODES:
        raise DeployError("DEPLOY_HERMES_RENDER_CONFIG must be missing, force or off")
    run = runner or _default_run
    env = hermes_env(config)
    live = gateway.read()  # no-follow; a symlink or a non-regular file is refused
    render = mode == "force" or (mode == "missing" and live is None)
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
        if done.returncode != 0 or staged.is_symlink() or not staged.is_file():
            raise DeployError(
                "hermes not recreated: rendering config.yaml from the effective hermes config failed"
            )
    else:
        if live is None:
            raise DeployError(
                "hermes not recreated: data/hermes/gateway/config.yaml is missing (DEPLOY_HERMES_RENDER_CONFIG=off)"
            )
        write_private(staged, live.data)
    check_file(config, staged, root=root, runner=run)
    return render


# --- targets, need, and the recreate+settle loop ------------------------------

TARGETS = ("hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes", "hermes-dashboard-proxy")
WAIT_S = {"hermes": 300}  # readiness wait; the gateway healthcheck start_period is 180s
DEFAULT_WAIT_S = 120
UP_EXTRA_S = 60  # create + start after the old container's stop grace
RESERVE_S = 60  # config restore + the final checks
READ_SLACK_S = 30  # per target: the state re-read, the flag guard and the inspects before its recreate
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


LIVE = frozenset({"running", "restarting"})


def targets(config: dict, running: set[str], present: set[str] | None = None) -> tuple[list[str], list[str]]:
    """(targets, notices). RUNNING: services with a running/restarting container;
    PRESENT: services with any (non-one-off) container. A target that has
    containers but none live was stopped on purpose (the owner kill-switch) and
    stays stopped; a stopped hermes skips the whole Hermes step. A service with
    no container at all is created (first deploy)."""
    services = config.get("services") or {}
    present = set(running) if present is None else present | running
    stopped = present - running
    if "hermes" in stopped:
        return [], ["hermes is stopped: the Hermes step is skipped (start it by hand to deploy it)"]
    want = ["hermes-firecrawl-proxy"]
    if hermes_env(config).get("HERMES_CONTEXT_MCP") == "1":
        want.append("jarvise-context-mcp")
    want.append("hermes")
    if "hermes-dashboard-proxy" in running:
        want.append("hermes-dashboard-proxy")
    for svc in want:
        if svc not in services:
            raise DeployError(f"{svc} is missing from the frozen hermes config")
    notices = [f"{s} is stopped and stays stopped (not recreated)" for s in want if s in stopped]
    return [s for s in want if s not in stopped], notices


DEPENDENTS = {"hermes": ("hermes-dashboard-proxy",)}  # skipped with it (shares its image and network)


PARENT = {
    "hermes-dashboard-proxy": "hermes"
}  # skipped when its gateway is stopped, even after hermes settled


def stopped_now(rows: list, service: str, fresh: bool) -> bool:
    """True when SERVICE must be left alone right now: it has no live (running or
    restarting) non-one-off container, unless it is a first create that is still
    absent. Applies to a container the owner stopped or removed after prepare."""
    mine = [r for r in rows if r.service == service and not r.oneoff]
    if any(r.state in LIVE for r in mine):
        return False
    return bool(mine) or not fresh


def step_need(config: dict, service: str, settle_s: int) -> int:
    return grace_s(config, service) + UP_EXTRA_S + WAIT_S.get(service, DEFAULT_WAIT_S) + settle_s


def need_s(config: dict, plan_targets: list[str], settle_s: int) -> int:
    """The admitted span: every step in full, a read allowance per target, and the reserve."""
    return sum(step_need(config, s, settle_s) + READ_SLACK_S for s in plan_targets) + RESERVE_S


def config_files_ok(label: str, repo: Path, run_roots: list[Path]) -> bool:
    if not label:
        return False
    allowed = {str(repo / "docker-compose.yml"), str(repo / "docker-compose.prod.yml")}
    for item in label.split(","):
        p = Path(item)
        frozen = p.name == FROZEN and p.parent.name.startswith("run.") and p.parent.parent in run_roots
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
    config = compose_guard.load_frozen(run_dir / FROZEN)
    refused = compose_guard.refused_flags(config, compose_guard.capture_baseline(runner))
    if refused:
        raise GuardError(f"live trading flags are not allowed for this deploy: {' '.join(refused)}")
    rows = ps_rows(runner)
    running = {r.service for r in rows if r.state in LIVE and not r.oneoff}
    present = {r.service for r in rows if not r.oneoff}
    plan_targets, notices = targets(config, running, present)
    for msg in notices:
        print(f"::notice::{msg}", file=sys.stderr)
    if "hermes" in plan_targets:
        hermes_owner(config)  # a bad HERMES_UID/GID refuses here, before any target moves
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
    live = GatewayConfig(repo).read() if plan_targets else None
    render = plan_targets and render_check(
        config,
        mode=render_mode,
        gateway=GatewayConfig(repo),
        staged=run_dir / "gateway-config.yaml",
        renderer=renderer,
        runner=render_runner,
    )
    services = config["services"]
    plan = {
        "targets": plan_targets,
        "publish": bool(render),
        "live_sha": None if live is None else gc_digest(live.data),  # the gateway config the plan was made on
        "fresh": [s for s in plan_targets if s not in present],  # no container yet: the first create
        "images": {s: compose_guard.service_image(config, s) for s in plan_targets},
        "build": [s for s in plan_targets if services[s].get("build")],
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
    deadline: float = 0.0  # the one deploy deadline (monotonic); every mutation ends before it
    runner: Runner = run_cmd
    mono: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    admit: Callable[[int, float], float] | None = None  # (need, deadline) -> span end
    log: Callable[[str], None] = _stderr
    poll: float = 3.0
    gateway: GatewayConfig | None = None
    check_runner: Callable | None = None


def gateway_bytes(a: Apply, config: dict, plan: dict, gateway: GatewayConfig) -> bytes:
    """The bytes to publish, checked: the render, or the live file (checked again if it changed)."""
    checked = (a.run_dir / "gateway-config.yaml").read_bytes()
    if plan["publish"]:
        return checked
    cur = gateway.read()
    if cur is None:
        raise DeployError("hermes not recreated: data/hermes/gateway/config.yaml disappeared after its check")
    if cur.data == checked:
        return checked
    recheck = a.run_dir / "gateway-recheck.yaml"
    recheck.unlink(missing_ok=True)
    write_private(recheck, cur.data)
    check_file(config, recheck, runner=a.check_runner)
    a.log("::notice::data/hermes/gateway/config.yaml changed after its check; the new bytes passed --check")
    return cur.data


def apply(a: Apply) -> int:
    with stop_signals():
        return _apply(a)


def _apply(a: Apply) -> int:
    plan = json.loads((a.run_dir / "plan.json").read_text(encoding="utf-8"))
    frozen = a.run_dir / FROZEN
    config = compose_guard.load_frozen(frozen)
    compose = compose_guard.frozen_args(frozen, ["hermes"], str(a.repo))
    gateway = a.gateway or GatewayConfig(a.repo)
    if not plan["targets"]:  # hermes stopped on purpose: nothing is touched, not even the config
        a.log(
            "::warning::Hermes NOT deployed: no Hermes target to recreate (hermes is stopped); nothing was touched"
        )
        save_settled(a.run_dir, "hermes", {})
        return 0
    try:
        built = {s: image_id(a.runner, plan["images"][s]) for s in plan["targets"]}
        need = need_s(config, plan["targets"], a.settle_s)
        admit = a.admit or (
            lambda n, d: deploy_window.wait(n, deadline=d, max_wait=deploy_window.MAX_WAIT_DEFAULT_S)
        )
        end = admit(need, a.deadline)
    except deploy_window.WindowError as exc:
        a.log(f"::error::hermes not recreated: {exc}")
        return 2
    except (DeployError, GuardError) as exc:
        a.log(f"::error::{exc}")
        return 1
    span = Span(end, a.runner, a.mono, a.log)
    settled: dict[str, Obs] = {}
    current = ""
    left_alone: set[str] = set()
    fresh = plan.get("fresh", [])

    def leave(svc: str) -> None:
        a.log(f"::notice::{svc} is stopped and stays stopped (it was stopped after the plan was made)")
        left_alone.update((svc, *DEPENDENTS.get(svc, ())))

    try:
        if "hermes" in plan["targets"] and stopped_now(
            ps_rows(a.runner, span.read_s(30)), "hermes", "hermes" in fresh
        ):  # the gateway was stopped after the plan: the whole Hermes step stands aside
            leave("hermes")
            left_alone.update(plan["targets"])
        for svc in plan["targets"]:
            current = ""
            # Re-read the container state right before this target: the owner may have
            # stopped it (kill-switch) during the build or the window wait since prepare.
            rows = ps_rows(a.runner, span.read_s(30))
            parent = PARENT.get(svc)
            if (
                svc in left_alone
                or stopped_now(rows, svc, svc in fresh)
                or (parent in plan["targets"] and stopped_now(rows, parent, False))
            ):
                if svc not in left_alone:
                    leave(svc)
                continue
            up_s = grace_s(config, svc) + UP_EXTRA_S
            # Budget first: nothing (not even the gateway publish) is touched unless the
            # whole step - recreate, readiness, settle - still fits before the cutoff.
            span.cap(step_need(config, svc, a.settle_s), f"{svc} recreate", RESERVE_S, full=True)
            current = svc
            refused = compose_guard.refused_flags(config, compose_guard.capture_baseline(a.runner))
            if refused:
                raise GuardError(f"live trading flags are not allowed for this deploy: {' '.join(refused)}")
            seen = observe(a.runner, svc)
            if not any(o.status in ("running", "restarting") for o in seen) and (seen or svc not in fresh):
                leave(svc)  # stopped during the checks above: nothing is published or recreated
                continue
            before = frozenset(o.id for o in seen)
            if svc == "hermes":
                data = gateway_bytes(a, config, plan, gateway)
                # A kept file: exactly the bytes just checked. A render: the file as it was when
                # the plan was made. An edit in between is refused, never overwritten.
                expect = gc_digest(data) if not plan["publish"] else plan.get("live_sha", ANY)
                gateway.publish(data, hermes_owner(config), expect)
            up = [*compose, "up", "-d", "--no-deps", "--force-recreate", "--no-build", svc]
            span.mutate(up, up_s, f"{svc} recreate", RESERVE_S)
            wait = WAIT_S.get(svc, DEFAULT_WAIT_S)
            settled[svc] = settle(
                svc,
                lambda svc=svc: observe(a.runner, svc),
                wait_s=max(0.0, span.cap(wait + a.settle_s, f"{svc} settle", RESERVE_S) - a.settle_s),
                settle_s=a.settle_s,
                fresh_from=before,
                image=built[svc],
                clock=a.mono,
                sleep=a.sleep,
                poll=a.poll,
            )
    except (DeployError, GuardError, OSError) as exc:
        a.log(f"::error::{exc if not isinstance(exc, OSError) else f'gateway config: {type(exc).__name__}'}")
        if current == "hermes":  # its publish, up or settle failed
            try:  # a file write, not a container change: allowed after the cutoff too
                with signals_held():
                    restored = gateway.restore()
                if restored:
                    a.log("::warning::restored the previous data/hermes/gateway/config.yaml")
            except (DeployError, OSError) as err:
                where = gateway.backup_path or "no backup (there was no prior file)"
                a.log(
                    f"::error::could not restore data/hermes/gateway/config.yaml ({type(err).__name__}); copy back {where} by hand"
                )
        return 2 if isinstance(exc, GuardError) else 1
    # Whole-run check: a target that settled early must still be the same healthy
    # container after the last one settled (a later recreate can knock out a dependant).
    try:
        for svc in settled:
            verify_same(svc, settled[svc], observe(a.runner, svc))
    except DeployError as exc:
        a.log(f"::error::whole-run check after the last settle: {exc}; the next run recreates every target")
        return 1
    save_settled(a.run_dir, "hermes", settled)
    if left_alone:
        a.log(
            f"::warning::Hermes NOT fully deployed: {' '.join(sorted(left_alone))} left stopped"
            " (owner kill-switch); the deploy is green but they were not rebuilt"
        )
    for svc in settled:
        o = settled[svc]
        print(f"{svc} image {o.image[7:19]} container {o.id[:12]} started {o.started}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "apply"))
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--render-mode", default="missing")
    parser.add_argument("--deadline", type=float)
    parser.add_argument("--settle", type=int, default=30)
    args = parser.parse_args(argv)
    run_dir = Path(args.run_dir)
    repo = Path.cwd()
    if args.command == "prepare":
        roots = [Path(compose_guard.RUN_ROOT)]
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
    if args.deadline is None:
        parser.error("apply needs --deadline (deploy_containers.py deadline)")
    return apply(Apply(run_dir, repo, settle_s=args.settle, deadline=args.deadline))


if __name__ == "__main__":
    raise SystemExit(main())
