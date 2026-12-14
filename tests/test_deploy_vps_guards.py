"""vps-deploy.sh guards: host lock, effective-config live flags, checked writer stop."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
GUARD = ROOT / "infra" / "deploy" / "compose_guard.py"
FLAGS = (
    "JARVISE_LIVE_TRADING",
    "JARVISE_QUICK_EXECUTE",
    "JARVISE_ASSIST_EXECUTE",
    "JARVISE_ASSIST_REDUCE",
    "JARVISE_ASSIST_CANCEL_OWNER",
)


def _load_guard():
    spec = importlib.util.spec_from_file_location("compose_guard", GUARD)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["compose_guard"] = module
    spec.loader.exec_module(module)
    return module


guard = _load_guard()


def _block(name: str) -> str:
    text = DEPLOY.read_text(encoding="utf-8")
    match = re.search(rf"# >>> {name}\n(.*?)# <<< {name}\n", text, re.S)
    assert match is not None, name
    return match.group(1)


def _bash() -> str:
    bash = shutil.which("bash")
    if sys.platform == "win32" or bash is None:
        pytest.skip("POSIX bash")
    return bash


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in FLAGS}


def _cfg(jobs: dict[str, str] | None = None, web: dict[str, str] | None = None) -> dict:
    return {
        "services": {
            "jobs": {"environment": jobs or {}},
            "web": {"environment": web or {}},
            "hermes": {"profiles": ["hermes"], "environment": {}},
        }
    }


def _refused(cfg: dict, running: dict[str, dict[str, str]] | None = None) -> list[str]:
    return guard.refused_flags(cfg, running or {})


# --- the policy over the effective jobs/web environment ---------------------


@pytest.mark.parametrize("value", ["", "0", "off", "false", "no", "OFF", " 'False' ", '"no"'])
@pytest.mark.parametrize(
    "name", ["JARVISE_LIVE_TRADING", "JARVISE_ASSIST_REDUCE", "JARVISE_ASSIST_CANCEL_OWNER"]
)
def test_strict_flags_allow_only_off_values(name: str, value: str) -> None:
    assert _refused(_cfg({name: value}, {name: value})) == []


@pytest.mark.parametrize("value", ["true", "1", "on", "Yes", "live", "dryrun", "testnet", "x"])
@pytest.mark.parametrize(
    "name", ["JARVISE_LIVE_TRADING", "JARVISE_ASSIST_REDUCE", "JARVISE_ASSIST_CANCEL_OWNER"]
)
def test_strict_flags_refuse_every_other_value_on_jobs_or_web(name: str, value: str) -> None:
    assert _refused(_cfg({name: value})) == [name]
    assert _refused(_cfg(web={name: value})) == [name]


@pytest.mark.parametrize("value", ["", "off", "false", "dryrun", "DryRun", "'dryrun'"])
def test_quick_execute_allows_off_and_dryrun(value: str) -> None:
    assert _refused(_cfg({"JARVISE_QUICK_EXECUTE": value})) == []


@pytest.mark.parametrize("value", ["on", "true", "live", "1", "yes"])
def test_quick_execute_refuses_other_on_values(value: str) -> None:
    assert _refused(_cfg({"JARVISE_QUICK_EXECUTE": value})) == ["JARVISE_QUICK_EXECUTE"]


def test_assist_execute_may_keep_the_running_value_even_live() -> None:
    running = {"jobs": {"JARVISE_ASSIST_EXECUTE": "live"}, "web": {"JARVISE_ASSIST_EXECUTE": "live"}}
    cfg = _cfg({"JARVISE_ASSIST_EXECUTE": "live"}, {"JARVISE_ASSIST_EXECUTE": "LIVE"})
    assert _refused(cfg, running) == []


def test_assist_execute_change_from_the_running_value_is_refused() -> None:
    running = {"jobs": {"JARVISE_ASSIST_EXECUTE": "off"}, "web": {"JARVISE_ASSIST_EXECUTE": "live"}}
    cfg = _cfg({"JARVISE_ASSIST_EXECUTE": "live"}, {"JARVISE_ASSIST_EXECUTE": "live"})
    assert _refused(cfg, running) == ["JARVISE_ASSIST_EXECUTE"]
    cfg = _cfg({"JARVISE_ASSIST_EXECUTE": "dryrun"}, {"JARVISE_ASSIST_EXECUTE": "live"})
    assert _refused(cfg, running) == ["JARVISE_ASSIST_EXECUTE"]


def test_assist_execute_new_live_without_a_running_container_is_refused() -> None:
    cfg = _cfg({"JARVISE_ASSIST_EXECUTE": "live"})
    assert _refused(cfg, {}) == ["JARVISE_ASSIST_EXECUTE"]


@pytest.mark.parametrize("value", ["off", "", "false"])
def test_assist_execute_off_is_always_allowed(value: str) -> None:
    running = {"jobs": {"JARVISE_ASSIST_EXECUTE": "live"}}
    assert _refused(_cfg({"JARVISE_ASSIST_EXECUTE": value}), running) == []


def test_refuse_live_policy_is_a_one_constant_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "ASSIST_EXECUTE_POLICY", "refuse_live")
    running = {"jobs": {"JARVISE_ASSIST_EXECUTE": "live"}}
    assert _refused(_cfg({"JARVISE_ASSIST_EXECUTE": "live"}), running) == ["JARVISE_ASSIST_EXECUTE"]
    assert _refused(_cfg({"JARVISE_ASSIST_EXECUTE": "dryrun"}), running) == []


def test_environment_as_a_list_and_missing_services_are_handled() -> None:
    cfg = {
        "services": {
            "jobs": {"environment": ["JARVISE_LIVE_TRADING=true", "X"]},
            "web": {},
        }
    }
    assert _refused(cfg) == ["JARVISE_LIVE_TRADING"]
    with pytest.raises(guard.GuardError):
        _refused({"services": {"jobs": {}}})


def test_paper_services_are_the_ones_without_a_profile() -> None:
    cfg = _cfg()
    cfg["services"]["db"] = {"profiles": []}
    assert guard.paper_services(cfg) == ["jobs", "web", "db"]


def test_extra_hash_changes_with_the_network_and_volume_definition() -> None:
    def cfg(driver: str, subnet: str) -> dict:
        return {
            "services": {
                "hermes": {
                    "networks": {"internal": None},
                    "volumes": [{"type": "volume", "source": "state"}, {"type": "bind", "source": "/x"}],
                }
            },
            "networks": {"internal": {"driver": driver, "ipam": {"subnet": subnet}}},
            "volumes": {"state": {"driver": "local"}},
        }

    base = guard.extra_hash(cfg("bridge", "10.0.0.0/24"), "hermes")
    assert base == guard.extra_hash(cfg("bridge", "10.0.0.0/24"), "hermes")
    assert base != guard.extra_hash(cfg("bridge", "10.0.1.0/24"), "hermes")
    assert base != guard.extra_hash(cfg("overlay", "10.0.0.0/24"), "hermes")


def _run_guard(tmp_path: Path, *args: str, cfg: dict | None = None, running: dict | None = None):
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg if cfg is not None else _cfg()), encoding="utf-8")
    cmd = [sys.executable, str(GUARD), *args, "--config-file", str(config)]
    if running is not None:
        file = tmp_path / "running.json"
        file.write_text(json.dumps(running), encoding="utf-8")
        cmd += ["--running-file", file.as_posix()]
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)


def test_cli_prints_names_only_never_values(tmp_path: Path) -> None:
    secret = "sup3r-secret-value"
    cfg = _cfg({"JARVISE_LIVE_TRADING": secret, "OTHER_TOKEN": secret})
    proc = _run_guard(tmp_path, "live-flags", cfg=cfg, running={})
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["JARVISE_LIVE_TRADING"]
    assert secret not in proc.stdout + proc.stderr


def test_cli_fails_closed_on_an_unreadable_config(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text("not json", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            str(GUARD),
            "live-flags",
            "--config-file",
            str(config),
            "--running-file",
            str(config),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""


# --- check_live_flags in vps-deploy.sh, against a fake docker ---------------

FAKE_COMPOSE = r"""#!/bin/bash
state="${FAKE_STATE:?}"
args=" $* "
case "$args" in
  *" config --format json "*) cat "$state/config.json"; exit "$(cat "$state/config.rc" 2>/dev/null || echo 0)" ;;
  *" ps -a -q "*) svc="${@: -1}"; [[ -f "$state/env-$svc.json" ]] && echo "id-$svc"; exit 0 ;;
  " inspect "*) id="${@: -1}"; cat "$state/env-${id#id-}.json"; exit 0 ;;
esac
exit 97
""".replace("$\\{", "$" + "{")


def _check(
    tmp_path: Path,
    cfg: dict,
    running: dict[str, list[str]] | None = None,
    config_rc: int = 0,
) -> subprocess.CompletedProcess[str]:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    (bindir / "docker").write_text(FAKE_COMPOSE, encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    (state / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    (state / "config.rc").write_text(str(config_rc), encoding="utf-8")
    for svc, env in (running or {}).items():
        (state / f"env-{svc}.json").write_text(json.dumps(env), encoding="utf-8")
    env = _clean_env()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_STATE"] = str(state)
    script = (
        "set -euo pipefail\n"
        'die() { echo "::error::$1" >&2; exit 2; }\n'
        + _block("live-flags")
        + "\ncheck_live_flags\necho passed\n"
    )
    return subprocess.run(
        [_bash(), "-c", script], cwd=ROOT, env=env, capture_output=True, text=True, timeout=30, check=False
    )


def test_check_live_flags_passes_for_paper_config(tmp_path: Path) -> None:
    proc = _check(tmp_path, _cfg({"JARVISE_LIVE_TRADING": "false"}), {})
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "passed"


def test_check_live_flags_refuses_by_name_and_hides_values(tmp_path: Path) -> None:
    cfg = _cfg({"JARVISE_LIVE_TRADING": "tRuE-7731"}, {"JARVISE_ASSIST_REDUCE": "yes-8842"})
    proc = _check(tmp_path, cfg, {})
    assert proc.returncode == 2
    assert "JARVISE_LIVE_TRADING" in proc.stderr
    assert "JARVISE_ASSIST_REDUCE" in proc.stderr
    assert "7731" not in proc.stdout + proc.stderr
    assert "8842" not in proc.stdout + proc.stderr
    assert "passed" not in proc.stdout


def test_check_live_flags_compares_assist_execute_with_the_running_container(
    tmp_path: Path,
) -> None:
    cfg = _cfg({"JARVISE_ASSIST_EXECUTE": "live"}, {"JARVISE_ASSIST_EXECUTE": "live"})
    same = _check(
        tmp_path / "same",
        cfg,
        {"jobs": ["JARVISE_ASSIST_EXECUTE=live"], "web": ["JARVISE_ASSIST_EXECUTE=live"]},
    )
    assert same.returncode == 0, same.stderr
    changed = _check(
        tmp_path / "changed",
        cfg,
        {"jobs": ["JARVISE_ASSIST_EXECUTE=off"], "web": ["JARVISE_ASSIST_EXECUTE=live"]},
    )
    assert changed.returncode == 2
    assert "JARVISE_ASSIST_EXECUTE" in changed.stderr


def test_check_live_flags_fails_closed_when_compose_config_fails(tmp_path: Path) -> None:
    proc = _check(tmp_path, _cfg(), {}, config_rc=1)
    assert proc.returncode == 2
    assert "could not be read" in proc.stderr
    assert "passed" not in proc.stdout


def test_live_flags_are_checked_twice_before_anything_is_stopped() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    first = text.index("\ncheck_live_flags\n")
    second = text.index("\ncheck_live_flags\n", first + 1)
    assert text.index("COMPOSE=(docker compose") < first
    assert first < text.index('"${COMPOSE[@]}" build')
    assert text.index("deploy-window.sh --need") < second < text.index("stop_writers || exit 1")
    assert "live_flags_on" not in text


def test_every_compose_call_is_pinned_to_the_jarvise_project() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "COMPOSE=(docker compose --project-name jarvise --env-file .env -f docker-compose.yml" in text
    assert not re.search(r"^\s*docker compose -f", text, re.M)
    assert 'export COMPOSE_PROFILES=""' in text
    assert "COMPOSE_ENV_FILES" in text


def test_paper_up_names_its_services_and_is_bounded() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert 'run_bounded "$up_s" "${COMPOSE[@]}" up -d "${paper_services[@]}"' in text
    assert "compose_guard.py paper-services" in text
    assert re.search(r'^"[$][{]COMPOSE\[@\]}" up -d$', text, re.M) is None


def test_reserve_is_the_sum_of_the_bounded_phases() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "paper_need_s=$(( stop_timeout_s + 30 + ownership_s + up_s + health_s + restore_s ))" in text
    values = {}
    for name in ("stop_timeout_s", "ownership_s", "up_s", "health_s", "restore_s"):
        match = re.search(rf"^{name}=(\d+)$", text, re.M)
        assert match is not None, name
        values[name] = int(match.group(1))
    assert sum(values.values()) + 30 == 840
    assert values["ownership_s"] == 300
    assert values["up_s"] == 300


def test_failed_deploy_after_the_stop_restores_the_writers() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "trap on_exit EXIT" in text
    assert text.index("trap on_exit EXIT") < text.index("stop_writers || exit 1")
    assert "paper_up_done=1" in text
    assert "DEPLOY_PREVIOUS_SHA=" in text
    assert text.index("previous_sha=") < text.index("git checkout -f -B main")


# --- stop_writers ------------------------------------------------------------

FAKE = r"""#!/bin/bash
state="${FAKE_STATE:?}"
printf '%s\n' "$*" >> "$state/log"
args=" $* "
svc="${@: -1}"
case "$args" in
  *" ps -a -q "*)
    if [[ -f "$state/ps-fails" ]]; then exit 1; fi
    if [[ -f "$state/st-$svc" ]]; then echo "id-$svc"; fi
    exit 0 ;;
  " inspect "*)
    if [[ -f "$state/inspect-fails" ]]; then exit 1; fi
    cat "$state/st-${svc#id-}"
    exit 0 ;;
  *" stop "*)
    rc=0
    for s in "$@"; do
      case "$s" in jobs|web) ;; *) continue ;; esac
      if [[ -f "$state/stuck-$s" ]]; then rc=1
      elif [[ -f "$state/zombie-$s" ]]; then :
      elif [[ -f "$state/st-$s" ]]; then echo exited > "$state/st-$s"; fi
    done
    exit "$rc" ;;
  *" unpause "*)
    if [[ "$(cat "$state/st-$svc" 2>/dev/null)" == paused ]]; then echo running > "$state/st-$svc"; exit 0; fi
    exit 1 ;;
  *" start "*)
    echo running > "$state/st-$svc"
    exit 0 ;;
esac
exit 97
""".replace("$\\{", "$" + "{")


def _stop(
    tmp_path: Path,
    states: dict[str, str],
    stuck: list[str] | None = None,
    zombie: list[str] | None = None,
    ps_fails: bool = False,
    inspect_fails: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    state = tmp_path / "state"
    state.mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir(parents=True)
    (bindir / "docker").write_text(FAKE, encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    for svc, status in states.items():
        (state / f"st-{svc}").write_text(status + "\n", encoding="utf-8")
    for svc in stuck or []:
        (state / f"stuck-{svc}").touch()
    for svc in zombie or []:
        (state / f"zombie-{svc}").touch()
    if ps_fails:
        (state / "ps-fails").touch()
    if inspect_fails:
        (state / "inspect-fails").touch()
    env = _clean_env()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["FAKE_STATE"] = str(state)
    script = (
        "set -euo pipefail\nCOMPOSE=(docker compose)\nstop_timeout_s=30\n"
        + _block("bounded")
        + _block("stop-writers")
        + "\nstop_writers\n"
    )
    proc = subprocess.run(
        [_bash(), "-c", script], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    return proc, state


def _status(state: Path, svc: str) -> str:
    return (state / f"st-{svc}").read_text(encoding="utf-8").strip()


def test_stop_writers_stops_running_ones(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, {"jobs": "running", "web": "running"})
    assert proc.returncode == 0, proc.stderr
    assert _status(state, "jobs") == "exited"
    assert _status(state, "web") == "exited"
    assert "compose stop -t 30 jobs web" in (state / "log").read_text(encoding="utf-8")


def test_stop_is_always_issued_even_when_the_query_says_stopped(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, {"jobs": "exited", "web": "exited"})
    assert proc.returncode == 0, proc.stderr
    assert "compose stop -t 30 jobs web" in (state / "log").read_text(encoding="utf-8")


def test_missing_containers_count_as_stopped(tmp_path: Path) -> None:
    proc, _state = _stop(tmp_path, {})
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("status", ["restarting", "paused", "running"])
def test_a_writer_still_active_after_the_stop_fails_and_restores(tmp_path: Path, status: str) -> None:
    proc, state = _stop(tmp_path, {"jobs": status, "web": "running"}, zombie=["jobs"])
    assert proc.returncode == 1
    assert "writers not confirmed stopped" in proc.stderr
    assert "still active: jobs" in proc.stderr
    log = (state / "log").read_text(encoding="utf-8")
    assert "compose start web" in log
    assert _status(state, "web") == "running"


def test_stop_failure_restores_the_previously_active_writers(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, {"jobs": "running", "web": "running"}, stuck=["web"])
    assert proc.returncode == 1
    assert "stop exit 1" in proc.stderr
    assert _status(state, "jobs") == "running"
    log = (state / "log").read_text(encoding="utf-8")
    assert "compose start jobs" in log
    assert "compose start web" in log


def test_paused_writer_is_unpaused_when_restoring(tmp_path: Path) -> None:
    proc, state = _stop(tmp_path, {"jobs": "paused", "web": "running"}, stuck=["web"])
    assert proc.returncode == 1
    assert "compose unpause jobs" in (state / "log").read_text(encoding="utf-8")


def test_unreadable_writer_state_fails_closed(tmp_path: Path) -> None:
    proc, _state = _stop(tmp_path, {"jobs": "running"}, ps_fails=True)
    assert proc.returncode == 1
    assert "still active" in proc.stderr


def test_failed_state_inspection_fails_closed(tmp_path: Path) -> None:
    proc, _state = _stop(tmp_path, {"jobs": "running", "web": "running"}, inspect_fails=True)
    assert proc.returncode == 1


def test_stop_is_checked_before_ownership_changes() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "stop jobs web >/dev/null 2>&1 || true" not in text
    assert text.index("stop_writers || exit 1") < text.index(
        "bounded_own find data -mindepth 1 -maxdepth 1 ! -name hermes -exec chown"
    )


def test_ownership_work_is_bounded() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert not re.search(r"^\s*(chown -R|find (data|secrets))", text, re.M)


def test_missing_gateway_config_is_rendered_before_the_seed_fallback() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    render = text.index("render_hermes_config.py --template")
    assert render < text.index("hermes_config_toolsets.py --seed")


def test_host_lock_is_taken_before_fetch_and_blocks_a_second_deploy(tmp_path: Path) -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert text.index("acquire_deploy_lock /var/lock/jarvise-deploy.lock 600") < text.index(
        "git fetch origin main"
    )
    if shutil.which("flock") is None:
        pytest.skip("flock(1) not installed")
    lock = tmp_path / "deploy.lock"
    script = (
        "set -euo pipefail\n"
        + _block("deploy-lock")
        + f"\nacquire_deploy_lock '{lock}' 0\n"
        + f"if ( acquire_deploy_lock '{lock}' 0 ); then echo second-got-it; else echo second-refused; fi\n"
    )
    proc = subprocess.run([_bash(), "-c", script], capture_output=True, text=True, timeout=10, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "second-refused" in proc.stdout
    assert "another deploy holds" in proc.stderr
