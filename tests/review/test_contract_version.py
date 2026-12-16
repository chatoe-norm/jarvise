"""Item 5: the jobs / hermes-ingest / n8n reviewer contract is versioned (contract 2).

A partial deploy fails closed in both directions: an old caller hitting a new
service gets 410 and nothing is read, spent, or settled; a new caller hitting
an old service gets 404 because the old build has no /v2 paths.
"""

from __future__ import annotations

import json
import time
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from tests.review.test_hermes_ingest_review import (
    REVIEW_TOKEN,
    _arm_adapter,
    _opener,
    _post,
    _serve,
    _ticket,
)

from jarvise.jobs import ROUTES, JobHandler
from jarvise_intel.app import AdapterConfig

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / "infra" / "n8n" / "workflows" / "jarvise-hermes-reviewer.json"


class _JobsCall(JobHandler):
    def __init__(self, path: str) -> None:
        self.command = "POST"
        self.path = path
        self.headers = {"X-Jarvise-Token": "jobs-token-test-value", "Content-Length": "2"}
        self.rfile = BytesIO(b"{}")
        self.wfile = BytesIO()
        self.status: int | None = None

    def send_response(self, code: int, message: str | None = None) -> None:
        self.status = code

    def send_header(self, keyword: str, value: str) -> None:
        return

    def end_headers(self) -> None:
        return


@pytest.mark.parametrize("name", ["prepare", "finish", "release"])
def test_item5_old_workflow_paths_get_410_and_touch_nothing(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_JOBS_TOKEN", "jobs-token-test-value")

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a contract-1 call reached the reviewer")

    for runner in ("run_hermes_review_prepare", "run_hermes_review_finish", "run_hermes_review_release"):
        monkeypatch.setattr(f"jarvise.jobs.{runner}", boom)
    call = _JobsCall(f"/jobs/hermes-review/{name}")
    call._dispatch()
    assert call.status == 410
    body = json.loads(call.wfile.getvalue().decode("utf-8"))
    assert body["error"] == "contract"
    assert body["contract"] == 2


def test_item5_jobs_serves_the_reviewer_only_on_v2() -> None:
    reviewer = {path: action for (_method, path), action in ROUTES.items() if "hermes-review" in path}
    assert {path for path, action in reviewer.items() if action != "hermes_review_legacy"} == {
        "/jobs/hermes-review/v2/prepare",
        "/jobs/hermes-review/v2/finish",
        "/jobs/hermes-review/v2/release",
    }


def test_item5_workflow_calls_only_v2_paths() -> None:
    # A contract-1 jobs or hermes-ingest build has no /v2 path, so it answers
    # 404 and the claim expires spent: no extra fallback, no settlement.
    workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    urls = [str((node.get("parameters") or {}).get("url", "")) for node in workflow["nodes"]]
    reviewer = [url for url in urls if "hermes-review" in url or url.endswith("/review")]
    assert len(reviewer) == 7
    assert all("/v2/" in url for url in reviewer)


def test_item5_old_ingest_path_gets_410_and_does_not_spend_the_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _arm_adapter(tmp_path, monkeypatch)
    calls: list[Any] = []
    cfg = AdapterConfig()
    cfg.review_open_url = _opener("gpt-6.2-sol", calls)
    server, thread = _serve(cfg)
    port = server.server_address[1]
    try:
        ticket = _ticket(bundle={"a": 1}, now_ms=int(time.time() * 1000))
        body = json.dumps({"bundle": {"a": 1}, "ticket": ticket}).encode("utf-8")
        status, reply = _post(port, "/review", body, REVIEW_TOKEN)
        assert status == 410
        assert reply["error"] == "contract"
        assert calls == []
        # The ticket was not spent: the v2 path still accepts it once.
        status, reply = _post(port, "/v2/review", body, REVIEW_TOKEN)
        assert status == 200
        assert reply["ok"] is True
    finally:
        server.shutdown()
        thread.join(timeout=5)
