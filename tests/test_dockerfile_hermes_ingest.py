"""hermes-ingest image: PyYAML is installed, pinned with hashes (the image crash-looped on
ModuleNotFoundError: No module named 'yaml'), and CI imports the reviewer modules in the image."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.hermes-ingest"
LOCK = ROOT / "requirements" / "hermes-ingest.lock"
WORKER_LOCK = ROOT / "requirements" / "worker.lock"
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _block(text: str, name: str) -> str:
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{name}=="))
    end = start + 1
    while end < len(lines) and lines[end].startswith(" "):
        end += 1
    return "\n".join(ln for ln in lines[start:end] if not ln.lstrip().startswith("#"))


def test_ingest_lock_pins_pyyaml_with_the_worker_lock_hashes() -> None:
    lock = _block(LOCK.read_text(encoding="utf-8"), "pyyaml")
    assert lock.splitlines()[0] == "pyyaml==6.0.3 \\"
    assert lock == _block(WORKER_LOCK.read_text(encoding="utf-8"), "pyyaml")
    assert len(re.findall(r"--hash=sha256:[0-9a-f]{64}", lock)) >= 70


def test_ingest_dockerfile_installs_the_lock_with_hashes_before_dropping_root() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY requirements/hermes-ingest.lock" in text
    install = re.search(r"pip install[^\n]*--require-hashes[^\n]*-r /tmp/hermes-ingest\.lock", text)
    assert install is not None
    assert text.index("COPY requirements/hermes-ingest.lock") < install.start() < text.index("\nUSER jarvise")


def test_ci_imports_the_reviewer_modules_inside_the_ingest_image() -> None:
    text = CI.read_text(encoding="utf-8")
    build = text.index("docker build -f infra/docker/Dockerfile.hermes-ingest -t jarvise-hermes-ingest:ci .")
    check = 'docker run --rm jarvise-hermes-ingest:ci python -c "import jarvise_intel.hermes_profile, jarvise_intel.review_selfcheck"'
    assert check in text and text.index(check) > build
