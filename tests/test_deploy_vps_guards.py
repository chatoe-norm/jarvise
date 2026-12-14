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


def test_every_compose_call_is_pinned_to_the_jarvise_project() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "COMPOSE=(docker compose --project-name jarvise --env-file .env -f docker-compose.yml" in text
    assert not re.search(r"^\s*docker compose -f", text, re.M)
    assert 'export COMPOSE_PROFILES=""' in text
    assert "COMPOSE_ENV_FILES" in text


def test_flags_are_checked_before_the_build_and_again_inside_the_span() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    first = text.index("\ncheck_live_flags\n")
    assert text.index("COMPOSE=(docker compose") < first < text.index('"${COMPOSE[@]}" build')
    assert text.index('"${COMPOSE[@]}" build') < text.index("python3 infra/deploy/paper_deploy.py span")
    assert " stop " not in text and "chown" not in text  # the span and fix-ownership.sh own these
    assert "deploy-window.sh" not in text


def test_paper_up_names_its_services_through_the_span() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert '--services "${paper_services[@]}"' in text
    assert "compose_guard.py paper-services" in text
    assert re.search(r'^"[$][{]COMPOSE\[@\]}" up', text, re.M) is None
