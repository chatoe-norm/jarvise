"""Round 7 HIGH: hermes-ingest checks the reviewer profile Hermes serves, not the checkout copy."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
import yaml
from tests.review.test_hermes_ingest_review import _opener, _review, _settings

from jarvise_intel import hermes_profile
from jarvise_intel.hermes_profile import REVIEWER_PROFILE_SHA256, served_profile_problems

ROOT = Path(__file__).resolve().parents[2]
CHECKOUT = ROOT / "config" / "hermes" / "profiles" / "reviewer"
INSTALLER = ROOT / "infra" / "docker" / "install_hermes_reviewer_profile.py"
# The round-5 profile (b6bd554): no retry bound, no auxiliary block. It made 26
# calls in a 5xx outage plus a paid title call per run.
R5_PROFILE = """model:
  default: gpt-6.2-sol
  provider: reviewer-openrouter
providers:
  reviewer-openrouter:
    base_url: https://openrouter.ai/api/v1
    key_env: OPENROUTER_API_KEY
    extra_body:
      max_tokens: 16384
agent:
  max_turns: 1
fallback_providers: []
memory:
  memory_enabled: false
  user_profile_enabled: false
platform_toolsets:
  api_server: []
"""


def _compose() -> dict[str, Any]:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def _env(service: dict[str, Any]) -> dict[str, str]:
    return dict(item.split("=", 1) for item in service.get("environment", []))


def _mounts(service: dict[str, Any]) -> list[tuple[str, str]]:
    pairs = []
    for item in service.get("volumes", []):
        if isinstance(item, dict):
            pairs.append((str(item["source"]), str(item["target"])))
        else:
            source, target = str(item).split(":")[:2]
            pairs.append((source, target))
    return pairs


def _host_path(service: dict[str, Any], container_path: str) -> str | None:
    """The host path (relative to the compose dir) behind *container_path*, longest mount first."""
    wanted = PurePosixPath(container_path)
    for source, target in sorted(_mounts(service), key=lambda pair: -len(pair[1])):
        mount = PurePosixPath(target)
        if wanted == mount or mount in wanted.parents:
            return str(PurePosixPath(source) / wanted.relative_to(mount))
    return None


def _ingest_host_path() -> str | None:
    ingest = _compose()["services"]["hermes-ingest"]
    return _host_path(ingest, _env(ingest)["JARVISE_HERMES_REVIEW_PROFILE_CONFIG"])


def _served_host_path() -> str | None:
    hermes = _compose()["services"]["hermes"]
    home = _env(hermes)["HERMES_HOME"]
    # install_hermes_reviewer_profile.py writes HOME/profiles/reviewer/config.yaml,
    # and Hermes serves /p/reviewer from get_profile_dir("reviewer") under HERMES_HOME.
    return _host_path(hermes, f"{home}/profiles/reviewer/config.yaml")


def test_r7_ingest_reads_the_file_hermes_serves() -> None:
    assert _served_host_path() == "data/hermes/gateway/profiles/reviewer/config.yaml"
    assert _ingest_host_path() == _served_host_path()


def test_r7_the_mount_is_that_one_file_read_only_and_never_created() -> None:
    ingest = _compose()["services"]["hermes-ingest"]
    served = [item for item in ingest["volumes"] if isinstance(item, dict)]
    assert served == [
        {
            "type": "bind",
            "source": "./data/hermes/gateway/profiles/reviewer/config.yaml",
            "target": "/served/hermes-reviewer/config.yaml",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    ]
    for source, _target in _mounts(ingest):
        assert not source.endswith(".env")
        assert "data/hermes/gateway" not in source or source.endswith("/reviewer/config.yaml")


def _host_tree(tmp_path: Path, served_source: str) -> Path:
    """A compose directory: the r7 checkout, and Hermes's home installed from *served_source*."""
    (tmp_path / "config" / "hermes" / "profiles").mkdir(parents=True)
    shutil.copytree(CHECKOUT, tmp_path / "config" / "hermes" / "profiles" / "reviewer")
    source = tmp_path / "served-src"
    source.mkdir()
    (source / "config.yaml").write_text(served_source, encoding="utf-8")
    shutil.copy(CHECKOUT / "SOUL.md", source / "SOUL.md")
    subprocess.run(
        [
            sys.executable,
            str(INSTALLER),
            "--home",
            str(tmp_path / "data" / "hermes" / "gateway"),
            "--source",
            str(source),
        ],
        check=True,
    )
    return tmp_path


def _review_through_compose(tmp_path: Path) -> tuple[int, dict[str, Any], list[Any]]:
    relative = _ingest_host_path()
    assert relative is not None
    settings = _settings(JARVISE_HERMES_REVIEW_PROFILE_CONFIG=str(tmp_path / relative))
    calls: list[Any] = []
    code, reply = _review(settings, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    return code, reply, calls


def test_r7_hermes_still_serving_the_r5_profile_fails_closed(tmp_path: Path) -> None:
    """Only hermes-ingest was recreated: the checkout is round 7, Hermes still serves round 5."""
    _host_tree(tmp_path, R5_PROFILE)
    code, reply, calls = _review_through_compose(tmp_path)
    assert (code, reply["error"]) == (200, "profile_or_key")
    assert calls == []


def test_r7_hermes_serving_the_probed_profile_runs(tmp_path: Path) -> None:
    _host_tree(tmp_path, (CHECKOUT / "config.yaml").read_text(encoding="utf-8"))
    code, reply, calls = _review_through_compose(tmp_path)
    assert code == 200 and reply.get("error") != "profile_or_key"
    assert calls != []


def test_r7_the_pin_is_the_checkout_profile_and_the_probe_evidence() -> None:
    data = (CHECKOUT / "config.yaml").read_bytes()
    assert hashlib.sha256(data).hexdigest() == REVIEWER_PROFILE_SHA256
    for name in ("hermes-cap-probe-v0.23.4.json", "hermes-cap-probe-v0.23.4-image.json"):
        evidence = json.loads((ROOT / "docs" / "ops" / "evidence" / name).read_text(encoding="utf-8"))
        assert evidence["profile_sha256"] == REVIEWER_PROFILE_SHA256
        failed = {item["scenario"] for item in evidence["results"] if not item["pass"]}
        # Only the open 3-call finding fails (owner decision, see test_r7_probe.py).
        assert failed == {"length_then_empty", "reasoning_cut"}


def test_r7_a_safe_but_unprobed_profile_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_bytes((CHECKOUT / "config.yaml").read_bytes() + b"# edited\n")
    assert hermes_profile.profile_problems(hermes_profile.load_profile_config(path)) == []
    assert served_profile_problems(path) == ["served_profile_not_probed"]


def test_r7_r5_profile_problems_are_named(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(R5_PROFILE, encoding="utf-8")
    problems = served_profile_problems(path)
    assert problems[0] == "served_profile_not_probed" and len(problems) > 1


def test_r7_a_symlink_or_directory_or_missing_file_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "link.yaml"
    link.symlink_to(CHECKOUT / "config.yaml")
    assert served_profile_problems(link) == ["served_profile_unreadable"]
    folder = tmp_path / "dir.yaml"
    folder.mkdir()
    assert served_profile_problems(folder) != []
    assert served_profile_problems(tmp_path / "absent.yaml") == ["served_profile_unreadable"]


def test_r7_a_stale_bind_mount_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An atomic reinstall leaves an older single-file bind mount on the unlinked inode."""
    path = tmp_path / "config.yaml"
    shutil.copy(CHECKOUT / "config.yaml", path)
    assert served_profile_problems(path) == []
    real = os.fstat

    class _Unlinked:
        def __init__(self, info: os.stat_result) -> None:
            self._info = info
            self.st_nlink = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(self._info, name)

    monkeypatch.setattr(hermes_profile.os, "fstat", lambda fd: _Unlinked(real(fd)))
    assert served_profile_problems(path) == ["served_profile_stale_mount"]


_STALE_SCRIPT = """
import os, shutil, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from jarvise_intel.hermes_profile import served_profile_problems
host, view, checkout = Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4])
subprocess.run(["mount", "--bind", str(host / "config.yaml"), str(view)], check=True)
print(served_profile_problems(view))
tmp = host / ".config.yaml.tmp"
tmp.write_bytes((checkout / "config.yaml").read_bytes())
os.replace(tmp, host / "config.yaml")
print(served_profile_problems(view))
"""


def test_r7_a_real_bind_mount_goes_stale_after_an_atomic_reinstall(tmp_path: Path) -> None:
    if shutil.which("unshare") is None:
        pytest.skip("unshare not available")
    host = tmp_path / "host"
    host.mkdir()
    shutil.copy(CHECKOUT / "config.yaml", host / "config.yaml")
    view = tmp_path / "view.yaml"
    view.write_text("", encoding="utf-8")
    run = subprocess.run(
        [
            "unshare",
            "-rm",
            sys.executable,
            "-c",
            _STALE_SCRIPT,
            str(ROOT / "src"),
            str(host),
            str(view),
            str(CHECKOUT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if run.returncode != 0 and "Operation not permitted" in run.stderr:
        pytest.skip("user namespaces not permitted here")
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == ["[]", "['served_profile_stale_mount']"]


def test_r7_an_unset_profile_path_refuses_every_run() -> None:
    settings = _settings()
    settings = settings.__class__(**{**settings.__dict__, "profile_config": ""})  # type: ignore[arg-type]
    calls: list[Any] = []
    code, reply = _review(settings, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    assert (code, reply["error"]) == (200, "profile_or_key")
    assert calls == []
