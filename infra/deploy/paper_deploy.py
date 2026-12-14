#!/usr/bin/env python3
"""The paper stop..healthz span, owned end to end (stdlib only).

  paper_deploy.py span --config-file F --services S... --healthz-url URL --own-cmd PATH --deadline MONO

One admission (deploy_window.wait) reserves the whole span: stop (30s grace +
30s), ownership work, paper 'up', web /healthz, the jobs/web settle, and the
recovery reserve. Inside it, in this order: the final live-flag guard, the
writer state of jobs and web (every container row, one-offs included), 'stop
-t 30 jobs web', the writers confirmed stopped, ownership, 'up -d' of the named
paper services, healthz-wait.sh, then jobs and web must each be running,
healthy and stable for the settle window (web healthy with jobs unhealthy is a
failure), then the retired openclaw container/network is removed (label
scoped). The admitted span ends before the one deploy deadline. Every
mutation goes through deploy_containers.Span.mutate: none starts unless it can
end before the cutoff minus the recovery reserve, and no timeout passes it. If
anything fails (or a TERM/INT/HUP arrives) after the stop and before 'up'
finished, the writers that were active are unpaused/started again inside the
cutoff, and their state is confirmed.

Exit 0 done, 1 failed (writers restored when the failure came before 'up'),
2 refused before anything was stopped (window, flags).
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import compose_guard  # noqa: E402
import deploy_window  # noqa: E402
from deploy_containers import (  # noqa: E402
    PROJECT,
    DeployError,
    Interrupted,
    Runner,
    _stderr,
    observe,
    ps_rows,
    recover,
    run_cmd,
    save_settled,
    settle,
    stop_signals,
    verify_same,
    writer_active,
)
from deploy_containers import Span as ContainerSpan  # noqa: E402

WRITERS = ("jobs", "web")

STOP_GRACE_S = 30
STOP_S = STOP_GRACE_S + 30
OWN_S = 300
UP_S = 300
HEALTH_S = 120
SETTLE_S = 30
RESTORE_S = 60


def need_s(settle_s: int = SETTLE_S) -> int:
    return STOP_S + OWN_S + UP_S + HEALTH_S + settle_s + RESTORE_S


class Refused(Exception):
    pass


@dataclass
class Span:
    services: list[str]
    healthz_url: str
    own_cmd: str
    config_file: str = ""  # the frozen config (compose_guard.py freeze); guard and every mutation use it
    settle_s: int = SETTLE_S
    max_wait: int = deploy_window.MAX_WAIT_DEFAULT_S
    compose: list[str] = field(default_factory=list)
    guard: Callable[[], list[str]] | None = None  # refused flag names; raises on read error
    runner: Runner = run_cmd
    mono: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    admit: Callable[[int], float] | None = None  # need -> span end (monotonic)
    log: Callable[[str], None] = _stderr
    owners: tuple[int, ...] = ()  # tests; empty: read from the frozen config
    deadline: float | None = None  # the one deploy deadline (monotonic); the span must end before it
    settled_out: str = ""  # run dir: settled-paper.json for the final check

    def __post_init__(self) -> None:
        if not self.compose:
            self.compose = compose_guard.frozen_args(self.config_file)

    def own_ids(self) -> tuple[int, ...]:
        """JARVISE_UID JARVISE_GID HERMES_UID HERMES_GID, from the frozen config only."""
        return self.owners or compose_guard.owners(compose_guard.load_frozen(self.config_file))

    def guard_names(self) -> list[str]:
        """The frozen config against the ASSIST_EXECUTE mode running NOW, before the stop."""
        return compose_guard.refused_flags(
            compose_guard.load_frozen(self.config_file), compose_guard.capture_baseline(self.runner)
        )


def run_span(s: Span) -> int:
    with stop_signals():
        return _run_span(s)


def _run_span(s: Span) -> int:
    admit = s.admit or (lambda need: deploy_window.wait(need, deadline=s.deadline, max_wait=s.max_wait))
    try:
        end = admit(need_s(s.settle_s))
        refused = (s.guard or s.guard_names)()
        own_ids = [str(i) for i in s.own_ids()]  # read before anything is stopped
    except deploy_window.WindowError as exc:
        s.log(f"::error::deploy refused: {exc}")
        return 2
    except Interrupted as exc:
        s.log(f"::error::deploy stopped before the paper span: {exc}")
        return 1
    except Exception as exc:  # unreadable config or containers: fail closed
        s.log(
            f"::error::deploy refused: live trading flags or owners could not be read ({type(exc).__name__})"
        )
        return 2
    if refused:
        s.log(
            f"::error::deploy refused: live trading flags are not allowed for this deploy: {' '.join(refused)}"
        )
        return 2

    span = ContainerSpan(end, s.runner, s.mono, s.log)
    was_active: list[str] = []
    stop_sent = up_done = False
    try:
        was_active = _active(s, span, unknown=list(WRITERS))
        stop_err = None
        stop_sent = True
        try:
            span.mutate(
                [*s.compose, "stop", "-t", str(STOP_GRACE_S), *WRITERS], STOP_S, "stop jobs web", RESTORE_S
            )
        except Interrupted:
            raise
        except DeployError as exc:
            stop_err = exc
        still = _active(s, span, unknown=list(WRITERS))
        if stop_err or still:
            raise DeployError(
                f"writers not confirmed stopped ({stop_err or 'stop ok'}; still active: {' '.join(still) or 'none'});"
                " ownership not changed"
            )
        span.mutate(["bash", s.own_cmd, *own_ids], OWN_S, "ownership work", RESTORE_S)
        span.mutate([*s.compose, "up", "-d", "--no-build", *s.services], UP_S, "paper up", RESTORE_S)
        up_done = True
        span.mutate(
            ["bash", "infra/deploy/healthz-wait.sh", s.healthz_url], HEALTH_S, "web /healthz", RESTORE_S
        )
        snaps = {}
        for w in WRITERS:
            snaps[w] = settle(
                w,
                lambda w=w: observe(s.runner, w, 30),
                wait_s=max(0.0, min(HEALTH_S + s.settle_s, span.left(RESTORE_S)) - s.settle_s),
                settle_s=s.settle_s,
                clock=s.mono,
                sleep=s.sleep,
            )
        for w in WRITERS:  # an earlier writer may have restarted while the next one settled
            verify_same(w, snaps[w], observe(s.runner, w, 30))
        if s.settled_out:  # for the final whole-deploy check after the Hermes step
            save_settled(s.settled_out, "paper", snaps)
    except DeployError as exc:
        s.log(f"::error::{exc}")
        if stop_sent and not up_done:
            s.log("::warning::deploy failed after stopping the writers; starting them again")
            recover(span, s.compose, was_active, RESTORE_S)
        return 1
    retire_openclaw(span)
    return 0


def _active(s: Span, span: ContainerSpan, unknown: list[str]) -> list[str]:
    """The writers with any non-stopped container row; UNKNOWN when docker ps fails."""
    try:
        rows = ps_rows(s.runner, span.read_s(30))
    except Interrupted:
        raise
    except DeployError:
        return unknown
    return [w for w in WRITERS if writer_active(rows, w)]


_DOCKER_ID = re.compile(r"^[0-9a-f]{12,64}$")


def retire_openclaw(span: ContainerSpan) -> None:
    """Remove this project's retired openclaw container and network, by label only.

    Inside the paper span's cutoff (the unused recovery reserve). Never a name
    glob, never another project's objects, never host files. Failures are warnings.
    """
    project = f"label=com.docker.compose.project={PROJECT}"
    for kind, lookup, remove in (
        (
            "container",
            [
                "docker",
                "ps",
                "-aq",
                "--filter",
                project,
                "--filter",
                "label=com.docker.compose.service=openclaw",
            ],
            ["docker", "rm", "-f"],
        ),
        (
            "network",
            [
                "docker",
                "network",
                "ls",
                "-q",
                "--filter",
                project,
                "--filter",
                "label=com.docker.compose.network=openclaw_net",
            ],
            ["docker", "network", "rm"],
        ),
    ):
        done = span.runner(lookup, span.read_s(30))
        if done.returncode != 0:
            span.log(f"::warning::OpenClaw cleanup pending: {kind} lookup failed")
            continue
        for oid in done.stdout.split():
            if not _DOCKER_ID.match(oid):
                span.log(f"::warning::OpenClaw cleanup pending: unexpected {kind} id from docker")
                continue
            try:
                span.mutate([*remove, oid], 30, f"{kind} removal for {oid}")
            except DeployError:
                span.log(f"::warning::OpenClaw cleanup pending: {kind} removal failed for {oid}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("span",))
    parser.add_argument("--services", nargs="+", required=True)
    parser.add_argument("--healthz-url", required=True)
    parser.add_argument("--own-cmd", required=True)
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--settle-s", type=int, default=SETTLE_S)
    parser.add_argument("--deadline", type=float, required=True)
    parser.add_argument("--settled-out", default="")
    args = parser.parse_args(argv)
    os.environ.setdefault("COMPOSE_PROFILES", "")
    span = Span(
        args.services,
        args.healthz_url,
        args.own_cmd,
        config_file=args.config_file,
        settle_s=args.settle_s,
        deadline=args.deadline,
        settled_out=args.settled_out,
    )
    return run_span(span)


if __name__ == "__main__":
    raise SystemExit(main())
