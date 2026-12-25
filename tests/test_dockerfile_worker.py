"""Worker image: torch is the CPU-only build. The PyPI wheel pulls the whole CUDA stack (about 3 GB
of downloads), which no service uses and which pushed a deploy build past its time limit."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.worker"
LOCK = ROOT / "requirements" / "worker.lock"


def test_worker_lock_has_cpu_torch_and_no_gpu_packages() -> None:
    pins = re.findall(
        r"^([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?==([^\s\\;]+)", LOCK.read_text(encoding="utf-8"), re.M
    )
    assert [version.endswith("+cpu") for name, version in pins if name == "torch"] == [True]
    assert [name for name, _ in pins if name.startswith(("nvidia-", "cuda-", "triton"))] == []


def test_worker_lock_has_no_notebooklm_and_keeps_fastmcp_for_the_context_server() -> None:
    text = LOCK.read_text(encoding="utf-8")
    assert not re.search(r"^notebooklm", text, re.M)
    assert re.search(r"^fastmcp==", text, re.M)


def test_worker_dockerfile_installs_the_lock_with_hashes_and_the_cpu_index() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\\\n", " ")
    install = next(line for line in text.splitlines() if "-r requirements/worker.lock" in line)
    assert "--require-hashes" in install
    assert "--extra-index-url https://download.pytorch.org/whl/cpu" in install
