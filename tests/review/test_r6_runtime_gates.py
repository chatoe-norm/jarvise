"""Round 6 F2 runtime gates: the served profile, the bundle size, the reserve."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from tests.review.support import NOW_MS, Sink, cards_by_id, enabled_settings, insert_signal, open_review_db
from tests.review.test_hermes_ingest_review import _opener, _review, _settings
from tests.test_compose_env import _service_env

from jarvise_review.job import prepare_review

ROOT = Path(__file__).resolve().parents[2]
CARDS = cards_by_id("cards.json")
DEFAULT_PROFILE_CONFIG = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"


def _profile(tmp_path: Path, **agent: object) -> str:
    config = yaml.safe_load(DEFAULT_PROFILE_CONFIG.read_text(encoding="utf-8"))
    config["agent"].update(agent)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return str(path)


def test_ingest_default_profile_is_the_repo_profile_and_runs() -> None:
    settings = _settings()
    assert settings.profile_config == str(DEFAULT_PROFILE_CONFIG)
    calls: list[Any] = []
    code, reply = _review(settings, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    assert code == 200
    assert reply.get("error") != "profile_or_key"
    assert calls != []


@pytest.mark.parametrize("unsafe", ["retries", "missing", "empty"])
def test_ingest_refuses_a_run_on_an_unsafe_profile(tmp_path: Path, unsafe: str) -> None:
    path = {
        "retries": _profile(tmp_path, api_max_retries=3),
        "missing": str(tmp_path / "absent.yaml"),
        "empty": "",
    }[unsafe]
    settings = _settings(JARVISE_HERMES_REVIEW_PROFILE_CONFIG=path) if path else _settings()
    if not path:
        settings = settings.__class__(**{**settings.__dict__, "profile_config": ""})  # type: ignore[arg-type]
    calls: list[Any] = []
    code, reply = _review(settings, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    assert (code, reply["error"]) == (200, "profile_or_key")
    assert calls == []


def test_ingest_refuses_a_bundle_past_the_body_bound() -> None:
    settings = _settings(REVIEWER_MAX_BODY_BYTES="1024")
    calls: list[Any] = []
    big = {"a": "x" * 1100}
    code, reply = _review(settings, {"bundle": big}, open_url=_opener("gpt-6.2-sol", calls))
    assert (code, reply["error"]) == (200, "bundle_size")
    assert calls == []
    small = {"a": "x" * 900}
    code, reply = _review(settings, {"bundle": small}, open_url=_opener("gpt-6.2-sol", calls))
    assert reply.get("error") != "bundle_size"
    assert calls != []


def test_compose_mounts_the_profile_config_for_ingest() -> None:
    env = _service_env((ROOT / "docker-compose.yml").read_text(encoding="utf-8"), "hermes-ingest")
    # Round 7 HIGH: the file Hermes serves (tests/review/test_r7_served_profile.py).
    assert env["JARVISE_HERMES_REVIEW_PROFILE_CONFIG"] == "/served/hermes-reviewer/config.yaml"


@pytest.mark.parametrize(
    ("extra", "claims"),
    [
        ({}, True),
        # Round 9: 3 calls, 32 KiB body, 11,700 output tokens, answers resent = 0.98289 USD.
        ({"REVIEWER_MAX_COST_PER_RUN_USD": "0.98289"}, True),
        ({"REVIEWER_MAX_COST_PER_RUN_USD": "0.98288"}, False),
        ({"REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD": "20"}, False),
        # The fallback model counts too: its price alone can break the bound.
        ({"REVIEWER_PRICE_GPT61_OUTPUT_PER_MTOK_USD": "20"}, False),
        ({"REVIEWER_PRICE_GPT61_INPUT_PER_MTOK_USD": "4"}, False),
    ],
)
def test_prepare_claims_only_when_the_worst_case_fits_the_reserve(
    tmp_path: Path, extra: dict[str, str], claims: bool
) -> None:
    conn = open_review_db(tmp_path / "review.db")
    try:
        insert_signal(conn, "p1", sent_at_ms=NOW_MS)
        prepared = prepare_review(
            conn, now_ms=NOW_MS, settings=enabled_settings(**extra), cards={"p1": CARDS["P1"]}, send=Sink()
        )
        assert (prepared is not None) is claims
        rows = conn.execute("SELECT COUNT(*) FROM hermes_review").fetchone()[0]
        assert rows == (1 if claims else 0)
    finally:
        conn.close()
