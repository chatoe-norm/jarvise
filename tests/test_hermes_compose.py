"""Compose/profile/deploy guards for the dormant Hermes Stage A stack."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
PROD = ROOT / "docker-compose.prod.yml"
DEPLOY = ROOT / "infra" / "deploy" / "deploy-run.sh"  # stage 2 holds every compose call
FIX_OWNERSHIP = ROOT / "infra" / "deploy" / "fix-ownership.sh"
PAPER_SPAN = ROOT / "infra" / "deploy" / "paper_deploy.py"
HERMES_STEP = ROOT / "infra" / "deploy" / "hermes_deploy.py"
COMPOSE_ARRAY = 'COMPOSE=(docker compose --project-name jarvise --project-directory "$PWD" --env-file "$run_dir/empty.env" -f "$config")'
MCP = ROOT / "scripts" / "hermes-mcp-stdio.ps1"
CI = ROOT / ".github" / "workflows" / "ci.yml"
WORKFLOWS = ROOT / "infra" / "n8n" / "workflows"
PLUGIN_PIN = ROOT / "config" / "hermes" / "plugins" / "mcp-serve" / "PIN"
CONFIG_TMPL = ROOT / "config" / "hermes" / "config.yaml.template"
INIT = ROOT / "infra" / "docker" / "init-hermes-plugins.sh"
CONFIG_HELPER = ROOT / "infra" / "docker" / "hermes_config_toolsets.py"
DOCKERFILE_HERMES = ROOT / "infra" / "docker" / "Dockerfile.hermes"
HERMES_BASE_PIN = (
    "nousresearch/hermes-agent@sha256:3bc37fd8546e90fc41fe0d29511b4052840c281617cbcec6093bfe03d86a4ad9"
)
ISO_SCRIPT = ROOT / "scripts" / "hermes-isolation-check.sh"


def _service_block(text: str, service: str) -> str:
    match = re.search(rf"^  {service}:\n(.*?)(?=^  [a-z][\w-]*:\n|^networks:\n|\Z)", text, re.M | re.S)
    assert match, f"service {service!r} not found"
    return match.group(1)


def _networks(block: str) -> set[str]:
    match = re.search(r"^    networks: \[(.*)\]", block, re.M)
    assert match, "networks list missing"
    return {part.strip() for part in match.group(1).split(",") if part.strip()}


def _network_block(text: str, name: str) -> str:
    match = re.search(rf"^  {name}:\n(.*?)(?=^  [a-z][\w-]*:\n|^volumes:\n|\Z)", text, re.M | re.S)
    assert match, f"network {name!r} not found"
    return match.group(1)


def test_hermes_services_are_profile_gated() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    for name in (
        "hermes",
        "hermes-ingest",
        "hermes-egress",
        "hermes-dashboard-proxy",
        "hermes-firecrawl-proxy",
    ):
        block = _service_block(text, name)
        assert "profiles: [hermes]" in block
        assert "ports:" not in block
        assert "privileged:" not in block
        assert "/var/run/docker.sock" not in block
        assert "network_mode: host" not in block
        assert "./secrets" not in block
        assert "workspace-ingest/digests" not in block
        assert "JARVISE_LIVE_TRADING" not in block
        assert "BINANCE_" not in block
        assert "TELEGRAM_" not in block
        assert "REDIS_URL" not in block


def test_hermes_image_pin_gateway_run_and_isolation() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    hermes = _service_block(text, "hermes")
    image_lines = [line.strip() for line in hermes.splitlines() if line.strip().startswith("image:")]
    assert image_lines == ["image: jarvise-hermes:local"]
    assert HERMES_BASE_PIN not in image_lines[0]
    assert "latest" not in image_lines[0]
    assert "stable" not in image_lines[0]
    assert "dockerfile: infra/docker/Dockerfile.hermes" in hermes
    assert "context: ." in hermes
    assert "HERMES_UID: ${HERMES_UID:-10000}" in hermes
    assert "HERMES_GID: ${HERMES_GID:-10000}" in hermes
    assert "JARVISE_TRADER_ROOT: ${JARVISE_TRADER_ROOT:-/opt/jarvise/src}" in hermes
    dockerfile = DOCKERFILE_HERMES.read_text(encoding="utf-8")
    assert f"FROM {HERMES_BASE_PIN}" in dockerfile
    assert 'command: ["gateway", "run"]' in hermes
    assert "hermes-entrypoint.sh" in hermes
    assert _networks(hermes) == {
        "hermes_net",
        "hermes_api",
        "hermes_dashboard",
        "hermes_tools",
        "hermes_firecrawl",
    }
    assert "rag_ro" not in text
    assert "hermes_egress" not in _networks(hermes)
    assert "hermes_publish" not in _networks(hermes)
    assert "jarvise_net" not in _networks(hermes)
    assert "openclaw_net" not in _networks(hermes)
    assert "mem_limit: 3072m" in hermes
    assert "cpus: 1.5" in hermes

    egress = _service_block(text, "hermes-egress")
    assert _networks(egress) == {"hermes_net", "hermes_egress"}

    ingest = _service_block(text, "hermes-ingest")
    assert _networks(ingest) == {"hermes_api", "hermes_ingress"}
    assert "JARVISE_HERMES_DIGEST_DIR=${HERMES_INGEST_DIGEST_DIR:-/data/hermes/digests}" in ingest
    assert "JARVISE_HERMES_STATE_DIR=/data/hermes/adapter" in ingest
    assert "JARVISE_HERMES_SMOKE_STATE_DIR=/data/hermes/adapter-smoke" in ingest
    assert "JARVISE_HERMES_SHARED_LOCK=/data/hermes/adapter/locks/shared-admission.lock" in ingest
    assert "./data/hermes/adapter:/data/hermes/adapter" in ingest
    assert "./data/hermes/adapter:/data/hermes/adapter:ro" not in ingest
    assert "./data/hermes/adapter-smoke:/data/hermes/adapter-smoke" in ingest
    assert "./data/hermes/digests:/data/hermes/digests" in ingest
    assert "pilot-digests" in ingest
    assert "hermes_egress" not in _networks(ingest)
    assert "hermes_net" not in _networks(ingest)

    n8n = _networks(_service_block(text, "n8n"))
    assert "hermes_ingress" in n8n
    assert "openclaw_net" not in n8n
    assert "8642" not in PROD.read_text(encoding="utf-8")

    for name in (
        "hermes_net",
        "hermes_api",
        "hermes_ingress",
        "hermes_dashboard",
        "hermes_tools",
        "hermes_firecrawl",
    ):
        block = _network_block(text, name)
        assert "internal: true" in block
        assert "enable_ipv6: false" in block
    egress_net = _network_block(text, "hermes_egress")
    assert "internal: true" not in egress_net
    assert "enable_ipv6: false" in egress_net
    firecrawl_out = _network_block(text, "hermes_firecrawl_out")
    assert "internal: true" not in firecrawl_out
    assert "enable_ipv6: false" in firecrawl_out
    assert "enable_ip_masquerade" not in firecrawl_out
    publish_net = _network_block(text, "hermes_publish")
    assert "internal: true" not in publish_net
    assert "enable_ipv6: false" in publish_net
    assert 'com.docker.network.bridge.enable_ip_masquerade: "false"' in publish_net


def test_context_mcp_cannot_reach_redis_jobs_web_or_the_ledger() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    server = _service_block(text, "jarvise-context-mcp")
    nets = _networks(server)
    assert nets == {"hermes_tools"}
    for forbidden in (
        "hermes_net",
        "hermes_egress",
        "hermes_publish",
        "jarvise_net",
        "openclaw_net",
        "rag_ro",
    ):
        assert forbidden not in nets
    assert "profiles: [hermes]" in server
    assert "entrypoint: []" in server
    assert 'command: ["python", "-m", "jarvise_context_mcp"]' in server
    assert "read_only: true" in server
    assert "cap_drop: [ALL]" in server
    assert "no-new-privileges:true" in server
    assert "mem_limit: 768m" in server
    assert "cpus: 0.5" in server
    assert "pids_limit: 128" in server
    assert "ports:" not in server
    assert "/var/run/docker.sock" not in server
    assert "privileged:" not in server
    assert "JARVISE_LIVE_TRADING" not in server
    assert "REDIS_URL" not in server
    assert "BINANCE_" not in server
    assert "TELEGRAM_" not in server
    assert "JARVISE_CONTEXT_MCP_TOKEN=${JARVISE_CONTEXT_MCP_TOKEN:-}" in server
    assert "JARVISE_CONTEXT_DIGEST_DIR=/data/hermes/digests" in server
    assert "./data/hermes/digests:/data/hermes/digests:ro" in server
    assert "workspace-ingest" not in text
    assert "data/openclaw" not in text
    assert "driver: json-file" in server
    assert 'max-size: "10m"' in server
    assert 'max-file: "3"' in server
    assert "QDRANT_READ_ONLY_API_KEY" not in server
    assert "JARVISE_CONTEXT_MCP_DOCTRINE" not in text
    assert "depends_on" not in server
    assert "qdrant" not in server
    assert "./data/hermes-context:/app/data/hermes-context:ro" in server
    assert "./data/hermes-external-context:/app/data/hermes-external-context:ro" in server
    assert "./data/hermes-external:/app/data/hermes-external" not in server
    assert (
        "JARVISE_HERMES_EXTERNAL_DB=${JARVISE_HERMES_EXTERNAL_DB:-/app/data/hermes-external-context/external_context.db}"
        in server
    )
    assert 'user: "${JARVISE_UID:-1000}:${JARVISE_GID:-1000}"' in server

    hermes = _networks(_service_block(text, "hermes"))
    assert "hermes_tools" in hermes
    qdrant = _networks(_service_block(text, "qdrant"))
    assert qdrant == {"jarvise_net"}
    assert "hermes_tools" not in qdrant
    for name in ("redis", "jobs", "web", "qdrant"):
        other = _networks(_service_block(text, name))
        assert "hermes_tools" not in other
    ingest = _service_block(text, "hermes-ingest")
    assert "JARVISE_HERMES_DIGEST_DIR=${HERMES_INGEST_DIGEST_DIR:-/data/hermes/digests}" in ingest
    assert "./data/hermes/digests:/data/hermes/digests" in ingest
    assert "--profile hermes" not in DEPLOY.read_text(encoding="utf-8")
    deploy = FIX_OWNERSHIP.read_text(encoding="utf-8")
    assert "data/hermes-context" in deploy
    assert "data/hermes-external" in deploy
    assert "data/hermes-external-context" in deploy
    assert "chmod 0750 data/hermes-external-context" in deploy
    span = PAPER_SPAN.read_text(encoding="utf-8")
    assert span.index('span.mutate(["bash", s.own_cmd') < span.index('span.mutate([*s.compose, "up", "-d"')
    assert "data/hermes/adapter-smoke" in deploy
    assert "data/hermes/digests" in deploy


def test_firecrawl_proxy_is_not_the_jobs_container() -> None:
    """Hermes reaches Firecrawl only through a service that has the key pool."""
    text = COMPOSE.read_text(encoding="utf-8")
    proxy = _service_block(text, "hermes-firecrawl-proxy")
    assert _networks(proxy) == {"hermes_firecrawl", "hermes_firecrawl_out"}
    assert "profiles: [hermes]" in proxy
    assert "entrypoint: []" in proxy
    assert 'command: ["python", "-m", "jarvise.hermes.firecrawl_proxy"]' in proxy
    assert "read_only: true" in proxy
    assert "cap_drop: [ALL]" in proxy
    assert "no-new-privileges:true" in proxy
    assert "ports:" not in proxy
    assert "./secrets" not in proxy
    assert "BINANCE_" not in proxy
    assert "TELEGRAM_" not in proxy
    assert "OPENROUTER" not in proxy
    assert "REDIS" not in proxy
    assert "\n      - FIRECRAWL_API_KEY=" not in proxy
    assert "JARVISE_FIRECRAWL_PROXY_TOKEN=${JARVISE_FIRECRAWL_PROXY_TOKEN:-}" in proxy
    assert "JARVISE_FIRECRAWL_API_KEYS=${JARVISE_FIRECRAWL_API_KEYS:-}" in proxy
    assert "./data/hermes-external:/app/data/hermes-external" in proxy
    assert "hermes-external-context" not in proxy
    assert "./data:/app/data" not in proxy
    assert 'user: "${JARVISE_UID:-1000}:${JARVISE_GID:-1000}"' in proxy
    hermes = _networks(_service_block(text, "hermes"))
    assert "hermes_firecrawl" in hermes
    assert "hermes_firecrawl_out" not in hermes
    for name in ("jobs", "web", "worker", "redis", "qdrant", "jarvise-context-mcp"):
        other = _networks(_service_block(text, name))
        assert "hermes_firecrawl" not in other
        assert "hermes_firecrawl_out" not in other
    worker = _service_block(text, "worker")
    jobs = _service_block(text, "jobs")
    assert "FIRECRAWL_API_KEY=${FIRECRAWL_API_KEY:-}" in worker
    assert "FIRECRAWL_API_KEY=${FIRECRAWL_API_KEY:-}" in jobs


def test_firecrawl_proxy_health_and_cost_settings_interpolate() -> None:
    """Healthcheck timings and the sqlite lock wait are settings. Defaults stay."""
    text = COMPOSE.read_text(encoding="utf-8")
    proxy = _service_block(text, "hermes-firecrawl-proxy")
    jobs = _service_block(text, "jobs")
    sqlite = "JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S=${JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S:-}"
    assert sqlite in proxy
    assert sqlite in jobs
    assert "JARVISE_HERMES_FIRECRAWL_MAX_CONNS=${JARVISE_HERMES_FIRECRAWL_MAX_CONNS:-}" in proxy
    assert "JARVISE_HERMES_FIRECRAWL_MAX_CONNS" not in jobs
    for name in (
        "JARVISE_HERMES_FIRECRAWL_REQUEST_DEADLINE_S",
        "JARVISE_HERMES_FIRECRAWL_BODY_DEADLINE_S",
        "JARVISE_HERMES_FIRECRAWL_MAX_JSON_DEPTH",
    ):
        assert f"{name}=${{{name}:-}}" in proxy
        assert name not in jobs
    rendered = _interpolate("services:\n  hermes-firecrawl-proxy:\n" + proxy)
    loaded = yaml.safe_load(rendered)
    health = loaded["services"]["hermes-firecrawl-proxy"]["healthcheck"]
    assert health["interval"] == "15s"
    assert health["timeout"] == "5s"
    assert health["retries"] == 5
    assert health["start_period"] == "20s"
    overridden = _interpolate(
        "services:\n  hermes-firecrawl-proxy:\n" + proxy,
        {
            "HERMES_FIRECRAWL_PROXY_HEALTH_INTERVAL": "30s",
            "HERMES_FIRECRAWL_PROXY_HEALTH_TIMEOUT": "8s",
            "HERMES_FIRECRAWL_PROXY_HEALTH_RETRIES": "7",
            "HERMES_FIRECRAWL_PROXY_HEALTH_START_PERIOD": "25s",
        },
    )
    changed = yaml.safe_load(overridden)["services"]["hermes-firecrawl-proxy"]["healthcheck"]
    assert changed["interval"] == "30s"
    assert changed["timeout"] == "8s"
    assert changed["retries"] == 7
    assert changed["start_period"] == "25s"


def test_openclaw_service_is_gone() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^  openclaw:\n", text, re.M) is None
    assert "openclaw_net" not in text
    jobs = _service_block(text, "jobs")
    assert "./data/hermes/digests:/digests:ro" in jobs
    assert "./data/hermes/digests:/app/data/hermes/digests:ro" in jobs
    data_at = jobs.index("./data:/app/data")
    nested_at = jobs.index("./data/hermes/digests:/app/data/hermes/digests:ro")
    assert data_at < nested_at
    assert "JARVISE_NEWS_DIGEST_DIR=/digests" in jobs
    assert "JARVISE_SHADOW_DIGEST_DIR=/digests" in jobs


def test_jobs_digest_resolvers_share_the_read_only_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """News, shadow veto, and slot-check use the same jobs path."""
    monkeypatch.setenv("JARVISE_NEWS_DIGEST_DIR", "/digests")
    monkeypatch.setenv("JARVISE_SHADOW_DIGEST_DIR", "/digests")
    from jarvise.digest_slot import digest_dir as slot_digest_dir
    from jarvise_context.news_sources import default_digest_dir
    from jarvise_paper.shadow_veto import digest_dir

    assert default_digest_dir() == digest_dir() == slot_digest_dir() == Path("/digests")


_HERMES_PROFILE_FLAG = re.compile(
    r"""--profile(?:[ \t]*=[ \t]*|[ \t]+)(?:"hermes"|'hermes'|hermes)(?![A-Za-z0-9_-])"""
)
_COMPOSE_PROFILES_ASSIGN = re.compile(r"""COMPOSE_PROFILES[ \t]*=[ \t]*("[^"]*"|'[^']*'|[^\s#]+)""")


def _deploy_selects_hermes_profile(text: str) -> bool:
    """True when script text would activate the compose profile named hermes.

    Line-continuation backslashes are folded first. ``--profile`` matches
    ``=``, quotes, and runs of spaces or tabs. ``COMPOSE_PROFILES`` matches a
    hermes token in an assignment, including quotes, spaces around ``=``, and
    a comma-separated list.
    """
    folded = re.sub(r"\\\r?\n", " ", text)
    if _HERMES_PROFILE_FLAG.search(folded):
        return True
    for match in _COMPOSE_PROFILES_ASSIGN.finditer(folded):
        raw = match.group(1)
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        names = [part.strip().strip("\"'").rstrip(");") for part in raw.split(",")]
        if "hermes" in names:
            return True
    return False


def _assert_deploy_omits_hermes_profile(text: str) -> None:
    own = FIX_OWNERSHIP.read_text(encoding="utf-8")
    assert "data/hermes/gateway" in own
    assert 'chown -R "$hermes_uid:$hermes_gid" data/hermes/gateway' in own
    assert "/opt/learningyard" not in text.lower() and "/opt/learningyard" not in own.lower()
    assert "up -d --profile" not in text
    assert "compose --profile hermes" not in text
    assert "--profile hermes" not in text
    assert not _deploy_selects_hermes_profile(text)
    assert "config/hermes/config.yaml.template" in HERMES_STEP.read_text(encoding="utf-8")


def test_deploy_scopes_hermes_gateway_uid() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    _assert_deploy_omits_hermes_profile(text)
    compose_array = COMPOSE_ARRAY
    assert compose_array in text
    mutated = text.replace(compose_array, compose_array[:-1] + " --profile hermes)", 1)
    assert mutated != text
    assert "compose --profile hermes" not in mutated
    assert "up -d --profile" not in mutated
    with pytest.raises(AssertionError):
        _assert_deploy_omits_hermes_profile(mutated)


def test_deploy_rejects_hermes_profile_spellings() -> None:
    """Spellings that still select the hermes profile must fail the deploy guard."""
    text = DEPLOY.read_text(encoding="utf-8")
    _assert_deploy_omits_hermes_profile(text)
    compose_array = COMPOSE_ARRAY
    assert compose_array in text
    flag_spellings = (
        "--profile=hermes",
        '--profile "hermes"',
        "--profile 'hermes'",
        "--profile   hermes",
        "--profile\thermes",
        "--profile\t\thermes",
        '--profile="hermes"',
        "--profile='hermes'",
    )
    for spelling in flag_spellings:
        mutated = text.replace(compose_array, f"{compose_array[:-1]} {spelling})", 1)
        assert mutated != text
        assert "--profile hermes" not in mutated
        assert "up -d --profile" not in mutated
        with pytest.raises(AssertionError):
            _assert_deploy_omits_hermes_profile(mutated)
    assignments = (
        "COMPOSE_PROFILES=hermes",
        'COMPOSE_PROFILES="hermes"',
        "COMPOSE_PROFILES='hermes'",
        "COMPOSE_PROFILES = hermes",
        "COMPOSE_PROFILES= hermes",
        'COMPOSE_PROFILES = "hermes"',
        "COMPOSE_PROFILES='hermes,other'",
    )
    for assignment in assignments:
        mutated = text.replace(compose_array, f"{assignment}\n{compose_array}", 1)
        assert mutated != text
        assert "--profile hermes" not in mutated
        with pytest.raises(AssertionError):
            _assert_deploy_omits_hermes_profile(mutated)
    continued = text.replace(
        compose_array,
        "COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml \\\n"
        "  --profile \\\n"
        "  hermes)",
        1,
    )
    assert continued != text
    assert "--profile hermes" not in continued
    with pytest.raises(AssertionError):
        _assert_deploy_omits_hermes_profile(continued)


def test_mcp_wrapper_is_tools_only_non_root() -> None:
    text = MCP.read_text(encoding="utf-8")
    assert "--user hermes" in text
    assert "mcp-serve --tools-only" in text
    assert "--profile hermes" in text
    assert "ssh -T" in text
    assert "18789" not in text
    assert "8642" not in text
    assert "Authorization" not in text
    assert "API_KEY" not in text


def test_vendored_mcp_serve_pin_and_init() -> None:
    assert PLUGIN_PIN.is_file()
    pin = PLUGIN_PIN.read_text(encoding="utf-8")
    assert "80025332933bf84fb3c7b68f369d9fe59a771e98" in pin
    assert "1.0.1" in pin
    assert (ROOT / "config" / "hermes" / "plugins" / "mcp-serve" / "plugin.yaml").is_file()
    assert INIT.is_file()
    init = INIT.read_text(encoding="utf-8")
    assert "mcp-serve" in init
    assert "git clone" not in init.lower()
    assert "plugins enable mcp-serve" in init
    assert "tree_hash" in init
    assert "hermes_config_toolsets.py" in init
    assert "HERMES_CONFIG_TEMPLATE" in init
    assert 'cp "${CONFIG_TEMPLATE}"' not in init
    assert init.index('--seed "${HERMES_HOME}/config.yaml"') < init.index(
        'python3 "${CONFIG_HELPER}" "${HERMES_HOME}/config.yaml"'
    )
    assert "[[ ! -f data/hermes/gateway/config.yaml ]]" not in DEPLOY.read_text(encoding="utf-8")
    assert CONFIG_HELPER.is_file()
    helper = CONFIG_HELPER.read_text(encoding="utf-8")
    assert "yaml.safe_load" in helper
    assert "skills" in helper
    hermes = _service_block(COMPOSE.read_text(encoding="utf-8"), "hermes")
    assert "hermes_config_toolsets.py" in hermes
    assert "HERMES_CONTEXT_MCP=${HERMES_CONTEXT_MCP:-0}" in hermes
    assert "HERMES_CONTEXT_MCP=${HERMES_CONTEXT_MCP:-1}" not in hermes
    tmpl = CONFIG_TMPL.read_text(encoding="utf-8")
    assert "fallback_providers: []" in tmpl
    assert "dashboard:\n  enabled: false" not in tmpl
    assert "HERMES_DASHBOARD" in tmpl
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD" in tmpl
    assert "mcp-serve" in tmpl
    assert 'default: ""' in tmpl
    assert "- skills" not in tmpl
    assert "- web" in tmpl
    assert "- mcp-jarvise-context" in tmpl
    assert "Bearer ${JARVISE_CONTEXT_MCP_TOKEN}" in tmpl
    assert "- doctrine_search" not in tmpl
    assert "disabled pending Qdrant JWT" in tmpl
    prompt = (ROOT / "config" / "hermes" / "ingest-prompt.md").read_text(encoding="utf-8")
    assert "disabled pending Qdrant JWT" in prompt
    assert "`doctrine_search`" in prompt
    jobs = _service_block(COMPOSE.read_text(encoding="utf-8"), "jobs")
    assert "JARVISE_DIGEST_PRODUCER" in jobs
    deploy = FIX_OWNERSHIP.read_text(encoding="utf-8")
    assert "! -name gateway" in deploy or "exclude" in deploy.lower()
    render = (ROOT / "infra" / "docker" / "render-n8n-hermes-ingest.sh").read_text(encoding="utf-8")
    assert "publish:workflow" not in render
    assert "json.dumps" in render
    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "HERMES_IMAGE=" not in env_ex


def test_ci_builds_hermes_images() -> None:
    text = CI.read_text(encoding="utf-8")
    assert "Dockerfile.hermes-ingest" in text
    assert "Dockerfile.hermes-egress" in text
    # Gateway base is 4.65 GB. Contract tests cover Dockerfile.hermes; CI does not build it.
    assert "docker build -f infra/docker/Dockerfile.hermes " not in text
    assert "docker build -f infra/docker/Dockerfile.hermes\n" not in text


def test_isolation_script_builds_custom_gateway_before_up() -> None:
    text = ISO_SCRIPT.read_text(encoding="utf-8")
    assert "Never the VPS" in text
    assert 'PROJECT="jarvise-hermes-iso-$$"' in text
    assert "build hermes-egress hermes-ingest" not in text
    build_at = text.index("build hermes-egress hermes hermes-ingest")
    up_at = text.index("up -d hermes-egress hermes")
    assert build_at < up_at
    assert "import jarvise_trader" in text


def test_hermes_dashboard_publishes_tailscale_only() -> None:
    """Desktop remote gateway: prod binds Tailscale, base publishes nothing."""
    text = COMPOSE.read_text(encoding="utf-8")
    hermes = _service_block(text, "hermes")
    assert "ports:" not in hermes
    assert "traefik" not in hermes.lower()
    assert "HERMES_DASHBOARD=${HERMES_DASHBOARD:-0}" in hermes
    assert "HERMES_DASHBOARD_HOST=${HERMES_DASHBOARD_HOST:-0.0.0.0}" in hermes
    assert "HERMES_DASHBOARD_PORT=${HERMES_DASHBOARD_PORT:-9119}" in hermes
    assert "HERMES_DASHBOARD_BASIC_AUTH_USERNAME=${HERMES_DASHBOARD_BASIC_AUTH_USERNAME:-}" in hermes
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=${HERMES_DASHBOARD_BASIC_AUTH_PASSWORD:-}" in hermes
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET=${HERMES_DASHBOARD_BASIC_AUTH_SECRET:-}" in hermes
    assert (
        "HERMES_DASHBOARD_BASIC_AUTH_TTL_SECONDS=${HERMES_DASHBOARD_BASIC_AUTH_TTL_SECONDS:-43200}" in hermes
    )
    # Interpolation only. Strip those lines, then no leftover assignment remains.
    stripped = hermes
    for line in (
        "HERMES_DASHBOARD_BASIC_AUTH_USERNAME=${HERMES_DASHBOARD_BASIC_AUTH_USERNAME:-}",
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=${HERMES_DASHBOARD_BASIC_AUTH_PASSWORD:-}",
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET=${HERMES_DASHBOARD_BASIC_AUTH_SECRET:-}",
    ):
        assert line in stripped
        stripped = stripped.replace(line, "")
    assert "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD=" not in stripped
    assert "HERMES_DASHBOARD_BASIC_AUTH_SECRET=" not in stripped

    proxy = _service_block(text, "hermes-dashboard-proxy")
    assert "image: jarvise-hermes:local" in proxy
    assert "hermes-dashboard-proxy.py" in proxy
    assert 'user: "10000:10000"' not in proxy
    assert 'user: "${HERMES_UID:-10000}:${HERMES_GID:-10000}"' in proxy
    assert "cap_drop: [ALL]" in proxy
    assert "init: true" in proxy
    assert _networks(proxy) == {"hermes_dashboard", "hermes_publish"}
    assert "hermes_net" not in _networks(proxy)
    assert "hermes_egress" not in _networks(proxy)
    assert "hermes_api" not in _networks(proxy)
    assert "jarvise_net" not in _networks(proxy)
    assert "openclaw_net" not in _networks(proxy)
    assert "HERMES_DASHBOARD_PROXY_PORT=${HERMES_DASHBOARD_PORT:-9119}" in proxy
    assert "HERMES_DASHBOARD_PROXY_TARGET_PORT=${HERMES_DASHBOARD_PORT:-9119}" in proxy
    assert "HERMES_DASHBOARD_PROXY_TIMEOUT_S=${HERMES_DASHBOARD_PROXY_TIMEOUT_S:-10}" in proxy
    assert "HERMES_DASHBOARD_PROXY_MAX_CONNS=${HERMES_DASHBOARD_PROXY_MAX_CONNS:-16}" in proxy
    assert "HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S=${HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S:-300}" in proxy
    assert "HERMES_DASHBOARD_PROXY_BUFFER_BYTES=${HERMES_DASHBOARD_PROXY_BUFFER_BYTES:-65536}" in proxy
    assert "HERMES_DASHBOARD_PROXY_BACKLOG=${HERMES_DASHBOARD_PROXY_BACKLOG:-64}" in proxy
    assert "HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S=${HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S:-3}" in proxy
    assert "condition: service_healthy" in proxy
    assert "socket.create_connection" not in proxy
    assert "--healthcheck" in proxy
    assert "traefik" not in proxy.lower()

    prod = PROD.read_text(encoding="utf-8")
    prod_hermes = _service_block(prod, "hermes")
    prod_proxy = _service_block(prod, "hermes-dashboard-proxy")
    bind = (
        "${TAILSCALE_IP:?Set TAILSCALE_IP to the VPS Tailscale IPv4}:"
        "${HERMES_DASHBOARD_PORT:-9119}:${HERMES_DASHBOARD_PORT:-9119}"
    )
    assert "ports:" not in prod_hermes
    assert bind not in prod_hermes
    assert bind in prod_proxy
    assert "0.0.0.0" not in prod_proxy
    assert "0.0.0.0" not in prod_hermes
    assert "HERMES_DASHBOARD: ${HERMES_DASHBOARD:-1}" in prod_hermes
    assert "traefik" not in prod.lower()
    assert "8642" not in prod

    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
        "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
        "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
    ):
        match = re.search(rf"^{name}=(.*)$", env_ex, re.M)
        assert match is not None
        assert match.group(1).strip() == ""


_COMPOSE_DEFAULT = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")

_PROXY_ENV_DEFAULTS = {
    "HERMES_DASHBOARD_PROXY_MAX_CONNS": "16",
    "HERMES_DASHBOARD_PROXY_IDLE_TIMEOUT_S": "300",
    "HERMES_DASHBOARD_PROXY_BUFFER_BYTES": "65536",
    "HERMES_DASHBOARD_PROXY_BACKLOG": "64",
    "HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT_S": "3",
    "HERMES_DASHBOARD_PROXY_MEM_LIMIT": "128m",
    "HERMES_DASHBOARD_PROXY_CPUS": "0.25",
    "HERMES_DASHBOARD_PROXY_PIDS_LIMIT": "64",
    "HERMES_DASHBOARD_PROXY_LOG_MAX_SIZE": "10m",
    "HERMES_DASHBOARD_PROXY_LOG_MAX_FILE": "3",
    "HERMES_DASHBOARD_PROXY_HEALTH_INTERVAL": "15s",
    "HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT": "5s",
    "HERMES_DASHBOARD_PROXY_HEALTH_RETRIES": "5",
    "HERMES_DASHBOARD_PROXY_HEALTH_START_PERIOD": "10s",
}


def _interpolate(text: str, overrides: dict[str, str] | None = None) -> str:
    """Apply compose ``${NAME:-default}`` the way an empty or overridden env would."""
    overrides = overrides or {}

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in overrides:
            return overrides[name]
        return match.group(2)

    return _COMPOSE_DEFAULT.sub(repl, text)


def _proxy_service(overrides: dict[str, str] | None = None) -> dict[str, object]:
    body = _service_block(COMPOSE.read_text(encoding="utf-8"), "hermes-dashboard-proxy")
    rendered = _interpolate("services:\n  hermes-dashboard-proxy:\n" + body, overrides)
    loaded = yaml.safe_load(rendered)
    assert isinstance(loaded, dict)
    services = loaded["services"]
    assert isinstance(services, dict)
    proxy = services["hermes-dashboard-proxy"]
    assert isinstance(proxy, dict)
    return proxy


def test_hermes_dashboard_proxy_limits_interpolate() -> None:
    """Named defaults stay valid compose types after substitution."""
    proxy = _proxy_service()
    assert proxy["init"] is True
    assert proxy["user"] == "10000:10000"
    assert proxy["mem_limit"] == "128m"
    assert proxy["cpus"] == 0.25
    assert proxy["pids_limit"] == 64
    logging = proxy["logging"]
    assert isinstance(logging, dict)
    options = logging["options"]
    assert isinstance(options, dict)
    assert options["max-size"] == "10m"
    assert options["max-file"] == "3"
    health = proxy["healthcheck"]
    assert isinstance(health, dict)
    assert health["test"] == [
        "CMD",
        "/opt/hermes/.venv/bin/python",
        "-u",
        "/opt/jarvise/hermes-dashboard-proxy.py",
        "--healthcheck",
    ]
    assert health["interval"] == "15s"
    assert health["timeout"] == "5s"
    assert health["retries"] == 5
    assert health["start_period"] == "10s"
    depends = proxy["depends_on"]
    assert isinstance(depends, dict)
    assert depends["hermes"] == {"condition": "service_healthy"}

    overridden = _proxy_service(
        {
            "HERMES_DASHBOARD_PROXY_MEM_LIMIT": "256m",
            "HERMES_DASHBOARD_PROXY_CPUS": "0.5",
            # 2*16+8 = 40, so 48 stays a valid pair with the default max conns.
            "HERMES_DASHBOARD_PROXY_PIDS_LIMIT": "48",
            "HERMES_DASHBOARD_PROXY_LOG_MAX_SIZE": "20m",
            "HERMES_DASHBOARD_PROXY_LOG_MAX_FILE": "5",
            "HERMES_DASHBOARD_PROXY_HEALTH_INTERVAL": "30s",
            "HERMES_DASHBOARD_PROXY_HEALTH_TIMEOUT": "8s",
            "HERMES_DASHBOARD_PROXY_HEALTH_RETRIES": "7",
            "HERMES_DASHBOARD_PROXY_HEALTH_START_PERIOD": "20s",
            "HERMES_UID": "10001",
            "HERMES_GID": "10002",
        }
    )
    assert overridden["user"] == "10001:10002"
    assert overridden["mem_limit"] == "256m"
    assert overridden["cpus"] == 0.5
    assert overridden["pids_limit"] == 48
    environment = overridden["environment"]
    assert isinstance(environment, list)
    max_conns_line = next(
        item
        for item in environment
        if isinstance(item, str) and item.startswith("HERMES_DASHBOARD_PROXY_MAX_CONNS=")
    )
    max_conns = int(max_conns_line.split("=", 1)[1])
    assert overridden["pids_limit"] >= 2 * max_conns + 8
    overridden_logging = overridden["logging"]
    assert isinstance(overridden_logging, dict)
    overridden_options = overridden_logging["options"]
    assert isinstance(overridden_options, dict)
    assert overridden_options["max-size"] == "20m"
    assert overridden_options["max-file"] == "5"
    overridden_health = overridden["healthcheck"]
    assert isinstance(overridden_health, dict)
    assert overridden_health["interval"] == "30s"
    assert overridden_health["timeout"] == "8s"
    assert overridden_health["retries"] == 7
    assert overridden_health["start_period"] == "20s"

    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    for name, default in _PROXY_ENV_DEFAULTS.items():
        commented = f"# {name}={default}"
        assert commented in env_ex
        assert f"\n{name}=" not in env_ex
        assert name in doc
    assert "up -d --no-build --pull never --no-deps hermes-dashboard-proxy" in doc
    assert "stop hermes-dashboard-proxy" in doc
    assert "rm -f hermes-dashboard-proxy" in doc
    assert "HERMES_DASHBOARD=0" in doc
    assert "2 threads" in doc or "2 thread" in doc


def _compose_default_int(block: str, name: str) -> int:
    match = re.search(rf"\$\{{{re.escape(name)}:-(\d+)\}}", block)
    assert match is not None, name
    return int(match.group(1))


def test_hermes_dashboard_proxy_pids_cover_conn_headroom() -> None:
    """Default pids_limit covers two threads per conn plus accept, probe, and drain."""
    proxy = _service_block(COMPOSE.read_text(encoding="utf-8"), "hermes-dashboard-proxy")
    max_conns = _compose_default_int(proxy, "HERMES_DASHBOARD_PROXY_MAX_CONNS")
    pids_limit = _compose_default_int(proxy, "HERMES_DASHBOARD_PROXY_PIDS_LIMIT")
    assert pids_limit >= 2 * max_conns + 8


def test_dashboard_override_cutover_doc_commands_omit_down() -> None:
    """Owner cutover stays in the runbook, and its command blocks never compose down."""
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    heading = "Cutover from the out-of-tree override (`/root/hermes-dashboard.compose.yml`)"
    assert heading in doc
    start = doc.index(heading)
    nxt = doc.find("\n## ", start)
    section = doc[start:] if nxt < 0 else doc[start:nxt]
    assert "/root/hermes-dashboard.compose.yml" in section
    commands = re.findall(r"```bash\n(.*?)```", section, re.S)
    assert commands
    for command in commands:
        assert re.search(r"\bdown\b", command) is None
    assert doc.count("TAILSCALE_IP MISMATCH") >= 2


def test_hermes_openrouter_key_is_not_the_shared_host_key() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    hermes = _service_block(text, "hermes")
    jobs = _service_block(text, "jobs")
    assert "OPENROUTER_API_KEY=${JARVISE_HERMES_OPENROUTER_KEY:-}" in hermes
    assert "${OPENROUTER_API_KEY" not in hermes
    assert "OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}" not in hermes
    assert "API_SERVER_KEY=${JARVISE_HERMES_API_KEY:-}" in hermes
    assert "OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}" in jobs
    egress = _service_block(text, "hermes-egress")
    assert (
        "JARVISE_HERMES_CONNECT_ALLOWLIST=${JARVISE_HERMES_CONNECT_ALLOWLIST-/config/hermes/connect-allowlist.json}"
        in egress
    )
    assert "${JARVISE_HERMES_CONNECT_ALLOWLIST:-" not in egress
    assert "./config/hermes:/config/hermes:ro" in egress
    allow = ROOT / "config" / "hermes" / "connect-allowlist.json"
    assert allow.is_file()
    connect_doc = json.loads(allow.read_text(encoding="utf-8"))
    assert "openrouter.ai" in connect_doc["allow_suffixes"]
    assert "api.firecrawl.dev" not in connect_doc["allow_suffixes"]
    source_doc = json.loads((ROOT / "config" / "hermes" / "source-policy.json").read_text(encoding="utf-8"))
    assert "openrouter.ai" not in source_doc["allow_suffixes"]
    assert "api.firecrawl.dev" not in source_doc["allow_suffixes"]
    assert "JARVISE_FIRECRAWL_API_KEY" not in hermes
    assert (
        "FIRECRAWL_API_URL=http://hermes-firecrawl-proxy:${JARVISE_HERMES_FIRECRAWL_PROXY_PORT:-8096}"
        in hermes
    )
    assert "FIRECRAWL_API_KEY=${JARVISE_FIRECRAWL_PROXY_TOKEN:-}" in hermes
    jobs_block = _service_block(text, "jobs")
    assert "JARVISE_FIRECRAWL_API_KEY=${JARVISE_FIRECRAWL_API_KEY:-}" in jobs_block
    assert "JARVISE_FIRECRAWL_API_KEYS=${JARVISE_FIRECRAWL_API_KEYS:-}" in jobs_block
    assert (
        "JARVISE_HERMES_FIRECRAWL_USAGE_DB=${JARVISE_HERMES_FIRECRAWL_USAGE_DB:-/app/data/hermes-external/usage.sqlite}"
        in jobs_block
    )
    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    match = re.search(r"^JARVISE_HERMES_OPENROUTER_KEY=(.*)$", env_ex, re.M)
    assert match is not None
    assert match.group(1).strip() == ""
    assert "JARVISE_HERMES_OPENCLAW_BACKUP_RETENTION_DAYS=30" in env_ex
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    assert "JARVISE_HERMES_OPENROUTER_KEY" in doc
    assert "JARVISE_HERMES_OPENCLAW_BACKUP_RETENTION_DAYS" in doc
    assert "default **30**" in doc
    assert "through 127.0.0.1" not in env_ex
    assert "The probe dials" in env_ex
    assert "HERMES_DASHBOARD_PROXY_HOST (fallback 127.0.0.1" in env_ex
    assert "stop OpenClaw with its 90s grace" not in doc
    assert "Chana" in doc


_CONTEXT_MCP_HOST = "jarvise-context-mcp,hermes-firecrawl-proxy"


def test_context_mcp_bypasses_only_the_internal_host() -> None:
    """Hermes calls the context MCP and the Firecrawl proxy directly. Other hosts use hermes-egress."""
    text = COMPOSE.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    env = data["services"]["hermes"]["environment"]
    found: dict[str, str] = {}
    for item in env:
        assert isinstance(item, str)
        key, value = item.split("=", 1)
        if key in {"NO_PROXY", "no_proxy", "ALL_PROXY"}:
            found[key] = value
    assert found["ALL_PROXY"] == "http://hermes-egress:8899"
    assert found["NO_PROXY"] == _CONTEXT_MCP_HOST
    assert found["no_proxy"] == _CONTEXT_MCP_HOST
    assignments = [
        line.strip().lstrip("-").strip()
        for line in text.splitlines()
        if "NO_PROXY=" in line or "no_proxy=" in line
    ]
    assert assignments
    for item in assignments:
        assert item.split("=", 1)[1] == _CONTEXT_MCP_HOST
    for name, service in data["services"].items():
        if name == "hermes":
            continue
        raw = service.get("environment") or []
        if isinstance(raw, dict):
            keys = raw
        else:
            keys = {entry.split("=", 1)[0]: entry.split("=", 1)[1] for entry in raw if isinstance(entry, str)}
        assert "NO_PROXY" not in keys
        assert "no_proxy" not in keys


def test_context_cutover_lists_tools_on_the_context_server() -> None:
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    start = doc.index("### Staging the context MCP")
    section = doc[start : doc.index("### Hermes MCP client keys")]
    assert "mcp-serve" not in section
    assert "http://jarvise-context-mcp:8095/mcp" in section
    assert "tools/list" in section
    assert "JARVISE_CONTEXT_MCP_TOKEN" in section
    assert "do not print" in section.lower()
    assert "/v1/runs" in section
    assert "universe_active" in section


def test_hermes_workflow_inactive_fixed_body() -> None:
    path = WORKFLOWS / "jarvise-hermes-ingest.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    assert workflow.get("active") is False
    assert workflow.get("id") == "jrvsHermesIngest0719"
    blob = json.dumps(workflow)
    assert "hermes-ingest:8092/ingest" in blob
    assert "__JARVISE_HERMES_INGEST_TOKEN__" in blob
    assert '"timeout": 660000' in blob
    assert '"timeout": 600000' not in blob
    assert "hooks/agent" not in blob
    assert "executeCommand" not in blob
    assert "openclaw" not in blob.lower()
    assert not (WORKFLOWS / "jarvise-news-ingest.json").exists()


_CRED_NAMES = (
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET",
)


def _credential_blocks(doc: str) -> list[str]:
    blocks = re.findall(r"```bash\n(.*?)```", doc, re.S)
    return [block for block in blocks if "credential check failed: compose config or json" in block]


def _credential_python(block: str) -> str:
    match = re.search(r"<<'PY'\n(.*)\nPY\n", block, re.S)
    assert match is not None
    return match.group(1)


def _hermes_env(environment: dict[str, str] | list[str]) -> str:
    return json.dumps({"services": {"hermes": {"environment": environment}}})


def test_dashboard_credential_snippet_on_synthetic_env(tmp_path: Path) -> None:
    """Rendered JSON only. A failing docker does not fall back to a dotenv read."""
    doc = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    blocks = _credential_blocks(doc)
    assert len(blocks) == 2
    assert blocks[0] == blocks[1]
    assert "set -o pipefail" in blocks[0]
    assert "PIPESTATUS" in blocks[0]
    assert "--file" not in blocks[0]
    assert "dotenv" not in blocks[0].lower()
    assert "HERMES_DASHBOARD_SKIP_COMPOSE_CONFIG" not in doc
    assert "HERMES_DASHBOARD_ENV_FILE" not in doc
    assert "dotenv" not in doc.lower()
    assert "Do not proceed if any name is empty" in doc
    assert "in a lab or on this VPS" not in doc
    assert "lab only" in doc
    assert "Never do that on this VPS while the override proxy is live on the Tailscale IP" in doc
    assert "ในแล็บหรือบน VPS นี้" not in doc
    assert doc.count("bash -c") >= 2
    user, password, secret = _CRED_NAMES
    py = _credential_python(blocks[0])
    secret_text = "kept-secret"

    def run_rendered(raw: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", py, "--rendered"],
            input=raw,
            capture_output=True,
            text=True,
            check=False,
        )

    samples: list[tuple[str, str, tuple[str, str, str], int]] = [
        (
            "all set",
            _hermes_env({user: secret_text, password: secret_text, secret: secret_text}),
            ("set", "set", "set"),
            0,
        ),
        (
            "rendered empty from ${UNSET_VAR:-}",
            _hermes_env({user: "", password: secret_text, secret: secret_text}),
            ("empty", "set", "set"),
            1,
        ),
        (
            "whitespace-only rendered value",
            _hermes_env({user: secret_text, password: " \t ", secret: secret_text}),
            ("set", "empty", "set"),
            1,
        ),
        (
            "missing key",
            _hermes_env({user: secret_text, password: secret_text}),
            ("set", "set", "empty"),
            1,
        ),
        (
            "list form empty and whitespace",
            _hermes_env([f"{user}=", f"{password}={secret_text}", f"{secret}=   "]),
            ("empty", "set", "empty"),
            1,
        ),
    ]
    for label, raw, expected, want in samples:
        proc = run_rendered(raw)
        assert proc.stdout.splitlines() == [
            f"{name} {state}" for name, state in zip(_CRED_NAMES, expected, strict=True)
        ], label
        assert secret_text not in proc.stdout, label
        assert proc.stderr == "", label
        assert proc.returncode == want, (label, proc.returncode, proc.stderr)
    for label, raw in (
        ("not json", "not-json"),
        ("json array", "[]"),
        ("hermes missing", json.dumps({"services": {}})),
    ):
        proc = run_rendered(raw)
        assert proc.returncode == 2, label
        assert proc.stdout == "", label
        assert proc.stderr == "", label

    trap = tmp_path / "bin"
    trap.mkdir()
    docker_marker = tmp_path / "docker-ran"
    tailscale_marker = tmp_path / "tailscale-ran"
    tailscale = trap / "tailscale"
    tailscale.write_text(
        '#!/bin/sh\necho ran >> "${TAILSCALE_MARKER}"\necho 100.64.0.2\n',
        encoding="utf-8",
    )
    tailscale.chmod(0o755)
    docker = trap / "docker"
    env_file = tmp_path / "tailscale.env"
    assert " " not in str(env_file)
    env_file.write_text(
        '# TAILSCALE_IP=100.64.0.9\nTAILSCALE_IP=100.64.0.9\nexport TAILSCALE_IP="100.64.0.2"\n',
        encoding="utf-8",
    )
    script = tmp_path / "check.sh"
    script.write_text(blocks[0].replace("/opt/jarvise/.env", str(env_file)), encoding="utf-8")
    path = os.pathsep.join((str(trap), os.path.dirname(sys.executable), os.environ.get("PATH", "")))
    failure = "credential check failed: compose config or json"

    def write_docker(stdout: str, code: int) -> None:
        docker.write_text(
            f"#!/bin/sh\necho invoked >> \"${{DOCKER_MARKER}}\"\ncat <<'EOF'\n{stdout}EOF\nexit {code}\n",
            encoding="utf-8",
        )
        docker.chmod(0o755)

    def run_block(extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
        docker_marker.unlink(missing_ok=True)
        tailscale_marker.unlink(missing_ok=True)
        env = {
            "PATH": path,
            "HOME": str(tmp_path),
            "DOCKER_MARKER": str(docker_marker),
            "TAILSCALE_MARKER": str(tailscale_marker),
        }
        env.update(extra)
        return subprocess.run(
            ["/bin/bash", str(script)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    write_docker("", 99)
    mismatched = run_block({"TAILSCALE_IP": "100.64.0.9"})
    assert mismatched.returncode != 0
    assert mismatched.stdout == "TAILSCALE_IP MISMATCH\n"
    assert "100.64.0.2" not in mismatched.stdout
    assert "100.64.0.9" not in mismatched.stdout
    assert failure not in mismatched.stdout
    assert not docker_marker.exists()
    assert tailscale_marker.is_file()

    failed = run_block({})
    assert failed.returncode != 0
    assert failed.stdout == f"TAILSCALE_IP ok\n{failure}\n"
    assert secret_text not in failed.stdout
    assert " set" not in failed.stdout
    assert " empty" not in failed.stdout
    for name in _CRED_NAMES:
        assert name not in failed.stdout
    assert docker_marker.read_text(encoding="utf-8") == "invoked\n"
    assert "100.64.0.2" not in failed.stdout

    write_docker("not-json\n", 0)
    bad_json = run_block({})
    assert bad_json.returncode != 0
    assert bad_json.stdout == f"TAILSCALE_IP ok\n{failure}\n"
    assert " set" not in bad_json.stdout
    assert " empty" not in bad_json.stdout

    write_docker(
        _hermes_env({user: secret_text, password: secret_text, secret: secret_text}) + "\n",
        0,
    )
    ok = run_block({})
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.splitlines() == [
        "TAILSCALE_IP ok",
        f"{user} set",
        f"{password} set",
        f"{secret} set",
    ]
    assert secret_text not in ok.stdout
    assert secret_text not in ok.stderr
