"""compose_guard.py argument parsing: an option between the subcommand and its services
(as deploy-run.sh used to pass it) must not drop the services, on any Python version
(Python 3.12.x parse_args did)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra" / "deploy"))

import compose_guard  # noqa: E402

CONFIG = {
    "name": "jarvise",
    "services": {
        "jobs": {"image": "jarvise-worker:local", "build": {"context": "."}},
        "web": {"image": "jarvise-web:local", "build": {"context": "."}},
        "hermes": {"image": "jarvise-hermes:local", "build": {"context": "."}},
        "n8n": {"image": "n8nio/n8n:2.40.0"},
    },
}


@pytest.fixture
def frozen(tmp_path: Path) -> str:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(CONFIG), encoding="utf-8")
    return str(path)


def test_build_services_with_the_option_between_subcommand_and_services(
    frozen: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        compose_guard.main(["build-services", "--config-file", frozen, "jobs", "n8n", "web", "hermes"]) == 0
    )
    assert capsys.readouterr().out.split() == ["jobs", "web", "hermes"]  # n8n has no build; one per image


def test_image_with_the_option_between_subcommand_and_service(
    frozen: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert compose_guard.main(["image", "--config-file", frozen, "hermes"]) == 0
    assert capsys.readouterr().out.strip() == "jarvise-hermes:local"


def test_the_option_before_the_subcommand_gives_the_same_result(
    frozen: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert compose_guard.main(["--config-file", frozen, "build-services", "jobs", "web"]) == 0
    assert capsys.readouterr().out.split() == ["jobs", "web"]


def test_main_does_not_use_parse_args(frozen: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Version-independent: fails on any Python if main() goes back to parse_args."""

    def refuse(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        raise AssertionError("compose_guard.main must use parse_intermixed_args")

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", refuse)
    assert compose_guard.main(["build-services", "--config-file", frozen, "jobs", "web"]) == 0
    assert compose_guard.main(["image", "--config-file", frozen, "web"]) == 0
