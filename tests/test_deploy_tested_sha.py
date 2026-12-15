"""Astra A03: Deploy ships the commit CI tested, one deploy at a time."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
OPS = ROOT / "docs" / "deploy" / "ops.md"

_BLOCK = re.compile(r"# >>> deploy-sha.*?\n(.*?)# <<< deploy-sha", re.S)


def _need_tools() -> None:
    if sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None:
        pytest.skip("POSIX bash and git")


def _clean_env() -> dict[str, str]:
    """Drop GIT_* that a git hook exports (GIT_DIR, GIT_INDEX_FILE, ...), so temp repos stay isolated."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        env=_clean_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, list[str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    shas: list[str] = []
    for n in range(3):
        (repo / "f.txt").write_text(str(n), encoding="utf-8")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-q", "-m", f"c{n}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return repo, shas


def _resolve(repo: Path, want: str, fetched: str) -> subprocess.CompletedProcess[str]:
    match = _BLOCK.search(DEPLOY.read_text(encoding="utf-8"))
    assert match is not None
    script = match.group(1) + '\nresolve_deploy_sha "$1" "$2"\n'
    return subprocess.run(
        ["bash", "-c", script, "resolve", want, fetched],
        cwd=repo,
        env=_clean_env(),
        capture_output=True,
        text=True,
    )


def test_tip_equal_to_the_tested_sha_deploys_it(tmp_path: Path) -> None:
    _need_tools()
    repo, shas = _repo(tmp_path)
    out = _resolve(repo, shas[2], shas[2])
    assert out.returncode == 0 and out.stdout.strip() == shas[2]


def test_main_moved_past_the_tested_sha_skips(tmp_path: Path) -> None:
    _need_tools()
    repo, shas = _repo(tmp_path)
    out = _resolve(repo, shas[0], shas[2])
    assert out.returncode == 0 and out.stdout.strip() == ""
    assert "deploy skipped" in out.stderr


def test_tested_sha_not_on_main_is_refused(tmp_path: Path) -> None:
    _need_tools()
    repo, shas = _repo(tmp_path)
    out = _resolve(repo, shas[2], shas[0])
    assert out.returncode == 2 and out.stdout.strip() == ""
    unknown = _resolve(repo, "f" * 40, shas[2])
    assert unknown.returncode == 2 and "not on origin/main" in unknown.stderr


@pytest.mark.parametrize("bad", ["abc", "F" * 40, "a" * 39, "a" * 41, "-a", "$(id)", "a" * 39 + "\n"])
def test_malformed_sha_is_refused(tmp_path: Path, bad: str) -> None:
    _need_tools()
    repo, shas = _repo(tmp_path)
    out = _resolve(repo, bad, shas[2])
    assert out.returncode == 2 and out.stdout.strip() == ""
    assert "40 lowercase hex" in out.stderr


def test_no_sha_keeps_the_manual_behaviour(tmp_path: Path) -> None:
    _need_tools()
    repo, shas = _repo(tmp_path)
    out = _resolve(repo, "", shas[1])
    assert out.returncode == 0 and out.stdout.strip() == shas[1]


def test_script_checks_out_the_resolved_sha_not_fetch_head() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "git checkout -f -B main FETCH_HEAD" not in text
    assert 'git checkout -f -B main "$deploy_sha"' in text
    assert text.index('resolve_deploy_sha "$want_sha"') < text.index(
        'exec bash infra/deploy/deploy-run.sh "$deploy_sha"'
    )
    assert 'want_sha="${1:-}"' in text


def test_skip_is_visible_in_the_workflow_log() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert "::notice::deploy skipped" in text


def test_workflow_serialises_and_passes_head_sha_through_env() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    # Job level: a run skipped by `if` must not take the one pending slot from a green run.
    assert not re.search(r"^concurrency:", text, re.M)
    assert re.search(
        r"^    concurrency:\n      group: deploy-main\n      cancel-in-progress: false$", text, re.M
    )
    assert text.index("    if: >-") < text.index("    concurrency:")
    assert "DEPLOY_SHA: ${{ github.event.workflow_run.head_sha }}" in text
    run_lines = text.split("run: |", 1)[1]
    assert "${{" not in run_lines
    assert '[[ -n "$DEPLOY_SHA" ]] && sudo -n -l "$script" "$DEPLOY_SHA"' in run_lines
    assert 'sudo -n "$script" "$DEPLOY_SHA"' in run_lines
    # The fallback is exactly the previous call.
    assert '\n            sudo "$script"\n' in run_lines
    assert "github.event.workflow_run.conclusion == 'success'" in text


def test_ops_doc_describes_the_pin() -> None:
    text = OPS.read_text(encoding="utf-8")
    assert "head_sha" in text and "deploy-main" in text
