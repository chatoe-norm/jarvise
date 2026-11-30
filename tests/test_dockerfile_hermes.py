"""Contract tests for the custom Hermes gateway image.

These checks read the Dockerfile and import a copied package layout.
They do not pull the 4.65 GB base image.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.hermes"
PIN = "nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
_FORBIDDEN = (
    ".env",
    "secrets",
    "REDIS",
    "BINANCE",
    "TELEGRAM",
    "JARVISE_LIVE_TRADING",
    "live-trading",
    "live_trading",
)


def _instructions(text: str) -> list[str]:
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buf and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
            continue
        logical.append((buf + stripped).strip())
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    return logical


def _copy_sources(line: str) -> list[str]:
    parts = line.split()
    assert parts[0].upper() == "COPY"
    args: list[str] = []
    index = 1
    while index < len(parts):
        token = parts[index]
        if token.startswith("--"):
            if "=" not in token:
                index += 1
            index += 1
            continue
        args.append(token)
        index += 1
    assert len(args) >= 2
    return args[:-1]


def test_dockerfile_hermes_pins_base_and_copies_only_trader() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    instructions = _instructions(text)
    froms = [line for line in instructions if line.upper().startswith("FROM ")]
    assert froms == [f"FROM {PIN}"]
    copies = [line for line in instructions if line.upper().startswith("COPY")]
    assert len(copies) == 1
    assert _copy_sources(copies[0]) == ["src/jarvise_trader"]
    assert "${JARVISE_TRADER_ROOT}/jarvise_trader" in copies[0]
    assert "--chown=${HERMES_UID}:${HERMES_GID}" in copies[0]
    heads = {line.split()[0].upper() for line in instructions}
    assert heads.isdisjoint({"ENTRYPOINT", "CMD", "USER"})
    assert "ARG HERMES_UID=10000" in instructions
    assert "ARG HERMES_GID=10000" in instructions
    assert "ARG JARVISE_TRADER_ROOT=/opt/jarvise/src" in instructions
    assert any(
        line.startswith("ENV ") and "PYTHONPATH=${JARVISE_TRADER_ROOT}" in line for line in instructions
    )
    lowered = text.lower()
    assert "pip install" not in lowered
    assert "requirements" not in lowered
    assert "jarvise_intel" not in text
    for needle in _FORBIDDEN:
        assert needle not in text, needle
    for name in ("Dockerfile.hermes-ingest", "Dockerfile.hermes-egress"):
        sibling = (ROOT / "infra" / "docker" / name).read_text(encoding="utf-8")
        assert "jarvise_trader" not in sibling


def test_stage_a_doc_records_the_library_bake() -> None:
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    assert "jarvise-hermes:local" in doc
    assert "import jarvise_trader" in doc
    assert "build hermes-egress hermes hermes-ingest" in doc
    assert "up -d hermes-egress" in doc
    assert "up -d hermes" in doc
    assert "up -d hermes-ingest" in doc
    assert "does not wire S4" in doc
    assert "does not enable trading" in doc
    assert "does not require a `.env` change" in doc
    assert "4.65 GB" in doc
    assert "Contract tests cover the gateway Dockerfile" in doc
    assert "omits `--profile hermes`" in doc
    assert "Do not `down -v`" in doc


def test_jarvise_trader_imports_from_a_trader_root_copy(tmp_path: Path) -> None:
    root = tmp_path / "opt" / "jarvise" / "src"
    dest = root / "jarvise_trader"
    shutil.copytree(
        ROOT / "src" / "jarvise_trader",
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root)
    probe = "import pathlib, jarvise_trader; print(pathlib.Path(jarvise_trader.__file__).resolve())"
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    loaded = Path(result.stdout.strip())
    assert loaded.is_file()
    assert dest.resolve() in loaded.parents
