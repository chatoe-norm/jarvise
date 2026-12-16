"""Round 8 HIGH: the worst case prices 3 calls (owner option (c))."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from tests.review.support import NOW_MS, Sink, cards_by_id, enabled_settings, insert_signal, open_review_db

from jarvise_intel import hermes_profile
from jarvise_review import spend
from jarvise_review.job import prepare_review

ROOT = Path(__file__).resolve().parents[2]
CARDS = cards_by_id("cards.json")
PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"


def _claims(tmp_path: Path, **extra: str) -> bool:
    conn = open_review_db(tmp_path / "review.db")
    try:
        insert_signal(conn, "p1", sent_at_ms=NOW_MS)
        prepared = prepare_review(
            conn, now_ms=NOW_MS, settings=enabled_settings(**extra), cards={"p1": CARDS["P1"]}, send=Sink()
        )
        rows = conn.execute("SELECT COUNT(*) FROM hermes_review").fetchone()[0]
        assert rows == (0 if prepared is None else 1)
        return prepared is not None
    finally:
        conn.close()


def test_r8_the_worst_case_prices_three_capped_calls() -> None:
    assert hermes_profile.REVIEWER_MAX_MODEL_CALLS_PER_RUN == 3
    assert hermes_profile.REVIEWER_OUTPUT_TOKEN_CAP == 11_700
    assert spend.MAX_REVIEW_BODY_BYTES == 32_768
    # Round 9: input 3 * (32,768 + 16,384) + (1 + 2) * 11,700 = 182,556 at 2.5
    # (call 3 may resend both earlier answers); output 3 * 11,700 = 35,100 at 15.
    assert hermes_profile.worst_case_run_tokens(32_768) == (182_556, 35_100)
    assert hermes_profile.worst_case_run_usd(32_768, 2.5, 15.0) == pytest.approx(0.98289)


def test_r9_the_largest_cap_that_fits_with_both_answers_resent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hermes_profile, "REVIEWER_OUTPUT_TOKEN_CAP", 12_025)
    assert hermes_profile.worst_case_run_usd(32_768, 2.5, 15.0) <= 1.0
    monkeypatch.setattr(hermes_profile, "REVIEWER_OUTPUT_TOKEN_CAP", 12_026)
    assert hermes_profile.worst_case_run_usd(32_768, 2.5, 15.0) > 1.0


@pytest.mark.parametrize(
    "patch",
    [
        # The round-7 profile: 3 calls at 16,384 output tokens and a 32 KiB body = 1.2288 USD.
        {"REVIEWER_OUTPUT_TOKEN_CAP": 16_384},
        # The round-8 profile once call 3 resends both answers: 12,627 tokens = 1.0315575 USD.
        {"REVIEWER_OUTPUT_TOKEN_CAP": 12_627},
        # The largest cap that fits 1 USD is 12,025; one more = 1.000005 USD.
        {"REVIEWER_OUTPUT_TOKEN_CAP": 12_026},
        # The round-7 body: 3 calls over 64 KiB at 11,700 output tokens = 1.22865 USD.
        {"MAX_REVIEW_BODY_BYTES": 65_536},
    ],
)
def test_r8_a_profile_whose_three_call_worst_case_passes_the_reserve_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patch: dict[str, int]
) -> None:
    assert _claims(tmp_path / "ok")
    for name, value in patch.items():
        monkeypatch.setattr(spend if name == "MAX_REVIEW_BODY_BYTES" else hermes_profile, name, value)
    assert _claims(tmp_path / "over") is False


def test_r8_a_served_profile_above_the_output_cap_is_refused() -> None:
    config = yaml.safe_load(PROFILE.read_text(encoding="utf-8"))
    assert hermes_profile.profile_problems(config) == []
    name = config["model"]["provider"]
    config["providers"][name]["extra_body"]["max_tokens"] = 16_384
    assert "output_cap" in hermes_profile.profile_problems(config)
