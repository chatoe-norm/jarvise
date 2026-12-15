"""The retired openclaw cleanup runs inside the paper span (paper_deploy.retire_openclaw).

Behaviour (label scope, warnings, ids) is tested in test_deploy_paper_span.py with
the fake host; this file pins where it runs.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import paper_deploy as pd  # noqa: E402

RUN = ROOT / "infra" / "deploy" / "deploy-run.sh"


def test_the_shell_no_longer_removes_containers() -> None:
    text = RUN.read_text(encoding="utf-8")
    assert "docker rm" not in text and "docker network rm" not in text
    assert "retire_openclaw" not in text


def test_retire_runs_after_the_writers_settled_and_through_the_span() -> None:
    body = inspect.getsource(pd._run_span)
    assert body.index("verify_same(") < body.index("retire_openclaw(span)")
    retire = inspect.getsource(pd.retire_openclaw)
    assert "span.mutate(" in retire and "name=" not in retire
