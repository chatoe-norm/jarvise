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
_JOB = re.compile(r"(?ms)^  (?P<name>[^:\n]+):\n.*?(?=^  [^ \n]|\Z)")
# `run:` or list-item `- run:` (inline and block). A step written only as `- run:` is still a script.
_RUN_BLOCK = re.compile(r"^[ ]*(?:-[ ]+)?run: (?P<kind>[|>])[+-]?[ ]*(?:#.*)?$")
_RUN_INLINE = re.compile(r"^[ ]*(?:-[ ]+)?run:[ ]+(?![|>])(.*)$")


def _job_yaml(text: str, name: str) -> str:
    """One job under `jobs:`, from its key up to the next job."""
    for match in _JOB.finditer(text):
        if match.group("name") == name:
            return match.group(0)
    raise AssertionError(name)


def _workflow_run_if(job_yaml: str) -> str:
    """Folded job `if:` body (workflow_run conclusion, event, and branch)."""
    match = re.search(r"^    if: >-\n(?P<body>(?:      .+\n)+)", job_yaml, re.M)
    if match is None:
        raise AssertionError("workflow_run if")
    return match.group("body")


def _run_bodies(job_yaml: str, *, pipes_only: bool = False) -> list[str]:
    """Script text of every `run:` in a job, including list-item `- run:`."""
    lines = job_yaml.splitlines(keepends=True)
    bodies: list[str] = []
    index = 0
    while index < len(lines):
        content = lines[index].rstrip("\n")
        block = _RUN_BLOCK.match(content)
        if block:
            index += 1
            chunk: list[str] = []
            content_indent: int | None = None
            while index < len(lines):
                current = lines[index]
                body = current.rstrip("\n")
                if body.strip() == "":
                    chunk.append(current)
                    index += 1
                    continue
                indent = len(body) - len(body.lstrip(" "))
                if content_indent is None:
                    content_indent = indent
                if indent < content_indent:
                    break
                chunk.append(current)
                index += 1
            if not pipes_only or block.group("kind") == "|":
                bodies.append("".join(chunk))
            continue
        inline = _RUN_INLINE.match(content)
        if inline:
            if not pipes_only:
                bodies.append(inline.group(1))
            index += 1
            continue
        index += 1
    return bodies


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
    job = _job_yaml(text, "deploy")
    # Job level: a run skipped by `if` must not take the one pending slot from a green run.
    # No workflow-level concurrency key. The VPS group, gate, and SHA live on this job only.
    assert not re.search(r"^concurrency:", text, re.M)
    assert re.search(
        r"^    concurrency:\n      group: deploy-main\n      cancel-in-progress: false$",
        job,
        re.M,
    )
    assert job.index("    if: >-") < job.index("    concurrency:")
    assert "DEPLOY_SHA: ${{ github.event.workflow_run.head_sha }}" in job
    pipe_runs = _run_bodies(job, pipes_only=True)
    assert pipe_runs
    run_lines = pipe_runs[0]
    assert "${{" not in run_lines
    assert "deploy-partner-pages" not in run_lines
    assert "wrangler@4" not in run_lines
    assert '[[ -n "$DEPLOY_SHA" ]] && sudo -n -l "$script" "$DEPLOY_SHA"' in run_lines
    assert 'sudo -n "$script" "$DEPLOY_SHA"' in run_lines
    # The fallback is exactly the previous call.
    assert '\n            sudo "$script"\n' in run_lines
    assert "github.event.workflow_run.conclusion == 'success'" in job


def test_partner_pages_job_deploys_tested_sha_without_run_expressions() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    job = _job_yaml(text, "deploy-partner-pages")
    pages_gate = _workflow_run_if(job)
    assert pages_gate == _workflow_run_if(_job_yaml(text, "deploy"))
    assert "github.event.workflow_run.conclusion == 'success'" in pages_gate
    assert "github.event.workflow_run.event == 'push'" in pages_gate
    assert "github.event.workflow_run.head_branch == 'main'" in pages_gate
    assert job.index("    if: >-") < job.index("    concurrency:")
    assert re.search(
        r"^    concurrency:\n      group: deploy-partner-pages-main\n"
        r"      cancel-in-progress: false\n      queue: max$",
        job,
        re.M,
    )
    assert job.index("    concurrency:") < job.index("    steps:")
    assert re.search(r"^    permissions:\n      contents: read$", job, re.M)
    assert job.index("    permissions:") < job.index("    steps:")
    assert "ref: ${{ github.event.workflow_run.head_sha }}" in job
    assert "DEPLOY_SHA: ${{ github.event.workflow_run.head_sha }}" in job
    bodies = _run_bodies(job)
    assert bodies
    assert all("${{" not in body for body in bodies)
    deploy_runs = [body for body in bodies if "wrangler@4" in body]
    assert len(deploy_runs) == 1
    deploy_run = deploy_runs[0]
    assert (
        "npx --yes wrangler@4 pages deploy web-partner/dist "
        '--project-name "$PAGES_PROJECT" --branch main --commit-hash "$DEPLOY_SHA"'
    ) in deploy_run
    assert deploy_run.index("CLOUDFLARE_API_TOKEN") < deploy_run.index("git ls-remote origin refs/heads/main")
    assert deploy_run.index("git ls-remote origin refs/heads/main") < deploy_run.index("npx --yes wrangler@4")
    assert "40 lowercase hex" in deploy_run
    assert "::error::git ls-remote origin refs/heads/main failed" in deploy_run
    assert "empty or unexpected output" in deploy_run
    notice_text = "::notice::Pages deploy skipped because main moved past the tested commit"
    stale_if = 'if [[ "$tip" != "$DEPLOY_SHA" ]]; then'
    stale_at = deploy_run.index(stale_if)
    fi_match = re.search(r"(?m)^[ ]*fi[ ]*$", deploy_run[stale_at:])
    assert fi_match is not None
    fi_at = stale_at + fi_match.start()
    branch = deploy_run[stale_at:fi_at]
    notice = branch.index(notice_text)
    notice_line = branch[notice:].split("\n", 1)[0]
    assert "the newer commit's CI run deploys it" not in notice_line
    assert "deploys" not in notice_line
    assert branch.index("exit 0") > notice
    assert "npx --yes wrangler@4" not in branch
    assert deploy_run.index("npx --yes wrangler@4") > fi_at
    # Inline `run:`, folded `run: >`, and list-item `- run:` are script bodies, same as `run: |`.
    inline = _run_bodies(_job_yaml("  demo:\n    run: echo ${{ secrets.X }}\n", "demo"))
    folded = _run_bodies(_job_yaml("  demo:\n    run: >\n      echo ${{ vars.X }}\n", "demo"))
    listed = _run_bodies(_job_yaml("  demo:\n    - run: echo ${{ secrets.Y }}\n", "demo"))
    listed_block = _run_bodies(_job_yaml("  demo:\n    - run: |\n        echo ${{ secrets.Z }}\n", "demo"))
    listed_fold = _run_bodies(_job_yaml("  demo:\n    - run: >\n        echo ${{ vars.W }}\n", "demo"))
    listed_pipes = _run_bodies(
        _job_yaml("  demo:\n    - run: |\n        echo pin\n    - run: echo ${{ secrets.N }}\n", "demo"),
        pipes_only=True,
    )
    assert "${{" in inline[0]
    assert "${{" in folded[0]
    assert listed == ["echo ${{ secrets.Y }}"]
    assert "echo ${{ secrets.Z }}" in listed_block[0]
    assert "${{" in listed_block[0]
    assert "echo ${{ vars.W }}" in listed_fold[0]
    assert "${{" in listed_fold[0]
    assert len(listed_pipes) == 1
    assert "echo pin" in listed_pipes[0]
    assert "secrets.N" not in listed_pipes[0]


def test_ops_doc_describes_the_pin() -> None:
    text = OPS.read_text(encoding="utf-8")
    assert "head_sha" in text and "deploy-main" in text
