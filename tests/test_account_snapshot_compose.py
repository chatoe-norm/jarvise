"""Compose guards for the dormant account-snapshot writer."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from pathlib import Path

import yaml
from tests.test_compose_env import _service_env

from jarvise_trader.catalog import settings_catalog

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.yml"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
RUN = ROOT / "infra" / "deploy" / "deploy-run.sh"
GUARD = ROOT / "infra" / "deploy" / "compose_guard.py"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

_UNCHANGED = (
    "redis",
    "qdrant",
    "n8n",
    "worker",
    "web",
    "prometheus",
    "grafana",
    "hermes-egress",
    "hermes",
    "hermes-ingest",
)
# Re-pinned for PR #434 (on main): web gains JARVISE_PARTNER_FX_SPREAD_BPS (deposit FX spread, default 0).
# Re-pinned for fix/partner-admin-auth-hardening: web gains JARVISE_PARTNER_PUBLIC_HOST (empty = off).
# Re-pinned for feat/kill-switch-confirm: web gains JARVISE_KILL_CONFIRM_TTL_SEC and
# JARVISE_KILL_CONFIRM_WORD (empty = code default).
# Re-pinned for fix/a05-keymount-n8n: n8n drops the repo-root mount and JARVISE_ROOT
# and gains cap_drop ALL; web mounts three key files instead of ./secrets.
# Web and worker environment blocks are unchanged (_WEB_WORKER_ENV_SHA stays).
# Re-pinned for feat/hermes-dashboard-tailscale: hermes joins hermes_dashboard and
# gains the dashboard env; hermes-dashboard-proxy is a new service outside this blob.
# Re-pinned again for the proxy comment: it is the only container whose published
# host port is the dashboard, and the only dashboard-facing member of hermes_publish.
# Re-pinned for feat/retire-openclaw: the openclaw service block is gone, so it
# is no longer in this blob. qdrant and n8n drop openclaw_net. hermes-ingest
# writes data/hermes/digests and still mounts pilot-digests for smoke only.
# Re-pinned again when JARVISE_HERMES_DIGEST_DIR became
# ${HERMES_INGEST_DIGEST_DIR:-/data/hermes/digests} so smoke can point at
# /data/hermes/pilot-digests without changing the default mount.
# Re-pinned when hermes-ingest gained JARVISE_HERMES_SMOKE_STATE_DIR and the
# ./data/hermes/adapter-smoke mount, so smoke admission state is not the
# production adapter directory.
# Re-pinned when hermes-ingest gained JARVISE_HERMES_SHARED_LOCK on the existing
# read-write ./data/hermes/adapter mount, so smoke and production share one
# admission lock. No new volume.
# Re-pinned for the merge of origin/main (#486) into feat/hermes-context-mcp.
# The blob is main's services plus this branch's hermes service: hermes_tools,
# JARVISE_CONTEXT_MCP_TOKEN, and HERMES_CONTEXT_MCP default 0. The hermes-ingest
# slice also includes the column-2 comment that introduces jarvise-context-mcp,
# because this hasher reads until the next service key. That service is outside
# this blob. Jobs env hash is unchanged.
# Re-pinned when hermes NO_PROXY and no_proxy became exactly jarvise-context-mcp
# so context-MCP calls skip hermes-egress. No other host was added.
# Re-pinned when the HERMES_CONTEXT_MCP comment stopped saying flag 0 is web-only.
# The flag value and the rest of the hermes service are unchanged.
# Re-pinned for PR #487: hermes gains FIRECRAWL_API_KEY=${JARVISE_FIRECRAWL_API_KEY:-}.
# No other service in this blob changed.
# Re-pinned for the #487 proxy round: inside this blob only the hermes service
# changes (hermes_firecrawl, NO_PROXY adds hermes-firecrawl-proxy,
# FIRECRAWL_API_URL plus FIRECRAWL_API_KEY=${JARVISE_FIRECRAWL_PROXY_TOKEN:-},
# depends_on hermes-firecrawl-proxy). Restoring that service block from the
# previous pin recovers 927418d49ad6742a3bf6007efa933671230c6661cdd47d8c1e546e91233f2982.
# hermes-firecrawl-proxy is a new service and is outside this blob.
_UNCHANGED_SHA = "abc8f7ce2c1560665db5a3eb47bef16e3f7232e3c68872668d36063710785d27"
# web and worker environment blocks (including the PR #434 FX env on main). Jobs is allowed to grow for the reader.
# Jobs environment block on main 2da7575 (PR #441 base), without the reader lines this branch adds.
# Re-pinned for PR #487: jobs gains JARVISE_FIRECRAWL_API_KEY,
# JARVISE_HERMES_FIRECRAWL_USAGE_DB, JARVISE_HERMES_FIRECRAWL_MONTHLY_CREDITS,
# JARVISE_HERMES_FIRECRAWL_MAX_SEARCHES_PER_RUN, and
# JARVISE_HERMES_FIRECRAWL_CREDIT_WARN_REMAINING.
# Re-pinned for the #487 proxy round: jobs also gains JARVISE_FIRECRAWL_API_KEYS,
# JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH, and
# JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE. Removing those three lines
# recovers e16a552315c3154454d7107fb264f029a71c52d3ab027bf398a94cea9ca538bb.
# Re-pinned for the #487 f2 round: jobs gains JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S
# only. Removing that line recovers
# 92e2675cdb008add67010f0dd92558b43a4bebbb4b691d881a455c0537447c7b.
# That proxy-round block hashes to 88e2a223ba2aca6f4a782c0cd4843f9a55a8124d0266150cf1dd75488e9a1d7b.
# Re-pinned for the #489 merge: jobs also forwards JARVISE_HERMES_EXTERNAL_DB,
# JARVISE_COINGECKO_API_KEY, JARVISE_FRED_API_KEY, and JARVISE_ALPHAVANTAGE_API_KEY.
# Re-pinned for #489 f1: jobs also forwards JARVISE_HERMES_EXTERNAL_HTTP_TIMEOUT_S=12,
# JARVISE_HERMES_EXTERNAL_HTTP_DEADLINE_S=12, JARVISE_HERMES_EXTERNAL_MAX_BODY_BYTES=262144,
# and JARVISE_HERMES_EXTERNAL_MACRO_STALE_AFTER_MS=172800000.
# Re-pinned for #489 f2: jobs also forwards JARVISE_HERMES_EXTERNAL_FUTURE_SKEW_MS=300000
# and JARVISE_HERMES_EXTERNAL_MIN_OBSERVATION_YEAR=1970. Removing those two lines
# from the pre-proxy #489 block restores
# fa2d135f681ccc37676cf4048db1a3b51493280a81783ef7876b760ff3f17fab.
# #489's jobs block, including its earlier Firecrawl lines and those external
# lines, hashes to a06222b89d6b3a5a5e5e4a579e2327ed535a716aecaf0e5459a4af9ec31c0f1d.
# Re-pinned for the merge of origin/main (#487 proxy) into #489. The hashed jobs
# block is main's Firecrawl lines plus #489's external lines. Removing #489's
# lines (JARVISE_HERMES_EXTERNAL_*, the three provider keys, and the external
# fetch-bounds comment) restores main's
# 88e2a223ba2aca6f4a782c0cd4843f9a55a8124d0266150cf1dd75488e9a1d7b.
# Removing #487's proxy-round lines (JARVISE_FIRECRAWL_API_KEYS,
# JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SEARCH,
# JARVISE_HERMES_FIRECRAWL_CREDITS_PER_SCRAPE, and
# JARVISE_HERMES_FIRECRAWL_SQLITE_TIMEOUT_S) from that merge block restores
# #489's a06222b89d6b3a5a5e5e4a579e2327ed535a716aecaf0e5459a4af9ec31c0f1d.
# Re-pinned for #489 f3: jobs also forwards
# JARVISE_HERMES_EXTERNAL_DEADLINE_EPSILON_S=0.25 and
# JARVISE_HERMES_EXTERNAL_WATCHDOG_POLL_S=0.05. That pin was
# 434380d17f4407f3592a1b502dc43dddce830802b37b45104eee920d2adc65b4.
# Re-pinned for #489 f4: the external DB default moves to
# /app/data/hermes-external-context/external_context.db and jobs forwards
# JARVISE_HERMES_EXTERNAL_DNS_MAX_WORKERS=4. The context-mcp mount is outside
# this blob. Putting that DB default back to
# /app/data/hermes-external/external_context.db and deleting the DNS line
# restores 434380d17f4407f3592a1b502dc43dddce830802b37b45104eee920d2adc65b4.
# From that restored block, removing the two f3 lines restores
# b381bf87f3791c775ed1ea301e9d98563959a72fdb80b1908c8e97084c7d3d2e.
# Removing only those two lines from this f4 block hashes to
# c51e4a2699c192ea40381721e67d1796c4845e59eaf42ea55e249bc67f52f276.
# Removing #489's lines (JARVISE_HERMES_EXTERNAL_*, the three provider keys,
# and the external fetch-bounds comment) still restores
# 88e2a223ba2aca6f4a782c0cd4843f9a55a8124d0266150cf1dd75488e9a1d7b.
# Removing only the four #487 proxy-round lines from this f4 block hashes to
# c7a860c3b1277dea2ed3f32f3a98e7ac8d09b6d6dcc1bb7bb770f8b99d5a3e80.
# From the restored f3 block, removing those four restores
# 9a14ef1331f66b02d60345130f6b5ab68b0c857336aed9f50e8c3282dbf3ea34,
# and removing those four plus the two f3 lines restores
# a06222b89d6b3a5a5e5e4a579e2327ed535a716aecaf0e5459a4af9ec31c0f1d.
# Re-pinned for the assist market scan. Only the disabled flag and top-N setting are added.
# Re-pinned for the jobs JARVISE_QUICK_GUARD forwarding line.
# Re-pinned for the jobs JARVISE_QUICK_SCAN forwarding line.
_JOBS_BASE_ENV_SHA = "7c0d609d752ca39afb80b56cc3993ac25a2d64f1368d4e1949e4bc0da947636d"
# Reviewer catalog lines on jobs, and the /review env on hermes-ingest, are
# excluded from the historical hashes below and asserted on their own.
# Deleting them restores this jobs pin and _UNCHANGED_SHA. Any other line in
# those blocks still moves the pin.
_REVIEWER_JOBS_MARKERS = (
    "HERMES_REVIEWER_",
    "LLM_BUDGET_CAP_USD_MO",
    "LLM_BUDGET_ALERT_USD_MO",
    "Reviewer catalog.",
    "JARVISE_HERMES_REVIEW_TICKET_KEY",
    "Shared HMAC key.",
    "Reviewer usage key.",
    "JARVISE_REVIEWER_OPENROUTER_KEY",
)
_REVIEWER_UNCHANGED_MARKERS = (
    "hermes-profile-reviewer",
    "install_hermes_reviewer_profile.py",
    "/review only.",
    "Unset profile becomes reviewer.",
    "JARVISE_HERMES_REVIEW_",
    "REVIEWER_MAX_BODY_BYTES",
    "REVIEWER_MAX_CONCURRENCY",
    "REVIEWER_TIMEOUT_S",
    "REVIEWER_MODEL",
    "REVIEWER_FALLBACK_MODEL",
    "HERMES_REVIEWER_ENABLED",
    "Ingest kill switch.",
)
# Round 7: hermes-ingest reads the served reviewer profile. This exact block is
# removed before the historical hash, so any other change still moves the pin.
_SERVED_PROFILE_MOUNT = """      # Round 7: the reviewer profile Hermes serves (its HERMES_HOME is
      # ./data/hermes/gateway), this one file only, never the profile .env.
      - type: bind
        source: ./data/hermes/gateway/profiles/reviewer/config.yaml
        target: /served/hermes-reviewer/config.yaml
        read_only: true
        bind:
          create_host_path: false
"""
# Re-pinned for feat/kill-switch-confirm: web gains JARVISE_KILL_CONFIRM_TTL_SEC and
# JARVISE_KILL_CONFIRM_WORD (empty = code default).
_WEB_WORKER_ENV_SHA = "9979c754ef2cfe6c7e02936662442eb68e00c92647450dadb386e50fdee65c49"
_JOBS_READER_EXPLICIT = {
    "HERMES_ACCOUNT_SNAPSHOT_READER_MODE": "off",
    "HERMES_ACCOUNT_SNAPSHOT_ALERTS_ON": "false",
    "HERMES_ACCOUNT_SNAPSHOT_DIR": "/var/lib/jarvise/account-snapshot",
    "HERMES_ACCOUNT_SNAPSHOT_SHARED_GID": "10011",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_BUDGET_MS": "250",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_DB_PATH": "/app/data/hermes-shadow/account_shadow.sqlite",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_GAP_MAX_S": "900",
}
_JOBS_READER_EMPTY = (
    "HERMES_ACCOUNT_SNAPSHOT_ALERT_DEDUP_MIN",
    "HERMES_ACCOUNT_SNAPSHOT_AGREE_MIN",
    "HERMES_ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC",
    "HERMES_ACCOUNT_SNAPSHOT_BALANCE_TOL_USDT",
    "HERMES_ACCOUNT_SNAPSHOT_DANGER_TOLERANCE",
    "HERMES_ACCOUNT_SNAPSHOT_FAIL_ALERT_COUNT",
    "HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL",
    "HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT",
    "HERMES_ACCOUNT_SNAPSHOT_MARGIN_SCALE",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_AGE_S",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_BYTES",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DEPTH",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_LEVERAGE",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_REASON_LEN",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_ROWS",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_MIN_DAYS",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_MIN_POSITION_MIN",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_RETENTION_DAYS",
    "HERMES_ACCOUNT_SNAPSHOT_QTY_REL_TOL",
    "HERMES_ACCOUNT_SNAPSHOT_QTY_ABS_TOL",
    "HERMES_ACCOUNT_SNAPSHOT_SHADOW_SQLITE_TIMEOUT_S",
    "HERMES_ACCOUNT_SNAPSHOT_STATUS_MAX_BYTES",
    "HERMES_ACCOUNT_SNAPSHOT_STALE_ALERT_S",
    "HERMES_EQUITY_STALE_MIN",
    "HERMES_POS_STALE_MIN",
    "HERMES_STOP_LIQ_BUFFER_ATR_MULT",
    "HERMES_STOP_LIQ_BUFFER_PCT",
    "HERMES_STOP_LIQ_MIN_TICKS",
)
# Re-pinned for feat/hermes-dashboard-tailscale: networks gain hermes_dashboard
# and hermes_publish only.
# Re-pinned for the merge of origin/main (#486) into feat/hermes-context-mcp:
# openclaw_net is removed (main) and hermes_tools is added (this branch).
# rag_ro stays absent.
# Re-pinned for the #487 proxy round: networks gain hermes_firecrawl and
# hermes_firecrawl_out. Removing those two blocks and keeping the blank line
# before volumes recovers 1abdf0275681811dee9b82d3f940ee960c0c1f50937c6034a1fab8ec2fa0fe8d.
_NETWORKS_SHA = "edadd73e605a2e74451c9834f444ada166e43e481fee7e2e40a9f16806b71d04"
_JOBS_HEALTH = (
    "    healthcheck:\n"
    '      test: ["CMD", "python", "-c", "import urllib.request; '
    "urllib.request.urlopen('http://127.0.0.1:8090/healthz')\"]\n"
    "      interval: 15s\n"
    "      timeout: 5s\n"
    "      retries: 10\n"
    "      start_period: 40s\n"
)
_READ_KEYS = ("BINANCE_API_PRIVATE_KEY_PASSPHRASE",)
_WRITER_KEY_ENV = (
    "HERMES_ACCOUNT_SNAPSHOT_API_KEY",
    "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH",
)
_SHARED_BINANCE = (
    "BINANCE_API_KEY",
    "BINANCE_API_SECRET",
    "BINANCE_API_PRIVATE_KEY_PATH",
)
_EXPLICIT = {
    "HERMES_ACCOUNT_SNAPSHOT_WRITER_ON": "false",
    "HERMES_ACCOUNT_SNAPSHOT_DIR": "/var/lib/jarvise/account-snapshot",
    "HERMES_ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S": "662",
    "HERMES_ACCOUNT_SNAPSHOT_API_KEY": "",
    "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH": "/opt/jarvise/secrets/binance-ed25519-prv.pem",
}
_PASSTHROUGH = (
    "HERMES_ACCOUNT_SNAPSHOT_BACKOFF_BASE_S",
    "HERMES_ACCOUNT_SNAPSHOT_BACKOFF_FACTOR",
    "HERMES_ACCOUNT_SNAPSHOT_BACKOFF_MAX_S",
    "HERMES_ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC",
    "HERMES_ACCOUNT_SNAPSHOT_BALANCE_TOL_USDT",
    "HERMES_ACCOUNT_SNAPSHOT_BAN_MAX_S",
    "HERMES_ACCOUNT_SNAPSHOT_CLOCK_CHECK_S",
    "HERMES_ACCOUNT_SNAPSHOT_CLOCK_SKEW_MAX_MS",
    "HERMES_ACCOUNT_SNAPSHOT_CLOCK_STEP_MS",
    "HERMES_ACCOUNT_SNAPSHOT_FAST_AFTER_FILL_S",
    "HERMES_ACCOUNT_SNAPSHOT_FAST_INTERVAL_S",
    "HERMES_ACCOUNT_SNAPSHOT_HTTP_TIMEOUT_MS",
    "HERMES_ACCOUNT_SNAPSHOT_JITTER_MS",
    "HERMES_ACCOUNT_SNAPSHOT_KEY_AUDIT_S",
    "HERMES_ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S",
    "HERMES_ACCOUNT_SNAPSHOT_KEY_RETRY_MAX_S",
    "HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL",
    "HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT",
    "HERMES_ACCOUNT_SNAPSHOT_MARGIN_SCALE",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_AGE_S",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_BYTES",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_CONFIG_ROWS",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_DEPTH",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_LEVERAGE",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_REASON_LEN",
    "HERMES_ACCOUNT_SNAPSHOT_MAX_ROWS",
    "HERMES_ACCOUNT_SNAPSHOT_MODE_REFRESH_S",
    "HERMES_ACCOUNT_SNAPSHOT_ON_FAIL",
    "HERMES_ACCOUNT_SNAPSHOT_RECV_WINDOW_MS",
    "HERMES_ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ",
    "HERMES_ACCOUNT_SNAPSHOT_USED_WEIGHT_CEILING_1M",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_ACCOUNT",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_LEVERAGE_BRACKET",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_MULTI_ASSETS",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ALGO_ORDERS",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_OPEN_ORDERS",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_POSITION_MODE",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_POSITION_RISK",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_SERVER_TIME",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_SYMBOL_CONFIG",
    "HERMES_ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS",
    "HERMES_ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S",
)
_FORBIDDEN = (
    "BINANCE_TRADE_",
    "TELEGRAM_",
    "OPENROUTER_",
    "REDIS_URL",
    "QDRANT_URL",
    "JARVISE_LIVE_TRADING",
    "JARVISE_QUICK_EXECUTE",
    "JARVISE_ASSIST_",
    "JARVISE_PARTNER_",
    "JARVISE_JOBS_TOKEN",
)
_READ_KEY_FILE = "./secrets/binance-ed25519-prv.pem"
_READ_KEY_CONTAINER = "/opt/jarvise/secrets/binance-ed25519-prv.pem"
_TRADE_KEY = "binance-trade-ed25519-prv.pem"
_ENTRY_EXPORT = re.compile(r"(?m)^export\s+([A-Z][A-Z0-9_]*)=")
_DEPLOY_UID = re.compile(r"^DEFAULT_JARVISE_UID = (\d+)$", re.M)  # the fix-ownership.sh uid default
_SECRETS_CHOWN = re.compile(r'^  chown -R "\$uid:\$gid" secrets$', re.M)
_SECRETS_DIR_MODE = re.compile(r"^  find secrets -type d -exec chmod 0500 \{\} \+$", re.M)
_SECRETS_FILE_MODE = re.compile(r"^  find secrets -type f -exec chmod 0400 \{\} \+$", re.M)
OWNERSHIP = ROOT / "infra" / "deploy" / "fix-ownership.sh"
_VALUE = re.compile(r"^\$\{([A-Z][A-Z0-9_]*):-(.*)\}$")
_BARE_PROFILE = re.compile(r"docker\s+compose\s+--profile(?:=|\s+)(hermes|acctsnap)\s+up\s+-d\s*(#|$)")


def _compose() -> dict[str, object]:
    loaded = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def _service_block(text: str, service: str) -> str:
    match = re.search(rf"^  {service}:\n(.*?)(?=^  [a-z][\w-]*:\n|^networks:\n|\Z)", text, re.M | re.S)
    assert match, service
    return match.group(0)


def _catalog_default(key: str) -> object:
    spec = next(item for item in settings_catalog() if item.key == key)
    return spec.default


def _writer() -> dict[str, object]:
    loaded = _compose()
    services = loaded["services"]
    assert isinstance(services, dict)
    svc = services["account-snapshot"]
    assert isinstance(svc, dict)
    return svc


def _bind(spec: str) -> tuple[str, str, bool]:
    """Split ``source:target[:ro]``. Interpolation ``:-`` is not a separator."""
    readonly = spec.endswith(":ro")
    body = spec[: -len(":ro")] if readonly else spec
    masked = body.replace(":-", "\x00")
    source, sep, target = masked.rpartition(":")
    assert sep == ":"
    return source.replace("\x00", ":-"), target.replace("\x00", ":-"), readonly


def _default_of(expr: str) -> str:
    match = _VALUE.fullmatch(expr)
    assert match is not None
    return match.group(2)


def _fill(expr: str, env: dict[str, str]) -> str:
    match = _VALUE.fullmatch(expr)
    assert match is not None
    value = env.get(match.group(1), "")
    return value if value else match.group(2)


def _read_key_mount(volumes: object) -> str:
    assert isinstance(volumes, list)
    matches = [item for item in volumes if isinstance(item, str) and _READ_KEY_FILE in item]
    assert matches == [
        "${HERMES_ACCOUNT_SNAPSHOT_READ_KEY_FILE:-"
        f"{_READ_KEY_FILE}}}"
        ":${HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH:-"
        f"{_READ_KEY_CONTAINER}}}:ro"
    ]
    return matches[0]


def test_account_snapshot_is_profile_gated_and_hardened() -> None:
    loaded = _compose()
    services = loaded["services"]
    assert isinstance(services, dict)
    svc = services["account-snapshot"]
    assert isinstance(svc, dict)
    assert svc["profiles"] == ["acctsnap"]
    assert svc["image"] == "jarvise-worker:local"
    assert svc["build"] == services["jobs"]["build"]
    assert svc["entrypoint"] == []
    assert svc["command"] == ["python", "-m", "jarvise_trader_writer.account_snapshot"]
    assert svc["networks"] == ["jarvise_net"]
    assert svc["read_only"] is True
    assert svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert svc["tmpfs"] == ["/tmp"]
    assert svc["restart"] == "unless-stopped"
    assert "ports" not in svc
    assert "env_file" not in svc
    assert "depends_on" not in svc
    deploy_uid = _DEPLOY_UID.search(GUARD.read_text(encoding="utf-8"))
    assert deploy_uid is not None
    shared = _catalog_default("ACCOUNT_SNAPSHOT_SHARED_GID")
    assert svc["user"] == (
        f"${{JARVISE_UID:-{deploy_uid.group(1)}}}:${{HERMES_ACCOUNT_SNAPSHOT_SHARED_GID:-{shared}}}"
    )
    assert "WRITER_UID" not in str(svc["user"])
    assert "WRITER_GID" not in str(svc["user"])
    assert (
        svc["mem_limit"]
        == f"${{HERMES_ACCOUNT_SNAPSHOT_WRITER_MEM_MB:-{_catalog_default('ACCOUNT_SNAPSHOT_WRITER_MEM_MB')}}}m"
    )
    assert (
        svc["cpus"]
        == f"${{HERMES_ACCOUNT_SNAPSHOT_WRITER_CPUS:-{_catalog_default('ACCOUNT_SNAPSHOT_WRITER_CPUS')}}}"
    )
    assert svc["pids_limit"] == (
        f"${{HERMES_ACCOUNT_SNAPSHOT_WRITER_PIDS_LIMIT:-{_catalog_default('ACCOUNT_SNAPSHOT_WRITER_PIDS_LIMIT')}}}"
    )
    health = svc["healthcheck"]
    assert health["test"] == ["CMD", "python", "-m", "jarvise_trader_writer.healthcheck"]
    assert health["interval"] == (
        f"${{HERMES_ACCOUNT_SNAPSHOT_HEALTH_INTERVAL_S:-{_catalog_default('ACCOUNT_SNAPSHOT_HEALTH_INTERVAL_S')}}}s"
    )
    assert health["timeout"] == (
        f"${{HERMES_ACCOUNT_SNAPSHOT_HEALTH_TIMEOUT_S:-{_catalog_default('ACCOUNT_SNAPSHOT_HEALTH_TIMEOUT_S')}}}s"
    )
    assert health["retries"] == (
        f"${{HERMES_ACCOUNT_SNAPSHOT_HEALTH_RETRIES:-{_catalog_default('ACCOUNT_SNAPSHOT_HEALTH_RETRIES')}}}"
    )
    assert health["start_period"] == (
        "${HERMES_ACCOUNT_SNAPSHOT_HEALTH_START_PERIOD_S:-"
        f"{_catalog_default('ACCOUNT_SNAPSHOT_HEALTH_START_PERIOD_S')}}}s"
    )
    for name, body in services.items():
        assert isinstance(body, dict)
        profiles = body.get("profiles") or []
        if name == "account-snapshot":
            assert profiles == ["acctsnap"]
        else:
            assert "acctsnap" not in profiles


def test_writer_env_is_an_allowlist_without_secret_values() -> None:
    loaded = _compose()
    services = loaded["services"]
    assert isinstance(services, dict)
    svc = services["account-snapshot"]
    assert isinstance(svc, dict)
    env = svc["environment"]
    assert isinstance(env, list)
    parsed: dict[str, str] = {}
    for item in env:
        assert isinstance(item, str)
        key, separator, value = item.partition("=")
        assert separator == "="
        match = _VALUE.fullmatch(value)
        assert match, item
        assert match.group(1) == key
        parsed[key] = match.group(2)
        for banned in _FORBIDDEN:
            assert banned not in key
    assert set(parsed) == set(_READ_KEYS) | set(_EXPLICIT) | set(_PASSTHROUGH)
    for key in _READ_KEYS:
        assert parsed[key] == ""
    for key, default in _EXPLICIT.items():
        assert parsed[key] == default
    assert parsed["HERMES_ACCOUNT_SNAPSHOT_WRITER_ON"] == "false"
    assert parsed["HERMES_ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S"] == str(
        _catalog_default("ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S")
    )
    assert parsed["HERMES_ACCOUNT_SNAPSHOT_API_KEY"] == str(_catalog_default("ACCOUNT_SNAPSHOT_API_KEY"))
    assert parsed["HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH"] == str(
        _catalog_default("ACCOUNT_SNAPSHOT_READ_KEY_PATH")
    )
    for name in _WRITER_KEY_ENV:
        assert name in parsed
    for key in _PASSTHROUGH:
        assert parsed[key] == ""
    blob = "\n".join(env)
    for name in _SHARED_BINANCE:
        assert name not in parsed
        assert f"{name}=" not in blob
    for banned in _FORBIDDEN:
        assert banned not in blob


def test_snapshot_volume_is_private_and_jobs_mounts_it_read_only() -> None:
    loaded = _compose()
    services = loaded["services"]
    assert isinstance(services, dict)
    volumes = loaded["volumes"]
    assert isinstance(volumes, dict)
    assert "jarvise_account_snapshot" in volumes
    assert volumes["jarvise_account_snapshot"] is None
    target = "${HERMES_ACCOUNT_SNAPSHOT_DIR:-/var/lib/jarvise/account-snapshot}"
    writer = services["account-snapshot"]["volumes"]
    jobs = services["jobs"]["volumes"]
    assert f"jarvise_account_snapshot:{target}" in writer
    assert f"jarvise_account_snapshot:{target}:ro" in jobs
    assert "./config:/app/config:ro" in writer
    assert "./secrets:/opt/jarvise/secrets:ro" not in writer
    assert all(not str(item).startswith("./data") for item in writer)
    assert all(not str(item).startswith("./secrets:") for item in writer)
    read_key = _read_key_mount(writer)
    assert read_key.endswith(":ro")
    assert services["jobs"]["group_add"] == ["${HERMES_ACCOUNT_SNAPSHOT_SHARED_GID:-10011}"]
    for name, body in services.items():
        assert isinstance(body, dict)
        if name in {"jobs", "account-snapshot"}:
            continue
        rendered = yaml.dump(body.get("volumes"))
        assert "jarvise_account_snapshot" not in rendered
        assert "account-snapshot" not in rendered


def _without_marked_lines(text: str, markers: tuple[str, ...]) -> str:
    return "".join(
        line for line in text.splitlines(keepends=True) if not any(marker in line for marker in markers)
    )


def _without_username_settings(text: str) -> str:
    """Drop later env lines so the historical service hashes stay put."""
    return "".join(
        line
        for line in text.splitlines(keepends=True)
        if "JARVISE_PARTNER_USERNAME_" not in line
        and "JARVISE_PARTNER_RETIRE_NAME_SUFFIX" not in line
        and "JARVISE_VENUE_WINDOW_READ_TIMEOUT_S" not in line
    )


def _environment_block(text: str, service: str) -> str:
    """Environment section, including comments, through the next service key."""
    block = _service_block(text, service)
    lines = block.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("    environment:"))
    end = start + 1
    while end < len(lines) and re.match(r"^    [^ \n]", lines[end]) is None:
        end += 1
    assert end > start + 1, service
    return "".join(lines[start:end])


def test_web_and_worker_env_unchanged() -> None:
    """Web and worker environment blocks stay put. Jobs carries the reader."""
    current = COMPOSE.read_text(encoding="utf-8")
    blocks = [_environment_block(current, name) for name in ("web", "worker")]
    blob = "\n".join(blocks)
    assert hashlib.sha256(_without_username_settings(blob).encode()).hexdigest() == _WEB_WORKER_ENV_SHA
    jobs = _environment_block(current, "jobs")
    for block in (*blocks, jobs):
        for shared in _SHARED_BINANCE:
            assert f"{shared}=${{{shared}:-}}" in block
    # Everything on jobs except the reader lines stays exactly what main had.
    base = "".join(
        line
        for line in jobs.splitlines(keepends=True)
        if "JARVISE_PARTNER_USERNAME_" not in line
        and "JARVISE_VENUE_WINDOW_READ_TIMEOUT_S" not in line
        and not any(
            marker in line
            for marker in (
                "HERMES_ACCOUNT_SNAPSHOT_",
                "HERMES_EQUITY_STALE_MIN",
                "HERMES_POS_STALE_MIN",
                "HERMES_STOP_LIQ_",
                "HERMES_NIGHT_",
                "Account-snapshot reader.",
                "JARVISE_PARTNER_RESET_",
                "JARVISE_PARTNER_RETIRE_",
                "Partner ledger epoch reset.",
                # Read-only news digest path. The shadow dir line was already on jobs.
                "JARVISE_NEWS_DIGEST_DIR",
                *_REVIEWER_JOBS_MARKERS,
            )
        )
    )
    for line in (
        "HERMES_REVIEWER_ENABLED=${HERMES_REVIEWER_ENABLED:-}",
        "HERMES_REVIEWER_MODEL=${HERMES_REVIEWER_MODEL:-}",
        "HERMES_REVIEWER_FALLBACK_MODEL=${HERMES_REVIEWER_FALLBACK_MODEL:-}",
        "LLM_BUDGET_CAP_USD_MO=${LLM_BUDGET_CAP_USD_MO:-}",
        "LLM_BUDGET_ALERT_USD_MO=${LLM_BUDGET_ALERT_USD_MO:-}",
    ):
        assert line in jobs
        assert line not in blocks[0]
        assert line not in blocks[1]
    assert hashlib.sha256(base.encode()).hexdigest() == _JOBS_BASE_ENV_SHA
    # Kept from PR #434 on main: jobs and web both carry the deposit FX env.
    assert "JARVISE_PARTNER_THB_PER_USDT=${JARVISE_PARTNER_THB_PER_USDT:-36}" in jobs
    for block in (jobs, blocks[0]):
        assert "JARVISE_PARTNER_FX_SPREAD_BPS=${JARVISE_PARTNER_FX_SPREAD_BPS:-0}" in block
    # Public-host guard: web only, empty default keeps it off.
    assert "JARVISE_PARTNER_PUBLIC_HOST=${JARVISE_PARTNER_PUBLIC_HOST:-}" in blocks[0]
    assert "JARVISE_PARTNER_PUBLIC_HOST" not in jobs


_NIGHT_HOLD_ENV = (
    "HERMES_NIGHT_HOLD_ENABLED",
    "HERMES_NIGHT_START",
    "HERMES_NIGHT_END",
    "HERMES_NIGHT_HOLD_MAX_MINUTES",
)


def test_jobs_forwards_night_hold_env() -> None:
    """Night-hold knobs reach jobs only, blank so the catalog default stays off."""
    text = COMPOSE.read_text(encoding="utf-8")
    jobs = _service_env(text, "jobs")
    web = _service_env(text, "web")
    worker = _service_env(text, "worker")
    for key in _NIGHT_HOLD_ENV:
        assert jobs[key] == f"${{{key}:-}}"
        assert key not in web
        assert key not in worker


def test_jobs_forwards_the_account_snapshot_reader() -> None:
    """Reader flags live on jobs only. Compose v2 accepts the nested uid default."""
    text = COMPOSE.read_text(encoding="utf-8")
    jobs = _service_env(text, "jobs")
    for key, default in _JOBS_READER_EXPLICIT.items():
        assert jobs[key] == f"${{{key}:-{default}}}"
    assert jobs["HERMES_ACCOUNT_SNAPSHOT_EXPECTED_UID"] == (
        "${HERMES_ACCOUNT_SNAPSHOT_EXPECTED_UID:-${JARVISE_UID:-1000}}"
    )
    for key in _JOBS_READER_EMPTY:
        assert jobs[key] == f"${{{key}:-}}"
    for name in ("web", "worker", "account-snapshot", "hermes"):
        env = _service_env(text, name)
        assert "HERMES_ACCOUNT_SNAPSHOT_READER_MODE" not in env
        assert "HERMES_ACCOUNT_SNAPSHOT_EXPECTED_UID" not in env
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_EXPECTED_UID")
    assert spec.default == 1000
    assert spec.minimum == 0
    assert spec.maximum == 65534
    doc = (ROOT / "docs" / "ops" / "hermes-account-snapshot.md").read_text(encoding="utf-8")
    assert "defaults to `1000`" in doc
    assert "${HERMES_ACCOUNT_SNAPSHOT_EXPECTED_UID:-${JARVISE_UID:-1000}}" in doc


def test_other_services_and_deploy_do_not_select_the_writer() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert "openclaw" not in _UNCHANGED
    assert re.search(r"^  openclaw:\n", text, re.M) is None
    blob = "\n".join(_service_block(text, name) for name in _UNCHANGED)
    assert blob.count(_SERVED_PROFILE_MOUNT) == 1
    assert _SERVED_PROFILE_MOUNT in _service_block(text, "hermes-ingest")
    blob = blob.replace(_SERVED_PROFILE_MOUNT, "")
    historical = _without_username_settings(_without_marked_lines(blob, _REVIEWER_UNCHANGED_MARKERS))
    assert hashlib.sha256(historical.encode()).hexdigest() == _UNCHANGED_SHA
    hermes = _service_block(text, "hermes")
    ingest = _service_block(text, "hermes-ingest")
    assert "./config/hermes/profiles/reviewer:/opt/jarvise/hermes-profile-reviewer:ro" in hermes
    assert (
        "./infra/docker/install_hermes_reviewer_profile.py:/opt/jarvise/install_hermes_reviewer_profile.py:ro"
        in hermes
    )
    for line in (
        "JARVISE_HERMES_REVIEW_API_KEY=${JARVISE_HERMES_REVIEW_API_KEY:-}",
        "JARVISE_HERMES_REVIEW_TOKEN=${JARVISE_HERMES_REVIEW_TOKEN:-}",
        "JARVISE_HERMES_REVIEW_PROFILE=${JARVISE_HERMES_REVIEW_PROFILE-reviewer}",
        "JARVISE_HERMES_REVIEW_TICKET_KEY=${JARVISE_HERMES_REVIEW_TICKET_KEY:-}",
        "REVIEWER_TIMEOUT_S=${REVIEWER_TIMEOUT_S:-}",
        "HERMES_REVIEWER_ENABLED=${HERMES_REVIEWER_ENABLED:-}",
        "HERMES_REVIEWER_MODEL=${HERMES_REVIEWER_MODEL:-}",
        "HERMES_REVIEWER_FALLBACK_MODEL=${HERMES_REVIEWER_FALLBACK_MODEL:-}",
    ):
        assert line in ingest
        assert line not in hermes
    # An extra line that is not one of the reviewer markers moves the historical pin.
    mutated = blob.replace(
        "JARVISE_HERMES_REVIEW_TOKEN=${JARVISE_HERMES_REVIEW_TOKEN:-}\n",
        "JARVISE_HERMES_REVIEW_TOKEN=${JARVISE_HERMES_REVIEW_TOKEN:-}\n      - JARVISE_UNRELATED_PROBE=${JARVISE_UNRELATED_PROBE:-}\n",
        1,
    )
    mutated_historical = _without_username_settings(
        _without_marked_lines(mutated, _REVIEWER_UNCHANGED_MARKERS)
    )
    assert hashlib.sha256(mutated_historical.encode()).hexdigest() != _UNCHANGED_SHA
    networks = re.search(r"^networks:\n(.*)^volumes:\n", text, re.M | re.S)
    assert networks is not None
    assert hashlib.sha256(networks.group(1).encode()).hexdigest() == _NETWORKS_SHA
    assert text.count(_JOBS_HEALTH) == 1
    # Pre-existing comments name the co-tenant host. The writer and networks must not.
    for block_name in ("jobs", "account-snapshot"):
        assert "learningyard" not in _service_block(text, block_name).lower()
    assert "learningyard" not in networks.group(1).lower()
    assert _BARE_PROFILE.search(text) is None
    for path in (DEPLOY, RUN, WORKFLOW):
        deploy = path.read_text(encoding="utf-8")
        assert "acctsnap" not in deploy
        assert "--profile" not in deploy
        assert _BARE_PROFILE.search(deploy) is None


def test_writer_entrypoint_does_not_export_redis_or_qdrant() -> None:
    """The image entrypoint exports REDIS_URL and QDRANT_URL. This service skips it."""
    script = (ROOT / "infra" / "docker" / "worker-entrypoint.sh").read_text(encoding="utf-8")
    exported = set(_ENTRY_EXPORT.findall(script))
    assert {"JARVISE_PAPER_ONLY", "REDIS_URL", "QDRANT_URL"} <= exported
    image = (ROOT / "infra" / "docker" / "Dockerfile.worker").read_text(encoding="utf-8")
    assert "JARVISE_PAPER_ONLY=true" in image
    assert 'ENTRYPOINT ["/entrypoint.sh"]' in image
    svc = _writer()
    # An inherited or script entrypoint would put every exported name in the process.
    assert "entrypoint" in svc
    assert svc["entrypoint"] == []
    assert "entrypoint.sh" not in json.dumps(svc["entrypoint"])
    joined = "\n".join(item for item in svc["environment"] if isinstance(item, str))
    for name in exported:
        assert name not in json.dumps(svc["entrypoint"])
        assert name not in joined


def test_writer_uid_matches_the_secrets_owner_and_mounts_only_the_read_key() -> None:
    """0500/0400 are owner-read. The writer uid is that owner, so it can read the PEM."""
    uid_match = _DEPLOY_UID.search(GUARD.read_text(encoding="utf-8"))
    assert uid_match is not None
    ownership = OWNERSHIP.read_text(encoding="utf-8")
    assert _SECRETS_CHOWN.search(ownership) is not None
    assert _SECRETS_DIR_MODE.search(ownership) is not None
    assert _SECRETS_FILE_MODE.search(ownership) is not None
    dir_mode = 0o500
    file_mode = 0o400
    assert stat.S_IMODE(dir_mode) & stat.S_IRUSR
    assert stat.S_IMODE(dir_mode) & stat.S_IXUSR
    assert stat.S_IMODE(file_mode) & stat.S_IRUSR
    assert stat.S_IMODE(dir_mode) & 0o077 == 0
    assert stat.S_IMODE(file_mode) & 0o077 == 0
    svc = _writer()
    shared = _catalog_default("ACCOUNT_SNAPSHOT_SHARED_GID")
    assert svc["user"] == (
        f"${{JARVISE_UID:-{uid_match.group(1)}}}:${{HERMES_ACCOUNT_SNAPSHOT_SHARED_GID:-{shared}}}"
    )
    volumes = svc["volumes"]
    assert isinstance(volumes, list)
    for item in volumes:
        assert isinstance(item, str)
        source, _target, _readonly = _bind(item)
        assert source != "./secrets"
        assert _TRADE_KEY not in item
        assert "BINANCE_TRADE_PRIVATE_KEY" not in item
    text = COMPOSE.read_text(encoding="utf-8")
    assert "BINANCE_API_PRIVATE_KEY_PATH" not in _service_block(text, "account-snapshot")
    mount = _read_key_mount(volumes)
    source, target, readonly = _bind(mount)
    assert readonly is True
    assert "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH" in target
    assert _default_of(source) == _READ_KEY_FILE
    assert _default_of(target) == _READ_KEY_CONTAINER
    assert _fill(target, {}) == _READ_KEY_CONTAINER
    assert _fill(target, {"HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH": "/tmp/other.pem"}) == "/tmp/other.pem"
    assert not _default_of(source).endswith("/")
    env = svc["environment"]
    assert isinstance(env, list)
    path_row = next(item for item in env if str(item).startswith("HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH="))
    assert path_row == (
        "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH=${HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH:-"
        f"{_READ_KEY_CONTAINER}}}"
    )
    for name in _SHARED_BINANCE:
        assert not any(str(item).startswith(f"{name}=") for item in env)
    names = {item.key for item in settings_catalog()}
    assert "ACCOUNT_SNAPSHOT_READ_KEY_FILE" not in names
    doc = (ROOT / "docs" / "ops" / "hermes-account-snapshot.md").read_text(encoding="utf-8")
    assert "JARVISE_UID" in doc
    assert "0500" in doc and "0400" in doc
    assert "owner-read" in doc
    assert _READ_KEY_FILE in doc
    assert "root-owned directory" in doc
    assert "ACCOUNT_SNAPSHOT_EXPECTED_UID" in doc
    assert "entrypoint: []" in doc
    assert "REDIS_URL" in doc
    assert "Jobs cannot write because its mount is `:ro`" in doc
    assert "jobs itself has `cap_drop ALL` and `no-new-privileges`" in doc
    assert "trade PEM included" in doc
    assert "File permissions no longer do" in doc
    assert "0750" in doc and "ST_RDONLY" in doc
    assert "`up` or `run` (E4)" in doc
    assert "regular file, not a directory, before E4" in doc
    assert "docker inspect -f '{{.Path}} {{json .Args}}'" in doc
    assert '["-m","jarvise_trader_writer.account_snapshot"]' in doc
    assert "must not show `/entrypoint.sh`" in doc
    assert "Do not use `exec env` or `/proc/1/environ`" in doc
    assert "stays `missing`" not in doc
    assert "effective uid is 0" in doc
    assert "HERMES_ACCOUNT_SNAPSHOT_API_KEY" in doc
    assert "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH" in doc
    assert _READ_KEY_CONTAINER in doc
    assert "Do not set `BINANCE_API_KEY`, `BINANCE_API_SECRET`, or `BINANCE_API_PRIVATE_KEY_PATH`" in doc
    assert "The writer ignores all three even when they are set." in doc
    assert "E3 sets the reader mode and does not set the read key." in doc
    assert f"`{_catalog_default('ACCOUNT_SNAPSHOT_READ_KEY_PATH')}`" in doc
