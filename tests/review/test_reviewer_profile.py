"""Reviewer profile gates A1, A2, A5, A6, and D4.

Toolsets go through the Hermes v0.23.4 loader when ``hermes_cli`` imports, and
through the mirrored loader otherwise. Checks call that loader. They do not
treat the YAML text as the result.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from tests.test_compose_env import _service_env

from jarvise_intel.hermes_profile import (
    API_SERVER_DEFAULT_TOOLSETS,
    enabled_api_server_toolsets,
    enabled_toolset_names,
    load_profile_config,
    memory_flags,
    profile_problems,
    served_profile_names,
    system_prompt,
)
from jarvise_trader.catalog import settings_catalog

ROOT = Path(__file__).resolve().parents[2]
PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
SOUL = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "SOUL.md"
INSTALLER = ROOT / "infra" / "docker" / "install_hermes_reviewer_profile.py"
INIT = ROOT / "infra" / "docker" / "init-hermes-plugins.sh"
COMPOSE = ROOT / "docker-compose.yml"


def _load() -> dict:
    return load_profile_config(PROFILE)


def _closed(config: dict) -> None:
    problems = profile_problems(config)
    if problems:
        raise AssertionError(",".join(problems))


def _installer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("install_hermes_reviewer_profile", INSTALLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a1_reviewer_profile_tools_are_empty() -> None:
    config = _load()
    assert enabled_api_server_toolsets(config) == []
    _closed(config)
    assert memory_flags(config) == (False, False)
    soul = SOUL.read_text(encoding="utf-8")
    assert "range_pos" in soul
    assert "JSON" in soul


def test_e2_toolsets_body_passes_only_when_every_enabled_flag_is_false() -> None:
    """The pinned GET /v1/toolsets body is a catalog, not an empty list."""
    catalog = {
        "object": "list",
        "platform": "api_server",
        "data": [
            {"name": "terminal", "enabled": False, "configured": True, "tools": []},
            {"name": "web", "enabled": False, "configured": False, "tools": []},
        ],
    }
    assert enabled_toolset_names(catalog) == []
    mutated = {
        "object": "list",
        "platform": "api_server",
        "data": [{"name": "terminal", "enabled": True, "configured": True, "tools": []}],
    }
    assert enabled_toolset_names(mutated) == ["terminal"]
    with pytest.raises(ValueError, match="toolsets_shape"):
        enabled_toolset_names({"object": "list", "data": []})


def test_a2_terminal_mutation_is_detected() -> None:
    config = _load()
    config["platform_toolsets"]["api_server"] = ["terminal"]
    assert "terminal" in enabled_api_server_toolsets(config)
    with pytest.raises(AssertionError, match="tools"):
        _closed(config)


def test_a2_mcp_server_mutation_is_detected() -> None:
    config = _load()
    config["mcp_servers"] = {"probe": {"enabled": True, "command": "true"}}
    assert enabled_api_server_toolsets(config) == []
    _closed(config)
    config["platform_toolsets"]["api_server"] = ["probe"]
    assert enabled_api_server_toolsets(config) == ["probe"]
    with pytest.raises(AssertionError, match="tools"):
        _closed(config)


def test_a5_missing_api_server_key_loads_default_toolsets() -> None:
    config = _load()
    del config["platform_toolsets"]["api_server"]
    loaded = enabled_api_server_toolsets(config)
    assert loaded == list(API_SERVER_DEFAULT_TOOLSETS)
    assert len(loaded) == 14
    assert "terminal" in loaded
    assert "file" in loaded
    with pytest.raises(AssertionError, match="tools"):
        _closed(config)


def test_a6_memory_off_omits_store_block() -> None:
    config = _load()
    prompt = system_prompt(
        config,
        SOUL.read_text(encoding="utf-8"),
        memory_entries=["secret-memory-note"],
        user_entries=["secret-user-note"],
    )
    assert "MEMORY (your personal notes)" not in prompt
    assert "USER PROFILE (who the user is)" not in prompt
    assert "secret-memory-note" not in prompt
    assert "secret-user-note" not in prompt


def test_a6_memory_flag_mutation_injects_store_block() -> None:
    config = _load()
    config["memory"]["memory_enabled"] = True
    prompt = system_prompt(
        config,
        "soul",
        memory_entries=["secret-memory-note"],
        user_entries=["secret-user-note"],
    )
    assert "MEMORY (your personal notes)" in prompt
    assert "secret-memory-note" in prompt
    assert "USER PROFILE (who the user is)" not in prompt
    with pytest.raises(AssertionError, match="memory"):
        _closed(config)


def test_d4_fallback_providers_stay_empty() -> None:
    assert _load()["fallback_providers"] == []
    _closed(_load())


def test_d4_fallback_providers_mutation_is_detected() -> None:
    config = _load()
    config["fallback_providers"] = ["openrouter"]
    with pytest.raises(AssertionError, match="fallback_providers"):
        _closed(config)


def test_install_copies_profile_and_leaves_env(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "config.yaml").write_text(PROFILE.read_text(encoding="utf-8"), encoding="utf-8")
    (source / "SOUL.md").write_text(SOUL.read_text(encoding="utf-8"), encoding="utf-8")
    (source / ".env").write_text("API_SERVER_KEY=do-not-copy\n", encoding="utf-8")
    home = tmp_path / "home"
    dest = home / "profiles" / "reviewer"
    dest.mkdir(parents=True)
    env_file = dest / ".env"
    env_file.write_text("API_SERVER_KEY=keep\n", encoding="utf-8")
    before = env_file.read_bytes()
    _installer().install_reviewer_profile(home, source)
    assert env_file.read_bytes() == before
    assert "do-not-copy" not in env_file.read_text(encoding="utf-8")
    assert (dest / "config.yaml").read_text(encoding="utf-8") == (source / "config.yaml").read_text(
        encoding="utf-8"
    )
    assert served_profile_names(home) == ("default", "reviewer")
    init = INIT.read_text(encoding="utf-8")
    assert "install_hermes_reviewer_profile.py" in init
    assert init.index('--seed "${HERMES_HOME}/config.yaml"') < init.index(
        "install_hermes_reviewer_profile.py"
    )


def test_jobs_compose_forwards_reviewer_catalog_env() -> None:
    jobs = _service_env(COMPOSE.read_text(encoding="utf-8"), "jobs")
    hermes = _service_env(COMPOSE.read_text(encoding="utf-8"), "hermes")
    assert "hermes-profile-reviewer:ro" in COMPOSE.read_text(encoding="utf-8")
    for spec in settings_catalog():
        if spec.key.startswith("REVIEWER_") or spec.key.startswith("LLM_BUDGET_"):
            assert jobs.get(spec.env) == f"${{{spec.env}:-}}", spec.env
    assert "JARVISE_HERMES_REVIEW_API_KEY" not in hermes
    assert "JARVISE_HERMES_REVIEW_API_KEY" not in jobs


def test_f2_profile_caps_one_call_and_its_output() -> None:
    config = _load()
    assert profile_problems(config) == []
    entry = config["providers"][config["model"]["provider"]]
    assert entry["base_url"] == "https://openrouter.ai/api/v1"
    assert entry["key_env"] == "OPENROUTER_API_KEY"
    assert entry["extra_body"] == {"max_tokens": 11700}
    assert config["agent"]["max_turns"] == 1


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("agent", "max_turns"), 2, "max_turns"),
        (("agent", "max_turns"), True, "max_turns"),
        (("providers", "reviewer-openrouter", "extra_body", "max_tokens"), 16385, "output_cap"),
        (("providers", "reviewer-openrouter", "extra_body", "max_tokens"), "16384", "output_cap"),
        (("providers", "reviewer-openrouter", "base_url"), "https://example.com/v1", "output_cap"),
        (("model", "provider"), "openrouter", "output_cap"),
    ],
)
def test_f2_run_cap_mutation_is_detected(path: tuple[str, ...], value: object, problem: str) -> None:
    config = _load()
    node = config
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert problem in profile_problems(config)


def test_f2_probe_script_targets_the_local_gateway_only() -> None:
    text = (ROOT / "scripts" / "hermes-reviewer-cap-probe.py").read_text(encoding="utf-8")
    assert 'LOOPBACK = "127.0.0.1"' in text
    assert 'entry["base_url"] = fake' in text
    assert '"/p/reviewer/v1/runs"' in text
    # Allowlisted env only: no box secret (TELEGRAM_BOT_TOKEN, BINANCE_*) reaches Hermes.
    assert 'ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ", "PYTHONDONTWRITEBYTECODE")' in text
    assert "if k in ENV_ALLOW}" in text
    assert "os.environ.copy" not in text and "dict(os.environ)" not in text


def test_n3_runbook_states_the_profile_cap_and_keeps_the_key_limit() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    assert "no supported per-profile output cap" not in text
    assert "extra_body.max_tokens" in text
    assert "agent.max_turns: 1" in text
    assert "dedicated reviewer OpenRouter key with a credit limit" in text
    assert "## Schema 56 → 57" in text
    assert "Backup first." in text
    assert "PRAGMA user_version = 56" in text


def test_n1_runbook_promises_no_relayed_refund() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    assert "unless release was called with" not in text
    assert "only a signed \u0060429 busy\u0060 receipt for the open attempt refunds" in text


def test_round5_runbook_names_deploy_order_rotation_and_reset() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    assert "reservation released" not in text
    assert "**Deploy order:**" in text
    assert "**Rotate keys only with the reviewer off.**" in text
    assert "**Key-limit reset.**" in text
    assert "410 `contract`" in text
    assert "provisional:<micro-USD>" in text


@pytest.mark.parametrize(
    ("path", "value", "problem"),
    [
        (("agent", "api_max_retries"), 3, "api_max_retries"),
        (("agent", "api_max_retries"), True, "api_max_retries"),
        (("agent", "auto_recovery_cycles"), 5, "auto_recovery_cycles"),
        (("auxiliary", "free_only"), False, "auxiliary_free_only"),
        (("auxiliary", "title_generation", "enabled"), True, "auxiliary_title_generation"),
        (("auxiliary", "background_review", "enabled"), True, "auxiliary_background_review"),
    ],
)
def test_r6_extra_paid_call_mutation_is_detected(path: tuple[str, ...], value: object, problem: str) -> None:
    config = _load()
    node = config
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    assert problem in profile_problems(config)


def test_r6_missing_auxiliary_section_is_refused() -> None:
    config = _load()
    del config["auxiliary"]
    problems = profile_problems(config)
    for name in ("auxiliary_free_only", "auxiliary_title_generation", "auxiliary_background_review"):
        assert name in problems


def test_r6_worst_case_at_the_body_ceiling_fits_the_reserve() -> None:
    from jarvise_intel.hermes_profile import worst_case_run_usd
    from jarvise_intel.review_settings import MAX_REVIEW_BODY_BYTES

    specs = {spec.key: spec for spec in settings_catalog()}
    reserve = float(specs["REVIEWER_MAX_COST_PER_RUN_USD"].default)
    inp = max(float(specs[k].default) for k in specs if k.startswith("REVIEWER_PRICE_") and "INPUT" in k)
    out = max(float(specs[k].default) for k in specs if k.startswith("REVIEWER_PRICE_") and "OUTPUT" in k)
    assert (inp, out) == (2.5, 15.0)
    # Round 9: 3 calls; (3 * (32,768 + 16,384) + 3 * 11,700) * 2.5 + 3 * 11,700 * 15, per 1M.
    assert worst_case_run_usd(MAX_REVIEW_BODY_BYTES, inp, out) == pytest.approx(0.98289)
    assert worst_case_run_usd(MAX_REVIEW_BODY_BYTES, inp, out) <= reserve
    # The derived ceiling in the runbook: one byte more passes the reserve.
    assert worst_case_run_usd(35_049, inp, out) <= reserve < worst_case_run_usd(35_050, inp, out)


def test_r6_body_bytes_above_the_ceiling_fall_back_to_default() -> None:
    from jarvise_intel.review_settings import load_review_settings

    assert load_review_settings({"REVIEWER_MAX_BODY_BYTES": "32768"}).max_body_bytes == 32768
    assert load_review_settings({"REVIEWER_MAX_BODY_BYTES": "32769"}).max_body_bytes == 32768
    assert load_review_settings({"REVIEWER_MAX_BODY_BYTES": "65536"}).max_body_bytes == 32768
    assert load_review_settings({"REVIEWER_MAX_BODY_BYTES": "5000000"}).max_body_bytes == 32768
    assert load_review_settings({"REVIEWER_MAX_BODY_BYTES": "2048"}).max_body_bytes == 2048


def test_r6_probe_evidence_counts_every_paid_call() -> None:
    import json

    from jarvise_intel.hermes_profile import (
        REVIEWER_MAX_MODEL_CALLS_PER_RUN,
        REVIEWER_OUTPUT_TOKEN_CAP,
        REVIEWER_PROFILE_SHA256,
    )

    text = (ROOT / "scripts" / "hermes-reviewer-cap-probe.py").read_text(encoding="utf-8")
    assert "MAX_MODEL_CALLS_PER_RUN = REVIEWER_MAX_MODEL_CALLS_PER_RUN\n" in text
    # Round 8: 3 calls are in the bound, so every scenario passes.
    for name, target in (
        ("hermes-cap-probe-v0.23.4.json", "source"),
        ("hermes-cap-probe-v0.23.4-image.json", "image"),
    ):
        report = json.loads((ROOT / "docs" / "ops" / "evidence" / name).read_text())
        assert report["target"] == target
        assert report["pass"] is True
        assert [item["scenario"] for item in report["results"] if not item["pass"]] == []
        assert report["profile_sha256"] == REVIEWER_PROFILE_SHA256
        assert report["openai_sdk"] == ["2.54.0"]
        assert report["profile"] == "config/hermes/profiles/reviewer/config.yaml"
        assert {item["scenario"] for item in report["results"]} >= {
            "stop",
            "length",
            "error5xx_all",
            "drop_all",
            # Round 9: full-cap answers, resent on later calls within the envelope.
            "full_stop",
            "full_length",
            "full_length_then_empty",
        }
        for item in report["results"]:
            posts = [req for req in item["requests"] if req["method"] == "POST"]
            assert 1 <= len(posts) == item["expected_model_calls"] <= REVIEWER_MAX_MODEL_CALLS_PER_RUN
            assert all(item["checks"].values()), item["scenario"]
            for req in posts:
                assert req["body"]["max_tokens"] == REVIEWER_OUTPUT_TOKEN_CAP
                assert req["body"]["model"] == "gpt-6.2-sol"
                assert not req["body"].get("stream")
                assert req["tools"] == 0
        if target == "source":
            assert report["hermes_commit"] == "8fc0374447313e276f6b9a2764bfc750190c966a"
        else:
            assert report["image_manifest_sha256"] == (
                "3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
            )


def test_r6_runbook_drains_gates_and_smokes_before_enabling() -> None:
    text = (ROOT / "docs" / "ops" / "hermes-reviewer.md").read_text(encoding="utf-8")
    section = text[text.index("## Round 6 (owner OK 2026-12-15 10:49 ICT)") :]
    for phrase in (
        "**Leave the n8n workflow active**",
        "see `PASS` (**gate**)",
        "Rebuild and recreate `hermes`",
        "profile_problems(load_profile_config(",
        "/opt/data/profiles/reviewer/config.yaml",
        "expect **401**",
        "/v2/review",
        "meter:openrouter_key",
        "0.98289 USD",
        "`LLM_BUDGET_CAP_USD_MO` defaults to 45 USD",
        "45 USD holds 45 runs and 50 USD holds 50",
    ):
        assert phrase in section, phrase
    assert section.index("**Leave the n8n workflow active**") < section.index("(**gate**)")
    assert section.index("(**gate**)") < section.index("`REVIEWER_ENABLED=1`")
