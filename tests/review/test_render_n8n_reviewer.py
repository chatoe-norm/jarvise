"""G5: render the reviewer workflow, and keep the digest renders unchanged."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "infra" / "n8n" / "workflows" / "jarvise-hermes-reviewer.json"
RENDER = ROOT / "infra" / "docker" / "render-n8n-hermes-ingest.sh"
JOBS_RENDER = ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh"
FLOWS = ROOT / "infra" / "n8n" / "workflows"
DOC = ROOT / "docs" / "ops" / "hermes-reviewer.md"
_LEFTOVER = re.compile(r"__[A-Za-z0-9_]+__")

PREPARE = "POST hermes review prepare"
REVIEW = "POST hermes review"
FINISH = "POST hermes review finish"
RETRY = "Retry if fallback"
REVIEW_FALLBACK = "POST hermes review fallback"
FINISH_FALLBACK = "POST hermes review finish fallback"


def _env(tmp_path: Path, extra: dict[str, str]) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    env.update(extra)
    return env


def _run(script: Path, tmp_path: Path, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env=_env(tmp_path, extra),
        check=False,
    )


def _tokens() -> dict[str, str]:
    return {
        "JARVISE_JOBS_TOKEN": "J" * 24,
        "JARVISE_HERMES_INGEST_TOKEN": "H" * 40,
        "JARVISE_HERMES_REVIEW_TOKEN": 'rev"iew\\token!!x',
    }


def _legacy_digest(raw: str, ingest: str, jobs: str) -> str:
    """Pre-change replacement: ingest token, then jobs token. No review token."""
    ingest_escaped = json.dumps(ingest)[1:-1]
    jobs_escaped = json.dumps(jobs)[1:-1]
    rendered = raw.replace("__JARVISE_HERMES_INGEST_TOKEN__", ingest_escaped)
    return rendered.replace("__JARVISE_JOBS_TOKEN__", jobs_escaped)


def _rendered_dir(stdout: str) -> Path:
    line = next(item for item in stdout.splitlines() if item.startswith("rendered "))
    return Path(line.split(" under ", 1)[1].split(" (", 1)[0])


def _cleanup(path: Path | None) -> None:
    if path is None or not path.is_dir():
        return
    for child in path.iterdir():
        if child.is_file():
            child.unlink()
    path.rmdir()


def _stage(tmp_path: Path, reviewer_text: str, script_text: str | None = None) -> Path:
    root = tmp_path / "repo"
    docker = root / "infra" / "docker"
    flows = root / "infra" / "n8n" / "workflows"
    docker.mkdir(parents=True)
    flows.mkdir(parents=True)
    text = RENDER.read_text(encoding="utf-8") if script_text is None else script_text
    script = docker / "render-n8n-hermes-ingest.sh"
    script.write_text(text, encoding="utf-8")
    for name in ("jarvise-hermes-ingest.json", "jarvise-hermes-backfill.json"):
        (flows / name).write_bytes((FLOWS / name).read_bytes())
    (flows / "jarvise-hermes-reviewer.json").write_text(reviewer_text, encoding="utf-8")
    return script


def _http(workflow: dict[str, object], name: str) -> dict[str, object]:
    nodes = workflow["nodes"]
    assert isinstance(nodes, list)
    found = [node for node in nodes if isinstance(node, dict) and node.get("name") == name]
    assert len(found) == 1
    node = found[0]
    assert isinstance(node, dict)
    return node


def _headers(node: dict[str, object]) -> dict[str, str]:
    params = node["parameters"]
    assert isinstance(params, dict)
    header_parameters = params["headerParameters"]
    assert isinstance(header_parameters, dict)
    rows = header_parameters["parameters"]
    assert isinstance(rows, list)
    headers: dict[str, str] = {}
    for row in rows:
        assert isinstance(row, dict)
        headers[str(row["name"])] = str(row["value"])
    return headers


def test_g5_workflow_relays_prepare_review_finish_once() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    workflow = json.loads(raw)
    assert workflow["id"] == "jrvsHermesReviewer1m"
    assert workflow["active"] is False
    assert workflow["settings"]["timezone"] == "Asia/Bangkok"
    assert "openclaw" not in raw.lower()
    assert "hooks/agent" not in raw
    assert "/v1/runs" not in raw
    assert raw.count("__JARVISE_JOBS_TOKEN__") == 5
    assert raw.count("__JARVISE_HERMES_REVIEW_TOKEN__") == 2
    assert "__JARVISE_HERMES_INGEST_TOKEN__" not in raw
    cron = next(
        item["expression"]
        for node in workflow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
        if item.get("field") == "cronExpression"
    )
    assert cron == "* * * * *"
    assert "n8n cannot read" in workflow["meta"]["jarvise"]["timeouts"]
    assert "120000" in workflow["meta"]["jarvise"]["timeouts"]
    assert workflow["meta"]["jarvise"]["dry_run"] is True
    assert workflow["meta"]["jarvise"]["no_order_placement"] is True

    prepare = _http(workflow, PREPARE)
    review = _http(workflow, REVIEW)
    finish = _http(workflow, FINISH)
    fallback = _http(workflow, REVIEW_FALLBACK)
    finish_fallback = _http(workflow, FINISH_FALLBACK)
    for node in (prepare, review, finish, fallback, finish_fallback):
        assert node["retryOnFail"] is False
        assert "maxTries" not in node
        assert node["type"] == "n8n-nodes-base.httpRequest"

    assert prepare["parameters"]["url"] == "http://jobs:8090/jobs/hermes-review/v2/prepare"
    assert finish["parameters"]["url"] == "http://jobs:8090/jobs/hermes-review/v2/finish"
    assert finish_fallback["parameters"]["url"] == "http://jobs:8090/jobs/hermes-review/v2/finish"
    assert review["parameters"]["url"] == "http://hermes-ingest:8092/v2/review"
    assert fallback["parameters"]["url"] == "http://hermes-ingest:8092/v2/review"
    assert prepare["parameters"]["options"]["timeout"] == 30000
    assert finish["parameters"]["options"]["timeout"] == 30000
    assert finish_fallback["parameters"]["options"]["timeout"] == 30000
    assert review["parameters"]["options"]["timeout"] == 120000
    assert fallback["parameters"]["options"]["timeout"] == 120000
    assert "REVIEWER_TIMEOUT_S" in str(review["notes"])
    assert "n8n cannot read" in str(prepare["notes"])

    assert _headers(prepare)["X-Jarvise-Token"] == "__JARVISE_JOBS_TOKEN__"
    assert _headers(finish)["X-Jarvise-Token"] == "__JARVISE_JOBS_TOKEN__"
    assert _headers(finish_fallback)["X-Jarvise-Token"] == "__JARVISE_JOBS_TOKEN__"
    assert _headers(review)["Authorization"] == "Bearer __JARVISE_HERMES_REVIEW_TOKEN__"
    assert _headers(fallback)["Authorization"] == "Bearer __JARVISE_HERMES_REVIEW_TOKEN__"
    assert "ticket:" in str(review["parameters"]["jsonBody"])
    assert "fallback:" not in str(review["parameters"]["jsonBody"])
    assert "ticket:" in str(fallback["parameters"]["jsonBody"])
    assert "fallback:" not in str(fallback["parameters"]["jsonBody"])
    assert review["onError"] == "continueErrorOutput"
    assert fallback["onError"] == "continueErrorOutput"
    for node in (review, fallback):
        answer = node["parameters"]["options"]["response"]["response"]
        assert answer == {"fullResponse": True, "neverError": True, "responseFormat": "json"}
    for node in (finish, finish_fallback):
        # Jobs settles from the signed receipt only. No relayed field is sent.
        body = str(node["parameters"]["jsonBody"])
        assert "receipt: $json.body.receipt" in body
        for relayed in ("raw:", "model:", "usage:", "error:", "fallback:", "run_id:"):
            assert relayed not in body
    assert "bundle:" not in str(finish["parameters"]["jsonBody"])
    assert "bundle:" not in str(finish_fallback["parameters"]["jsonBody"])
    assert PREPARE in str(review["parameters"]["jsonBody"])

    links = workflow["connections"]
    assert links["Every minute"]["main"][0][0]["node"] == PREPARE
    assert links[PREPARE]["main"][0][0]["node"] == "Bundle present"
    assert links["Bundle present"]["main"][0][0]["node"] == REVIEW
    assert links["Bundle present"]["main"][1] == []
    assert links[REVIEW]["main"][0][0]["node"] == "Review answered 200"
    assert links[REVIEW]["main"][1][0]["node"] == "POST hermes review release"
    assert links["Review answered 200"]["main"][0][0]["node"] == FINISH
    assert links["Review answered 200"]["main"][1][0]["node"] == "POST hermes review release"
    assert links[FINISH]["main"][0][0]["node"] == RETRY
    assert links[RETRY]["main"][0][0]["node"] == REVIEW_FALLBACK
    assert links[RETRY]["main"][1] == []
    assert links[REVIEW_FALLBACK]["main"][0][0]["node"] == "Fallback answered 200"
    assert links[REVIEW_FALLBACK]["main"][1][0]["node"] == "POST hermes review release fallback"
    assert links["Fallback answered 200"]["main"][0][0]["node"] == FINISH_FALLBACK
    assert links["Fallback answered 200"]["main"][1][0]["node"] == "POST hermes review release fallback"
    assert FINISH_FALLBACK not in links
    review_nodes = [
        node["name"]
        for node in workflow["nodes"]
        if isinstance(node, dict) and str((node.get("parameters") or {}).get("url", "")).endswith("/review")
    ]
    assert review_nodes == [REVIEW, REVIEW_FALLBACK]


def test_g5_render_fills_tokens_and_digest_bytes_stay(tmp_path: Path) -> None:
    tokens = _tokens()
    proc = _run(RENDER, tmp_path, tokens)
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    for value in tokens.values():
        assert value not in combined
    rendered: Path | None = None
    try:
        rendered = _rendered_dir(proc.stdout)
        reviewer = (rendered / "jarvise-hermes-reviewer.json").read_text(encoding="utf-8")
        assert _LEFTOVER.search(reviewer) is None
        parsed = json.loads(reviewer)
        assert parsed["active"] is False
        review = _http(parsed, REVIEW)
        finish = _http(parsed, FINISH)
        fallback = _http(parsed, REVIEW_FALLBACK)
        assert _headers(review)["Authorization"] == "Bearer " + tokens["JARVISE_HERMES_REVIEW_TOKEN"]
        assert _headers(fallback)["Authorization"] == "Bearer " + tokens["JARVISE_HERMES_REVIEW_TOKEN"]
        assert _headers(finish)["X-Jarvise-Token"] == tokens["JARVISE_JOBS_TOKEN"]
        assert tokens["JARVISE_HERMES_INGEST_TOKEN"] not in reviewer
        for name in ("jarvise-hermes-ingest.json", "jarvise-hermes-backfill.json"):
            got = (rendered / name).read_text(encoding="utf-8")
            source = (FLOWS / name).read_text(encoding="utf-8")
            expect = _legacy_digest(
                source,
                tokens["JARVISE_HERMES_INGEST_TOKEN"],
                tokens["JARVISE_JOBS_TOKEN"],
            )
            assert got == expect
            assert tokens["JARVISE_HERMES_REVIEW_TOKEN"] not in got
    finally:
        _cleanup(rendered)


def test_g5_missing_short_and_placeholder_review_token_refuse(tmp_path: Path) -> None:
    jobs = "J" * 24
    ingest = "H" * 40
    missing = _run(
        RENDER,
        tmp_path,
        {"JARVISE_JOBS_TOKEN": jobs, "JARVISE_HERMES_INGEST_TOKEN": ingest},
    )
    assert missing.returncode != 0
    assert "JARVISE_HERMES_REVIEW_TOKEN is unset" in missing.stderr
    assert jobs not in missing.stderr
    assert ingest not in missing.stderr

    short = _run(
        RENDER,
        tmp_path,
        {
            "JARVISE_JOBS_TOKEN": jobs,
            "JARVISE_HERMES_INGEST_TOKEN": ingest,
            "JARVISE_HERMES_REVIEW_TOKEN": "R" * 15,
        },
    )
    assert short.returncode != 0
    assert "JARVISE_HERMES_REVIEW_TOKEN is too short" in short.stderr

    placeholder = _run(
        RENDER,
        tmp_path,
        {
            "JARVISE_JOBS_TOKEN": jobs,
            "JARVISE_HERMES_INGEST_TOKEN": ingest,
            "JARVISE_HERMES_REVIEW_TOKEN": "__JARVISE_HERMES_REVIEW_TOKEN__",
        },
    )
    assert placeholder.returncode != 0
    assert "JARVISE_HERMES_REVIEW_TOKEN is still the placeholder" in placeholder.stderr


def test_g5_mutated_leftover_placeholder_is_refused(tmp_path: Path) -> None:
    mutated = WORKFLOW.read_text(encoding="utf-8").replace(
        '"active": false\n',
        '"active": false,\n  "probe": "__LEFTOVER_TOKEN__"\n',
        1,
    )
    assert "__LEFTOVER_TOKEN__" in mutated
    script = _stage(tmp_path, mutated)
    proc = _run(script, tmp_path, _tokens())
    assert proc.returncode != 0
    assert "placeholder left in jarvise-hermes-reviewer.json" in proc.stderr
    for value in _tokens().values():
        assert value not in proc.stdout + proc.stderr


def test_g5_mutated_workflow_without_review_placeholder_is_refused(tmp_path: Path) -> None:
    mutated = WORKFLOW.read_text(encoding="utf-8").replace("__JARVISE_HERMES_REVIEW_TOKEN__", "NOT-A-TOKEN")
    assert "__JARVISE_HERMES_REVIEW_TOKEN__" not in mutated
    script = _stage(tmp_path, mutated)
    proc = _run(script, tmp_path, _tokens())
    assert proc.returncode != 0
    assert "review placeholder missing in jarvise-hermes-reviewer.json" in proc.stderr


def test_g5_dropped_leftover_guard_misses_the_mutation(tmp_path: Path) -> None:
    """A script without the leftover check accepts the mutated workflow.

    The real script refuses that same file in the test above. Deleting the
    check is the mutation that makes this guard fail open.
    """
    source = RENDER.read_text(encoding="utf-8")
    needle = (
        '    if name == "jarvise-hermes-reviewer.json" and leftover.search(rendered):\n'
        '        raise SystemExit(f"placeholder left in {name}")\n'
    )
    assert needle in source
    weakened = source.replace(needle, "", 1)
    mutated = WORKFLOW.read_text(encoding="utf-8").replace(
        '"active": false\n',
        '"active": false,\n  "probe": "__LEFTOVER_TOKEN__"\n',
        1,
    )
    script = _stage(tmp_path, mutated, weakened)
    proc = _run(script, tmp_path, _tokens())
    assert proc.returncode == 0, proc.stderr
    rendered = _rendered_dir(proc.stdout)
    try:
        blob = (rendered / "jarvise-hermes-reviewer.json").read_text(encoding="utf-8")
        assert "__LEFTOVER_TOKEN__" in blob
    finally:
        _cleanup(rendered)


def test_g5_jobs_render_does_not_emit_the_reviewer_workflow(tmp_path: Path) -> None:
    proc = _run(JOBS_RENDER, tmp_path, {"JARVISE_JOBS_TOKEN": "J" * 24})
    assert proc.returncode == 0, proc.stderr
    assert "J" * 24 not in proc.stdout + proc.stderr
    assert "d/jarvise-hermes-reviewer.json" not in proc.stdout
    rendered = tmp_path / "jarvise-n8n-jobs-rendered"
    assert rendered.is_dir()
    assert not (rendered / "jarvise-hermes-reviewer.json").exists()
    _cleanup(rendered)


def test_runbook_lists_owner_steps_and_no_secret_values() -> None:
    text = DOC.read_text(encoding="utf-8")
    assert text.startswith("# Hermes Reviewer — frozen spec rev 4 + locked decisions")
    for phrase in (
        "33.0 <= range_pos_pct <= 67.0",
        "bar close time",
        "POST /jobs/hermes-review/v2/prepare",
        "JARVISE_HERMES_REVIEW_TOKEN",
        "JARVISE_HERMES_REVIEW_API_KEY",
        "never calls plain `/v1/runs`",
        "REVIEWER_ENABLED",
        "gpt-6.2-sol",
        "gpt-6.1-sol",
        "LLM_BUDGET_CAP_USD_MO",
        "ผ่าน gate ไม่ได้แปลว่าจะได้กำไร",
        "gate pass is not a profit forecast",
        "Main card is never blocked",
        "profiles/reviewer/.env",
        "API_SERVER_KEY",
        "OPENROUTER_API_KEY",
        "HERMES_REVIEWER_ENABLED=1",
        "jrvsHermesReviewer1m",
        "120000",
        "E1.",
        "E2.",
        "JARVISE_HERMES_REVIEW_TICKET_KEY",
        "enabled",
        "live A1 and A6 evidence",
        "E3.",
        "E4.",
        "08:13",
    ):
        assert phrase in text
    assert "sk-" not in text
    assert "ghp_" not in text
    assert re.search(r"\b[0-9a-fA-F]{32,}\b", text) is None
