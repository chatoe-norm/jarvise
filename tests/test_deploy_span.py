"""deploy_containers.Span: one cutoff for every mutation; recovery inside it; signals."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import deploy_containers as dc  # noqa: E402


class Clock:
    def __init__(self) -> None:
        self.t = 100.0
        self.calls: list[tuple[list[str], float]] = []
        self.rc = 0
        self.rows = ""

    def mono(self) -> float:
        return self.t

    def run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append((cmd, timeout))
        self.t += 1
        out = self.rows if cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, self.rc, out, "")


def test_cap_never_passes_the_cutoff_minus_the_reserve() -> None:
    c = Clock()
    span = dc.Span(200.0, c.run, c.mono, log=lambda m: None)
    assert span.cap(1000, "x", reserve=60) == 40.0
    assert span.cap(5, "x", reserve=60) == 5.0
    with pytest.raises(dc.DeployError, match="x not started"):
        span.cap(5, "x", reserve=99.5)  # less than MIN_STEP_S left
    with pytest.raises(dc.DeployError, match="y not started"):
        span.cap(41, "y", reserve=60, full=True)  # the whole step must fit
    assert span.cap(40, "y", reserve=60, full=True) == 40.0


def test_mutate_refuses_before_running_and_reports_a_failed_command() -> None:
    c = Clock()
    span = dc.Span(100.5, c.run, c.mono, log=lambda m: None)
    with pytest.raises(dc.DeployError, match="not started"):
        span.mutate(["docker", "stop"], 30, "stop")
    assert c.calls == []
    span = dc.Span(200.0, c.run, c.mono, log=lambda m: None)
    c.rc = 1
    with pytest.raises(dc.DeployError, match="stop failed"):
        span.mutate(["docker", "stop"], 30, "stop")
    assert c.calls == [(["docker", "stop"], 30.0)]


def test_reads_get_at_least_a_second_even_at_the_cutoff() -> None:
    c = Clock()
    span = dc.Span(100.0, c.run, c.mono, log=lambda m: None)
    assert span.read_s(30) == dc.MIN_STEP_S


def _ps(*running: str) -> str:
    import json

    return "\n".join(
        json.dumps({"ID": f"c-{s}", "State": "running", "Labels": f"com.docker.compose.service={s}"})
        for s in running
    )


def test_recover_starts_inside_the_cutoff_and_confirms() -> None:
    c = Clock()
    logs: list[str] = []
    c.rows = _ps("jobs", "web")
    span = dc.Span(200.0, c.run, c.mono, log=logs.append)
    assert dc.recover(span, ["dc"], ["jobs", "web"]) is True
    assert [cmd[1] for cmd, _ in c.calls[:4]] == ["unpause", "start", "unpause", "start"]
    assert all(c_t <= 200.0 for _, c_t in c.calls)
    assert logs == []


def test_recover_past_the_cutoff_starts_nothing_and_says_so() -> None:
    c = Clock()
    logs: list[str] = []
    span = dc.Span(100.5, c.run, c.mono, log=logs.append)
    assert dc.recover(span, ["dc"], ["jobs"]) is False
    assert [cmd[0] for cmd, _ in c.calls] == ["docker"]  # only the confirming read
    assert any("not running after recovery: jobs" in m for m in logs)


def test_a_second_signal_cannot_abort_recovery() -> None:
    c = Clock()
    c.rows = _ps("jobs")
    real = c.run

    def run(cmd, timeout):
        if "unpause" in cmd:
            os.kill(os.getpid(), signal.SIGTERM)
        return real(cmd, timeout)

    span = dc.Span(200.0, run, c.mono, log=lambda m: None)
    with dc.stop_signals():
        assert dc.recover(span, ["dc"], ["jobs"]) is True
    assert any("start" in cmd for cmd, _ in c.calls)


def test_stop_signals_raise_interrupted_and_restore_the_handlers() -> None:
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(dc.Interrupted, match="SIGTERM"):
        with dc.stop_signals():
            os.kill(os.getpid(), signal.SIGTERM)
            for _ in range(1000):
                pass
    assert signal.getsignal(signal.SIGTERM) == before
    assert issubclass(dc.Interrupted, dc.DeployError)


def test_deadline_cli(capsys) -> None:
    assert dc.main(["deadline", "--budget", "6000"]) == 0
    assert float(capsys.readouterr().out) > 0
    for bad in ("0", str(dc.BUDGET_MAX_S + 1)):
        assert dc.main(["deadline", "--budget", bad]) == 2
    assert dc.deadline(10, mono=lambda: 5.0) == 15.0
