"""Round 7 MED 3: streaming off, the extra-turn guards, and the image evidence."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import ROOT

from jarvise_intel.hermes_profile import (
    REVIEWER_MAX_MODEL_CALLS_PER_RUN,
    REVIEWER_PROFILE_SHA256,
    load_profile_config,
    profile_problems,
)

PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
EVIDENCE = ROOT / "docs" / "ops" / "evidence"
IMAGE_DIGEST = "3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
# Open owner decision: length, then an empty summary, then its one retry.
THREE_CALL_SWEEP = {f"length,empty,{last}" for last in ("drop", "e429", "e500", "empty", "length")}


def _config() -> dict[str, Any]:
    return load_profile_config(PROFILE)


def test_the_committed_profile_turns_streaming_and_the_guards_off() -> None:
    config = _config()
    assert config["model"]["streaming"] is False
    assert config["agent"]["intent_ack_continuation"] is False
    assert config["agent"]["stall_guards"] is False
    assert profile_problems(config) == []


@pytest.mark.parametrize(
    ("section", "key", "value", "problem"),
    [
        ("model", "streaming", True, "model_streaming"),
        ("model", "streaming", None, "model_streaming"),
        ("model", "streaming", "false", "model_streaming"),
        ("agent", "intent_ack_continuation", True, "intent_ack_continuation"),
        ("agent", "intent_ack_continuation", None, "intent_ack_continuation"),
        ("agent", "stall_guards", True, "stall_guards"),
        ("agent", "stall_guards", None, "stall_guards"),
    ],
)
def test_each_call_count_setting_is_gated(section: str, key: str, value: Any, problem: str) -> None:
    config = copy.deepcopy(_config())
    if value is None:
        del config[section][key]
    else:
        config[section][key] = value
    assert problem in profile_problems(config)


def _load(name: str) -> dict[str, Any]:
    payload = json.loads((EVIDENCE / name).read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def test_the_round6_profile_made_3_calls_on_the_image() -> None:
    report = _load("hermes-cap-probe-v0.23.4-image-round6-profile.json")
    assert report["target"] == "image"
    assert report["image_manifest_sha256"] == IMAGE_DIGEST
    calls = {item["scenario"]: item["model_calls"] for item in report["results"]}
    assert calls["e500_then_length"] == 3
    assert report["stream_on_sweep"]["model_calls_histogram"] == {"2": 72, "3": 9}


def test_the_streaming_off_sweep_covers_every_sequence_and_names_the_3_call_ones() -> None:
    report = _load("hermes-cap-probe-v0.23.4-image-sweep.json")
    assert report["image_manifest_sha256"] == IMAGE_DIGEST
    assert (report["actions"], report["depth"]) == (["e500", "drop", "length", "e429", "empty"], 3)
    sequences = report["sequences"]
    assert len(sequences) == 125
    assert all(item["capped"] for item in sequences.values())
    assert all(item["model_calls"] >= 1 for item in sequences.values())
    # Round 8: the 3-call sequences are inside the bound; none makes a 4th call.
    three = {name for name, item in sequences.items() if item["model_calls"] == 3}
    assert three == THREE_CALL_SWEEP
    assert max(item["model_calls"] for item in sequences.values()) == REVIEWER_MAX_MODEL_CALLS_PER_RUN == 3
    assert report["over_bound"] == []
    assert report["profile_sha256"] == REVIEWER_PROFILE_SHA256
    assert report["pass"] is True


def test_the_dockerfile_pins_the_probed_image() -> None:
    text = (ROOT / "infra" / "docker" / "Dockerfile.hermes").read_text(encoding="utf-8")
    assert f"FROM nousresearch/hermes-agent@sha256:{IMAGE_DIGEST}\n" in text


def test_the_runbook_states_the_round8_3_call_bound() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    section = text[text.index("### Worst case per run") : text.index("## Round 5 (owner OK")]
    for phrase in (
        "probe PASS, 1.7% headroom",
        "1.4336 USD",
        "model.streaming: false",
        "3 · (32,768 + 16,384) + 3 · 11,700 = 182,556",
        "3 · 11,700 = 35,100",
        "0.98289 USD",
        "= 35,049 bytes",
        "217,656 tokens",
    ):
        assert phrase in section, phrase


def test_probe_counts_fail_a_case_with_no_call_or_past_the_bound() -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "cap_probe_count", ROOT / "scripts" / "hermes-reviewer-cap-probe.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cap_probe_count"] = module
    spec.loader.exec_module(module)
    ok = module.call_count_ok
    # r7 LOW 5: 0 upstream calls is not a pass, in a sweep (-1) or a named case.
    assert (ok(0, -1), ok(0, 0), ok(1, -1), ok(3, -1), ok(4, -1)) == (False, False, True, True, False)
    assert (ok(3, 3), ok(2, 3), ok(4, 4)) == (True, False, False)


@pytest.mark.parametrize("shard", ["1/1", "3/3", "0/0", "-1/3", "x/3", "1"])
def test_r9_a_sweep_shard_that_runs_nothing_is_refused(monkeypatch: pytest.MonkeyPatch, shard: str) -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "cap_probe_shard", ROOT / "scripts" / "hermes-reviewer-cap-probe.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cap_probe_shard"] = module
    spec.loader.exec_module(module)
    ran: list[str] = []

    def fake_run(name: str, *_args: object) -> dict[str, bool]:
        ran.append(name)
        return {"pass": True}

    monkeypatch.setattr(module, "run_scenario", fake_run)
    argv = ["probe", "--hermes-src", "/nonexistent", "--sweep", "e500,drop", "--depth", "1", "--shard", shard]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 2
    assert ran == []
    # r8 LOW 5: a report with no case fails; all([]) would pass it.
    assert module.report_passes([]) is False
    assert module.report_passes([{"pass": True}]) is True
    assert (
        module.report_passes([{"pass": True}, {"scenario": "x", "error": "gateway did not start"}]) is False
    )


def test_r9_the_resend_check_allows_n_earlier_answers_on_call_n() -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "cap_probe_resend", ROOT / "scripts" / "hermes-reviewer-cap-probe.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cap_probe_resend"] = module
    spec.loader.exec_module(module)
    ok = module.resend_within_envelope
    cap = 11_700
    # The source probe's full_length_then_empty: 3,212 / 15,351 / 15,351 bytes beyond the input.
    assert ok([3_212, 15_351, 15_351], cap) is True
    assert ok([16_384, 16_384 + cap, 16_384 + 2 * cap], cap) is True
    assert ok([16_385], cap) is False
    assert ok([3_000, 16_384 + cap + 1], cap) is False
    assert ok([3_000], None) is False


def test_probe_scenarios_expect_the_3_call_runs() -> None:
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "cap_probe", ROOT / "scripts" / "hermes-reviewer-cap-probe.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["cap_probe"] = module
    spec.loader.exec_module(module)
    assert module.MAX_MODEL_CALLS_PER_RUN == REVIEWER_MAX_MODEL_CALLS_PER_RUN == 3
    assert module.SCENARIOS["length_then_empty"].expected == 3
    assert module.SCENARIOS["reasoning_cut"].expected == 3
    # Round 9: a full-cap first answer, then an empty summary and its retry.
    assert module.SCENARIOS["full_length_then_empty"].expected == 3
    assert all(
        s.expected <= 2
        for n, s in module.SCENARIOS.items()
        if n not in {"length_then_empty", "reasoning_cut", "full_length_then_empty"}
    )
    assert Path(module.PROFILE) == PROFILE
