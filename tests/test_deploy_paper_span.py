"""paper_deploy.py: one admitted span from the final guard to settled writers."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import deploy_window  # noqa: E402
import paper_deploy as pd  # noqa: E402
from deploy_containers import parse_labels  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "deploy" / "vps-compose-2026-12-14.json"


class Host:
    """A fake docker host + clock. Every command advances the clock by its cost."""

    def __init__(self) -> None:
        self.t = 0.0
        self.calls: list[tuple[str, float, float]] = []  # (verb, timeout, time at call)
        self.rows = {"jobs": [("c-jobs", "running", False)], "web": [("c-web", "running", False)]}
        self.cost: dict[str, float] = {}
        self.fail: set[str] = set()
        self.stop_leaves: set[str] = set()  # services whose rows stay active after stop
        self.health = {"c-jobs": "healthy", "c-web": "healthy"}
        self.restarts = {"c-jobs": 0, "c-web": 0}
        self.on_inspect = None
        self.env: dict[str, list[str]] = {}
        self.oc = {"oc-ps": "", "net-ls": ""}  # openclaw lookups

    def mono(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s

    def verb(self, cmd: list[str]) -> str:
        if cmd[:3] == ["docker", "ps", "-aq"]:
            return "oc-ps"
        if cmd[:2] == ["docker", "ps"]:
            return "ps"
        if cmd[:2] == ["docker", "inspect"]:
            return "inspect"
        if cmd[0] == "bash":
            return "healthz" if "healthz-wait.sh" in cmd[1] else "own"
        if cmd[:2] == ["docker", "network"]:
            return "net-" + cmd[2]
        if cmd[:2] == ["docker", "rm"]:
            return "oc-rm"
        for v in ("stop", "up", "unpause", "start"):
            if v in cmd:
                return v
        return cmd[0]

    def run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        v = self.verb(cmd)
        self.calls.append((v, timeout, self.t))
        cost = self.cost.get(v, 1.0)
        if cost > timeout:  # like run_cmd: the command is killed at its timeout
            self.t += max(0.0, timeout)
            return subprocess.CompletedProcess(cmd, 124, "", "")
        self.t += cost
        if v in self.fail:
            return subprocess.CompletedProcess(cmd, 1, "", "")
        out = self.oc.get(v, "")
        if v == "stop":
            for svc in ("jobs", "web"):
                if svc not in self.stop_leaves:
                    self.rows[svc] = [(i, "exited", o) for i, _, o in self.rows[svc]]
        elif v == "up":
            for svc in ("jobs", "web"):
                self.rows[svc] = [(i, "running", o) for i, _, o in self.rows[svc]]
        elif v == "ps":
            lines = []
            for svc, rows in self.rows.items():
                for cid, state, oneoff in rows:
                    labels = (
                        f"com.docker.compose.project=jarvise,com.docker.compose.service={svc},"
                        f"com.docker.compose.oneoff={'True' if oneoff else 'False'},"
                        "com.docker.compose.project.config_files=/opt/jarvise/docker-compose.yml,"
                        "/opt/jarvise/docker-compose.prod.yml"
                    )
                    lines.append(json.dumps({"ID": cid, "State": state, "Labels": labels}))
            out = "\n".join(lines)
        elif v == "inspect" and "--format" in cmd:
            out = json.dumps(self.env.get(cmd[-1], []))
        elif v == "inspect":
            if self.on_inspect:
                self.on_inspect(self, cmd)
            items = []
            for cid in cmd[2:]:
                state = next(s for rows in self.rows.values() for i, s, _ in rows if i == cid)
                items.append(
                    {
                        "Id": cid,
                        "Image": "sha256:x",
                        "RestartCount": self.restarts.get(cid, 0),
                        "State": {
                            "Status": state,
                            "StartedAt": "t0",
                            "Health": {"Status": self.health.get(cid)},
                        },
                    }
                )
            out = json.dumps(items)
        return subprocess.CompletedProcess(cmd, 0, out, "")


def _span(
    h: Host, refused: list[str] | None = None, admit=None, guard=None, config_file: str = ""
) -> pd.Span:
    return pd.Span(
        ["jobs", "web", "redis"],
        "http://ts:8080/healthz",
        "infra/deploy/fix-ownership.sh",
        config_file=config_file or "/run/x/paper.json",
        settle_s=10,
        guard=guard or (lambda: list(refused or [])),
        runner=h.run,
        mono=h.mono,
        sleep=h.sleep,
        admit=admit or (lambda need: h.t + need),
        log=lambda m: None,
        owners=(1000, 1000, 10000, 10000),
    )


def _verbs(h: Host) -> list[str]:
    return [v for v, _, _ in h.calls if v not in ("ps", "inspect", "oc-ps", "net-ls")]


def test_need_is_the_sum_of_the_bounded_phases_with_the_reserve() -> None:
    assert pd.need_s(30) == 60 + 300 + 300 + 120 + 30 + 60 == 870
    assert pd.RESTORE_S == 60 and pd.STOP_GRACE_S == 30


def test_happy_path_order_and_names() -> None:
    h = Host()
    assert pd.run_span(_span(h)) == 0
    assert _verbs(h) == ["stop", "own", "up", "healthz"]
    assert h.calls[0][0] == "ps"  # writer state read before the stop


def test_admission_happens_before_the_guard_and_both_before_any_stop() -> None:
    h = Host()
    order: list[str] = []
    span = _span(h, admit=lambda need: order.append(f"admit {need}") or h.t + need)
    span.guard = lambda: order.append("guard") or []
    assert pd.run_span(span) == 0
    assert order == [f"admit {pd.need_s(10)}", "guard"]


def test_window_refusal_stops_nothing() -> None:
    h = Host()

    def refuse(need: int) -> float:
        raise deploy_window.WindowError("busy")

    assert pd.run_span(_span(h, admit=refuse)) == 2
    assert h.calls == []


@pytest.mark.parametrize("bad", [["JARVISE_LIVE_TRADING"], "raise"])
def test_flag_refusal_or_read_error_stops_nothing(bad) -> None:
    h = Host()

    def guard() -> list[str]:
        if bad == "raise":
            raise RuntimeError("compose config unreadable")
        return bad

    assert pd.run_span(_span(h, guard=guard)) == 2
    assert _verbs(h) == []


@pytest.mark.parametrize(
    "rows",
    [
        [("c-jobs", "exited", False), ("c-jobs2", "running", False)],  # active second row
        [("c-jobs", "exited", False), ("c-run", "running", True)],  # active one-off
        [("c-jobs", "exited", False), ("c-jobs3", "paused", False)],
    ],
)
def test_an_active_writer_anywhere_blocks_ownership_and_restores(rows) -> None:
    h = Host()
    h.rows["jobs"] = rows
    h.stop_leaves = {"jobs"}
    assert pd.run_span(_span(h)) == 1
    assert "own" not in _verbs(h)
    assert _verbs(h)[-2:] == ["unpause", "start"] or _verbs(h).count("start") >= 1


def test_failed_stop_restores_the_writers_that_were_active() -> None:
    h = Host()
    h.rows["web"] = [("c-web", "exited", False)]
    h.fail = {"stop"}
    assert pd.run_span(_span(h)) == 1
    assert _verbs(h) == ["stop", "unpause", "start"]  # only jobs was active


def test_unreadable_state_after_the_stop_fails_closed() -> None:
    h = Host()
    real = h.run
    count = {"ps": 0}

    def run(cmd, timeout):
        if h.verb(cmd) == "ps":
            count["ps"] += 1
            if count["ps"] == 2:
                return subprocess.CompletedProcess(cmd, 1, "", "")
        return real(cmd, timeout)

    span = _span(h)
    span.runner = run
    assert pd.run_span(span) == 1
    assert "own" not in _verbs(h)


@pytest.mark.parametrize(("failing", "restored"), [("own", True), ("up", True), ("healthz", False)])
def test_restore_only_before_up_finished(failing: str, restored: bool) -> None:
    h = Host()
    h.fail = {failing}
    assert pd.run_span(_span(h)) == 1
    assert ("start" in _verbs(h)) is restored


def test_web_healthy_but_jobs_unhealthy_is_red() -> None:
    h = Host()
    h.health["c-jobs"] = "unhealthy"
    assert pd.run_span(_span(h)) == 1


def test_earlier_writer_restarting_while_the_next_settles_is_red() -> None:
    h = Host()
    seen = {"web": 0}

    def bump(host: Host, cmd: list[str]) -> None:
        if "c-web" in cmd:
            seen["web"] += 1
            if seen["web"] == 2:  # jobs already settled; web is in its settle window
                host.restarts["c-jobs"] = 1

    h.on_inspect = bump
    assert pd.run_span(_span(h)) == 1


def test_timeouts_are_capped_to_the_span_minus_the_recovery_reserve() -> None:
    h = Host()
    h.cost = {"stop": 50.0, "own": 290.0, "up": 100.0}
    end = pd.need_s(10) - 300  # a tight admission at t=0
    pd.run_span(_span(h, admit=lambda need: end))
    for verb, timeout, at in h.calls:
        if verb in ("stop", "own", "up", "healthz"):
            assert timeout <= end - pd.RESTORE_S - at + 1e-9, verb
    own = next(c for c in h.calls if c[0] == "own")
    assert own[1] == pd.OWN_S  # still enough room
    up = next(c for c in h.calls if c[0] == "up")
    assert up[1] < pd.UP_S  # a slow stop+ownership ate the span: no fresh 300s


def test_exhausted_span_fails_before_up_and_keeps_time_to_restore() -> None:
    h = Host()
    h.cost = {"stop": 300.0, "own": 600.0}
    assert pd.run_span(_span(h)) == 1
    starts = [c for c in h.calls if c[0] == "start"]
    assert starts and all(t > 0 for _, t, _ in starts)


def test_every_mutation_uses_the_frozen_config_only() -> None:
    h = Host()
    h.fail = {"own"}  # also exercises the restore commands
    pd.run_span(_span(h, config_file="/run/x/paper.json"))
    seen = 0
    for v, _, _ in h.calls:
        if v in ("stop", "up", "unpause", "start"):
            seen += 1
    span = _span(Host(), config_file="/run/x/paper.json")
    assert span.compose[span.compose.index("-f") + 1] == "/run/x/paper.json"
    assert "docker-compose.yml" not in span.compose and ".env" not in span.compose
    assert seen >= 3


def _frozen(tmp_path: Path, jobs_env: dict[str, str]) -> str:
    services = {"jobs": {"environment": jobs_env}, "web": {"environment": {}}}
    path = tmp_path / "paper.json"
    path.write_text(json.dumps({"services": services}), encoding="utf-8")
    return str(path)


def test_default_guard_captures_the_running_mode_before_the_stop(tmp_path: Path) -> None:
    h = Host()
    h.env = {"c-jobs": ["JARVISE_ASSIST_EXECUTE=live"]}
    span = _span(h, config_file=_frozen(tmp_path, {"JARVISE_ASSIST_EXECUTE": "live"}))
    span.guard = None
    assert pd.run_span(span) == 0  # unchanged live deploy passes: baseline read while jobs still ran
    first_stop = next(i for i, c in enumerate(h.calls) if c[0] == "stop")
    assert any(c[0] == "inspect" for c in h.calls[:first_stop])


def test_default_guard_refuses_live_to_off_and_stops_nothing(tmp_path: Path) -> None:
    h = Host()
    h.env = {"c-jobs": ["JARVISE_ASSIST_EXECUTE=live"]}
    span = _span(h, config_file=_frozen(tmp_path, {"JARVISE_ASSIST_EXECUTE": "off"}))
    span.guard = None
    assert pd.run_span(span) == 2
    assert _verbs(h) == []


def test_labels_with_commas_in_config_files_parse() -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for row in data["ps"]:
        labels = parse_labels(row["Labels"])
        assert labels["com.docker.compose.project"] == "jarvise"
        assert labels["com.docker.compose.service"] == row["Service"]
        files = labels["com.docker.compose.project.config_files"]
        assert files.endswith("docker-compose.prod.yml") or files.endswith(".yml"), files


def test_no_mutation_starts_without_room_and_none_runs_past_the_cutoff() -> None:
    h = Host()
    h.cost = {"own": 290.0}
    end = 353.0  # ownership ends with less than the reserve + 1s left
    assert pd.run_span(_span(h, admit=lambda need: end)) == 1
    verbs = _verbs(h)
    assert "up" not in verbs  # not started: less than the reserve left
    for verb, timeout, at in h.calls:
        assert at + timeout <= end + 1e-9, (verb, at, timeout)
    assert verbs[-2:] == ["unpause", "start"]  # recovery inside the cutoff


def test_recovery_never_starts_past_the_cutoff_and_says_so() -> None:
    h = Host()
    logs: list[str] = []
    h.cost = {"own": 30.0}
    span = _span(h, admit=lambda need: 95.0)
    span.log = logs.append
    h.fail = {"own"}
    h.cost["own"] = 30.0
    h.cost["stop"] = 2.0
    real = h.run

    def run(cmd, timeout):  # ownership work eats the reserve before failing
        done = real(cmd, timeout)
        if h.verb(cmd) == "own":
            h.t = 95.5
        return done

    span.runner = run
    assert pd.run_span(span) == 1
    assert "start" not in _verbs(h) and "unpause" not in _verbs(h)
    assert any("not running after recovery: jobs web" in m for m in logs)
    assert all(at <= 95.0 for v, _, at in h.calls if v in ("stop", "own", "up", "unpause", "start"))


def test_recovery_confirms_the_writers_run_again() -> None:
    h = Host()
    logs: list[str] = []
    h.fail = {"own", "start"}
    span = _span(h)
    span.log = logs.append
    assert pd.run_span(span) == 1
    assert any("not running after recovery: jobs web" in m for m in logs)


@pytest.mark.parametrize("at", ["stop", "own", "up", "healthz"])
def test_a_stop_signal_restores_the_writers_when_it_lands_before_up(at: str) -> None:
    import os
    import signal

    h = Host()
    real = h.run

    def run(cmd, timeout):
        if h.verb(cmd) == at:
            os.kill(os.getpid(), signal.SIGTERM)  # handled at the next bytecode
        return real(cmd, timeout)

    span = _span(h)
    span.runner = run
    assert pd.run_span(span) == 1
    assert ("start" in _verbs(h)) is (at != "healthz")  # during 'up' it may be half done: restore
    assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL or callable(signal.getsignal(signal.SIGTERM))


def test_a_stop_signal_before_the_stop_wakes_nothing() -> None:
    import os
    import signal

    h = Host()

    def guard() -> list[str]:
        os.kill(os.getpid(), signal.SIGTERM)
        return []

    assert pd.run_span(_span(h, guard=guard)) == 1
    assert _verbs(h) == []


def test_openclaw_is_retired_by_label_inside_the_span() -> None:
    h = Host()
    h.oc = {"oc-ps": "a" * 64 + "\n", "net-ls": "b" * 12 + "\nnot-an-id\n"}
    logs: list[str] = []
    span = _span(h)
    span.log = logs.append
    assert pd.run_span(span) == 0
    assert _verbs(h)[-2:] == ["oc-rm", "net-rm"]
    lookups = [c for c in h.calls if c[0] in ("oc-ps", "net-ls")]
    assert len(lookups) == 2
    assert any("unexpected network id" in m for m in logs)


def test_openclaw_lookup_and_removal_failures_are_warnings() -> None:
    h = Host()
    h.oc = {"oc-ps": "a" * 12}
    h.fail = {"oc-rm", "net-ls"}
    logs: list[str] = []
    span = _span(h)
    span.log = logs.append
    assert pd.run_span(span) == 0
    assert any("container removal failed" in m for m in logs)
    assert any("network lookup failed" in m for m in logs)


def test_openclaw_commands_are_project_label_scoped() -> None:
    h = Host()
    h.oc = {"oc-ps": "a" * 12, "net-ls": "b" * 12}
    seen: list[list[str]] = []
    real = h.run

    def run(cmd, timeout):
        seen.append(cmd)
        return real(cmd, timeout)

    span = _span(h)
    span.runner = run
    assert pd.run_span(span) == 0
    ps = next(c for c in seen if c[:3] == ["docker", "ps", "-aq"])
    net = next(c for c in seen if c[:3] == ["docker", "network", "ls"])
    for cmd, label in (
        (ps, "com.docker.compose.service=openclaw"),
        (net, "com.docker.compose.network=openclaw_net"),
    ):
        assert "label=com.docker.compose.project=jarvise" in cmd and f"label={label}" in cmd
    assert ["docker", "rm", "-f", "a" * 12] in seen and ["docker", "network", "rm", "b" * 12] in seen
    assert not any("--filter" in c and any("name=" in a for a in c) for c in seen)


def test_paper_cli_requires_the_one_deadline() -> None:
    with pytest.raises(SystemExit):
        pd.main(["span", "--config-file", "x", "--services", "jobs", "--healthz-url", "u", "--own-cmd", "o"])


def test_settled_writers_are_saved_for_the_final_check(tmp_path: Path) -> None:
    h = Host()
    span = _span(h)
    span.settled_out = str(tmp_path)
    assert pd.run_span(span) == 0
    saved = json.loads((tmp_path / "settled-paper.json").read_text("utf-8"))
    assert sorted(saved) == ["jobs", "web"] and saved["jobs"]["id"] == "c-jobs"


def test_nothing_is_saved_when_the_span_fails(tmp_path: Path) -> None:
    h = Host()
    h.health["c-jobs"] = "unhealthy"
    span = _span(h)
    span.settled_out = str(tmp_path)
    assert pd.run_span(span) == 1
    assert not (tmp_path / "settled-paper.json").exists()


def test_ownership_gets_the_frozen_ids_as_arguments() -> None:
    h = Host()
    seen: list[list[str]] = []
    real = h.run

    def run(cmd, timeout):
        seen.append(cmd)
        return real(cmd, timeout)

    span = _span(h)
    span.runner = run
    assert pd.run_span(span) == 0
    assert ["bash", "infra/deploy/fix-ownership.sh", "1000", "1000", "10000", "10000"] in seen


def test_a_stop_signal_while_reading_the_writers_restores_nothing() -> None:
    import os
    import signal

    h = Host()
    real = h.run
    first = {"ps": True}

    def run(cmd, timeout):
        if h.verb(cmd) == "ps" and first.pop("ps", False):
            os.kill(os.getpid(), signal.SIGTERM)
        return real(cmd, timeout)

    span = _span(h)
    span.runner = run
    assert pd.run_span(span) == 1
    assert _verbs(h) == []  # nothing was stopped, so nothing is unpaused or started
