#!/usr/bin/env python3
"""Container reads shared by the deploy steps (stdlib only; never prints env values).

ps_rows reads every container of project jarvise from one 'docker ps -a' call
(each row, so a multi-row service is judged on all of them); observe adds
'docker inspect'. settle() is the readiness rule: exactly one running
non-one-off container (optionally one that was not there before the up, on an
expected image id), with a healthcheck, healthy, then the same id, StartedAt and
RestartCount, still healthy, across a settle window. verify_same() re-checks a
settled snapshot later (whole-run verification).

Span is the one cutoff of an admitted span (deploy_window.wait gives its end,
inside the one deploy deadline): every mutation goes through Span.mutate,
which refuses to START a command that could not end before the cutoff (minus
a reserve kept for recovery) and caps its timeout so it never runs past it.
recover() starts stopped writers again inside the same cutoff, ignoring
further stop signals, and then confirms what is running. stop_signals() turns
TERM/INT/HUP into Interrupted (a DeployError), so the step's own error path
restores what it stopped; subprocess.run kills the running child first.

  deploy_containers.py deadline --budget SECONDS   print monotonic now + SECONDS
  deploy_containers.py left --deadline MONO --cap SECONDS
      Print min(CAP, time left before the deadline) in whole seconds; exit 1
      when none is left (the build's timeout must not pass the deadline).
  deploy_containers.py verify --run-dir D [--expect NAME...]
      The final whole-deploy check: every snapshot a step saved
      (D/settled-NAME.json: paper = jobs/web, hermes = the Hermes targets) must
      still be the same healthy container with the same RestartCount. Each
      NAME given must exist. Read-only. Exit 0 all same, 1 otherwise.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

PROJECT = "jarvise"
STOPPED = frozenset({"created", "exited", "dead"})
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
MIN_STEP_S = 1.0  # a mutation needs at least this much time before the cutoff
BUDGET_MAX_S = 6600

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class DeployError(Exception):
    pass


class Interrupted(DeployError):
    """A stop signal arrived; the step restores what it stopped and fails."""


@contextmanager
def stop_signals() -> Iterator[None]:
    """TERM/INT/HUP raise Interrupted in the main thread while the block runs."""

    def _raise(signum: int, _frame: object) -> None:
        raise Interrupted(f"stopped by {signal.Signals(signum).name}")

    old = {sig: signal.signal(sig, _raise) for sig in SIGNALS}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


@contextmanager
def signals_held() -> Iterator[None]:
    """Recovery must run to its end: further stop signals are ignored meanwhile."""
    old = {sig: signal.signal(sig, signal.SIG_IGN) for sig in SIGNALS}
    try:
        yield
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)


def run_cmd(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run CMD with a hard timeout; a timeout or a missing binary is exit 124/127."""
    if timeout <= 0:
        return subprocess.CompletedProcess(cmd, 124, "", "no time left in the admitted span")
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {int(timeout)}s")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: {exc.strerror}")


_LABEL_START = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*=")


def parse_labels(text: str) -> dict[str, str]:
    """docker ps 'Labels' (k=v,k=v); a value may itself hold commas (config_files)."""
    out: dict[str, str] = {}
    last = ""
    for part in (text or "").split(","):
        if _LABEL_START.match(part):
            key, _, value = part.partition("=")
            out[key] = value
            last = key
        elif last:
            out[last] += "," + part
    return out


@dataclass(frozen=True)
class Row:
    id: str
    service: str
    state: str
    oneoff: bool
    config_files: str


def ps_rows(runner: Runner, timeout: float = 60) -> list[Row]:
    done = runner(
        [
            "docker",
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--format",
            "{{json .}}",
        ],
        timeout,
    )
    if done.returncode != 0:
        raise DeployError("docker ps failed")
    rows: list[Row] = []
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as exc:
            raise DeployError("docker ps output is not JSON") from exc
        labels = raw.get("Labels")
        labels = labels if isinstance(labels, dict) else parse_labels(str(labels or ""))
        rows.append(
            Row(
                id=str(raw.get("ID") or ""),
                service=str(raw.get("Service") or labels.get("com.docker.compose.service", "")),
                state=str(raw.get("State") or "").lower(),
                oneoff=labels.get("com.docker.compose.oneoff", "").lower() == "true",
                config_files=labels.get("com.docker.compose.project.config_files", ""),
            )
        )
    return rows


def writer_active(rows: Iterable[Row], service: str) -> bool:
    """True when ANY container of SERVICE (one-off included) is not stopped."""
    return any(r.state not in STOPPED for r in rows if r.service == service)


@dataclass(frozen=True)
class Obs:
    id: str
    status: str
    image: str
    started: str
    restarts: int
    health: str | None  # None: the container has no healthcheck


def inspect(runner: Runner, ids: list[str], timeout: float = 60) -> dict[str, Obs]:
    if not ids:
        return {}
    done = runner(["docker", "inspect", *ids], timeout)
    if done.returncode != 0:
        raise DeployError("docker inspect failed")
    try:
        items = json.loads(done.stdout)
    except ValueError as exc:
        raise DeployError("docker inspect output is not JSON") from exc
    out: dict[str, Obs] = {}
    for item in items:
        state = item.get("State") or {}
        health = state.get("Health")
        out[str(item.get("Id"))] = Obs(
            id=str(item.get("Id")),
            status=str(state.get("Status") or "").lower(),
            image=str(item.get("Image") or ""),
            started=str(state.get("StartedAt") or ""),
            restarts=int(item.get("RestartCount") or 0),
            health=str(health.get("Status")).lower() if isinstance(health, dict) else None,
        )
    return out


def observe(runner: Runner, service: str, timeout: float = 60) -> list[Obs]:
    """Inspect of every non-one-off container of SERVICE."""
    ids = [r.id for r in ps_rows(runner, timeout) if r.service == service and not r.oneoff]
    found = inspect(runner, ids, timeout)
    return [found[i] for i in ids if i in found]


def _one_running(service: str, seen: list[Obs]) -> Obs | None:
    bad = [o for o in seen if o.status in ("restarting", "dead", "removing")]
    if bad:
        raise DeployError(f"{service}: a container is {bad[0].status}")
    running = [o for o in seen if o.status == "running"]
    if len(running) > 1:
        raise DeployError(f"{service}: more than one running container")
    return running[0] if running else None


def settle(
    service: str,
    look: Callable[[], list[Obs]],
    *,
    wait_s: float,
    settle_s: float,
    fresh_from: frozenset[str] | None = None,
    image: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll: float = 3.0,
) -> Obs:
    """Wait for SERVICE to be healthy, then require it to stay so; see the module doc."""
    deadline = clock() + wait_s
    first: Obs | None = None
    while True:
        cur = _one_running(service, look())
        if cur is not None:
            if fresh_from is not None and cur.id in fresh_from:
                raise DeployError(f"{service}: the container was not replaced (same id as before the up)")
            if image is not None and cur.image != image:
                raise DeployError(f"{service}: runs image {cur.image[:19]}, not the built {image[:19]}")
            if cur.health is None:
                raise DeployError(f"{service}: the container has no healthcheck")
            if first is None:
                first = cur
            elif (cur.id, cur.started, cur.restarts) != (first.id, first.started, first.restarts):
                raise DeployError(f"{service}: the container restarted or was replaced while starting")
            if cur.health == "healthy":
                break
        elif first is not None:
            raise DeployError(f"{service}: the container stopped while starting")
        if clock() >= deadline:
            state = "not running" if cur is None else f"health {cur.health}"
            raise DeployError(f"{service}: not healthy within {int(wait_s)}s ({state})")
        sleep(min(poll, max(0.0, deadline - clock())))
    end = clock() + settle_s
    while clock() < end:
        sleep(min(poll, max(0.0, end - clock())))
        verify_same(service, first, look())
    return first


def verify_same(service: str, snap: Obs, seen: list[Obs]) -> None:
    cur = _one_running(service, seen)
    if cur is None:
        raise DeployError(f"{service}: no longer running")
    if (cur.id, cur.started, cur.restarts) != (snap.id, snap.started, snap.restarts):
        raise DeployError(f"{service}: restarted or was replaced after it settled")
    if cur.health != "healthy":
        raise DeployError(f"{service}: health {cur.health} after it settled")


def _stderr(msg: str) -> None:
    try:
        print(msg, file=sys.stderr, flush=True)
    except OSError:  # the caller's pipe is gone (killed job); keep going
        pass


@dataclass
class Span:
    """The cutoff END (monotonic) of one admitted span; see the module doc."""

    end: float
    runner: Runner = run_cmd
    mono: Callable[[], float] = time.monotonic
    log: Callable[[str], None] = field(default=_stderr)

    def left(self, reserve: float = 0.0) -> float:
        return self.end - reserve - self.mono()

    def cap(self, want: float, what: str, reserve: float = 0.0, full: bool = False) -> float:
        """The timeout for a step: at most WANT, never past the cutoff minus RESERVE.

        FULL: refuse unless all of WANT still fits (a step that must not be cut short).
        """
        left = self.left(reserve)
        if left < MIN_STEP_S or (full and left < want):
            raise DeployError(f"{what} not started: the admitted span is used up ({int(max(left, 0))}s left)")
        return min(float(want), left)

    def mutate(self, cmd: list[str], want: float, what: str, reserve: float = 0.0) -> None:
        """Run a changing command only if it fits before the cutoff (minus RESERVE)."""
        done = self.runner(cmd, self.cap(want, what, reserve))
        if done.returncode != 0:
            raise DeployError(f"{what} failed (exit {done.returncode})")

    def read_s(self, want: float) -> float:
        """A timeout for a read (reads change nothing; they may end at the cutoff)."""
        return max(MIN_STEP_S, min(float(want), self.left()))


def recover(span: Span, compose: list[str], services: list[str], start_s: float = 60) -> bool:
    """Unpause and start SERVICES again inside the span's cutoff, then confirm they run."""
    if not services:
        return True
    with signals_held():
        for svc in services:
            try:
                span.runner([*compose, "unpause", svc], span.cap(30, f"unpause {svc}"))
                span.mutate([*compose, "start", svc], start_s, f"start {svc}")
            except DeployError as exc:
                span.log(f"::error::{exc}")
        try:
            rows = ps_rows(span.runner, span.read_s(30))
            # a one-off ("compose run") container is not the service: it must not mask a writer that is down
            down = [
                s
                for s in services
                if not any(r.state == "running" and r.service == s and not r.oneoff for r in rows)
            ]
        except DeployError:
            down = list(services)
    if down:
        span.log(
            f"::error::not running after recovery: {' '.join(down)}; start by hand outside a no-deploy window"
            " (docker compose -p jarvise start SERVICE)"
        )
        return False
    return True


def save_settled(run_dir: str | Path, name: str, snaps: dict[str, Obs]) -> Path:
    """Write the settled snapshots of one step for the final check (no env values in them)."""
    path = Path(run_dir) / f"settled-{name}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({s: dataclasses.asdict(o) for s, o in snaps.items()}), encoding="utf-8")
    tmp.replace(path)
    return path


def verify_run(run_dir: str | Path, expect: Iterable[str], runner: Runner = run_cmd) -> list[str]:
    """The final whole-deploy check; returns the problems (empty: every snapshot still holds)."""
    problems: list[str] = []
    files = {p.name[len("settled-") : -len(".json")]: p for p in sorted(Path(run_dir).glob("settled-*.json"))}
    for name in expect:
        if name not in files:
            problems.append(f"{name}: no settled snapshot was saved")
    for name, path in files.items():
        try:
            snaps = {s: Obs(**o) for s, o in json.loads(path.read_text(encoding="utf-8")).items()}
        except (ValueError, TypeError, AttributeError):
            problems.append(f"{name}: unreadable settled snapshot")
            continue
        for svc, snap in snaps.items():
            try:
                verify_same(svc, snap, observe(runner, svc, 30))
            except DeployError as exc:
                problems.append(str(exc))
    return problems


def time_left(deadline_at: float, cap_s: float, mono: Callable[[], float] = time.monotonic) -> int:
    """Whole seconds a step capped at CAP_S may still run before the one deploy deadline."""
    left = int(min(cap_s, deadline_at - mono()))
    if left < MIN_STEP_S:
        raise DeployError("no time left before the deploy deadline")
    return left


def deadline(budget_s: int, mono: Callable[[], float] = time.monotonic) -> float:
    """The one deploy deadline (CLOCK_MONOTONIC is shared by every process of the host)."""
    if not 1 <= budget_s <= BUDGET_MAX_S:
        raise ValueError(f"budget must be 1..{BUDGET_MAX_S} seconds")
    return mono() + budget_s


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("deadline", "verify", "left"))
    parser.add_argument("--budget", type=int)
    parser.add_argument("--deadline", type=float)
    parser.add_argument("--cap", type=float)
    parser.add_argument("--run-dir")
    parser.add_argument("--expect", nargs="*", default=[])
    args = parser.parse_args(argv)
    if args.command == "verify":
        if not args.run_dir:
            parser.error("verify needs --run-dir")
        problems = verify_run(args.run_dir, args.expect)
        for p in problems:
            _stderr(f"::error::final whole-deploy check: {p}")
        if not problems:
            print("final whole-deploy check: every settled service is still the same healthy container")
        return 1 if problems else 0
    if args.command == "left":
        if args.deadline is None or args.cap is None:
            parser.error("left needs --deadline and --cap")
        try:
            print(time_left(args.deadline, args.cap))
        except DeployError as exc:
            print(f"deploy_containers: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.budget is None:
        parser.error("deadline needs --budget")
    try:
        print(f"{deadline(args.budget):.3f}")
    except ValueError as exc:
        print(f"deploy_containers: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
