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


def _inspect_host(restarts: dict[str, int]):
    import json

    def run(cmd, timeout):
        if cmd[:2] == ["docker", "ps"]:
            out = _ps(*restarts)
        else:
            out = json.dumps(
                [
                    {
                        "Id": f"c-{cid[2:]}",
                        "Image": "sha256:x",
                        "RestartCount": restarts[cid[2:]],
                        "State": {"Status": "running", "StartedAt": "t0", "Health": {"Status": "healthy"}},
                    }
                    for cid in cmd[2:]
                ]
            )
        return subprocess.CompletedProcess(cmd, 0, out, "")

    return run


def _obs(svc: str, restarts: int = 0) -> dc.Obs:
    return dc.Obs(f"c-{svc}", "running", "sha256:x", "t0", restarts, "healthy")


def test_final_check_passes_when_every_snapshot_holds(tmp_path: Path) -> None:
    dc.save_settled(tmp_path, "paper", {"jobs": _obs("jobs"), "web": _obs("web")})
    dc.save_settled(tmp_path, "hermes", {"hermes": _obs("hermes")})
    run = _inspect_host({"jobs": 0, "web": 0, "hermes": 0})
    assert dc.verify_run(tmp_path, ["paper", "hermes"], run) == []


def test_final_check_catches_a_writer_that_restarted_during_the_hermes_span(tmp_path: Path) -> None:
    dc.save_settled(tmp_path, "paper", {"jobs": _obs("jobs"), "web": _obs("web")})
    run = _inspect_host({"jobs": 1, "web": 0})
    assert dc.verify_run(tmp_path, ["paper"], run) == ["jobs: restarted or was replaced after it settled"]


def test_final_check_requires_the_expected_snapshots(tmp_path: Path) -> None:
    run = _inspect_host({})
    assert dc.verify_run(tmp_path, ["paper"], run) == ["paper: no settled snapshot was saved"]
    (tmp_path / "settled-hermes.json").write_text("{not json", "utf-8")
    assert "hermes: unreadable settled snapshot" in dc.verify_run(tmp_path, [], run)


def test_two_running_containers_of_one_service_are_never_settled() -> None:
    # Mutant S7: without the 'more than one running container' rule, settle and the
    # final check would judge one container while a second (old) one keeps running.
    a, b = _obs("hermes"), dc.Obs("c-old", "running", "sha256:x", "t0", 0, "healthy")
    with pytest.raises(dc.DeployError, match="more than one running container"):
        dc.settle("hermes", lambda: [a, b], wait_s=10, settle_s=0, clock=lambda: 0.0, sleep=lambda s: None)
    with pytest.raises(dc.DeployError, match="more than one running container"):
        dc.verify_same("hermes", a, [a, b])


def test_time_left_caps_the_build_to_the_deadline() -> None:
    assert dc.time_left(1000.0, 900, mono=lambda: 0.0) == 900
    assert dc.time_left(500.5, 900, mono=lambda: 100.0) == 400
    for deadline_at in (100.0, 100.5, 99.0):
        with pytest.raises(dc.DeployError, match="no time left"):
            dc.time_left(deadline_at, 900, mono=lambda: 100.0)


def test_left_cli(capsys) -> None:
    import time

    assert dc.main(["left", "--deadline", str(time.monotonic() + 5000), "--cap", "900"]) == 0
    assert capsys.readouterr().out.strip() == "900"
    assert dc.main(["left", "--deadline", str(time.monotonic() - 1), "--cap", "900"]) == 1


def test_a_one_off_container_does_not_mask_a_writer_that_is_down() -> None:
    # r5 LOW: recover() counted a "compose run" row as the service running again.
    import json

    c = Clock()
    logs: list[str] = []
    c.rows = json.dumps(
        {
            "ID": "c-run",
            "State": "running",
            "Labels": "com.docker.compose.service=jobs,com.docker.compose.oneoff=True",
        }
    )
    span = dc.Span(200.0, c.run, c.mono, log=logs.append)
    assert dc.recover(span, ["dc"], ["jobs"]) is False
    assert any("not running after recovery: jobs" in m for m in logs)
