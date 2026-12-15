"""Guard option 1 over the frozen effective config, and the frozen-input plumbing."""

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

import compose_guard as guard  # noqa: E402

DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
RUN = ROOT / "infra" / "deploy" / "deploy-run.sh"
GUARD = ROOT / "infra" / "deploy" / "compose_guard.py"
FIXTURE = json.loads(
    (ROOT / "tests" / "fixtures" / "deploy" / "vps-compose-2026-12-14.json").read_text("utf-8")
)
STRICT = ("JARVISE_LIVE_TRADING", "JARVISE_ASSIST_REDUCE", "JARVISE_ASSIST_CANCEL_OWNER")
AE = "JARVISE_ASSIST_EXECUTE"


def _cfg(jobs: dict[str, str] | None = None, web: dict[str, str] | None = None) -> dict:
    """The real fixture's services with synthetic values injected on real environment keys."""
    services = {}
    for name, svc in FIXTURE["compose_config_redacted"]["services"].items():
        env = {k: "" for k in svc["environment_keys"]}
        services[name] = {k: v for k, v in svc.items() if k not in ("environment_keys", "volume_targets")}
        services[name]["environment"] = env
    services["jobs"]["environment"].update(jobs or {})
    services["web"]["environment"].update(web or {})
    return {"name": "jarvise", "services": services}


def _base(jobs: str | None = "off", web: str | None = "off") -> dict[str, str | None]:
    return {"jobs": jobs, "web": web}


def test_fixture_jobs_carries_every_guarded_flag() -> None:
    keys = FIXTURE["compose_config_redacted"]["services"]["jobs"]["environment_keys"]
    for name in (*STRICT, "JARVISE_QUICK_EXECUTE", AE):
        assert name in keys, name


@pytest.mark.parametrize("value", ["", "0", "off", "false", "no", "OFF", " False "])
@pytest.mark.parametrize("name", STRICT)
def test_strict_flags_allow_only_off_values(name: str, value: str) -> None:
    assert guard.refused_flags(_cfg({name: value}, {name: value}), _base()) == []


@pytest.mark.parametrize("value", ["'off'", '"no"', '"true"'])
@pytest.mark.parametrize("name", (*STRICT, "JARVISE_QUICK_EXECUTE"))
def test_quotes_are_part_of_the_value_as_in_the_app(name: str, value: str) -> None:
    # The app reads (v or "").strip().lower(): a quoted word is not the word. The
    # guard reads it the same way and refuses what it does not know (fail closed).
    assert guard.refused_flags(_cfg({name: value}), _base()) == [name]


def test_the_guard_parse_is_the_apps_parse() -> None:
    for raw in ("  LIVE ", "Off", "", None, "'live'"):
        assert guard.norm(raw) == (raw or "").strip().lower()
    src = (ROOT / "src" / "jarvise_assist" / "execute.py").read_text("utf-8")
    assert 'raw = (os.environ.get("JARVISE_ASSIST_EXECUTE") or "off").strip().lower()' in src
    assert 'if raw in {"testnet", "live"}:' in src


@pytest.mark.parametrize("value", ["1", "true", "on", "yes", "live", "dryrun"])
@pytest.mark.parametrize("name", STRICT)
@pytest.mark.parametrize("where", ["jobs", "web"])
def test_strict_flags_refuse_every_other_value_on_jobs_or_web(name: str, value: str, where: str) -> None:
    cfg = _cfg({name: value}) if where == "jobs" else _cfg(web={name: value})
    assert guard.refused_flags(cfg, _base()) == [name]


@pytest.mark.parametrize(
    ("value", "ok"), [("", True), ("off", True), ("dryrun", True), ("live", False), ("1", False)]
)
def test_quick_execute_allows_off_and_dryrun_only(value: str, ok: bool) -> None:
    refused = guard.refused_flags(_cfg({"JARVISE_QUICK_EXECUTE": value}), _base())
    assert (refused == []) is ok


def test_absent_flags_count_as_off() -> None:
    cfg = {"services": {"jobs": {"environment": {}}, "web": {"environment": []}}}
    assert guard.refused_flags(cfg, _base()) == []
    assert guard.refused_flags(cfg, _base("live", "live")) == [AE]  # live -> off by omission


@pytest.mark.parametrize(
    ("running", "configured", "ok"),
    [
        ("live", "live", True),
        ("testnet", "testnet", True),
        ("live", " Live ", True),
        ("off", "", True),
        ("off", "0", True),
        ("off", "OFF", True),
        ("off", "dryrun", True),  # the app runs dryrun as off: no change
        ("live", "off", False),  # Q1: live -> off is refused too
        ("live", "", False),
        ("live", "dryrun", False),
        ("off", "live", False),
        ("off", "testnet", False),
        ("testnet", "live", False),
        ("live", "testnet", False),
        ("off", "turbo", False),  # unknown wanted word: fail closed
        ("off", "'off'", False),  # quoted: unknown to the app
        ("live", '"live"', False),
        ("unknown", "off", False),  # unknown running word (capture_baseline): never equal
        ("unknown", "turbo", False),
        (None, "", True),  # no live container: only off
        (None, "dryrun", True),
        (None, "live", False),
        (None, "testnet", False),
    ],
)
def test_assist_execute_refuses_any_change(running: str | None, configured: str, ok: bool) -> None:
    refused = guard.refused_flags(_cfg({AE: configured}, {AE: configured}), _base(running, running))
    assert (refused == []) is ok, refused


def test_assist_execute_is_judged_per_writer() -> None:
    cfg = _cfg({AE: "live"}, {AE: "live"})
    assert guard.refused_flags(cfg, _base("live", "off")) == [AE]


def test_missing_writer_service_is_an_error() -> None:
    with pytest.raises(guard.GuardError):
        guard.refused_flags({"services": {"jobs": {}}}, _base())


# --- baseline: the one running non-one-off container -------------------------


class Docker:
    def __init__(self, rows: list[tuple[str, str, str, bool]], env: dict[str, list[str]]) -> None:
        self.rows = rows  # (id, service, state, oneoff)
        self.env = env
        self.calls: list[list[str]] = []
        self.inspect_rc = 0
        self.ps_rc = 0

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        if cmd[:2] == ["docker", "ps"] and self.ps_rc:
            return subprocess.CompletedProcess(cmd, self.ps_rc, "", "")
        if cmd[:2] == ["docker", "ps"]:
            lines = [
                json.dumps(
                    {
                        "ID": cid,
                        "State": state,
                        "Labels": f"com.docker.compose.project=jarvise,com.docker.compose.service={svc},"
                        f"com.docker.compose.oneoff={'True' if oneoff else 'False'}",
                    }
                )
                for cid, svc, state, oneoff in self.rows
            ]
            return subprocess.CompletedProcess(cmd, 0, "\n".join(lines), "")
        if cmd[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(
                cmd, self.inspect_rc, json.dumps(self.env.get(cmd[-1], [])), ""
            )
        return subprocess.CompletedProcess(cmd, 97, "", "")


def _fixture_rows() -> list[tuple[str, str, str, bool]]:
    return [(r["ID"], r["Service"], r["State"], False) for r in FIXTURE["ps"]]


def test_baseline_from_the_real_ps_rows() -> None:
    rows = _fixture_rows()
    ids = {svc: cid for cid, svc, _, _ in rows}
    docker = Docker(rows, {ids["jobs"]: [f"{AE}=live", "OTHER=x"], ids["web"]: ["PATH=/bin"]})
    assert guard.capture_baseline(docker) == {"jobs": "live", "web": "off"}


@pytest.mark.parametrize(
    ("rows", "expect"),
    [
        ([("a", "jobs", "exited", False), ("b", "jobs", "running", False)], "live"),  # exited decoy first
        ([("o", "jobs", "running", True), ("b", "jobs", "running", False)], "live"),  # one-off decoy
        ([("a", "jobs", "exited", False)], None),  # stopped writer: no baseline
        ([("o", "jobs", "running", True)], None),
        ([("a", "jobs", "restarting", False)], "off"),  # still the live writer (dryrun runs as off)
        ([("a", "jobs", "paused", False)], "off"),
        ([("q", "jobs", "running", False)], "unknown"),  # quoted running value: the app runs it as off
    ],
)
def test_baseline_ignores_decoys(rows, expect) -> None:
    env = {"a": [f"{AE}=dryrun"], "b": [f"{AE}=live"], "o": [f"{AE}=live"], "q": [f'{AE}="live"']}
    assert guard.capture_baseline(Docker(rows, env))["jobs"] == expect


@pytest.mark.parametrize(
    "rows",
    [
        [("a", "jobs", "running", False), ("b", "jobs", "running", False)],
        [("a", "jobs", "running", False), ("b", "jobs", "paused", False)],
        [("a", "jobs", "restarting", False), ("b", "jobs", "running", False)],
    ],
)
def test_several_live_writers_are_ambiguous_and_refused(rows) -> None:
    # Gate MED-3 repro: two running rows gave baseline None, so a wanted "off" passed
    # although the running mode was unknown (a live -> off change when one was live).
    docker = Docker(rows, {"a": [f"{AE}=live"], "b": [f"{AE}=live"]})
    with pytest.raises(guard.GuardError, match="ambiguous"):
        guard.refused_flags(_cfg({AE: "off"}, {AE: "off"}), guard.capture_baseline(docker))


def test_baseline_docker_ps_failure_fails_closed() -> None:
    # Mutant G9: a 'docker ps' failure must not become an empty baseline (= only off allowed).
    docker = Docker([("b", "jobs", "running", False)], {"b": [f"{AE}=live"]})
    docker.ps_rc = 1
    with pytest.raises(guard.GuardError):
        guard.capture_baseline(docker)


def test_a_baseline_without_a_writer_is_an_error() -> None:
    with pytest.raises(guard.GuardError):
        guard.refused_flags(_cfg(), {"jobs": "off"})


def test_compose_config_parse_fails_closed() -> None:
    # Mutants G11 (no services accepted) and G13 (non-JSON accepted).
    for text in ("not json", "[]", "{}", '{"services": []}', '{"name": "jarvise"}'):
        with pytest.raises(guard.GuardError):
            guard._parse(text)
    assert guard._parse('{"services": {}}') == {"services": {}}


def test_compose_config_exit_code_fails_closed() -> None:
    # Mutant G12: a failed 'docker compose config' must not be parsed.
    def runner(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, json.dumps(_cfg()), "")

    with pytest.raises(guard.GuardError, match="config failed"):
        guard._config(["docker", "compose"], runner)
    with pytest.raises(guard.GuardError):
        guard.live_config([], runner)


def test_baseline_inspect_error_fails_closed() -> None:
    docker = Docker([("b", "jobs", "running", False)], {"b": []})
    docker.inspect_rc = 1
    with pytest.raises(guard.GuardError):
        guard.capture_baseline(docker)


# --- frozen inputs ------------------------------------------------------------


class ComposeConfig:
    """A STUB of 'docker compose ... config': repo args return self.repo, frozen args read the file.

    'config --hash *' is faked as a sha256 of each service's JSON. This proves only
    the guard's comparison and fail-closed logic; it is NOT evidence of how real
    Compose hashes (that needs a read-only run on the VPS, see the runbook).
    """

    def __init__(self, repo: dict, mangle=None, hash_mangle=None) -> None:
        self.repo = repo
        self.mangle = mangle
        self.hash_mangle = hash_mangle
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        import hashlib

        self.calls.append(cmd)
        files = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-f"]
        repo = files == ["docker-compose.yml", "docker-compose.prod.yml"]
        if repo:
            assert cmd[cmd.index("--env-file") + 1] == ".env"
            data = self.repo
        else:
            data = json.loads(Path(files[0]).read_text("utf-8"))
            if self.mangle:
                data = self.mangle(data)
        if cmd[-3:] == ["config", "--hash", "*"]:
            hashes = {
                s: hashlib.sha256(json.dumps(v, sort_keys=True).encode()).hexdigest()
                for s, v in data["services"].items()
            }
            if self.hash_mangle and not repo:
                hashes = self.hash_mangle(hashes)
            return subprocess.CompletedProcess(cmd, 0, "".join(f"{s} {h}\n" for s, h in hashes.items()), "")
        assert cmd[-3:] == ["config", "--format", "json"], cmd
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")


def test_freeze_writes_a_private_file_that_round_trips(tmp_path: Path) -> None:
    cfg = _cfg({AE: "live"})
    runner = ComposeConfig(cfg)
    out = tmp_path / "paper.json"
    assert guard.freeze(out, [], runner) == cfg
    assert out.stat().st_mode & 0o777 == 0o600
    assert guard.load_frozen(out) == cfg
    roundtrip = runner.calls[1]
    assert roundtrip[roundtrip.index("-f") + 1] == str(out)
    assert roundtrip[roundtrip.index("--env-file") + 1] == str(tmp_path / "empty.env")
    assert "docker-compose.yml" not in roundtrip


def test_freeze_refuses_a_config_that_does_not_round_trip(tmp_path: Path) -> None:
    def interpolate_again(data: dict) -> dict:
        data["services"]["jobs"]["environment"]["N8N_PASSWORD"] = "re-interpolated"
        return data

    with pytest.raises(guard.GuardError, match="round-trip"):
        guard.freeze(tmp_path / "paper.json", [], ComposeConfig(_cfg(), interpolate_again))


def test_freeze_compares_composes_own_hash_per_service(tmp_path: Path) -> None:
    runner = ComposeConfig(_cfg())
    guard.freeze(tmp_path / "a.json", ["hermes"], runner)
    hashes = [c for c in runner.calls if c[-3:] == ["config", "--hash", "*"]]
    assert len(hashes) == 2
    assert hashes[0][hashes[0].index("--env-file") + 1] == ".env" and "--profile" in hashes[0]
    assert hashes[1][hashes[1].index("-f") + 1] == str(tmp_path / "a.json") and "--profile" in hashes[1]


@pytest.mark.parametrize(
    ("mangle", "why"),
    [
        (lambda h: {**h, "jobs": "0" * 64}, "hashes differently for: jobs"),
        (lambda h: {k: v for k, v in h.items() if k != "web"}, "exactly the frozen services"),
        (lambda h: {**h, "ghost": "1" * 64}, "exactly the frozen services"),
    ],
)
def test_freeze_refuses_a_hash_mismatch(tmp_path: Path, mangle, why: str) -> None:
    with pytest.raises(guard.GuardError, match=why):
        guard.freeze(tmp_path / "a.json", [], ComposeConfig(_cfg(), hash_mangle=mangle))


@pytest.mark.parametrize("out", ["jobs\n", "jobs a b\n", "jobs a\njobs a\n"])
def test_hash_output_must_be_service_hash_lines(out: str) -> None:
    def runner(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 0, out, "")

    with pytest.raises(guard.GuardError):
        guard.config_hashes(["docker", "compose"], runner)

    def failing(cmd, timeout):
        return subprocess.CompletedProcess(cmd, 1, "jobs a\n", "")

    with pytest.raises(guard.GuardError, match="--hash failed"):
        guard.config_hashes(["docker", "compose"], failing)


def test_freeze_never_overwrites(tmp_path: Path) -> None:
    out = tmp_path / "paper.json"
    out.write_text("{}", encoding="utf-8")
    with pytest.raises(FileExistsError):
        guard.freeze(out, [], ComposeConfig(_cfg()))


def test_guard_reads_the_frozen_file_not_a_later_edit(tmp_path: Path) -> None:
    runner = ComposeConfig(_cfg())
    out = tmp_path / "paper.json"
    guard.freeze(out, [], runner)
    runner.repo = _cfg({"JARVISE_LIVE_TRADING": "true"})  # owner edit after the freeze
    assert guard.refused_flags(guard.load_frozen(out), _base()) == []
    assert len(runner.calls) == 4  # config, round-trip, two hashes: nothing after the freeze


def test_paper_services_from_the_real_config() -> None:
    assert sorted(guard.paper_services(_cfg())) == sorted(FIXTURE["services_default_no_profile"])


def test_private_dir_refuses_shared_or_symlinked_roots(tmp_path: Path) -> None:
    ok = guard.private_dir(tmp_path / "root")
    assert ok.stat().st_mode & 0o777 == 0o700
    run = guard.mkrun(ok)
    assert run.parent == ok and run.name.startswith("run.")
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)
    with pytest.raises(guard.GuardError):
        guard.private_dir(shared)
    link = tmp_path / "link"
    link.symlink_to(ok)
    with pytest.raises(guard.GuardError):
        guard.private_dir(link)


def _cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVISE_")}
    return subprocess.run(
        [sys.executable, str(GUARD), *args], capture_output=True, text=True, timeout=20, env=env
    )


def test_cli_prints_names_only_never_values(tmp_path: Path) -> None:
    secret = "sup3r-secret-value"
    cfg = tmp_path / "cfg.json"
    cfg.write_text(
        json.dumps(_cfg({"JARVISE_LIVE_TRADING": secret, AE: "live", "OTHER_TOKEN": secret})), "utf-8"
    )
    base = tmp_path / "base.json"
    base.write_text(json.dumps(_base("off", "off")), "utf-8")
    proc = _cli(tmp_path, "live-flags", "--config-file", str(cfg), "--baseline-file", str(base))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == [AE, "JARVISE_LIVE_TRADING"]
    assert secret not in proc.stdout + proc.stderr


def test_cli_fails_closed_on_an_unreadable_config(tmp_path: Path) -> None:
    bad = tmp_path / "cfg.json"
    bad.write_text("not json", encoding="utf-8")
    base = tmp_path / "base.json"
    base.write_text("{}", "utf-8")
    proc = _cli(tmp_path, "live-flags", "--config-file", str(bad), "--baseline-file", str(base))
    assert proc.returncode == 2
    assert proc.stdout == ""


# --- vps-deploy.sh plumbing ---------------------------------------------------


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash not installed")
    return bash


def _block(name: str) -> str:
    match = re.search(rf"# >>> {name}\n(.*?)# <<< {name}\n", RUN.read_text("utf-8"), re.S)
    assert match is not None, name
    return match.group(1)


def test_check_live_flags_refuses_by_name_against_the_frozen_file(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "paper.json").write_text(json.dumps(_cfg({"JARVISE_LIVE_TRADING": "tRuE-7731"})), "utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")  # no containers
    (bindir / "docker").chmod(0o755)
    script = (
        'set -euo pipefail\ndie() { echo "::error::$1" >&2; exit 2; }\n'
        + _block("live-flags")
        + "\ncheck_live_flags\n"
    )
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "run_dir": str(run_dir)}
    proc = subprocess.run(
        [_bash(), "-c", f'config="{run_dir}/paper.json"\n' + script],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "JARVISE_LIVE_TRADING" in proc.stderr
    assert "7731" not in proc.stdout + proc.stderr


def test_stage_2_freezes_once_and_uses_only_the_frozen_file() -> None:
    text = RUN.read_text(encoding="utf-8")
    freeze = text.index('compose_guard.py" freeze --out "$config"')
    assert text.index('compose_guard.py" mkrun') < freeze
    assert freeze < text.index("\ncheck_live_flags\n") < text.index('"${COMPOSE[@]}" build')
    assert (
        'COMPOSE=(docker compose --project-name jarvise --project-directory "$PWD" --env-file "$run_dir/empty.env"'
        ' -f "$config")'
    ) in text
    assert '--config-file "$config"' in text.split('paper_deploy.py" span', 1)[1]
    assert not re.search(r"^\s*docker compose -f", text, re.M)
    assert 'export COMPOSE_PROFILES=""' in text
    assert "COMPOSE_ENV_FILES" in text
    assert "deploy-window.sh" not in text
    assert re.search(r'^"[$][{]COMPOSE\[@\]}" up', text, re.M) is None
    assert '--services "${paper_services[@]}"' in text
    assert "env_get" not in text + DEPLOY.read_text(encoding="utf-8")
    assert "JARVISE_UID" not in text  # ids come from the frozen config (compose_guard.owners)


def _svc_cfg() -> dict:
    cfg = _cfg()
    cfg["services"]["jobs"]["build"] = {
        "context": "/opt/jarvise",
        "args": {"JARVISE_UID": "1001", "JARVISE_GID": "1002"},
    }
    cfg["services"]["hermes"]["build"] = {
        "context": "/opt/jarvise",
        "args": {"HERMES_UID": "10001", "HERMES_GID": "10002"},
    }
    cfg["services"]["n8n"]["environment"]["N8N_BASIC_AUTH_PASSWORD"] = "s3cret-pw"
    cfg["services"]["web"]["ports"] = [
        {"mode": "ingress", "host_ip": "100.64.0.9", "target": 8080, "published": "8080", "protocol": "tcp"}
    ]
    return cfg


def test_owners_come_from_the_frozen_build_args() -> None:
    assert guard.owners(_svc_cfg()) == (1001, 1002, 10001, 10002)
    assert guard.owners({"services": {}}) == (1000, 1000, 10000, 10000)
    bad = _svc_cfg()
    bad["services"]["jobs"]["build"]["args"]["JARVISE_UID"] = "1000; rm -rf /"
    with pytest.raises(guard.GuardError):
        guard.owners(bad)


def test_preflight_gives_the_healthz_url_and_refuses_unsafe_inputs() -> None:
    cfg = _svc_cfg()
    assert guard.preflight(cfg) == "http://100.64.0.9:8080/healthz"
    for pw in ("", "change-me"):
        bad = _svc_cfg()
        bad["services"]["n8n"]["environment"]["N8N_BASIC_AUTH_PASSWORD"] = pw
        with pytest.raises(guard.GuardError, match="N8N_BASIC_AUTH_PASSWORD"):
            guard.preflight(bad)
    for host in ("", "0.0.0.0"):
        bad = _svc_cfg()
        bad["services"]["web"]["ports"][0]["host_ip"] = host
        with pytest.raises(guard.GuardError, match="TAILSCALE_IP"):
            guard.preflight(bad)
    try:
        guard.preflight(_svc_cfg() | {"services": {**cfg["services"], "n8n": {"environment": {}}}})
    except guard.GuardError as exc:
        assert "s3cret" not in str(exc)


def test_build_services_builds_a_shared_image_once() -> None:
    cfg = _svc_cfg()
    worker = {"context": "/opt/jarvise", "dockerfile": "Dockerfile.worker"}
    for svc in ("jobs", "hermes-firecrawl-proxy", "jarvise-context-mcp"):
        cfg["services"][svc]["build"] = dict(worker)
    cfg["services"]["web"]["build"] = {"context": "/opt/jarvise/web"}
    got = guard.build_services(
        cfg, ["jobs", "web", "redis", "hermes-firecrawl-proxy", "jarvise-context-mcp", "hermes"]
    )
    assert got == ["jobs", "web", "hermes"]
    cfg["services"]["hermes-firecrawl-proxy"]["build"] = {**worker, "target": "other"}  # differs: built too
    assert "hermes-firecrawl-proxy" in guard.build_services(cfg, ["jobs", "hermes-firecrawl-proxy"])
    with pytest.raises(guard.GuardError):
        guard.build_services(cfg, ["nope"])


def test_mkrun_clear_stale_removes_left_over_run_dirs(tmp_path: Path) -> None:
    root = guard.private_dir(tmp_path / "root")
    stale = root / "run.old"
    stale.mkdir()
    (stale / "config.json").write_text("{}", "utf-8")
    keep = root / "gateway-bak"
    keep.mkdir()
    assert guard.mkrun(root).parent == root and stale.exists()
    fresh = guard.mkrun(root, clear_stale=True)
    assert not stale.exists() and keep.exists() and fresh.exists()
