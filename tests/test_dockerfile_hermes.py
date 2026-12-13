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

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.hermes"
FIRECRAWL_REQS = ROOT / "infra" / "docker" / "hermes-firecrawl-requirements.txt"
PIN = "nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
FIRECRAWL_BUILDER = "python:3.14.0-slim-bookworm"
_REQS_NAME = "hermes-firecrawl-requirements.txt"
_SITE_PACKAGES = "/opt/hermes/.venv/lib/python3.14/site-packages"
# Wheel sha256 from PyPI. Dist-info names are what pip --target writes.
_FIRECRAWL_PINS = (
    (
        "firecrawl-py==4.53.2",
        "7619d29408c17da45fae4a2d6b96dbc0d34304f6df37e22258e0d91f9059f9e9",
        "firecrawl_py-4.53.2.dist-info",
    ),
    (
        "nest-asyncio==1.6.0",
        "87af6efd6b5e897c81050477ef65c62e2b2f35d51703cae01aff2905b1852e1c",
        "nest_asyncio-1.6.0.dist-info",
    ),
    (
        "python-dotenv==1.2.4",
        "42269a8a5b3fd54ffa6f3d84b18abed50064717576b4ecf03dc4a55d8aa04fdc",
        "python_dotenv-1.2.4.dist-info",
    ),
)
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
    """Join Dockerfile logical lines.

    A trailing ``\\`` continues an instruction. Blank lines and ``#`` comment
    lines are not part of the instruction, including while that continuation
    is still open. Docker drops those lines and keeps joining.
    """
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
            continue
        logical.append((buf + stripped).strip())
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    return logical


_FORBIDDEN_HEADS = frozenset({"ENTRYPOINT", "CMD", "USER", "ADD"})
_EXPORTED_IDS = frozenset({"HERMES_UID", "HERMES_GID"})
_COPY_LINE = (
    "COPY --chown=${HERMES_UID}:${HERMES_GID} src/jarvise_trader ${JARVISE_TRADER_ROOT}/jarvise_trader"
)


def _take_env_key(token: str, keys: set[str]) -> None:
    token = token.strip()
    if "=" not in token:
        return
    key, _value = token.split("=", 1)
    if key:
        keys.add(key)


def _env_keys(instruction: str) -> set[str]:
    """Names assigned by one logical ENV instruction.

    Equals-form values may be quoted. A build ARG is not an assignment here.
    """
    body = instruction.split(None, 1)[1].strip()
    if not body:
        return set()
    first = body.split(None, 1)[0]
    if "=" not in first:
        return {first}
    keys: set[str] = set()
    buf: list[str] = []
    quote: str | None = None
    for ch in body:
        if quote is not None:
            if ch == quote:
                quote = None
            else:
                buf.append(ch)
            continue
        if ch in {'"', "'"}:
            quote = ch
            continue
        if ch.isspace():
            _take_env_key("".join(buf), keys)
            buf = []
            continue
        buf.append(ch)
    _take_env_key("".join(buf), keys)
    return keys


def _requirement_pins(text: str) -> list[tuple[str, str]]:
    """Return (name==version, sha256) for each hash-pinned requirement line."""
    logical: list[str] = []
    buf = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buf += stripped[:-1].rstrip() + " "
            continue
        logical.append((buf + stripped).strip())
        buf = ""
    if buf.strip():
        logical.append(buf.strip())
    pins: list[tuple[str, str]] = []
    for line in logical:
        parts = line.split()
        name = parts[0]
        assert "==" in name
        hashes = [part.split("sha256:", 1)[1] for part in parts if part.startswith("--hash=sha256:")]
        assert len(hashes) == 1, line
        assert [part for part in parts[1:] if not part.startswith("--hash=")] == []
        pins.append((name, hashes[0]))
    return pins


def _assert_gateway_dockerfile(text: str) -> None:
    instructions = _instructions(text)
    froms = [line for line in instructions if line.upper().startswith("FROM ")]
    assert froms == [f"FROM {FIRECRAWL_BUILDER} AS firecrawl-pkgs", f"FROM {PIN}"]
    copies = [line for line in instructions if line.upper().startswith("COPY")]
    assert len(copies) == 5
    assert _copy_sources(copies[0]) == [f"infra/docker/{_REQS_NAME}"]
    assert copies[0].endswith(f"/tmp/{_REQS_NAME}")
    assert _copy_sources(copies[1]) == ["src/jarvise_trader"]
    assert "${JARVISE_TRADER_ROOT}/jarvise_trader" in copies[1]
    assert "--chown=${HERMES_UID}:${HERMES_GID}" in copies[1]
    assert copies[2].startswith("COPY --from=firecrawl-pkgs ")
    assert "--chown" not in copies[2]
    assert "/opt/firecrawl-pkgs/." in copies[2]
    assert copies[2].endswith(f"{_SITE_PACKAGES}/")
    assert copies[3] == (
        "COPY infra/docker/jarvise_runtime_identity.py /opt/hermes/gateway/jarvise_runtime_identity.py"
    )
    assert copies[4] == (
        "COPY infra/docker/hermes_runtime_identity_patch.py /tmp/hermes_runtime_identity_patch.py"
    )
    runs = [
        line
        for line in instructions
        if line.startswith("RUN ") and "hermes_runtime_identity_patch.py" in line
    ]
    assert len(runs) == 1
    assert "/opt/hermes/.venv/bin/python /tmp/hermes_runtime_identity_patch.py /opt/hermes" in runs[0]
    assert "chmod a+r /opt/hermes/gateway/jarvise_runtime_identity.py" in runs[0]
    assert "rm -f /tmp/hermes_runtime_identity_patch.py" in runs[0]
    heads = {line.split()[0].upper() for line in instructions}
    assert heads.isdisjoint(_FORBIDDEN_HEADS)
    assert "ARG HERMES_UID=10000" in instructions
    assert "ARG HERMES_GID=10000" in instructions
    assert "ARG JARVISE_TRADER_ROOT=/opt/jarvise/src" in instructions
    exported: set[str] = set()
    for line in instructions:
        if line.split()[0].upper() == "ENV":
            exported |= _env_keys(line)
    assert exported.isdisjoint(_EXPORTED_IDS)
    assert any(
        line.startswith("ENV ") and "PYTHONPATH=${JARVISE_TRADER_ROOT}" in line for line in instructions
    )
    pip_lines = [line for line in instructions if "pip install" in line.lower()]
    assert len(pip_lines) == 1
    pip_line = pip_lines[0]
    assert pip_line.lower().count("pip install") == 1
    for flag in (
        "--require-hashes",
        "--no-deps",
        "--only-binary=:all:",
        "--no-compile",
        "--disable-pip-version-check",
        "--target /opt/firecrawl-pkgs",
        f"-r /tmp/{_REQS_NAME}",
    ):
        assert flag in pip_line, flag
    assert "rm -rf /opt/firecrawl-pkgs/tests" in pip_line
    assert "/opt/firecrawl-pkgs/bin" in pip_line
    readable = [line for line in instructions if "chmod -R a+rX" in line and _SITE_PACKAGES in line]
    assert len(readable) == 1
    for _name, _digest, dist_info in _FIRECRAWL_PINS:
        assert dist_info in readable[0]
    for baked in ("/firecrawl", "/nest_asyncio.py", "/dotenv"):
        assert _SITE_PACKAGES + baked in readable[0]
    # Source path, container path, and the pip -r argument.
    assert text.count(_REQS_NAME) == 3
    assert "requirements/" not in text
    assert "jarvise_intel" not in text
    for needle in _FORBIDDEN:
        assert needle not in text, needle


def _insert_before_copy(text: str, block: str) -> str:
    assert _COPY_LINE in text
    return text.replace(_COPY_LINE, f"{block}\n{_COPY_LINE}", 1)


def _rebuild_section(doc: str) -> str:
    marker = "### Rebuild before Stage C"
    assert marker in doc
    return doc.split(marker, 1)[1].split("\n## Rollback", 1)[0]


def _assert_stage_a_library_bake(doc: str) -> None:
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
    assert "does not start a Hermes service that is not already running" in doc
    assert "Do not `down -v`" in doc
    section = _rebuild_section(doc)
    assert "docker inspect --format '{{.Image}}'" in section
    for name in (
        "jarvise-hermes-1",
        "jarvise-hermes-egress-1",
        "jarvise-hermes-ingest-1",
    ):
        assert name in section
    for tag in (
        "jarvise-hermes:local",
        "jarvise-hermes-egress:local",
        "jarvise-hermes-ingest:local",
    ):
        assert tag in section
    assert "infra/docker/Dockerfile.hermes" in section
    assert "`FROM`" in section
    assert "Image history does not reliably preserve the original `FROM` reference." in section
    assert "Image history still shows" not in doc
    assert "is the stock pin" not in doc
    digest = PIN.split("@", 1)[1]
    assert digest in doc
    assert digest not in section
    assert "3bc37fd" not in section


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


def test_dockerfile_hermes_pins_base_trader_and_hashed_firecrawl() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    _assert_gateway_dockerfile(text)
    pins = _requirement_pins(FIRECRAWL_REQS.read_text(encoding="utf-8"))
    assert pins == [(name, digest) for name, digest, _dist in _FIRECRAWL_PINS]
    for name in ("Dockerfile.hermes-ingest", "Dockerfile.hermes-egress"):
        sibling = (ROOT / "infra" / "docker" / name).read_text(encoding="utf-8")
        assert "jarvise_trader" not in sibling
        assert "firecrawl" not in sibling.lower()


def test_dockerfile_contract_rejects_unhashed_pip() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    stripped = text.replace("--require-hashes ", "", 1)
    assert stripped != text
    with pytest.raises(AssertionError):
        _assert_gateway_dockerfile(stripped)
    extra = text.replace(
        "python -m pip install ",
        "python -m pip install requests && python -m pip install ",
        1,
    )
    assert extra != text
    with pytest.raises(AssertionError):
        _assert_gateway_dockerfile(extra)


def test_dockerfile_contract_rejects_add_and_exported_ids() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    commented = _insert_before_copy(
        text,
        "# ADD src/ /app/src/\n# ENV HERMES_UID=1000 HERMES_GID=1000",
    )
    _assert_gateway_dockerfile(commented)
    blocks = (
        "ADD src/ /app/src/",
        "ENV HERMES_UID=1000",
        "ENV HERMES_UID=${HERMES_UID}",
        "ENV HERMES_UID=1000 HERMES_GID=1000",
        "ENV HERMES_GID 1000",
        "ENV HERMES_UID=${HERMES_UID} \\\n    HERMES_GID=${HERMES_GID}",
        "ENV PYTHONPATH=${JARVISE_TRADER_ROOT} HERMES_UID=${HERMES_UID}",
        # Docker drops a # line and keeps a pending \ continuation, so this is one ENV.
        "ENV OTHER=1 \\\n# Dockerfile comment\n    HERMES_UID=${HERMES_UID}",
        "ENV OTHER=1 \\\n\n    HERMES_GID=${HERMES_GID}",
    )
    for block in blocks:
        mutated = _insert_before_copy(text, block)
        assert mutated != text
        with pytest.raises(AssertionError):
            _assert_gateway_dockerfile(mutated)
    original_env = (
        "ENV JARVISE_TRADER_ROOT=${JARVISE_TRADER_ROOT} \\\n"
        "    PYTHONPATH=${JARVISE_TRADER_ROOT}${PYTHONPATH:+:${PYTHONPATH}}"
    )
    combined = text.replace(
        original_env,
        original_env + " \\\n    HERMES_UID=${HERMES_UID}",
        1,
    )
    assert combined != text
    with pytest.raises(AssertionError):
        _assert_gateway_dockerfile(combined)


def test_stage_a_doc_records_the_library_bake() -> None:
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    _assert_stage_a_library_bake(doc)
    digest = PIN.split("@", 1)[1]
    claimed = doc.replace(
        "Do not `down -v`.",
        f"The gateway ID from before the first custom build is the stock pin `{digest}`. Do not `down -v`.",
        1,
    )
    assert claimed != doc
    with pytest.raises(AssertionError):
        _assert_stage_a_library_bake(claimed)
    history_sentence = "Image history does not reliably preserve the original `FROM` reference."
    assert doc.count(history_sentence) == 1
    history = doc.replace(
        history_sentence,
        "Image history still shows the base `FROM` pin.",
        1,
    )
    assert history != doc
    with pytest.raises(AssertionError):
        _assert_stage_a_library_bake(history)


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
