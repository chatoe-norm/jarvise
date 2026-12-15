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
    over = {
        name for name, item in sequences.items() if item["model_calls"] > REVIEWER_MAX_MODEL_CALLS_PER_RUN
    }
    assert over == THREE_CALL_SWEEP == set(report["over_bound"])
    assert max(item["model_calls"] for item in sequences.values()) == 3
    assert report["pass"] is False


def test_the_dockerfile_pins_the_probed_image() -> None:
    text = (ROOT / "infra" / "docker" / "Dockerfile.hermes").read_text(encoding="utf-8")
    assert f"FROM nousresearch/hermes-agent@sha256:{IMAGE_DIGEST}\n" in text


def test_the_runbook_keeps_the_3_call_finding_open() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    section = text[text.index("### Worst case per run") : text.index("## Round 5 (owner OK")]
    for phrase in (
        "open owner decision",
        "1.4336 USD",
        "model.streaming: false",
        "gate stays closed",
        "0.94208 USD",
    ):
        assert phrase in section, phrase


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
    assert module.MAX_MODEL_CALLS_PER_RUN == REVIEWER_MAX_MODEL_CALLS_PER_RUN == 2
    assert module.SCENARIOS["length_then_empty"].expected == 3
    assert module.SCENARIOS["reasoning_cut"].expected == 3
    assert all(
        s.expected <= 2
        for n, s in module.SCENARIOS.items()
        if n not in {"length_then_empty", "reasoning_cut"}
    )
    assert Path(module.PROFILE) == PROFILE
