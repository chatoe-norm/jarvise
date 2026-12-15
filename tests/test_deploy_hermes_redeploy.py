"""The Hermes step: targets, recreate + settle, config publish/restore, and the bash glue."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import compose_guard  # noqa: E402
import deploy_window  # noqa: E402
import gateway_config as gc  # noqa: E402
import hermes_deploy as hd  # noqa: E402

HELPER = ROOT / "infra" / "deploy" / "hermes-redeploy.sh"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
RUN = ROOT / "infra" / "deploy" / "deploy-run.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
FIXTURE = json.loads(
    (ROOT / "tests" / "fixtures" / "deploy" / "vps-compose-2026-12-14.json").read_text("utf-8")
)
SHA = "a" * 40


def _cfg(ctx: str = "0", **hermes_extra) -> dict:
    services = {}
    for name, svc in FIXTURE["compose_config_redacted"]["services"].items():
        s = {k: v for k, v in svc.items() if k not in ("environment_keys", "volume_targets", "has_build")}
        s["environment"] = {k: "" for k in svc["environment_keys"]}
        if svc["has_build"]:
            s["build"] = {"context": "/opt/jarvise", "dockerfile": "Dockerfile"}
        services[name] = s
    services["hermes"]["environment"].update(HERMES_CONTEXT_MCP=ctx, HERMES_MODEL="openrouter/test-model")
    services["hermes"].update(hermes_extra)
    return {"name": "jarvise", "services": services}


# --- targets, image selection, need -----------------------------------------


@pytest.mark.parametrize(
    ("ctx", "running", "expect"),
    [
        ("0", set(), ["hermes-firecrawl-proxy", "hermes"]),
        ("1", set(), ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"]),
        ("true", set(), ["hermes-firecrawl-proxy", "hermes"]),  # the container's predicate is exactly "1"
        (" 1", set(), ["hermes-firecrawl-proxy", "hermes"]),
        (
            "1",
            {"hermes-dashboard-proxy"},
            ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes", "hermes-dashboard-proxy"],
        ),
    ],
)
def test_targets(ctx: str, running: set[str], expect: list[str]) -> None:
    assert hd.targets(_cfg(ctx), running) == (expect, [])


@pytest.mark.parametrize(
    ("running", "present", "expect", "notice"),
    [
        # gate MED-1 repro: nothing running but containers exist -> nothing is revived
        (set(), {"hermes", "hermes-firecrawl-proxy"}, [], "hermes is stopped"),
        ({"hermes-firecrawl-proxy"}, {"hermes", "hermes-firecrawl-proxy"}, [], "hermes is stopped"),
        (
            {"hermes"},
            {"hermes", "hermes-firecrawl-proxy"},
            ["jarvise-context-mcp", "hermes"],  # context-mcp has no container yet: created
            "hermes-firecrawl-proxy is stopped",
        ),
        (
            {"hermes", "hermes-firecrawl-proxy"},
            {"hermes", "hermes-firecrawl-proxy", "jarvise-context-mcp"},
            ["hermes-firecrawl-proxy", "hermes"],
            "jarvise-context-mcp is stopped",
        ),
        (set(), set(), ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"], None),  # first create
        ({"hermes"}, {"hermes"}, ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"], None),
        (
            {"hermes"},
            {"hermes", "hermes-dashboard-proxy"},
            ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"],
            None,
        ),
    ],
)
def test_stopped_targets_stay_stopped(running, present, expect, notice) -> None:
    got, notices = hd.targets(_cfg("1"), running, present)
    assert got == expect
    if notice:
        assert any(notice in n for n in notices), notices
    else:
        assert notices == []


def test_prepare_counts_restarting_as_live_and_paused_or_exited_as_stopped(tmp_path: Path) -> None:
    rows = [
        ("hermes", "restarting"),
        ("hermes-firecrawl-proxy", "paused"),
        ("jarvise-context-mcp", "exited"),
        ("hermes-dashboard-proxy", "running"),
    ]
    live = {s for s, st in rows if st in hd.LIVE}
    assert live == {"hermes", "hermes-dashboard-proxy"}
    got, _ = hd.targets(_cfg("1"), live, {s for s, _ in rows})
    assert got == ["hermes", "hermes-dashboard-proxy"]


def test_apply_with_no_target_touches_nothing(tmp_path: Path) -> None:
    host = Host([])
    run = _plan(tmp_path, [], publish=True)
    calls: list = []
    rc, logs = _apply(tmp_path, host, run, admit=lambda need, deadline: calls.append(need) or 0.0)
    assert rc == 0 and calls == [] and host.calls == []
    assert not (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").exists()
    assert json.loads((run / "settled-hermes.json").read_text("utf-8")) == {}


def test_real_ps_selects_the_dashboard_and_never_egress_or_ingest() -> None:
    running = {r["Service"] for r in FIXTURE["ps"] if r["State"] == "running"}
    got, _ = hd.targets(_cfg("1"), running)
    assert "hermes-dashboard-proxy" in got
    assert "hermes-egress" not in got and "hermes-ingest" not in got


def test_image_is_the_services_own_not_the_first_of_images() -> None:
    cfg = _cfg()
    shuffled = FIXTURE["images_flag_per_service_unordered"]
    for svc in ("hermes", "hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes-dashboard-proxy"):
        assert compose_guard.service_image(cfg, svc) == FIXTURE["image_per_service"][svc]
    assert shuffled["hermes"][0] != FIXTURE["image_per_service"]["hermes"]


@pytest.mark.parametrize(
    ("raw", "secs"), [(None, 10), ("1m30s", 90), ("90s", 90), ("10s", 10), ("2m", 120), (45, 45)]
)
def test_stop_grace(raw, secs: int) -> None:
    cfg = _cfg(stop_grace_period=raw) if raw is not None else _cfg()
    assert hd.grace_s(cfg, "hermes") == secs


def test_bad_stop_grace_is_refused() -> None:
    with pytest.raises(hd.DeployError):
        hd.grace_s(_cfg(stop_grace_period="ninety"), "hermes")


def test_need_includes_the_gateway_stop_grace_and_the_reserve() -> None:
    cfg = _cfg(stop_grace_period="1m30s")
    assert hd.need_s(cfg, ["hermes"], 30) == 90 + hd.UP_EXTRA_S + 300 + 30 + hd.READ_SLACK_S + hd.RESERVE_S
    assert re.search(
        r"^  hermes:\n(?:    .*\n|\n)*?    stop_grace_period: 90s$",
        (ROOT / "docker-compose.yml").read_text("utf-8"),
        re.M,
    )
    full = hd.need_s(cfg, hd.targets(cfg | {}, {"hermes-dashboard-proxy"})[0], 30)
    assert (
        full <= deploy_window.NEED_MAX_S and full + 600 <= 1800
    )  # fits the default budget with a window wait


def test_config_files_label() -> None:
    repo, roots = (
        Path("/opt/jarvise"),
        [Path("/var/lib/jarvise/deploy")],
    )
    ok = hd.config_files_ok
    assert ok("/opt/jarvise/docker-compose.yml,/opt/jarvise/docker-compose.prod.yml", repo, roots)
    assert ok("/var/lib/jarvise/deploy/run.abc123/config.json", repo, roots)
    assert not ok(
        "/var/lib/jarvise/hermes-redeploy/run.abc123/config.json", repo, roots
    )  # no settable state dir
    assert not ok("/var/lib/jarvise/deploy/run.abc123/hermes.json", repo, roots)
    assert not ok("/root/hermes-dashboard.compose.yml", repo, roots)
    assert not ok("/opt/jarvise/docker-compose.yml,/root/override.yml", repo, roots)
    assert not ok("", repo, roots)
    assert not ok("/tmp/run.x/config.json", repo, roots)


# --- apply: recreate + settle against a fake host ---------------------------


class Host:
    def __init__(self, targets: list[str]) -> None:
        self.t = 0.0
        self.calls: list[tuple[str, str, float, float]] = []  # (verb, service, timeout, at)
        self.containers: dict[str, list[dict]] = {}
        self.n = 0
        self.built = {
            "jarvise-worker:local": "sha256:" + "1" * 64,
            "jarvise-hermes:local": "sha256:" + "2" * 64,
        }
        self.mode: dict[
            str, str
        ] = {}  # svc -> reuse | wrong-image | no-health | restart | unhealthy | up-fails
        self.env = {"c-jobs": ["JARVISE_ASSIST_EXECUTE=off"]}
        self.after_up = None
        for svc in targets:
            if svc != "hermes-firecrawl-proxy":  # firecrawl is a first create
                self.containers[svc] = [self._new(svc, "sha256:old")]

    def _new(self, svc: str, image: str, health: str | None = "healthy") -> dict:
        self.n += 1
        return {
            "Id": f"{svc}-{self.n}",
            "Image": image,
            "RestartCount": 0,
            "Status": "running",
            "Started": f"s{self.n}",
            "Health": health,
        }

    def mono(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s
        for svc, mode in self.mode.items():
            if (
                mode in ("restart", "restart-starting")
                and svc in self.containers
                and self.t > self.restart_at.get(svc, 1e9)
            ):
                self.containers[svc][0]["RestartCount"] = 1
                self.containers[svc][0]["Health"] = "healthy"

    restart_at: dict[str, float] = {}

    def run(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        self.t += 1
        if cmd[:2] == ["docker", "ps"]:
            self.calls.append(("ps", "", timeout, self.t))
            rows = [
                {
                    "ID": "c-jobs",
                    "State": "running",
                    "Labels": "com.docker.compose.service=jobs,com.docker.compose.oneoff=False",
                }
            ]
            for svc, items in self.containers.items():
                for c in items:
                    rows.append(
                        {
                            "ID": c["Id"],
                            "State": c["Status"],
                            "Labels": f"com.docker.compose.service={svc},com.docker.compose.oneoff=False",
                        }
                    )
            return ok("\n".join(json.dumps(r) for r in rows))
        if cmd[:3] == ["docker", "image", "inspect"]:
            return ok(self.built[cmd[-1]] + "\n")
        if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:
            self.calls.append(("baseline", "", timeout, self.t))
            return ok(json.dumps(self.env.get(cmd[-1], [])))
        if cmd[:2] == ["docker", "inspect"]:
            out = []
            for cid in cmd[2:]:
                c = next(c for items in self.containers.values() for c in items if c["Id"] == cid)
                state = {"Status": c["Status"], "StartedAt": c["Started"]}
                if c["Health"] is not None:
                    state["Health"] = {"Status": c["Health"]}
                out.append(
                    {"Id": cid, "Image": c["Image"], "RestartCount": c["RestartCount"], "State": state}
                )
            return ok(json.dumps(out))
        if "up" in cmd:
            svc = cmd[-1]
            self.calls.append(("up", svc, timeout, self.t))
            assert cmd[cmd.index("-f") + 1].endswith("/config.json")
            assert cmd[cmd.index("--profile") + 1] == "hermes"
            assert "--no-deps" in cmd and "--force-recreate" in cmd and "--no-build" in cmd
            mode = self.mode.get(svc, "")
            if mode == "up-fails" or timeout <= 0:
                return subprocess.CompletedProcess(cmd, 1, "", "")
            tag = FIXTURE["image_per_service"][svc]
            if mode != "reuse":
                image = "sha256:wrong" if mode == "wrong-image" else self.built[tag]
                health = {"no-health": None, "unhealthy": "unhealthy", "restart-starting": "starting"}.get(
                    mode, "healthy"
                )
                self.containers[svc] = [self._new(svc, image, health)]
                if mode in ("restart", "restart-starting"):
                    self.restart_at[svc] = self.t + 5
            if self.after_up:
                self.after_up(self, svc)
            return ok()
        raise AssertionError(cmd)


def _plan(tmp_path: Path, targets: list[str], publish: bool = False, cfg: dict | None = None) -> Path:
    run = tmp_path / "run.x"
    run.mkdir()
    (run / "config.json").write_text(json.dumps(cfg or _cfg("1", stop_grace_period="1m30s")), "utf-8")
    plan = {
        "targets": targets,
        "publish": publish,
        "fresh": [
            s for s in targets if s == "hermes-firecrawl-proxy"
        ],  # the fake host has no container for it
        "images": {s: FIXTURE["image_per_service"][s] for s in targets},
        "build": [],
    }
    (run / "plan.json").write_text(json.dumps(plan), "utf-8")
    (run / "gateway-config.yaml").write_text("model:\n  default: new\n", "utf-8")
    if not publish:  # the live file was kept and checked: the run holds its exact bytes
        live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text("model:\n  default: new\n", "utf-8")
    return run


ALL = ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes", "hermes-dashboard-proxy"]


def _apply(
    tmp_path: Path, host: Host, run: Path, admit=None, check=None, deadline: float = 1e9
) -> tuple[int, list[str]]:
    logs: list[str] = []
    a = hd.Apply(
        run,
        tmp_path,
        settle_s=10,
        deadline=deadline,
        runner=host.run,
        mono=host.mono,
        sleep=host.sleep,
        admit=admit or (lambda need, deadline: host.t + need),
        log=logs.append,
        poll=2.0,
        gateway=gc.GatewayConfig(tmp_path, bak_root=tmp_path / "bak"),
        check_runner=check,
    )
    return hd.apply(a), logs


def _ups(host: Host) -> list[str]:
    return [svc for verb, svc, _, _ in host.calls if verb == "up"]


def test_all_targets_recreated_in_order_including_a_first_create(tmp_path: Path) -> None:
    host = Host(ALL)
    run = _plan(tmp_path, ALL)
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 0, logs
    assert _ups(host) == ALL
    assert sorted(json.loads((run / "settled-hermes.json").read_text("utf-8"))) == sorted(ALL)  # final check


def _stop(host: Host, svc: str, state: str = "exited") -> None:
    for c in host.containers.get(svc, []):
        c["Status"] = state


def test_a_target_stopped_after_prepare_is_not_revived(tmp_path: Path) -> None:
    """Gate repro (step1-repro-el-med.py): the owner stops hermes and firecrawl between prepare and apply."""
    host = Host(ALL)
    host.containers["hermes-firecrawl-proxy"] = [host._new("hermes-firecrawl-proxy", "sha256:old")]
    _stop(host, "hermes-firecrawl-proxy")
    _stop(host, "hermes")
    run = _plan(tmp_path, ALL, publish=True)
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 0, logs
    assert (
        _ups(host) == []
    )  # a stopped gateway stands the whole step aside: firecrawl, context-mcp and the proxy too
    assert not (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").exists()  # nothing published
    assert json.loads((run / "settled-hermes.json").read_text("utf-8")) == {}
    assert any(m.startswith("::warning::Hermes NOT fully deployed") for m in logs), logs


def test_a_single_target_plan_is_admitted_while_the_clock_ticks_on_every_read(tmp_path: Path) -> None:
    """r7 MED: the per-target state re-read used to eat the admitted need, so one target was always refused."""
    host = Host(["hermes"])
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ["hermes"]))  # every docker call advances the clock
    assert rc == 0, logs
    assert _ups(host) == ["hermes"]


def test_a_single_target_plan_survives_slow_reads(tmp_path: Path) -> None:
    host = Host(["hermes"])
    real = host.run

    def slow(cmd, timeout):
        host.t += 4  # each of the reads before the budget check takes 4s more
        return real(cmd, timeout)

    host.run = slow
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ["hermes"]))
    assert rc == 0, logs
    assert _ups(host) == ["hermes"]


def test_a_stopped_hermes_is_a_warning_not_a_green_notice(tmp_path: Path) -> None:
    host = Host(["hermes"])
    _stop(host, "hermes")
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ["hermes"]))
    assert rc == 0 and _ups(host) == []
    assert any(m.startswith("::warning::Hermes NOT fully deployed: hermes") for m in logs), logs


def test_an_empty_plan_is_a_warning_too(tmp_path: Path) -> None:
    rc, logs = _apply(tmp_path, Host([]), _plan(tmp_path, [], publish=True))
    assert rc == 0 and any(m.startswith("::warning::Hermes NOT deployed") for m in logs), logs


def test_a_clean_run_has_no_not_deployed_warning(tmp_path: Path) -> None:
    rc, logs = _apply(tmp_path, Host(ALL), _plan(tmp_path, ALL))
    assert rc == 0 and not any("NOT" in m for m in logs), logs


def test_a_gateway_stopped_after_prepare_stands_the_whole_step_aside(tmp_path: Path) -> None:
    host = Host(ALL)
    _stop(host, "hermes")  # firecrawl and context-mcp are still running
    host.containers["hermes-firecrawl-proxy"] = [host._new("hermes-firecrawl-proxy", "sha256:old")]
    run = _plan(tmp_path, ALL)
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 0 and _ups(host) == [], logs


def test_a_target_stopped_during_the_checks_before_its_up_is_left_alone(tmp_path: Path) -> None:
    host = Host(["hermes"])
    real = host.run

    def run(cmd, timeout):
        done = real(cmd, timeout)
        if cmd[:2] == ["docker", "inspect"] and "--format" in cmd:  # the flag guard, after the re-read
            _stop(host, "hermes")
        return done

    host.run = run
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ["hermes"], publish=True))
    assert rc == 0 and _ups(host) == [], logs
    assert not (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").exists()  # nothing published


def test_the_dashboard_is_not_recreated_when_its_gateway_stopped_after_settling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = Host(ALL)
    real = hd.settle

    def settle(svc, *args, **kw):
        out = real(svc, *args, **kw)
        if svc == "hermes":
            _stop(host, "hermes")  # stopped right after it settled, before the dashboard proxy's turn
        return out

    monkeypatch.setattr(hd, "settle", settle)
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert "hermes-dashboard-proxy" not in _ups(host)
    assert rc == 1  # the whole-run check still sees the gateway gone


def test_a_target_stopped_while_an_earlier_one_settles_is_not_revived(tmp_path: Path) -> None:
    host = Host(ALL)
    real = host.run

    def run(cmd, timeout):
        done = real(cmd, timeout)
        if "up" in cmd and cmd[-1] == "jarvise-context-mcp":
            _stop(host, "hermes")  # the owner pulls the kill-switch mid-run
        return done

    host.run = run
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 0, logs
    assert "hermes" not in _ups(host) and "hermes-dashboard-proxy" not in _ups(host)


@pytest.mark.parametrize("state", ["created", "dead", "paused"])
def test_every_non_live_state_counts_as_stopped(tmp_path: Path, state: str) -> None:
    host = Host(ALL)
    _stop(host, "hermes", state)
    rc, _ = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 0 and "hermes" not in _ups(host)


def test_a_restarting_target_is_still_recreated(tmp_path: Path) -> None:
    host = Host(ALL)
    _stop(host, "hermes", "restarting")
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert "hermes" in _ups(host)


def test_a_target_removed_after_prepare_is_not_created_again(tmp_path: Path) -> None:
    host = Host(ALL)
    del host.containers["jarvise-context-mcp"]  # it existed at prepare (not in 'fresh'), now gone
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 0 and "jarvise-context-mcp" not in _ups(host)


def test_a_one_off_run_does_not_make_a_stopped_service_live() -> None:
    from deploy_containers import Row

    rows = [Row("a", "hermes", "running", True, ""), Row("b", "hermes", "exited", False, "")]
    assert hd.stopped_now(rows, "hermes", fresh=False)
    assert not hd.stopped_now([Row("a", "hermes", "running", False, "")], "hermes", fresh=False)
    assert not hd.stopped_now([], "hermes-firecrawl-proxy", fresh=True)  # a first create proceeds
    assert hd.stopped_now([], "hermes", fresh=False)


def test_prepare_refuses_a_bad_hermes_owner_before_any_target_moves(tmp_path: Path) -> None:
    labels = f"{tmp_path}/docker-compose.yml,{tmp_path}/docker-compose.prod.yml"
    cfg = _cfg("1")
    cfg["services"]["hermes"]["build"] = {"args": {"HERMES_UID": "1; id"}}
    with pytest.raises(hd.GuardError):
        _prep(tmp_path, Prep(cfg, labels))
    assert not (tmp_path / "state" / "run.1" / "plan.json").exists()


def test_prepare_marks_the_targets_without_a_container_as_fresh(tmp_path: Path) -> None:
    labels = f"{tmp_path}/docker-compose.yml,{tmp_path}/docker-compose.prod.yml"
    plan, _ = _prep(tmp_path, Prep(_cfg("1"), labels))
    assert plan["fresh"] == ["hermes-firecrawl-proxy", "jarvise-context-mcp"]  # only hermes has a container


def test_a_render_is_refused_when_the_live_file_changed_since_prepare(tmp_path: Path) -> None:
    import hashlib

    host = Host(ALL)
    run = _plan(tmp_path, ALL, publish=True)
    plan = json.loads((run / "plan.json").read_text("utf-8"))
    plan["live_sha"] = hashlib.sha256(b"model:\n  default: seen at prepare\n").hexdigest()
    (run / "plan.json").write_text(json.dumps(plan), "utf-8")
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text("model:\n  default: edited by the owner later\n", "utf-8")
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 1 and "hermes" not in _ups(host)
    assert live.read_text("utf-8") == "model:\n  default: edited by the owner later\n"
    assert any("changed since it was checked" in m for m in logs), logs


def test_a_render_over_the_file_seen_at_prepare_is_published(tmp_path: Path) -> None:
    import hashlib

    host = Host(ALL)
    run = _plan(tmp_path, ALL, publish=True)
    plan = json.loads((run / "plan.json").read_text("utf-8"))
    plan["live_sha"] = hashlib.sha256(b"old\n").hexdigest()
    (run / "plan.json").write_text(json.dumps(plan), "utf-8")
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(b"old\n")
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 0, logs
    assert live.read_text("utf-8") == "model:\n  default: new\n"


def test_prepare_records_the_live_config_it_planned_against(tmp_path: Path) -> None:
    import hashlib

    labels = f"{tmp_path}/docker-compose.yml,{tmp_path}/docker-compose.prod.yml"
    plan, _ = _prep(tmp_path, Prep(_cfg("1"), labels))
    assert plan["live_sha"] is None  # no live file: the render is published over "absent"
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"model: kept\n")
    (tmp_path / "state" / "run.1").rename(tmp_path / "state" / "run.0")
    plan, _ = _prep(tmp_path, Prep(_cfg("1"), labels), mode="force")
    assert plan["live_sha"] == hashlib.sha256(b"model: kept\n").hexdigest()


def test_guard_runs_before_each_up(tmp_path: Path) -> None:
    host = Host(ALL)
    _apply(tmp_path, host, _plan(tmp_path, ALL))
    verbs = [v for v, _, _, _ in host.calls if v in ("baseline", "up")]
    assert verbs == ["baseline", "up"] * len(ALL)


def test_guard_refusal_mid_run_stops_before_the_next_up(tmp_path: Path) -> None:
    host = Host(ALL)

    def flip(h: Host, svc: str) -> None:
        if svc == "jarvise-context-mcp":
            h.env["c-jobs"] = ["JARVISE_ASSIST_EXECUTE=live"]  # running mode changed under the deploy

    host.after_up = flip
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 2
    assert _ups(host) == ALL[:2]
    assert any("JARVISE_ASSIST_EXECUTE" in m for m in logs)


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("reuse", "not replaced"),
        ("wrong-image", "not the built"),
        ("no-health", "no healthcheck"),
        ("restart", "restarted or was replaced after it settled"),
        ("restart-starting", "restarted or was replaced while starting"),
        ("unhealthy", "jarvise-context-mcp"),
        ("up-fails", "recreate failed"),
    ],
)
def test_settle_failures_are_red(tmp_path: Path, mode: str, why: str) -> None:
    host = Host(ALL)
    # The old container already runs the built image (a cached identical build), so only
    # the fresh-id rule can tell a no-op up from a recreate.
    host.containers["jarvise-context-mcp"][0]["Image"] = host.built["jarvise-worker:local"]
    host.mode = {"jarvise-context-mcp": mode}
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 1
    assert "hermes" not in _ups(host)
    assert any(why in m for m in logs), logs


def test_window_refusal_moves_nothing(tmp_path: Path) -> None:
    host = Host(ALL)

    def refuse(need, deadline):
        raise deploy_window.WindowError("busy")

    rc, _ = _apply(tmp_path, host, _plan(tmp_path, ALL), admit=refuse)
    assert rc == 2 and _ups(host) == []


def test_admission_uses_the_whole_run_deadline(tmp_path: Path) -> None:
    host = Host(ALL)
    seen = {}
    run = _plan(tmp_path, ALL)
    _apply(
        tmp_path,
        host,
        run,
        admit=lambda need, deadline: seen.update(need=need, deadline=deadline) or host.t + need,
        deadline=4321.0,
    )
    cfg = compose_guard.load_frozen(run / "config.json")
    assert seen == {"need": hd.need_s(cfg, ALL, 10), "deadline": 4321.0}  # the one deploy deadline


def test_budget_is_rechecked_before_the_publish(tmp_path: Path) -> None:
    host = Host(ALL)
    end = {}

    def admit(need, deadline):
        end["v"] = host.t + need
        return end["v"]

    real = host.run

    def run(cmd, timeout):  # the context-mcp recreate eats the span: not enough left for hermes
        done = real(cmd, timeout)
        if "up" in cmd and cmd[-1] == "jarvise-context-mcp":
            host.t = end["v"] - hd.RESERVE_S - 100
        return done

    host.run = run
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True), admit=admit)
    assert rc == 1
    assert "hermes" not in _ups(host)
    assert not live.exists()  # never published, so nothing to restore
    assert any("hermes recreate not started" in m for m in logs), logs
    for verb, svc, timeout, at in host.calls:
        if verb == "up":
            assert at + timeout <= end["v"] + 1e-9, svc


def test_a_stop_signal_during_the_hermes_up_restores_the_gateway_config(tmp_path: Path) -> None:
    import signal

    host = Host(ALL)
    real = host.run

    def run(cmd, timeout):
        if "up" in cmd and cmd[-1] == "hermes":
            os.kill(os.getpid(), signal.SIGTERM)
        return real(cmd, timeout)

    host_run = run
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    live.write_text("model:\n  default: old\n", "utf-8")
    logs: list[str] = []
    a = hd.Apply(
        _plan(tmp_path, ALL, publish=True),
        tmp_path,
        settle_s=10,
        deadline=1e9,
        runner=host_run,
        mono=host.mono,
        sleep=host.sleep,
        admit=lambda need, deadline: host.t + need,
        log=logs.append,
        poll=2.0,
        gateway=gc.GatewayConfig(tmp_path, bak_root=tmp_path / "bak"),
        check_runner=None,
    )
    assert hd.apply(a) == 1
    assert live.read_text("utf-8") == "model:\n  default: old\n"
    assert any("stopped by SIGTERM" in m for m in logs) and any("restored the previous" in m for m in logs)
    assert "hermes-dashboard-proxy" not in _ups(host)


def test_apply_cli_requires_the_one_deadline(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        hd.main(["apply", "--run-dir", str(tmp_path)])


def test_timeouts_are_capped_to_the_span_minus_the_reserve(tmp_path: Path) -> None:
    host = Host(ALL)
    end = {}

    def admit(need, deadline):
        end["v"] = host.t + 300  # a short span: later targets must get shrinking caps, not fresh ones
        return end["v"]

    _apply(tmp_path, host, _plan(tmp_path, ALL), admit=admit)
    for verb, svc, timeout, at in host.calls:
        if verb == "up":
            assert timeout <= end["v"] - hd.RESERVE_S - (at - 1) + 1e-9, svc


@pytest.mark.parametrize("prior", [None, b"model:\n  default: old\n"])
@pytest.mark.parametrize("mode", ["up-fails", "restart", "unhealthy"])
def test_failed_hermes_up_or_settle_restores_the_config(
    tmp_path: Path, prior: bytes | None, mode: str
) -> None:
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    if prior is not None:
        live.write_bytes(prior)
    host = Host(ALL)
    host.mode = {"hermes": mode}
    rc, _ = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True))
    assert rc == 1
    if prior is None:
        assert not live.exists()
    else:
        assert live.read_bytes() == prior


def test_config_is_published_just_before_the_hermes_up(tmp_path: Path) -> None:
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    seen = {}
    host = Host(ALL)
    host.after_up = lambda h, svc: seen.setdefault(svc, live.exists())
    rc, _ = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True))
    assert rc == 0
    assert seen["jarvise-context-mcp"] is False and seen["hermes"] is True
    assert live.read_text("utf-8") == "model:\n  default: new\n"


def test_failure_after_hermes_settled_keeps_the_new_config(tmp_path: Path) -> None:
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    host = Host(ALL)
    host.mode = {"hermes-dashboard-proxy": "up-fails"}
    rc, _ = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True))
    assert rc == 1
    assert live.read_text("utf-8") == "model:\n  default: new\n"


def test_kept_config_changed_after_the_check_is_checked_again_before_the_up(tmp_path: Path) -> None:
    run = _plan(tmp_path, ALL)
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.write_text("model:\n  default: edited\n", "utf-8")  # an edit after prepare's check
    host = Host(ALL)
    seen: list[bytes] = []

    def refuse(cmd, env):
        seen.append(Path(cmd[-1]).read_bytes())
        return subprocess.CompletedProcess(cmd, 1, "", "")

    rc, logs = _apply(tmp_path, host, run, check=refuse)
    assert rc == 1
    assert seen == [b"model:\n  default: edited\n"]
    assert "hermes" not in _ups(host)
    assert live.read_text("utf-8") == "model:\n  default: edited\n"  # nothing published

    host2 = Host(ALL)
    run2 = tmp_path / "again"
    run2.mkdir()
    run2 = _plan(run2, ALL)
    live2 = run2.parent / "data" / "hermes" / "gateway" / "config.yaml"
    live2.write_text("model:\n  default: edited\n", "utf-8")
    rc, logs = _apply(
        run2.parent, host2, run2, check=lambda cmd, env: subprocess.CompletedProcess(cmd, 0, "", "")
    )
    assert rc == 0, logs
    assert live2.read_text("utf-8") == "model:\n  default: edited\n"
    assert any("changed after its check" in m for m in logs)


def test_kept_config_that_disappeared_is_refused_before_the_up(tmp_path: Path) -> None:
    run = _plan(tmp_path, ALL)
    (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").unlink()
    host = Host(ALL)
    rc, logs = _apply(tmp_path, host, run)
    assert rc == 1 and "hermes" not in _ups(host)
    assert not (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").exists()


def test_os_error_after_the_rename_restores_and_is_red(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate repro MED-5: an OSError after os.replace must not escape apply() unrestored."""
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"model:\n  default: old\n")
    real = gc.os.fsync
    failed: list[int] = []

    def fsync(fd: int) -> None:
        if os.path.isdir(f"/proc/self/fd/{fd}") and not failed:  # the first directory fsync, after the rename
            failed.append(fd)
            raise OSError(5, "EIO")
        real(fd)

    monkeypatch.setattr(gc.os, "fsync", fsync)
    host = Host(ALL)
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True))
    assert rc == 1
    assert "hermes" not in _ups(host)
    assert live.read_bytes() == b"model:\n  default: old\n"
    assert any("restored the previous" in m for m in logs)


def test_symlinked_config_at_publish_time_is_red_and_writes_nothing(tmp_path: Path) -> None:
    victim = tmp_path / "victim.env"
    victim.write_bytes(b"SECRET\n")
    live = tmp_path / "data" / "hermes" / "gateway" / "config.yaml"
    live.parent.mkdir(parents=True)
    live.symlink_to(victim)
    host = Host(ALL)
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL, publish=True))
    assert rc == 1 and "hermes" not in _ups(host)
    assert victim.read_bytes() == b"SECRET\n" and live.is_symlink()


@pytest.mark.parametrize("what", ["restart", "replaced", "unhealthy", "gone"])
def test_whole_run_check_catches_an_early_target_that_changed(tmp_path: Path, what: str) -> None:
    host = Host(ALL)

    def knock(h: Host, svc: str) -> None:
        if svc == "hermes-dashboard-proxy":  # the last up: firecrawl settled long ago
            c = h.containers["hermes-firecrawl-proxy"][0]
            if what == "restart":
                c["RestartCount"] = 1
            elif what == "replaced":
                h.containers["hermes-firecrawl-proxy"] = [h._new("hermes-firecrawl-proxy", c["Image"])]
            elif what == "unhealthy":
                c["Health"] = "unhealthy"
            else:
                c["Status"] = "exited"

    host.after_up = knock
    rc, logs = _apply(tmp_path, host, _plan(tmp_path, ALL))
    assert rc == 1
    assert any("whole-run" in m and "hermes-firecrawl-proxy" in m for m in logs)


def test_rerun_after_a_failure_recreates_everything_again(tmp_path: Path) -> None:
    host = Host(ALL)
    host.mode = {"hermes": "up-fails"}
    assert _apply(tmp_path, host, _plan(tmp_path, ALL))[0] == 1
    host.mode = {}
    host.calls.clear()
    run2 = tmp_path / "second"
    run2.mkdir()
    assert _apply(run2, host, _plan(run2, ALL))[0] == 0
    assert _ups(host) == ALL  # no marker, no pending list: every target again


# --- prepare ------------------------------------------------------------------


class Prep:
    def __init__(self, cfg: dict, labels: str, env: list[str] | None = None) -> None:
        self.cfg = cfg
        self.labels = labels
        self.env = env or []
        self.extra: list[tuple[str, str, bool]] = []  # (service, state, oneoff)
        self.hermes_state = "running"

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        if cmd[:2] == ["docker", "ps"]:
            rows = [
                {
                    "ID": "c-jobs",
                    "State": "running",
                    "Labels": "com.docker.compose.service=jobs,com.docker.compose.oneoff=False",
                },
                {
                    "ID": "c-h",
                    "State": self.hermes_state,
                    "Labels": f"com.docker.compose.service=hermes,com.docker.compose.oneoff=False,com.docker.compose.project.config_files={self.labels}",
                },
            ]
            for i, (svc, state, oneoff) in enumerate(self.extra):
                rows.append(
                    {
                        "ID": f"c-x{i}",
                        "State": state,
                        "Labels": f"com.docker.compose.service={svc},com.docker.compose.oneoff={oneoff},"
                        f"com.docker.compose.project.config_files={self.labels}",
                    }
                )
            return ok("\n".join(json.dumps(r) for r in rows))
        if cmd[:2] == ["docker", "inspect"]:
            return ok(json.dumps(self.env))
        raise AssertionError(cmd)


def _prep(tmp_path: Path, runner: Prep, mode: str = "missing"):
    run = tmp_path / "state" / "run.1"
    run.mkdir(parents=True)
    (run / "config.json").write_text(json.dumps(runner.cfg), "utf-8")  # the deploy's one frozen config
    return hd.prepare(run, mode, repo=tmp_path, run_roots=[tmp_path / "state"], runner=runner), run


def test_prepare_writes_the_plan_and_build_list(tmp_path: Path) -> None:
    labels = f"{tmp_path}/docker-compose.yml,{tmp_path}/docker-compose.prod.yml"
    plan, run = _prep(tmp_path, Prep(_cfg("1"), labels))
    assert plan["targets"] == ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"]
    assert plan["build"] == plan["targets"]
    assert plan["publish"] is True and (run / "gateway-config.yaml").is_file()
    assert (run / "build").read_text("utf-8").split() == plan["targets"]
    assert not (tmp_path / "data" / "hermes" / "gateway" / "config.yaml").exists()


@pytest.mark.parametrize(
    ("hermes_state", "extra", "expect"),
    [
        ("exited", [], []),  # gate MED-1: a stopped hermes is never revived (kill-switch)
        ("restarting", [], ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"]),
        (
            "running",
            [("hermes-firecrawl-proxy", "exited", False), ("jarvise-context-mcp", "paused", False)],
            ["hermes"],
        ),
        (
            "running",  # a one-off run of a service is not its container
            [("hermes-firecrawl-proxy", "exited", True), ("hermes-dashboard-proxy", "running", True)],
            ["hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"],
        ),
    ],
)
def test_prepare_never_wakes_a_stopped_target(tmp_path: Path, hermes_state: str, extra, expect) -> None:
    labels = f"{tmp_path}/docker-compose.yml,{tmp_path}/docker-compose.prod.yml"
    runner = Prep(_cfg("1"), labels)
    runner.hermes_state = hermes_state
    runner.extra = extra
    plan, run = _prep(tmp_path, runner)
    assert plan["targets"] == expect
    assert (run / "build").read_text("utf-8").split() == expect


def test_prepare_refuses_a_foreign_compose_file_before_rendering(tmp_path: Path) -> None:
    with pytest.raises(hd.DeployError, match="owner cutover"):
        _prep(tmp_path, Prep(_cfg(), "/root/hermes-dashboard.compose.yml"))
    assert not (tmp_path / "state" / "run.1" / "gateway-config.yaml").exists()


def test_prepare_guard_refusal(tmp_path: Path) -> None:
    cfg = _cfg()
    cfg["services"]["jobs"]["environment"]["JARVISE_ASSIST_EXECUTE"] = "live"
    labels = f"{tmp_path}/docker-compose.yml"
    with pytest.raises(compose_guard.GuardError):
        _prep(tmp_path, Prep(cfg, labels, ["JARVISE_ASSIST_EXECUTE=off"]))


def test_prepare_render_refusal_stops_before_build(tmp_path: Path) -> None:
    cfg = _cfg()
    cfg["services"]["hermes"]["environment"]["HERMES_MODEL"] = ""
    with pytest.raises(hd.DeployError, match="rendering"):
        _prep(tmp_path, Prep(cfg, f"{tmp_path}/docker-compose.yml"))
    assert not (tmp_path / "state" / "run.1" / "build").exists()


# --- deploy-run.sh glue (command recorder) -----------------------------------

FAKE_PY = r"""#!/bin/bash
log="${FAKE_LOG:?}"
script="$(basename "$1")"
cmd="$2"
case "$script" in
  deploy_lock.py) exit "${FAKE_LOCK_RC:-0}" ;;
  compose_guard.py)
    case "$cmd" in
      mkrun) echo "py mkrun $3" >> "$log"; mkdir -p "$FAKE_STATE/run.1"; echo "$FAKE_STATE/run.1"; exit 0 ;;
      freeze) echo "py freeze" >> "$log"; out=""; while [[ $# -gt 0 ]]; do [[ "$1" == --out ]] && out="$2"; shift; done; : > "$out"; exit 0 ;;
      live-flags) echo "py live-flags" >> "$log"; printf '%s' "${FAKE_REFUSED:-}"; exit 0 ;;
      preflight) echo "py preflight" >> "$log"; echo "http://100.64.0.1:8080/healthz"; exit "${FAKE_PREFLIGHT_RC:-0}" ;;
      paper-services) echo "py paper-services" >> "$log"; printf 'jobs\nweb\nredis\n'; exit 0 ;;
      build-services) shift 4; echo "py build-services $*" >> "$log"; for s in "$@"; do [[ "$s" == redis ]] || echo "$s"; done; exit 0 ;;
    esac ;;
  hermes_deploy.py)
    echo "py $cmd" >> "$log"
    if [[ "$cmd" == prepare ]]; then
      run=""; while [[ $# -gt 0 ]]; do [[ "$1" == --run-dir ]] && run="$2"; shift; done
      printf '%s' "${FAKE_BUILD:-}" | tr ' ' '\n' > "$run/build"
      exit "${FAKE_PREPARE_RC:-0}"
    fi
    exit "${FAKE_APPLY_RC:-0}" ;;
  deploy_containers.py)
    if [[ "$cmd" == verify ]]; then shift 2; echo "py verify $*" >> "$log"; exit "${FAKE_VERIFY_RC:-0}"; fi
    if [[ "$cmd" == left ]]; then shift 2; echo "py left $*" >> "$log"; echo "${FAKE_BUILD_S:-900}"; exit "${FAKE_LEFT_RC:-0}"; fi
    echo "py deadline $3 $4" >> "$log"; echo 1234.5; exit "${FAKE_DEADLINE_RC:-0}" ;;
  paper_deploy.py)
    shift; echo "py span $*" >> "$log"
    if [[ -n "${FAKE_SPAN_HOLD:-}" ]]; then
      sleep 20 & sp=$!
      trap 'kill "$sp"; echo "py span got TERM" >> "$log"; exit 1' TERM
      wait
    fi
    exit "${FAKE_SPAN_RC:-0}" ;;
esac
exec "${REAL_PY:?}" "$@"
"""

FAKE_DOCKER = r"""#!/bin/bash
echo "docker $*" >> "${FAKE_LOG:?}"
"""

FAKE_TIMEOUT = r"""#!/bin/bash
if [[ "$1" == --kill-after=* ]]; then echo "${1#--kill-after=}" > "${FAKE_LOG:?}.kill-after"; shift; fi
echo "timeout $1" >> "${FAKE_LOG:?}"
shift
exec "$@"
"""


def _tree(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    deploy = work / "infra" / "deploy"
    if not deploy.exists():
        deploy.mkdir(parents=True)
        for name in ("deploy-run.sh", "healthz-wait.sh", "hermes-redeploy.sh"):
            shutil.copy(ROOT / "infra" / "deploy" / name, deploy / name)
        (work / ".env").write_text("SECRET_TOKEN=hunter2\n", encoding="utf-8")
    return work


def _glue(
    tmp_path: Path, *args: str, script: str = "deploy-run.sh", **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    for name, body in (("python3", FAKE_PY), ("docker", FAKE_DOCKER), ("timeout", FAKE_TIMEOUT)):
        (bindir / name).write_text(body, encoding="utf-8")
        (bindir / name).chmod(0o755)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    log = tmp_path / "log"
    log.unlink(missing_ok=True)
    base = {k: v for k, v in os.environ.items() if not k.startswith(("DEPLOY_", "JARVISE_DEPLOY"))}
    base.update(
        PATH=f"{bindir}{os.pathsep}{os.environ['PATH']}",
        REAL_PY=sys.executable,
        FAKE_LOG=str(log),
        FAKE_STATE=str(state),
    )
    base.update(env)
    work = _tree(tmp_path)
    proc = subprocess.run(
        [bash, str(work / "infra" / "deploy" / script), *args],
        cwd=tmp_path,
        env=base,
        capture_output=True,
        text=True,
        timeout=30,
    )
    lines = log.read_text("utf-8").splitlines() if log.exists() else []
    return proc, lines


def _names(lines: list[str]) -> list[str]:
    return [ln.split()[1] if ln.startswith("py ") else ln.split()[0] for ln in lines]


def test_glue_full_order_one_freeze_one_build(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_BUILD="hermes-firecrawl-proxy hermes")
    assert proc.returncode == 0, proc.stderr
    names = _names(lines)
    assert names[:12] == [
        "deadline",
        "mkrun",
        "freeze",
        "live-flags",
        "preflight",
        "paper-services",
        "prepare",
        "build-services",
        "left",
        "timeout",
        "docker",  # the one build
        "span",
    ]
    assert names[-2:] == ["apply", "verify"]
    assert lines[-1].startswith("py verify --run-dir ") and lines[-1].endswith("/run.1 --expect paper hermes")
    assert lines[0] == "py deadline --budget 6000"  # one deadline, set before anything else
    assert lines[1] == "py mkrun --clear-stale"
    assert lines.count("py freeze") == 1
    assert lines[7] == "py build-services jobs web redis hermes-firecrawl-proxy hermes"
    assert lines[8] == "py left --deadline 1234.5 --cap 900"  # the build's cap, from the one deadline
    assert lines[9] == "timeout 900"
    build = lines[10]
    assert build.startswith("docker compose --project-name jarvise --project-directory ")
    assert build.endswith("/run.1/config.json build jobs web hermes-firecrawl-proxy hermes")
    assert "--profile" not in build
    assert sum(1 for ln in lines if " build " in ln and ln.startswith("docker")) == 1
    span = lines[11]
    assert "--deadline 1234.5 " in span
    assert "--settled-out " in span
    assert span.split("--config-file ")[1].split()[0].endswith("/run.1/config.json")
    assert "--healthz-url http://100.64.0.1:8080/healthz" in span
    assert "--own-cmd infra/deploy/fix-ownership.sh" in span
    assert not (tmp_path / "state" / "run.1").exists()  # the run directory is removed on exit
    assert "hunter2" not in proc.stdout + proc.stderr


def test_glue_hermes_only_skips_the_paper_span(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, "--hermes-only", FAKE_BUILD="hermes")
    assert proc.returncode == 0, proc.stderr
    assert [ln for ln in lines if ln.startswith("py ")] == [
        "py deadline --budget 6000",
        "py mkrun --clear-stale",
        "py freeze",
        "py live-flags",
        "py prepare",
        "py build-services hermes",
        "py left --deadline 1234.5 --cap 900",
        "py apply",
        f"py verify --run-dir {tmp_path / 'state' / 'run.1'} --expect hermes",
    ]


def test_glue_refuses_without_the_lock_before_anything(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_LOCK_RC="1")
    assert proc.returncode == 2 and "deploy lock" in proc.stderr
    assert lines == []


def test_glue_live_flag_refusal_stops_before_prepare(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_REFUSED="JARVISE_LIVE_TRADING\n")
    assert proc.returncode == 2 and "JARVISE_LIVE_TRADING" in proc.stderr
    assert lines[-1] == "py live-flags"


def test_glue_preflight_refusal_stops_before_build(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_PREFLIGHT_RC="2")
    assert proc.returncode == 2
    assert lines[-1] == "py preflight"


def test_glue_prepare_refusal_stops_before_build(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_PREPARE_RC="2")
    assert proc.returncode == 2
    assert lines[-1] == "py prepare"


def test_glue_failed_span_skips_the_hermes_step(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_SPAN_RC="1")
    assert proc.returncode == 1
    assert lines[-1].startswith("py span")


def test_glue_apply_gets_the_same_deadline(tmp_path: Path) -> None:
    text = RUN.read_text("utf-8")
    apply_line = next(ln for ln in text.splitlines() if 'hermes_deploy.py" apply' in ln)
    assert apply_line.startswith("step ") and '--deadline "$deadline"' in apply_line
    assert text.count('deploy_containers.py" deadline') == 1
    assert "DEPLOY_HERMES_BUDGET_S" not in text


def test_glue_no_deadline_moves_nothing(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_DEADLINE_RC="2")
    assert proc.returncode == 1
    assert lines == ["py deadline --budget 6000"]


def test_glue_a_stop_signal_is_forwarded_to_the_running_step(tmp_path: Path) -> None:
    import signal
    import time

    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    _glue(tmp_path, "--check-settings")  # builds the fake bin and tree
    log = tmp_path / "log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("DEPLOY_", "JARVISE_DEPLOY"))}
    env.update(
        PATH=f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        REAL_PY=sys.executable,
        FAKE_LOG=str(log),
        FAKE_STATE=str(tmp_path / "state"),
        FAKE_SPAN_HOLD="1",
    )
    log.unlink(missing_ok=True)
    proc = subprocess.Popen(
        [bash, str(tmp_path / "work" / "infra" / "deploy" / "deploy-run.sh"), SHA],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    end = time.monotonic() + 15
    while not (log.exists() and "py span" in log.read_text("utf-8")):
        assert time.monotonic() < end, "the span never started"
        time.sleep(0.05)
    time.sleep(0.2)
    proc.send_signal(signal.SIGTERM)
    _, err = proc.communicate(timeout=15)
    lines = log.read_text("utf-8").splitlines()
    assert proc.returncode == 143, err
    assert "py span got TERM" in lines  # the step saw the signal (and would restore)
    assert "py apply" not in lines
    assert "stopped by a signal" in err


def test_glue_a_failed_final_check_is_red(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_VERIFY_RC="1")
    assert proc.returncode == 1
    assert lines[-1].startswith("py verify")


@pytest.mark.parametrize("apply_rc", ["1", "2"])
def test_glue_the_final_check_runs_after_a_failed_hermes_step(tmp_path: Path, apply_rc: str) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_APPLY_RC=apply_rc, FAKE_VERIFY_RC="1")
    assert proc.returncode == int(apply_rc)  # the Hermes result is kept
    assert lines[-1].endswith("--expect paper")  # jobs/web still checked; no Hermes snapshot expected


def test_glue_the_build_timeout_is_capped_to_the_deadline(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_BUILD_S="321")
    assert proc.returncode == 0, proc.stderr
    assert "timeout 321" in lines and "timeout 900" not in lines


def test_glue_no_time_left_for_the_build_refuses_before_any_stop(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, SHA, FAKE_LEFT_RC="1")
    assert proc.returncode == 2 and "deadline" in proc.stderr
    assert not any(ln.startswith(("timeout", "docker", "py span", "py apply")) for ln in lines)


def test_glue_the_build_is_force_killed_shortly_after_its_timeout(tmp_path: Path) -> None:
    proc, _ = _glue(tmp_path, SHA, FAKE_BUILD="hermes")
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "log.kill-after").read_text("utf-8").strip() == "10"


def test_empty_build_lists_do_not_trip_set_u_on_old_bash() -> None:
    """bash 3.2 (macOS) fails on an empty array in "${a[@]}" under set -u; the lists that can be empty use the guarded form."""
    src = (ROOT / "infra" / "deploy" / "deploy-run.sh").read_text("utf-8")
    assert 'hermes_build[@]+"${hermes_build[@]}"' in src
    assert 'paper_services[@]+"${paper_services[@]}"' in src


def test_glue_nothing_to_build_skips_the_build(tmp_path: Path) -> None:
    proc, lines = _glue(tmp_path, "--hermes-only", FAKE_APPLY_RC="1")
    assert proc.returncode == 1
    assert not any(ln.startswith("timeout") for ln in lines)


@pytest.mark.parametrize(
    "args", [(), ("abc",), (SHA, SHA), (SHA.upper(),), ("--check-settings", "x"), ("--hermes-only", "x")]
)
def test_glue_usage_is_exit_2(tmp_path: Path, args: tuple[str, ...]) -> None:
    proc, lines = _glue(tmp_path, *args)
    assert proc.returncode == 2
    assert lines == []


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DEPLOY_BUDGET_S", "0"),
        ("DEPLOY_BUDGET_S", "6601"),
        ("DEPLOY_BUDGET_S", ""),
        ("DEPLOY_HERMES_SETTLE_S", "601"),
        ("DEPLOY_HERMES_SETTLE_S", "$(id)"),
        ("DEPLOY_HERMES_RENDER_CONFIG", "always"),
        ("DEPLOY_HERMES_RENDER_CONFIG", ""),
    ],
)
def test_invalid_setting_exits_3_and_names_it(tmp_path: Path, name: str, value: str) -> None:
    proc, lines = _glue(tmp_path, "--check-settings", **{name: value})
    assert proc.returncode == 3
    assert name in proc.stderr
    assert lines == []
    if len(value) > 1:
        assert value not in proc.stderr.replace(name, "")


def test_settings_are_never_read_from_dotenv(tmp_path: Path) -> None:
    work = _tree(tmp_path)
    (work / ".env").write_text("SECRET_TOKEN=hunter2\nDEPLOY_HERMES_SETTLE_S=9999\n", encoding="utf-8")
    proc, _ = _glue(tmp_path, "--check-settings")
    assert proc.returncode == 0 and "hunter2" not in proc.stdout + proc.stderr
    assert "awk" not in RUN.read_text("utf-8") and "env_get" not in RUN.read_text("utf-8")


def test_hermes_redeploy_takes_the_lock_then_runs_stage_2_hermes_only(tmp_path: Path) -> None:
    text = HELPER.read_text("utf-8")
    assert (
        'exec python3 "$here/deploy_lock.py" exec --file /var/lock/jarvise-deploy.lock --wait 600 -- \\\n'
        '  bash "$here/deploy-run.sh" --hermes-only'
    ) in text
    assert "JARVISE_DEPLOY_LOCK_FILE" not in text and "DEPLOY_HERMES_STATE_DIR" not in text
    proc, lines = _glue(tmp_path, "extra", script="hermes-redeploy.sh")
    assert proc.returncode == 2 and lines == []


def _code(path: Path) -> str:
    return "\n".join(
        line for line in path.read_text("utf-8").splitlines() if not line.lstrip().startswith("#")
    )


def test_scripts_do_not_call_destructive_actions() -> None:
    for path in (
        HELPER,
        DEPLOY,
        RUN,
        ROOT / "infra" / "deploy" / "hermes_deploy.py",
        ROOT / "infra" / "deploy" / "paper_deploy.py",
    ):
        code = _code(path)
        for bad in (" down", "--volumes", "prune", "--no-cache", "docker exec", "--pull"):
            assert bad not in code, (path.name, bad)
        assert not re.search(r"\bup\b[^\n]*\s-v\b", code), path.name


def test_launcher_is_two_stages_and_stage_2_runs_the_hermes_step_last() -> None:
    stage1 = DEPLOY.read_text("utf-8")
    assert stage1.rstrip().endswith('exec bash infra/deploy/deploy-run.sh "$deploy_sha"')
    for gone in (
        "env_get",
        "awk",
        "compose_guard.py",
        "paper_deploy.py",
        "hermes_deploy.py",
        "docker compose",
    ):
        assert gone not in stage1, gone
    text = RUN.read_text("utf-8")
    assert text.count('compose_guard.py" freeze') == 1
    freeze = text.index('compose_guard.py" freeze')
    build = text.index('"${COMPOSE[@]}" build')
    span = text.index('python3 "$deploy/paper_deploy.py" span')
    apply_at = text.index('python3 "$deploy/hermes_deploy.py" apply')
    assert freeze < text.index('hermes_deploy.py" prepare') < build < span < apply_at
    assert text.count('"${COMPOSE[@]}" build') == 1
    assert "/opt/jarvise" not in text
    for path in (DEPLOY, RUN, HELPER):
        assert "--profile" not in path.read_text("utf-8"), path.name
    workflow = WORKFLOW.read_text("utf-8")
    assert "--profile" not in workflow
    assert "cancel-in-progress: false" in workflow


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bit")
def test_helpers_are_executable() -> None:
    for name in (
        "hermes-redeploy.sh",
        "deploy-run.sh",
        "hermes_deploy.py",
        "compose_guard.py",
        "paper_deploy.py",
        "deploy_lock.py",
        "deploy_containers.py",
    ):
        assert os.access(ROOT / "infra" / "deploy" / name, os.X_OK), name
