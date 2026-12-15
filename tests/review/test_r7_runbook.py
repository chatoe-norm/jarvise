"""Round 7 MED 5: self-checks that tell round 7 from older builds, and the runbook order."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.review.support import ROOT
from tests.review.test_r7_served_profile import R5_PROFILE

from jarvise_intel import review_selfcheck
from jarvise_intel.hermes_profile import REVIEWER_PROFILE_SHA256
from jarvise_review import selfcheck

PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"


def _run(env: dict[str, str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, object]]:
    code = review_selfcheck.main(env)
    return code, json.loads(capsys.readouterr().out)


def test_ingest_selfcheck_passes_on_the_probed_profile(capsys: pytest.CaptureFixture[str]) -> None:
    code, out = _run({"JARVISE_HERMES_REVIEW_PROFILE_CONFIG": str(PROFILE)}, capsys)
    assert code == 0
    assert out == {
        "contract": 2,
        "problems": [],
        "profile_config": str(PROFILE),
        "profile_sha256_pin": REVIEWER_PROFILE_SHA256,
        "round": 7,
    }


def test_ingest_selfcheck_fails_on_the_r5_profile_or_no_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = tmp_path / "config.yaml"
    old.write_text(R5_PROFILE, encoding="utf-8")
    code, out = _run({"JARVISE_HERMES_REVIEW_PROFILE_CONFIG": str(old)}, capsys)
    assert code == 1
    problems = out["problems"]
    assert isinstance(problems, list) and problems[0] == "served_profile_not_probed"
    code, out = _run({}, capsys)
    assert (code, out["problems"]) == (1, ["profile_config_unset"])


def test_jobs_selfcheck_prints_the_round(capsys: pytest.CaptureFixture[str]) -> None:
    assert selfcheck.main() == 0
    assert json.loads(capsys.readouterr().out) == {"contract": 2, "round": 7}


def test_r7_runbook_order() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    section = text[text.index("## Round 7 (owner OK") : text.index("## Schema 56")]
    steps = [
        "1. **Jobs first.**",
        "python -m jarvise_review.selfcheck",
        "**Leave the n8n workflow active**",
        "status = 'claimed'",
        "then deactivate the workflow",
        "(**gate**)",
        "Rebuild and recreate `hermes`",
        "**then always recreate `hermes-ingest`**",
        "python -m jarvise_intel.review_selfcheck",
        "**401**",
        "`REVIEWER_ENABLED=1`",
    ]
    positions = [section.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "Do not enable unless the cap probe passes on the deploy commit" in section
    # r7 LOW 4: the out-of-band check of the file Hermes serves, before the ingest self-check.
    check = "exec -T hermes sha256sum /opt/data/profiles/reviewer/config.yaml"
    assert section.index("Rebuild and recreate §hermes§".replace("§", chr(96))) < section.index(check)
    assert section.index(check) < section.index("python -m jarvise_intel.review_selfcheck")


def test_owner_cap_45_alert_40_reserve_1() -> None:
    from jarvise_trader.catalog import settings_catalog

    defaults = {spec.key: spec.default for spec in settings_catalog()}
    assert defaults["LLM_BUDGET_CAP_USD_MO"] == 45
    assert defaults["LLM_BUDGET_ALERT_USD_MO"] == 40
    assert defaults["REVIEWER_MAX_COST_PER_RUN_USD"] == 1.0
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    assert "default is now **45 USD** (was 50)" in text
