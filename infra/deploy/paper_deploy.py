#!/usr/bin/env python3
"""The paper stop..healthz span, owned end to end (stdlib only).

  paper_deploy.py span --services S... --healthz-url URL --own-cmd PATH

One admission (deploy_window.wait) reserves the whole span: stop (30s grace +
30s), ownership work, paper 'up', web /healthz, the jobs/web settle, and the
recovery reserve. Inside it, in this order: the final live-flag guard, the
writer state of jobs and web (every container row, one-offs included), 'stop
-t 30 jobs web', the writers confirmed stopped, ownership, 'up -d' of the named
paper services, healthz-wait.sh, then jobs and web must each be running,
healthy and stable for the settle window (web healthy with jobs unhealthy is a
failure). Every command runs with a hard timeout capped so the recovery
reserve stays available. If anything fails after the stop and before 'up'
finished, the writers that were active are unpaused/started again.

Exit 0 done, 1 failed (writers restored when the failure came before 'up'),
2 refused before anything was stopped (window, flags).
"""

from __future__ import annotations

import argparse
import os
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
    DeployError,
    Runner,
    observe,
    ps_rows,
    run_cmd,
    settle,
    verify_same,
    writer_active,
)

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
    log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True)
    owners: tuple[int, ...] = ()  # tests; empty: read from the frozen config

    def left(self, end: float, cap: float, reserve: float = RESTORE_S) -> float:
        return min(cap, end - reserve - self.mono())

    def run(self, cmd: list[str], timeout: float, what: str) -> None:
        done = self.runner(cmd, timeout)
        if done.returncode != 0:
            raise DeployError(f"{what} failed (exit {done.returncode})")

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
    admit = s.admit or (lambda need: deploy_window.wait(need, max_wait=s.max_wait))
    try:
        end = admit(need_s(s.settle_s))
        refused = (s.guard or s.guard_names)()
        own_ids = [str(i) for i in s.own_ids()]  # read before anything is stopped
    except deploy_window.WindowError as exc:
        s.log(f"::error::deploy refused: {exc}")
        return 2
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

    was_active: list[str] = []
    try:
        rows = ps_rows(s.runner, s.left(end, 30))
        was_active = [w for w in WRITERS if writer_active(rows, w)]
    except DeployError:
        was_active = list(WRITERS)  # unknown counts as active
    up_done = False
    try:
        stop_err = None
        try:
            s.run(
                [*s.compose, "stop", "-t", str(STOP_GRACE_S), *WRITERS], s.left(end, STOP_S), "stop jobs web"
            )
        except DeployError as exc:
            stop_err = exc
        try:
            rows = ps_rows(s.runner, s.left(end, 30))
            still = [w for w in WRITERS if writer_active(rows, w)]
        except DeployError:
            still = list(WRITERS)
        if stop_err or still:
            raise DeployError(
                f"writers not confirmed stopped ({stop_err or 'stop ok'}; still active: {' '.join(still) or 'none'});"
                " ownership not changed"
            )
        s.run(["bash", s.own_cmd, *own_ids], s.left(end, OWN_S), "ownership work")
        s.run([*s.compose, "up", "-d", "--no-build", *s.services], s.left(end, UP_S), "paper up")
        up_done = True
        s.run(["bash", "infra/deploy/healthz-wait.sh", s.healthz_url], s.left(end, HEALTH_S), "web /healthz")
        snaps = {}
        for w in WRITERS:
            snaps[w] = settle(
                w,
                lambda w=w: observe(s.runner, w, 30),
                wait_s=max(0.0, s.left(end, HEALTH_S + s.settle_s) - s.settle_s),
                settle_s=s.settle_s,
                clock=s.mono,
                sleep=s.sleep,
            )
        for w in WRITERS:  # an earlier writer may have restarted while the next one settled
            verify_same(w, snaps[w], observe(s.runner, w, 30))
    except DeployError as exc:
        s.log(f"::error::{exc}")
        if not up_done:
            s.log("::warning::deploy failed after stopping the writers; starting them again")
            restore(s, was_active, end)
        return 1
    return 0


def restore(s: Span, services: list[str], end: float) -> bool:
    ok = True
    for svc in services:
        budget = max(5.0, end - s.mono())
        s.runner([*s.compose, "unpause", svc], min(30.0, budget))
        if s.runner([*s.compose, "start", svc], min(float(RESTORE_S), budget)).returncode != 0:
            s.log(f"::error::could not start {svc} again")
            ok = False
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("span",))
    parser.add_argument("--services", nargs="+", required=True)
    parser.add_argument("--healthz-url", required=True)
    parser.add_argument("--own-cmd", required=True)
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--settle-s", type=int, default=SETTLE_S)
    args = parser.parse_args(argv)
    os.environ.setdefault("COMPOSE_PROFILES", "")
    span = Span(
        args.services, args.healthz_url, args.own_cmd, config_file=args.config_file, settle_s=args.settle_s
    )
    return run_span(span)


if __name__ == "__main__":
    raise SystemExit(main())
