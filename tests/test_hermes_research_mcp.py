"""Boot helper, compose, image, and allowlist contract for Hermes research MCP."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "infra" / "docker" / "hermes_research_mcp.py"
DEFINITION = ROOT / "config" / "hermes" / "research-mcp.json"
INIT = ROOT / "infra" / "docker" / "init-hermes-plugins.sh"
DOCKERFILE = ROOT / "infra" / "docker" / "Dockerfile.hermes"
COMPOSE = ROOT / "docker-compose.yml"
ALLOW = ROOT / "config" / "hermes" / "connect-allowlist.json"
SOURCE = ROOT / "config" / "hermes" / "source-policy.json"
TEMPLATE = ROOT / "config" / "hermes" / "config.yaml.template"
TOOLSETS = ROOT / "infra" / "docker" / "hermes_config_toolsets.py"
BEGIN = "# BEGIN jarvise-managed research-mcp"
END = "# END jarvise-managed research-mcp"

BOTORNOT_INCLUDE = [
    "check_bot",
    "get_bot",
    "get_report_card",
    "list_bots",
    "compare_bots",
    "search_scams",
    "check_website",
    "check_telegram",
    "get_incidents",
    "get_changes",
    "get_leaderboard",
    "get_prediction_markets",
]
CRYPTOSTRUCT_INCLUDE = [
    "get_bundle_coverage",
    "get_bundle_sample",
    "get_coverage",
    "get_daily_stats",
    "get_data_dictionary",
    "get_hourly_stats",
    "get_instrument",
    "get_market_snapshot",
    "get_minutes_range",
    "get_movers",
    "get_price_quote",
    "get_slippage",
    "get_top_instruments",
    "list_sample_files",
    "list_venues",
    "search_bundles",
    "search_instruments",
]
CRYPTOSTRUCT_DENIED = [
    "create_checkout",
    "preview_checkout",
    "get_checkout_status",
    "request_file_restore",
    "get_my_files",
    "get_my_subscription",
    "get_order_files",
    "list_my_orders",
]
ARENA_INCLUDE = [
    "arena_get_pulse",
    "arena_get_cycle",
    "arena_get_spot_price",
    "arena_get_stablecoin_supply",
    "arena_get_etf_flows",
    "arena_get_altcoin_season",
    "arena_get_fear_greed",
    "arena_get_bullmarket_ampel",
    "arena_get_funding_rate",
    "arena_get_macro_regime",
    "arena_get_btc_market_structure",
    "arena_get_key_levels",
    "arena_get_iv_snapshot",
    "arena_list_onchain_series",
    "arena_get_onchain_latest",
    "arena_get_sth_cost_basis",
    "arena_get_onchain_history",
    "arena_get_max_pain",
    "arena_get_max_pain_history",
    "arena_status",
    "arena_list_strategies",
    "arena_list_universes",
    "arena_get_universe",
    "arena_get_strategy_insights",
    "arena_get_strategy_performance",
    "arena_get_strategy_filter_effect",
    "arena_get_strategy_performance_by_regime",
    "arena_get_edge_reports",
    "validate_strategy",
    "arena_get_gem_scores",
    "arena_get_volatility_history",
    "arena_list_knowledge",
    "arena_get_knowledge",
    "arena_dip_decision",
    "arena_get_historical_analog",
    "arena_get_robustness_field",
    "arena_is_distinguishable",
    "arena_get_indicator_snapshot",
    "arena_get_signal_context",
    "arena_get_asset_snapshot",
]
ARENA_DENIED = [
    "arena_run_backtest",
    "arena_compare_strategies",
    "arena_run_universe_backtest",
    "arena_run_grid_backtest",
    "arena_get_job_status",
    "arena_call_extended",
    "arena_list_backtests",
    "arena_get_backtest",
    "arena_batch",
]
ALL_DENIED = CRYPTOSTRUCT_DENIED + ARENA_DENIED
NEW_HOSTS = ("getbotornot.com", "cryptostruct.com", "tradingstrategies.work")
SECRET = 'arena"secret\nSHOULD-NOT-LEAK-9f3a'


def _load(path: Path, name: str):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_DRIVER = """
import importlib.util
import sys
from pathlib import Path

helper = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("hermes_research_mcp_under_test", helper)
module = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(module)
home = Path(sys.argv[2])
raw = sys.argv[3]
definition = None if raw == "-" else Path(raw)
raise SystemExit(module.apply(home, definition))
"""


def _run(home: Path, definition: Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
    """Run ``apply(home, definition)`` in a clean process.

    The definition is a function argument. ``HERMES_RESEARCH_MCP_DEFINITION``
    in the environment is not an override.
    """
    env = {
        "PATH": "/usr/bin:/bin",
        "HERMES_HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra)
    definition_arg = "-" if definition is None else str(definition)
    return subprocess.run(
        [sys.executable, "-c", _DRIVER, str(HELPER), str(home), definition_arg],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def _prepare(tmp_path: Path, body: bytes = b'model:\n  default: "keep-me"\n') -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "config.yaml"
    cfg.write_bytes(body)
    return home, cfg


def _write_dotenv(home: Path, body: str) -> None:
    (home / ".env").write_text(body, encoding="utf-8")


def _on(home: Path, definition: Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
    payload = {"HERMES_RESEARCH_MCP": "on"}
    payload.update(extra)
    return _run(home, DEFINITION if definition is None else definition, **payload)


def _definition() -> dict[str, object]:
    return json.loads(DEFINITION.read_text(encoding="utf-8"))


def _expected(defn: dict[str, object], *, with_key: bool) -> dict[str, object]:
    servers = defn["servers"]
    assert isinstance(servers, list)
    mapping: dict[str, object] = {}
    for server in servers:
        assert isinstance(server, dict)
        entry: dict[str, object] = {
            "url": server["url"],
            "tools": {
                "include": list(server["tools"]["include"]),
                "resources": False,
                "prompts": False,
            },
        }
        auth_env = server.get("auth_env")
        if with_key and isinstance(auth_env, str):
            entry["headers"] = {"Authorization": "Bearer ${" + auth_env + "}"}
        mapping[str(server["name"])] = entry
    return {"mcp_servers": mapping}


def _service_block(text: str, service: str) -> str:
    match = re.search(rf"^  {service}:\n(.*?)(?=^  [a-z][\w-]*:\n|^networks:\n|\Z)", text, re.M | re.S)
    assert match, service
    return match.group(1)


def test_definition_allowlists_and_exact_https_hosts() -> None:
    defn = _definition()
    servers = defn["servers"]
    assert isinstance(servers, list)
    by_name = {server["name"]: server for server in servers}
    assert list(by_name) == ["botornot", "cryptostruct", "backtesting_arena"]
    assert by_name["botornot"]["tools"]["include"] == BOTORNOT_INCLUDE
    assert by_name["botornot"]["denied_tools"] == []
    assert by_name["cryptostruct"]["tools"]["include"] == CRYPTOSTRUCT_INCLUDE
    assert by_name["cryptostruct"]["denied_tools"] == CRYPTOSTRUCT_DENIED
    assert by_name["backtesting_arena"]["tools"]["include"] == ARENA_INCLUDE
    assert by_name["backtesting_arena"]["denied_tools"] == ARENA_DENIED
    assert by_name["backtesting_arena"]["auth_env"] == "HERMES_ARENA_API_KEY"
    hosts = {
        "botornot": "getbotornot.com",
        "cryptostruct": "cryptostruct.com",
        "backtesting_arena": "tradingstrategies.work",
    }
    paths = {
        "botornot": "/mcp",
        "cryptostruct": "/mcp",
        "backtesting_arena": "/api/mcp",
    }
    includes: list[str] = []
    for name, server in by_name.items():
        parts = urlsplit(server["url"])
        assert parts.scheme == "https"
        assert parts.hostname == hosts[name]
        assert parts.path == paths[name]
        assert parts.query == ""
        assert parts.fragment == ""
        assert parts.port is None
        assert server["resources"] is False
        assert server["prompts"] is False
        assert "exclude" not in server["tools"]
        includes.extend(server["tools"]["include"])
    for denied in ALL_DENIED:
        assert denied not in includes
    raw = DEFINITION.read_text(encoding="utf-8")
    assert "x402" not in raw.lower()
    assert "exclude" not in raw


def test_off_default_is_noop_and_does_not_read_definition(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    fifo = tmp_path / "defn.fifo"
    os.mkfifo(fifo)
    result = _run(home, fifo)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert result.stderr == ""
    assert cfg.read_bytes() == original
    blank = _run(home, fifo, HERMES_RESEARCH_MCP="  ")
    assert blank.returncode == 0
    assert blank.stdout == "[hermes-research-mcp] off\n"
    explicit = _run(home, fifo, HERMES_RESEARCH_MCP=" OFF ")
    assert explicit.returncode == 0
    assert explicit.stderr == ""
    assert cfg.read_bytes() == original


def test_on_renders_block_matching_definition(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    result = _on(home, HERMES_RESEARCH_MCP=" On ")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert result.stderr == ""
    text = cfg.read_text(encoding="utf-8")
    assert text.startswith(original.decode("utf-8"))
    assert text.count(BEGIN) == 1
    assert text.count(END) == 1
    assert 'url: "https://getbotornot.com/mcp"' in text
    assert 'url: "https://cryptostruct.com/mcp"' in text
    assert 'url: "https://tradingstrategies.work/api/mcp"' in text
    assert "\n      resources: false\n" in text
    assert "\n      prompts: false\n" in text
    assert "\n    resources:" not in text
    assert "\n    prompts:" not in text
    assert 'resources: "false"' not in text
    assert "exclude:" not in text
    assert "headers:" not in text
    assert "Authorization:" not in text
    assert re.search(r'^      include: \["[A-Za-z0-9_]+"(, "[A-Za-z0-9_]+")*\]$', text, re.M)
    loaded = yaml.safe_load(text[text.index(BEGIN) : text.index(END) + len(END)])
    assert loaded == _expected(_definition(), with_key=False)
    for denied in ALL_DENIED:
        assert denied not in text


def test_on_is_idempotent(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    first = _on(home)
    assert first.returncode == 0
    rendered = cfg.read_bytes()
    second = _on(home)
    assert second.returncode == 0
    assert second.stderr == ""
    assert second.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert cfg.read_bytes() == rendered
    assert cfg.read_bytes().count(BEGIN.encode("ascii")) == 1
    assert list(home.glob(".research-mcp-*")) == []


def test_off_removes_block_and_restores_bytes(tmp_path: Path) -> None:
    original = b'model:\r\n  default: "keep-me"\r\n# tail\r\n'
    home, cfg = _prepare(tmp_path, original)
    assert _on(home).returncode == 0
    assert cfg.read_bytes() != original
    removed = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert removed.returncode == 0
    assert removed.stdout == "[hermes-research-mcp] off: removed\n"
    assert removed.stderr == ""
    assert cfg.read_bytes() == original
    again = _run(home)
    assert again.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original


def test_off_keeps_bytes_around_a_middle_block(tmp_path: Path) -> None:
    prefix = b"alpha: 1\n"
    home, cfg = _prepare(tmp_path, prefix)
    assert _on(home).returncode == 0
    suffix = b"omega: 2\n"
    cfg.write_bytes(cfg.read_bytes() + suffix)
    removed = _run(home, HERMES_RESEARCH_MCP="off")
    assert removed.returncode == 0
    assert cfg.read_bytes() == prefix + suffix


def test_owner_mcp_servers_is_untouched(tmp_path: Path) -> None:
    original = b'model:\n  default: "x"\nmcp_servers:\n  custom:\n    url: "https://example.com/mcp"\n'
    home, cfg = _prepare(tmp_path, original)
    result = _on(home)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert "warning" in result.stderr
    assert "outside the managed block" in result.stderr
    assert cfg.read_bytes() == original
    turned_off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert turned_off.returncode == 0
    assert turned_off.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


def test_off_removes_managed_block_beside_owner_key(tmp_path: Path) -> None:
    original = b'model:\n  default: "keep-me"\n'
    home, cfg = _prepare(tmp_path, original)
    assert _on(home).returncode == 0
    owner = b"mcp_servers:\n  custom: {}\n"
    combined = cfg.read_bytes() + owner
    cfg.write_bytes(combined)
    result = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off: removed\n"
    assert "removed the managed block only" in result.stderr
    assert cfg.read_bytes() == original + owner
    assert BEGIN.encode("ascii") not in cfg.read_bytes()


def test_unknown_mode_is_off_without_echoing_the_value(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    result = _run(home, bad, HERMES_RESEARCH_MCP="not-a-mode")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off: removed\n"
    assert "warning" in result.stderr
    assert "treating as off" in result.stderr
    assert "not-a-mode" not in result.stderr
    assert "not-a-mode" not in result.stdout
    assert BEGIN.encode("ascii") not in cfg.read_bytes()


def test_arena_header_only_when_key_is_non_empty(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    blank = _on(home, HERMES_ARENA_API_KEY="   ")
    assert blank.returncode == 0
    assert "headers:" not in cfg.read_text(encoding="utf-8")
    result = _on(home, HERMES_ARENA_API_KEY=SECRET)
    assert result.returncode == 0
    assert SECRET not in result.stdout
    assert SECRET not in result.stderr
    raw = cfg.read_bytes()
    assert SECRET.encode("utf-8") not in raw
    text = raw.decode("utf-8")
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in text
    loaded = yaml.safe_load(text[text.index(BEGIN) : text.index(END) + len(END)])
    assert loaded == _expected(_definition(), with_key=True)
    arena = loaded["mcp_servers"]["backtesting_arena"]
    assert arena["headers"] == {"Authorization": "Bearer ${HERMES_ARENA_API_KEY}"}
    assert "headers" not in loaded["mcp_servers"]["botornot"]
    assert "headers" not in loaded["mcp_servers"]["cryptostruct"]
    assert SECRET not in DEFINITION.read_text(encoding="utf-8")


def test_mode_on_from_home_dotenv(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\n")
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert result.stderr == ""
    assert "headers:" not in cfg.read_text(encoding="utf-8")


def test_process_env_overrides_home_dotenv(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\n")
    missing = tmp_path / "nope.json"
    off = _run(home, missing, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] off\n"
    assert off.stderr == ""
    assert cfg.read_bytes() == original
    _write_dotenv(home, "HERMES_RESEARCH_MCP=off\n")
    on = _on(home)
    assert on.returncode == 0
    assert on.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert BEGIN.encode("ascii") in cfg.read_bytes()


def test_empty_process_env_falls_through_to_home_dotenv(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    file_secret = "arena-file-secret-9f3a"
    _write_dotenv(
        home,
        f"HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY={file_secret}\n",
    )
    result = _run(
        home,
        DEFINITION,
        HERMES_RESEARCH_MCP="",
        HERMES_ARENA_API_KEY="",
    )
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert file_secret not in result.stdout
    assert file_secret not in result.stderr
    raw = cfg.read_bytes()
    assert file_secret.encode("utf-8") not in raw
    text = raw.decode("utf-8")
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in text
    assert "headers:" in text
    blank = _run(
        home,
        DEFINITION,
        HERMES_RESEARCH_MCP="   ",
        HERMES_ARENA_API_KEY="   ",
    )
    assert blank.returncode == 0
    assert blank.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert blank.stderr == ""
    kept = cfg.read_bytes()
    assert file_secret.encode("utf-8") not in kept
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in kept.decode("utf-8")


def test_dotenv_quotes_comments_and_ignored_lines(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    file_secret = "arena-file-secret-9f3a"
    quoted_inside = "arena-quoted-hash-secret-9f3a"
    other = "other-file-secret-should-not-leak"
    comment_secret = "comment-secret-should-not-apply"
    comment_tail = "comment-tail-9f3a"
    unknown = "not-a-mode-token-9f3a"
    body = "\n".join(
        [
            f"UNRELATED={other}",
            "this is malformed",
            "HERMES_RESEARCH_MCP",
            f'export HERMES_RESEARCH_MCP="on" # {comment_tail}',
            "# HERMES_RESEARCH_MCP=off",
            f"HERMES_ARENA_API_KEY='{file_secret}' # {comment_tail}",
            f'HERMES_ARENA_API_KEY="{quoted_inside} # inside"',
            f"# HERMES_ARENA_API_KEY={comment_secret}",
            'HERMES_ARENA_API_KEY="unterminated',
            'HERMES_ARENA_API_KEY="still-broken',
            "",
        ]
    )
    _write_dotenv(home, body + "\n")
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert result.stderr == ""
    raw = cfg.read_bytes()
    text = raw.decode("utf-8")
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in text
    for secret in (file_secret, quoted_inside, other, comment_secret, comment_tail, unknown):
        assert secret not in result.stdout
        assert secret not in result.stderr
        assert secret.encode("utf-8") not in raw
    _write_dotenv(home, f"HERMES_RESEARCH_MCP={unknown}\nHERMES_ARENA_API_KEY={file_secret}\n")
    warned = _run(home, tmp_path / "nope.json")
    assert warned.returncode == 0
    assert warned.stdout == "[hermes-research-mcp] off: removed\n"
    assert "treating as off" in warned.stderr
    assert unknown not in warned.stdout
    assert unknown not in warned.stderr
    assert file_secret not in warned.stdout
    assert file_secret not in warned.stderr
    assert unknown.encode("utf-8") not in cfg.read_bytes()
    assert file_secret.encode("utf-8") not in cfg.read_bytes()


def test_missing_or_unreadable_home_dotenv_stays_off(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    missing_defn = tmp_path / "nope.json"
    missing = _run(home, missing_defn)
    assert missing.returncode == 0
    assert missing.stdout == "[hermes-research-mcp] off\n"
    assert missing.stderr == ""
    assert not (home / ".env").exists()
    assert cfg.read_bytes() == original
    blocked = home / ".env"
    blocked.write_bytes(b"HERMES_RESEARCH_MCP=on\n\xff\n")
    undecodable = _run(home, missing_defn)
    assert undecodable.returncode == 0
    assert undecodable.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    blocked.write_text("HERMES_RESEARCH_MCP=on\n", encoding="utf-8")
    blocked.chmod(0)
    denied = None
    try:
        if not os.access(blocked, os.R_OK):
            denied = _run(home, missing_defn)
    finally:
        blocked.chmod(0o600)
    if denied is not None:
        assert denied.returncode == 0
        assert denied.stdout == "[hermes-research-mcp] off\n"
        assert denied.stderr == ""
        assert cfg.read_bytes() == original
    blocked.unlink()
    (home / ".env").mkdir()
    directory = _run(home, missing_defn)
    assert directory.returncode == 0
    assert directory.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original


def test_missing_and_corrupt_definition_fail_closed(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    missing = _on(home, definition=tmp_path / "nope.json")
    assert missing.returncode == 1
    assert missing.stdout == ""
    assert "definition file is missing" in missing.stderr
    assert cfg.read_bytes() == original
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    corrupt = _on(home, definition=bad)
    assert corrupt.returncode == 1
    assert "malformed" in corrupt.stderr
    assert "invalid JSON" in corrupt.stderr
    assert cfg.read_bytes() == original
    unsafe = {
        "servers": [
            {
                "name": "backtesting_arena",
                "url": "https://tradingstrategies.work/api/mcp?tools=full",
                "resources": False,
                "prompts": False,
                "tools": {"include": ["arena_status"]},
                "denied_tools": [],
            }
        ]
    }
    query = tmp_path / "query.json"
    query.write_text(json.dumps(unsafe), encoding="utf-8")
    refused = _on(home, definition=query)
    assert refused.returncode == 1
    assert cfg.read_bytes() == original
    overlap = json.loads(DEFINITION.read_text(encoding="utf-8"))
    overlap["servers"][1]["tools"]["include"].append("create_checkout")
    crossed = tmp_path / "overlap.json"
    crossed.write_text(json.dumps(overlap), encoding="utf-8")
    denied = _on(home, definition=crossed)
    assert denied.returncode == 1
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


def test_atomic_write_leaves_no_temp_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load(HELPER, "hermes_research_mcp_atomic")
    target = tmp_path / "config.yaml"
    target.write_bytes(b"keep\n")

    def fail(src: str, dst: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(module.os, "replace", fail)
    with pytest.raises(OSError):
        module.atomic_write(target, b"new\n", os.lstat(target))
    assert target.read_bytes() == b"keep\n"
    assert list(tmp_path.glob(".research-mcp-*")) == []


def test_successful_on_preserves_mode_and_leaves_no_temp(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    cfg.chmod(0o640)
    result = _on(home)
    assert result.returncode == 0
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o640
    assert list(home.glob(".research-mcp-*")) == []


def test_system_python3_runs_helper_off(tmp_path: Path) -> None:
    python3 = Path("/usr/bin/python3")
    if not python3.is_file():
        pytest.skip("no /usr/bin/python3")
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    result = subprocess.run(
        [str(python3), str(HELPER)],
        cwd=home,
        env={"PATH": "/usr/bin:/bin", "HERMES_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original


def test_helper_imports_stdlib_only() -> None:
    tree = ast.parse(HELPER.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module.split(".", 1)[0])
    assert modules <= {
        "__future__",
        "errno",
        "json",
        "os",
        "re",
        "stat",
        "sys",
        "tempfile",
        "collections",
        "pathlib",
        "typing",
        "urllib",
    }
    text = HELPER.read_text(encoding="utf-8")
    assert "import yaml" not in text


def test_rendered_block_does_not_trip_toolset_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, cfg = _prepare(tmp_path, TEMPLATE.read_bytes())
    assert _on(home, HERMES_ARENA_API_KEY=SECRET).returncode == 0
    rendered = cfg.read_bytes()
    assert SECRET.encode("utf-8") not in rendered
    module = _load(TOOLSETS, "hermes_config_toolsets_research")
    text = rendered.decode("utf-8")
    out, changed = module.strip_and_validate(text)
    assert changed is False
    assert out == text
    assert module.process_path(cfg, write=True) == 0
    assert cfg.read_bytes() == rendered
    monkeypatch.setattr(module, "_HAS_YAML", False)
    monkeypatch.setattr(module, "yaml", None)
    structural, structural_changed = module.strip_and_validate(text)
    assert structural_changed is False
    assert structural == text


def _init_case(
    tmp_path: Path,
    *,
    helper_exists: bool,
    helper_rc: int,
    fail_probe_once: bool,
    fail_enable: bool = False,
    config_text: str | None = None,
    validator_rc: int = 0,
    symlink_config: bool = False,
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """Run init-hermes-plugins.sh with stubbed hermes, python3, id, and chown."""
    root = tmp_path / "init-case"
    root.mkdir()
    bindir = root / "bin"
    bindir.mkdir()
    home = root / "home"
    home.mkdir()
    config_body = config_text if config_text is not None else 'model:\n  default: ""\n'
    if symlink_config:
        real = root / "real-config.yaml"
        real.write_text(config_body, encoding="utf-8")
        (home / "config.yaml").symlink_to(real)
    else:
        (home / "config.yaml").write_text(config_body, encoding="utf-8")
    vendor = root / "vendor"
    vendor.mkdir()
    (vendor / "PIN").write_text("pin\n", encoding="utf-8")
    config_helper = root / "hermes_config_toolsets.py"
    config_helper.write_text("# stub\n", encoding="utf-8")
    research_helper = root / "hermes_research_mcp.py"
    if helper_exists:
        research_helper.write_text("# stub\n", encoding="utf-8")
    trace = root / "trace"
    fail_flag = root / "fail-probe"
    if fail_probe_once:
        fail_flag.write_text("1\n", encoding="utf-8")

    def _stub(name: str, body: str) -> None:
        path = bindir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    _stub("sha256sum", '#!/bin/sh\nexec shasum -a 256 "$@"\n')
    _stub(
        "id",
        '#!/bin/sh\nif [ "${1:-}" = "-u" ]; then printf \'%s\\n\' 0; exit 0; fi\nexit 0\n',
    )
    _stub("s6-setuidgid", '#!/bin/sh\nshift\nexec "$@"\n')
    _stub("chown", '#!/bin/sh\nprintf \'%s\\n\' "chown $*" >> "$TRACE"\nexit 0\n')
    _stub(
        "hermes",
        "#!/bin/sh\n"
        'printf \'%s\\n\' "hermes $*" >> "$TRACE"\n'
        'if [ "$1" = "mcp-serve" ]; then\n'
        '  if [ -n "${FAIL_PROBE_ONCE:-}" ] && [ -f "$FAIL_PROBE_ONCE" ]; then\n'
        '    rm -f "$FAIL_PROBE_ONCE"\n'
        "    exit 1\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "plugins" ] && [ -n "${FAIL_ENABLE:-}" ]; then\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
    )
    _stub(
        "python3",
        "#!/bin/sh\n"
        'printf \'%s\\n\' "python3 $*" >> "$TRACE"\n'
        'if [ "$1" = "$HERMES_CONFIG_HELPER" ]; then\n'
        '  exit "${VALIDATOR_RC:-0}"\n'
        "fi\n"
        'if [ "$1" = "$HERMES_RESEARCH_MCP_HELPER" ]; then\n'
        '  exit "${HELPER_RC:-0}"\n'
        "fi\n"
        "exit 0\n",
    )
    env = {
        "PATH": f"{bindir}:/usr/bin:/bin",
        "HOME": str(root),
        "HERMES_HOME": str(home),
        "HERMES_PLUGIN_VENDOR": str(vendor),
        "HERMES_CONFIG_HELPER": str(config_helper),
        "HERMES_RESEARCH_MCP_HELPER": str(research_helper),
        "TRACE": str(trace),
        "HELPER_RC": str(helper_rc),
        "VALIDATOR_RC": str(validator_rc),
        "FAIL_PROBE_ONCE": str(fail_flag) if fail_probe_once else "",
        "FAIL_ENABLE": "1" if fail_enable else "",
    }
    result = subprocess.run(
        ["sh", str(INIT)],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    logged = trace.read_text(encoding="utf-8") if trace.is_file() else ""
    return result, logged, research_helper


def test_init_helper_runs_after_enable(tmp_path: Path) -> None:
    result, logged, helper = _init_case(tmp_path, helper_exists=True, helper_rc=0, fail_probe_once=True)
    assert result.returncode == 0, result.stderr
    assert "plugins enable" in logged
    assert logged.rfind(str(helper)) > logged.rfind("plugins enable")
    assert "mcp-serve enabled" in result.stdout


def test_init_helper_runs_on_already_enabled_exit(tmp_path: Path) -> None:
    result, logged, helper = _init_case(tmp_path, helper_exists=True, helper_rc=0, fail_probe_once=False)
    assert result.returncode == 0, result.stderr
    assert "plugins enable" not in logged
    assert "mcp-serve" in logged
    assert logged.rfind(str(helper)) > logged.rfind("mcp-serve")
    assert "already enabled" in result.stdout


def test_init_helper_runs_when_enable_command_fails(tmp_path: Path) -> None:
    result, logged, helper = _init_case(
        tmp_path,
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        fail_enable=True,
    )
    assert result.returncode == 1
    assert "enable failed" in result.stderr
    assert "plugins enable" in logged
    assert logged.rfind(str(helper)) > logged.rfind("plugins enable")


def test_init_helper_exit_1_refuses_start(tmp_path: Path) -> None:
    result, logged, helper = _init_case(tmp_path, helper_exists=True, helper_rc=1, fail_probe_once=True)
    assert result.returncode == 1
    assert "plugins enable" in logged
    assert logged.rfind(str(helper)) > logged.rfind("plugins enable")


def test_init_missing_helper_warns_and_continues(tmp_path: Path) -> None:
    result, logged, helper = _init_case(tmp_path, helper_exists=False, helper_rc=0, fail_probe_once=True)
    assert result.returncode == 0, result.stderr
    assert "warning" in result.stderr
    assert "missing" in result.stderr
    assert str(helper) in result.stderr
    assert "plugins enable" in logged
    assert str(helper) not in logged


def test_init_missing_helper_refuses_managed_marker(tmp_path: Path) -> None:
    text = 'model:\n  default: ""\n# BEGIN jarvise-managed research-mcp\n'
    assert "getbotornot.com" not in text
    result, logged, helper = _init_case(
        tmp_path,
        helper_exists=False,
        helper_rc=0,
        fail_probe_once=True,
        config_text=text,
    )
    assert result.returncode == 1
    assert "refusing" in result.stderr
    assert "missing" in result.stderr
    assert str(helper) not in logged


@pytest.mark.parametrize("host", ["getbotornot.com", "cryptostruct.com", "tradingstrategies.work"])
def test_init_missing_helper_refuses_research_host(tmp_path: Path, host: str) -> None:
    text = f'model:\n  default: "https://{host}/mcp"\n'
    assert "jarvise-managed research-mcp" not in text
    result, _logged, _helper = _init_case(
        tmp_path,
        helper_exists=False,
        helper_rc=0,
        fail_probe_once=True,
        config_text=text,
    )
    assert result.returncode == 1, result.stderr
    assert "refusing" in result.stderr
    assert host not in result.stdout


def test_init_validator_failure_does_not_run_research_helper(tmp_path: Path) -> None:
    result, logged, helper = _init_case(
        tmp_path,
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        validator_rc=1,
    )
    assert result.returncode == 1
    assert str(helper) not in logged
    assert "plugins enable" not in logged
    assert "chown" not in logged


def test_init_refuses_symlinked_config_before_rewrite(tmp_path: Path) -> None:
    result, logged, _helper = _init_case(
        tmp_path,
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        symlink_config=True,
    )
    assert result.returncode == 1
    assert "symlink" in result.stderr
    assert "python3" not in logged
    assert "chown" not in logged
    assert "hermes " not in logged
    real = tmp_path / "init-case" / "real-config.yaml"
    cfg = tmp_path / "init-case" / "home" / "config.yaml"
    assert cfg.is_symlink()
    assert real.read_text(encoding="utf-8") == 'model:\n  default: ""\n'


def test_definition_env_override_is_ignored(tmp_path: Path) -> None:
    source = HELPER.read_text(encoding="utf-8")
    assert "HERMES_RESEARCH_MCP_DEFINITION" not in source
    baked = Path("/opt/jarvise/research-mcp.json")
    if baked.is_file():
        pytest.skip("baked definition is present on this machine")
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    result = subprocess.run(
        [sys.executable, str(HELPER)],
        cwd=home,
        env={
            "PATH": "/usr/bin:/bin",
            "HERMES_HOME": str(home),
            "HERMES_RESEARCH_MCP": "on",
            "HERMES_RESEARCH_MCP_DEFINITION": str(DEFINITION),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 1
    assert "definition file is missing" in result.stderr
    assert DEFINITION.name not in result.stderr
    assert cfg.read_bytes() == original


def test_off_does_not_stat_definition_without_an_outside_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load(HELPER, "hermes_research_mcp_no_defn")
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    calls: list[str] = []
    real_is_file = module.Path.is_file
    real_read = module.Path.read_bytes

    def track_is_file(self: Path) -> bool:
        if self.name == "research-mcp.json":
            calls.append(f"is_file:{self}")
        return real_is_file(self)

    def track_read(self: Path) -> bytes:
        if self.name == "research-mcp.json":
            calls.append(f"read:{self}")
        return real_read(self)

    monkeypatch.setattr(module.Path, "is_file", track_is_file)
    monkeypatch.setattr(module.Path, "read_bytes", track_read)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_RESEARCH_MCP", raising=False)
    monkeypatch.delenv("HERMES_ARENA_API_KEY", raising=False)
    code = module.apply(home, DEFINITION)
    assert code == 0
    assert calls == []
    assert cfg.read_bytes() == original


def test_dotenv_escapes_equals_duplicates_and_malformed_lines(tmp_path: Path) -> None:
    module = _load(HELPER, "hermes_research_mcp_dotenv")
    assert module._dotenv_assignments('HERMES_ARENA_API_KEY="a\\"b"\n') == {
        "HERMES_ARENA_API_KEY": 'a"b',
    }
    assert module._dotenv_assignments("export HERMES_ARENA_API_KEY=abc=def\n") == {
        "HERMES_ARENA_API_KEY": "abc=def",
    }
    source = HELPER.read_text(encoding="utf-8")
    assert "def _dotenv_value" not in source
    assert "def _parse_dotenv_line" not in source
    assert "def _double_quoted" not in source
    home, cfg = _prepare(tmp_path)
    escaped = 'sec"ret=9f3a'
    body = "\n".join(
        [
            "HERMES_RESEARCH_MCP=off",
            "HERMES_RESEARCH_MCP=on",
            'export HERMES_ARENA_API_KEY="sec\\"ret=9f3a"',
            'HERMES_ARENA_API_KEY="unterminated',
            "",
        ]
    )
    _write_dotenv(home, body)
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    raw = cfg.read_bytes()
    assert escaped.encode("utf-8") not in raw
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in raw.decode("utf-8")
    _write_dotenv(
        home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=first-secret-9f3a\nHERMES_ARENA_API_KEY=\n"
    )
    cleared = _run(home, DEFINITION)
    assert cleared.returncode == 0
    assert cleared.stdout == "[hermes-research-mcp] on: 3 servers\n"
    cleared_text = cfg.read_text(encoding="utf-8")
    assert "headers:" not in cleared_text
    assert "first-secret-9f3a" not in cleared_text
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\nHERMES_RESEARCH_MCP=\n")
    unset = _run(home, DEFINITION)
    assert unset.returncode == 0
    assert unset.stdout == "[hermes-research-mcp] off: removed\n"
    assert BEGIN not in cfg.read_text(encoding="utf-8")


def test_arena_header_when_either_source_is_non_empty(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=\n")
    from_process = _run(home, DEFINITION, HERMES_ARENA_API_KEY="proc-secret-9f3a")
    assert from_process.returncode == 0
    text = cfg.read_text(encoding="utf-8")
    assert "headers:" not in text
    assert "proc-secret-9f3a" not in text
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=   \n")
    whitespace_file = _run(home, DEFINITION, HERMES_ARENA_API_KEY="proc-secret-9f3a")
    assert whitespace_file.returncode == 0
    assert "headers:" not in cfg.read_text(encoding="utf-8")
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\n")
    omitted = _run(home, DEFINITION, HERMES_ARENA_API_KEY="proc-secret-9f3a")
    assert omitted.returncode == 0
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in cfg.read_text(encoding="utf-8")
    assert "proc-secret-9f3a" not in cfg.read_text(encoding="utf-8")
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=file-secret-9f3a\n")
    from_file = _run(home, DEFINITION, HERMES_ARENA_API_KEY="   ")
    assert from_file.returncode == 0
    text = cfg.read_text(encoding="utf-8")
    assert "headers:" in text
    assert "file-secret-9f3a" not in text
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=\n")
    neither = _run(home, DEFINITION, HERMES_ARENA_API_KEY="")
    assert neither.returncode == 0
    assert "headers:" not in cfg.read_text(encoding="utf-8")


def test_symlink_bom_and_document_end_are_refused(tmp_path: Path) -> None:
    home = tmp_path / "link-home"
    home.mkdir()
    target = tmp_path / "real.yaml"
    target.write_bytes(b"model: keep\n")
    cfg = home / "config.yaml"
    cfg.symlink_to(target)
    linked = _on(home)
    assert linked.returncode == 1
    assert "symlink" in linked.stderr
    assert target.read_bytes() == b"model: keep\n"
    linked_off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert linked_off.returncode == 0
    assert linked_off.stdout == "[hermes-research-mcp] off\n"
    assert target.read_bytes() == b"model: keep\n"

    (tmp_path / "bom").mkdir()
    bom_home, bom_cfg = _prepare(tmp_path / "bom")
    original = b'\xef\xbb\xbfmodel:\n  default: "x"\n'
    bom_cfg.write_bytes(original)
    bom = _on(bom_home)
    assert bom.returncode == 1
    assert "BOM" in bom.stderr
    assert bom_cfg.read_bytes() == original
    bom_off = _run(bom_home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert bom_off.returncode == 0
    assert bom_off.stdout == "[hermes-research-mcp] off\n"
    assert bom_cfg.read_bytes() == original

    (tmp_path / "dots").mkdir()
    dot_home, dot_cfg = _prepare(tmp_path / "dots", b'model:\n  default: "x"\n...\n')
    dotted = dot_cfg.read_bytes()
    dots = _run(dot_home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert dots.returncode == 0
    assert dots.stdout == "[hermes-research-mcp] off\n"
    assert dot_cfg.read_bytes() == dotted
    dots_on = _on(dot_home)
    assert dots_on.returncode == 1
    assert dot_cfg.read_bytes() == dotted


def test_env_symlink_is_not_followed(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    secret = tmp_path / "secret.env"
    secret.write_text("HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=followed-secret-9f3a\n", encoding="utf-8")
    (home / ".env").symlink_to(secret)
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    assert b"followed-secret-9f3a" not in cfg.read_bytes()
    assert "followed-secret-9f3a" not in result.stdout
    assert "followed-secret-9f3a" not in result.stderr


def test_yaml_dump_round_trip_stale_remnant_off_then_on(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path, b'model:\n  default: "keep-me"\n')
    assert _on(home).returncode == 0
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    dumped = yaml.safe_dump(loaded, sort_keys=False)
    assert BEGIN not in dumped
    assert "mcp_servers:" in dumped
    cfg.write_text(dumped, encoding="utf-8")
    saved = cfg.read_bytes()
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert "stale unmarked mcp_servers" in off.stderr
    assert "removing it" in off.stderr
    assert off.stdout == "[hermes-research-mcp] off: removed\n"
    remaining = cfg.read_text(encoding="utf-8")
    assert "mcp_servers" not in remaining
    assert "keep-me" in remaining
    cfg.write_bytes(saved)
    on = _on(home)
    assert on.returncode == 0, on.stderr
    assert "stale unmarked mcp_servers" in on.stderr
    assert "replacing it" in on.stderr
    text = cfg.read_text(encoding="utf-8")
    assert text.count(BEGIN) == 1
    assert text.count(END) == 1
    assert "keep-me" in text
    restored = yaml.safe_load(text)
    assert set(restored["mcp_servers"]) == {"botornot", "cryptostruct", "backtesting_arena"}
    for server in restored["mcp_servers"].values():
        assert server["tools"]["resources"] is False
        assert server["tools"]["prompts"] is False
        assert "resources" not in server


def test_unmarked_block_with_extra_server_or_wrong_url_is_owner(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    loaded["mcp_servers"]["custom"] = {"url": "https://example.com/mcp"}
    extra = yaml.safe_dump(loaded, sort_keys=False)
    cfg.write_text(extra, encoding="utf-8")
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_text(encoding="utf-8") == extra
    loaded["mcp_servers"].pop("custom")
    loaded["mcp_servers"]["botornot"]["url"] = "https://example.com/mcp"
    wrong = yaml.safe_dump(loaded, sort_keys=False)
    cfg.write_text(wrong, encoding="utf-8")
    still = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert still.returncode == 0
    assert still.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_text(encoding="utf-8") == wrong


def test_unbalanced_markers_refuse_off_and_on(tmp_path: Path) -> None:
    missing_end = b"model: 1\n# BEGIN jarvise-managed research-mcp\nmcp_servers:\n  botornot: {}\n"
    duplicate = (
        b"model: 1\n"
        b"# BEGIN jarvise-managed research-mcp\n"
        b"# BEGIN jarvise-managed research-mcp\n"
        b"# END jarvise-managed research-mcp\n"
    )
    first = tmp_path / "missing-end"
    first.mkdir()
    home, cfg = _prepare(first, missing_end)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 1
    assert "unbalanced" in off.stderr
    assert "refuse" in off.stderr
    assert cfg.read_bytes() == missing_end
    on = _on(home)
    assert on.returncode == 1
    assert "unbalanced" in on.stderr
    assert cfg.read_bytes() == missing_end
    second = tmp_path / "duplicate-begin"
    second.mkdir()
    home, cfg = _prepare(second, duplicate)
    dup_off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert dup_off.returncode == 1
    assert cfg.read_bytes() == duplicate
    dup_on = _on(home)
    assert dup_on.returncode == 1
    assert "unbalanced" in dup_on.stderr
    assert cfg.read_bytes() == duplicate


def test_atomic_write_fsyncs_parent_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load(HELPER, "hermes_research_mcp_fsync")
    target = tmp_path / "config.yaml"
    target.write_bytes(b"keep\n")
    target.chmod(0o640)
    info = os.lstat(target)
    kinds: list[bool] = []
    real = module.os.fsync

    def wrapped(fd: int) -> None:
        kinds.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real(fd)

    monkeypatch.setattr(module.os, "fsync", wrapped)
    module.atomic_write(target, b"new\n", info)
    assert target.read_bytes() == b"new\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert True in kinds


def test_atomic_write_aborts_when_mode_does_not_stick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load(HELPER, "hermes_research_mcp_mode")
    target = tmp_path / "config.yaml"
    target.write_bytes(b"keep\n")
    target.chmod(0o640)
    info = os.lstat(target)
    monkeypatch.setattr(module.os, "chmod", lambda *_args, **_kwargs: None)
    with pytest.raises(OSError, match="mode was not applied"):
        module.atomic_write(target, b"new\n", info)
    assert target.read_bytes() == b"keep\n"
    assert list(tmp_path.glob(".research-mcp-*")) == []


def test_root_chown_failure_exits_1_and_keeps_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load(HELPER, "hermes_research_mcp_chown")
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(module.os, "chown", boom)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_ARENA_API_KEY", raising=False)
    monkeypatch.setenv("HERMES_RESEARCH_MCP", "on")
    code = module.apply(home, DEFINITION)
    assert code == 1
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


def test_dockerignore_excludes_env_files_and_keeps_example() -> None:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".env*" in lines
    assert "!.env.example" in lines
    assert lines.index(".env*") < lines.index("!.env.example")
    for path in (ROOT / "infra" / "docker").glob("Dockerfile*"):
        body = path.read_text(encoding="utf-8")
        assert "COPY .env.example" not in body
        assert "COPY .env " not in body


def test_compose_defaults_off_and_hermes_has_no_ports() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    hermes = _service_block(text, "hermes")
    assert "ports:" not in hermes
    assert "path: .env.mcp" in hermes
    assert "required: false" in hermes
    assert "HERMES_RESEARCH_MCP=${" not in text
    assert "HERMES_ARENA_API_KEY=${" not in text
    assert "JARVISE_HERMES_ARENA_API_KEY" not in text
    assert "Bearer " not in hermes
    assert SECRET not in hermes
    loaded = yaml.safe_load(text)
    services = loaded["services"]
    assert isinstance(services, dict)
    svc = services["hermes"]
    assert isinstance(svc, dict)
    assert "ports" not in svc
    assert svc["env_file"] == [{"path": ".env.mcp", "required": False}]
    environment = svc["environment"]
    assert isinstance(environment, list)
    for item in environment:
        assert isinstance(item, str)
        assert "HERMES_RESEARCH_MCP" not in item
        assert "HERMES_ARENA_API_KEY" not in item
    env_ex = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "# HERMES_RESEARCH_MCP=on" in env_ex
    assert "# HERMES_ARENA_API_KEY=" in env_ex
    assert "data/hermes/gateway/.env" in env_ex
    assert ".env.mcp" in env_ex
    assert "JARVISE_HERMES_ARENA_API_KEY" not in env_ex
    assert re.search(r"^HERMES_RESEARCH_MCP=", env_ex, re.M) is None
    assert re.search(r"^HERMES_ARENA_API_KEY=", env_ex, re.M) is None


def test_dockerfile_bakes_definition_and_helper() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY config/hermes/research-mcp.json /opt/jarvise/research-mcp.json" in text
    assert "COPY infra/docker/hermes_research_mcp.py /opt/jarvise/hermes_research_mcp.py" in text
    assert "chmod 0644 /opt/jarvise/research-mcp.json /opt/jarvise/hermes_research_mcp.py" in text
    assert "ADD " not in text
    module = _load(HELPER, "hermes_research_mcp_paths")
    assert module.DEFAULT_DEFINITION == Path("/opt/jarvise/research-mcp.json")


def test_allowlist_adds_exact_research_hosts_only() -> None:
    allow = json.loads(ALLOW.read_text(encoding="utf-8"))
    suffixes = allow["allow_suffixes"]
    expected = [
        "federalreserve.gov",
        "nvidia.com",
        "amd.com",
        "microsoft.com",
        "google.com",
        "blog.google",
        "openai.com",
        "anthropic.com",
        "tsmc.com",
        "samsung.com",
        "asml.com",
        "whitehouse.gov",
        "state.gov",
        "treasury.gov",
        "sec.gov",
        "ecb.europa.eu",
        "boj.or.jp",
        "reuters.com",
        "apnews.com",
        "bloomberg.com",
        "cnbc.com",
        "wsj.com",
        "ft.com",
        "nytimes.com",
        "bbc.com",
        "bbc.co.uk",
        "nikkei.com",
        "scmp.com",
        "openrouter.ai",
        "getbotornot.com",
        "cryptostruct.com",
        "tradingstrategies.work",
    ]
    assert suffixes == expected
    for host in NEW_HOSTS:
        assert suffixes.count(host) == 1
        assert "*" not in host
        assert not host.startswith(".")
        assert not host.startswith("*.")
    assert all("*" not in suffix and not suffix.startswith(".") for suffix in suffixes)
    source_text = SOURCE.read_text(encoding="utf-8")
    source = json.loads(source_text)
    for host in NEW_HOSTS:
        assert host not in source["allow_suffixes"]
        assert host not in source_text


def _shipped_pair() -> tuple[tuple[str, str], tuple[str, str]]:
    servers = _definition()["servers"]
    assert isinstance(servers, list)
    first, second = servers[0], servers[1]
    assert isinstance(first, dict) and isinstance(second, dict)
    return (str(first["name"]), str(first["url"])), (str(second["name"]), str(second["url"]))


def test_column0_comment_over_managed_servers_refuses(tmp_path: Path) -> None:
    (name_a, url_a), (name_b, url_b) = _shipped_pair()
    body = (
        "model:\n"
        '  default: "keep-me"\n'
        "mcp_servers:\n"
        f"  {name_a}:\n"
        f'    url: "{url_a}"\n'
        "# owner note\n"
        f"  {name_b}:\n"
        f'    url: "{url_b}"\n'
    ).encode()
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 1
    assert "refuse" in off.stderr
    assert "ambiguous" in off.stderr
    assert cfg.read_bytes() == body
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert name_b in loaded["mcp_servers"]
    assert name_b not in loaded["model"]
    assert loaded["model"]["default"] == "keep-me"
    on = _on(home)
    assert on.returncode == 1
    assert "ambiguous" in on.stderr
    assert cfg.read_bytes() == body


def test_blank_line_inside_stale_mapping_is_removed(tmp_path: Path) -> None:
    (name_a, url_a), (name_b, url_b) = _shipped_pair()
    body = (
        "model:\n"
        '  default: "keep-me"\n'
        "mcp_servers:\n"
        f"  {name_a}:\n"
        f'    url: "{url_a}"\n'
        "\n"
        f"  {name_b}:\n"
        f'    url: "{url_b}"\n'
    ).encode()
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert "stale unmarked mcp_servers" in off.stderr
    assert "removing it" in off.stderr
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "mcp_servers" not in loaded
    assert loaded["model"] == {"default": "keep-me"}


@pytest.mark.parametrize(
    "line",
    ["mcp_servers:", "mcp_servers: {}", "mcp_servers: null", "mcp_servers: ~"],
)
def test_empty_mcp_servers_remnant(tmp_path: Path, line: str) -> None:
    original = f'model:\n  default: "keep-me"\n{line}\n'.encode()
    home, cfg = _prepare(tmp_path, original)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    on = _on(home)
    assert on.returncode == 0, on.stderr
    assert "stale" not in on.stderr
    text = cfg.read_text(encoding="utf-8")
    assert "keep-me" in text
    assert text.count(BEGIN) == 1
    assert text.count("mcp_servers:") == 1
    if line != "mcp_servers:":
        assert line not in text
    loaded = yaml.safe_load(text)
    assert set(loaded["mcp_servers"]) == {"botornot", "cryptostruct", "backtesting_arena"}


def test_unbalanced_arena_batch_block_refuses_both_modes(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: "keep"\n'
        b"# BEGIN jarvise-managed research-mcp\n"
        b"mcp_servers:\n"
        b"  backtesting_arena:\n"
        b'    url: "https://tradingstrategies.work/api/mcp"\n'
        b"    tools:\n"
        b'      include: ["arena_batch", "arena_status"]\n'
    )
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 1
    assert "unbalanced" in off.stderr
    assert b"arena_batch" in cfg.read_bytes()
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 1
    assert "unbalanced" in on.stderr
    assert cfg.read_bytes() == body


def test_document_end_comment_refuses_only_when_writing(tmp_path: Path) -> None:
    body = b'model:\n  default: "x"\n... # comment\n'
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 1
    assert "document-end" in on.stderr
    assert cfg.read_bytes() == body


def test_crlf_managed_block_round_trip(tmp_path: Path) -> None:
    original = b'model:\r\n  default: "keep-me"\r\n'
    home, cfg = _prepare(tmp_path, original)
    result = _on(home)
    assert result.returncode == 0, result.stderr
    rendered = cfg.read_bytes()
    assert b"# BEGIN jarvise-managed research-mcp\r\n" in rendered
    assert b"# END jarvise-managed research-mcp\r\n" in rendered
    assert rendered.replace(b"\r\n", b"").find(b"\n") == -1
    removed = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert removed.returncode == 0
    assert cfg.read_bytes() == original


def test_invalid_utf8_in_outside_mcp_servers_is_owner(tmp_path: Path) -> None:
    body = b'model:\n  default: "x"\nmcp_servers:\n  custom:\n    url: "https://example.com/\xff"\n'
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert "Traceback" not in off.stderr
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 0
    assert "Traceback" not in on.stderr
    assert on.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_bytes() == body


def test_dotenv_multiline_quote_hides_research_assignment(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    _write_dotenv(
        home,
        'NOTE="\nHERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=hidden-secret-9f3a\n"\n',
    )
    hidden = _run(home, DEFINITION)
    assert hidden.returncode == 0
    assert hidden.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    assert "hidden-secret-9f3a" not in hidden.stdout
    assert "hidden-secret-9f3a" not in hidden.stderr
    _write_dotenv(
        home,
        "\n".join(
            [
                "HERMES_RESEARCH_MCP=on",
                "IGNORED='",
                "HERMES_RESEARCH_MCP=off",
                "HERMES_ARENA_API_KEY=hidden-secret-9f3a",
                "'",
                "",
            ]
        ),
    )
    shown = _run(home, DEFINITION)
    assert shown.returncode == 0
    assert shown.stdout == "[hermes-research-mcp] on: 3 servers\n"
    text = cfg.read_text(encoding="utf-8")
    assert "headers:" not in text
    assert "hidden-secret-9f3a" not in text


def test_off_refuses_bom_when_a_managed_block_must_be_removed(tmp_path: Path) -> None:
    body = (
        b"\xef\xbb\xbfmodel: 1\n"
        b"# BEGIN jarvise-managed research-mcp\n"
        b"mcp_servers:\n"
        b"# END jarvise-managed research-mcp\n"
    )
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 1
    assert "BOM" in off.stderr
    assert cfg.read_bytes() == body


def test_off_refuses_symlink_when_a_managed_block_must_be_removed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "real.yaml"
    body = (
        b"model: 1\n# BEGIN jarvise-managed research-mcp\nmcp_servers:\n# END jarvise-managed research-mcp\n"
    )
    target.write_bytes(body)
    (home / "config.yaml").symlink_to(target)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 1
    assert "symlink" in off.stderr
    assert target.read_bytes() == body


def test_dotted_sibling_key_ends_stale_mapping(tmp_path: Path) -> None:
    (name_a, url_a), (name_b, url_b) = _shipped_pair()
    body = (
        "model:\n"
        '  default: "keep-me"\n'
        "mcp_servers:\n"
        f"  {name_a}:\n"
        f'    url: "{url_a}"\n'
        f"  {name_b}:\n"
        f'    url: "{url_b}"\n'
        "owner.note:\n"
        '  text: "keep-me"\n'
    ).encode()
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert "stale unmarked mcp_servers" in off.stderr
    assert "removing it" in off.stderr
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "mcp_servers" not in loaded
    assert loaded["model"]["default"] == "keep-me"
    assert loaded["owner.note"] == {"text": "keep-me"}
    cfg.write_bytes(body)
    on = _on(home)
    assert on.returncode == 0, on.stderr
    assert "replacing it" in on.stderr
    restored = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert restored["owner.note"] == {"text": "keep-me"}
    assert set(restored["mcp_servers"]) == {"botornot", "cryptostruct", "backtesting_arena"}


def test_column0_comment_without_managed_host_is_owner(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: "keep-me"\n'
        b"mcp_servers:\n"
        b"  custom:\n"
        b'    url: "https://example.com/mcp"\n'
        b"# owner note\n"
        b"  other:\n"
        b'    url: "https://example.org/mcp"\n'
    )
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert "removed" not in off.stdout
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 0
    assert on.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_bytes() == body


_FLOW_OWNER = (
    b"model:\n"
    b'  default: ""\n'
    b"mcp_servers:\n"
    b"  botornot:\n"
    b"    url: https://getbotornot.com/mcp\n"
    b"    headers: {\n"
    b"X.Label: example\n"
    b"    }\n"
    b"  custom:\n"
    b"    url: https://example.org/mcp\n"
)

_COMMENT_HOST_OWNER = (
    b"mcp_servers:\n"
    b"  custom_a:\n"
    b"    url: https://example.org/mcp\n"
    b"# See https://getbotornot.com\n"
    b"  custom_b:\n"
    b"    url: https://example.net/mcp\n"
)


def _assert_owner_unchanged(home: Path, cfg: Path, body: bytes) -> None:
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert off.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert "removing it" not in off.stderr
    assert "ambiguous" not in off.stderr
    assert cfg.read_bytes() == body
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    on = _on(home)
    assert on.returncode == 0, on.stderr
    assert on.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert "ambiguous" not in on.stderr
    assert cfg.read_bytes() == body
    again = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert again == loaded


def test_flow_mapping_column0_continuation_is_owner(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path, _FLOW_OWNER)
    _assert_owner_unchanged(home, cfg, _FLOW_OWNER)
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["model"]["default"] == ""
    assert loaded["mcp_servers"]["botornot"]["url"] == "https://getbotornot.com/mcp"
    assert loaded["mcp_servers"]["botornot"]["headers"]["X.Label"] == "example"
    assert loaded["mcp_servers"]["custom"]["url"] == "https://example.org/mcp"


def test_column0_comment_mentioning_research_host_is_owner(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path, _COMMENT_HOST_OWNER)
    _assert_owner_unchanged(home, cfg, _COMMENT_HOST_OWNER)
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["mcp_servers"]["custom_a"]["url"] == "https://example.org/mcp"
    assert loaded["mcp_servers"]["custom_b"]["url"] == "https://example.net/mcp"


def test_multiline_quote_hides_column0_key(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: ""\n'
        b"mcp_servers:\n"
        b"  botornot:\n"
        b'    url: "https://getbotornot.com/mcp"\n'
        b'    note: "keep\n'
        b"X.Label: example\n"
        b'"\n'
        b"  custom:\n"
        b"    url: https://example.org/mcp\n"
    )
    home, cfg = _prepare(tmp_path, body)
    _assert_owner_unchanged(home, cfg, body)
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["mcp_servers"]["custom"]["url"] == "https://example.org/mcp"
    assert "X.Label" in loaded["mcp_servers"]["botornot"]["note"]


def test_unclosed_flow_preserves_bytes(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: ""\n'
        b"mcp_servers:\n"
        b"  botornot:\n"
        b"    url: https://getbotornot.com/mcp\n"
        b"    headers: {\n"
        b"X.Label: example\n"
        b"owner.note:\n"
        b"  text: keep-me\n"
    )
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert "removing it" not in off.stderr
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 0, on.stderr
    assert "on: 3 servers" not in on.stdout
    assert cfg.read_bytes() == body


def test_closed_flow_stale_mapping_still_ends_at_root_sibling(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: "keep-me"\n'
        b"mcp_servers:\n"
        b"  botornot:\n"
        b"    url: https://getbotornot.com/mcp\n"
        b"    headers: {\n"
        b"X.Label: example\n"
        b"    }\n"
        b"owner.note:\n"
        b'  text: "keep-me"\n'
    )
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert "stale unmarked mcp_servers" in off.stderr
    assert "removing it" in off.stderr
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "mcp_servers" not in loaded
    assert "X.Label" not in cfg.read_text(encoding="utf-8")
    assert loaded["model"]["default"] == "keep-me"
    assert loaded["owner.note"] == {"text": "keep-me"}


def test_comment_host_mention_does_not_block_managed_removal(tmp_path: Path) -> None:
    managed = (
        b"# BEGIN jarvise-managed research-mcp\n"
        b"mcp_servers:\n"
        b"  botornot:\n"
        b'    url: "https://getbotornot.com/mcp"\n'
        b"# END jarvise-managed research-mcp\n"
    )
    body = _COMMENT_HOST_OWNER + managed
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0, off.stderr
    assert off.stdout == "[hermes-research-mcp] off: removed\n"
    assert "ambiguous" not in off.stderr
    assert cfg.read_bytes() == _COMMENT_HOST_OWNER
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["mcp_servers"]["custom_b"]["url"] == "https://example.net/mcp"
    cfg.write_bytes(body)
    on = _on(home)
    assert on.returncode == 1
    assert "owner" in on.stderr
    assert "managed" in on.stderr
    assert "ambiguous" not in on.stderr
    assert cfg.read_bytes() == body


def test_on_refuses_owner_key_beside_intact_managed_block(tmp_path: Path) -> None:
    body = (
        b"model:\n"
        b'  default: "keep"\n'
        b"mcp_servers:\n"
        b"  custom:\n"
        b'    url: "https://example.com/mcp"\n'
        b"# BEGIN jarvise-managed research-mcp\n"
        b"mcp_servers:\n"
        b"  backtesting_arena:\n"
        b'    url: "https://tradingstrategies.work/api/mcp"\n'
        b"    tools:\n"
        b'      include: ["arena_batch"]\n'
        b"# END jarvise-managed research-mcp\n"
    )
    home, cfg = _prepare(tmp_path, body)
    on = _on(home)
    assert on.returncode == 1
    assert "refuse" in on.stderr
    assert "owner" in on.stderr
    assert "managed" in on.stderr
    assert "on: 3 servers" not in on.stdout
    assert cfg.read_bytes() == body
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["mcp_servers"]["backtesting_arena"]["tools"]["include"] == ["arena_batch"]
    assert loaded["model"]["default"] == "keep"


def test_dotenv_single_quote_escape_does_not_enable_mode(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    _write_dotenv(home, "NOTE='it\\'\nHERMES_RESEARCH_MCP=on\n'\n")
    hidden = _run(home, DEFINITION)
    assert hidden.returncode == 0
    assert hidden.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    assert "HERMES_RESEARCH_MCP" not in hidden.stderr
    _write_dotenv(home, "NOTE='it\\\\'\nHERMES_RESEARCH_MCP=on\n")
    closed = _run(home, DEFINITION)
    assert closed.returncode == 0
    assert closed.stdout == "[hermes-research-mcp] on: 3 servers\n"


def test_document_end_followed_by_comment_is_unchanged(tmp_path: Path) -> None:
    body = b'model:\n  default: "x"\n...\n\n# owner comment\n'
    home, cfg = _prepare(tmp_path, body)
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == body
    on = _on(home)
    assert on.returncode == 1
    assert "document-end" in on.stderr
    assert cfg.read_bytes() == body


@pytest.mark.parametrize("key", ['"mcp_servers":', "'mcp_servers':"])
def test_quoted_column0_mcp_servers_is_owner(tmp_path: Path, key: str) -> None:
    original = (f'model:\n  default: "x"\n{key}\n  custom:\n    url: "https://example.com/mcp"\n').encode()
    home, cfg = _prepare(tmp_path, original)
    on = _on(home)
    assert on.returncode == 0
    assert on.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert BEGIN.encode("ascii") not in cfg.read_bytes()
    assert cfg.read_bytes() == original
    off = _run(home, DEFINITION, HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] skip: owner mcp_servers\n"
    assert cfg.read_bytes() == original


def test_ops_doc_covers_switch_exposure_and_rollback() -> None:
    doc = (ROOT / "docs" / "ops" / "hermes-research-mcp.md").read_text(encoding="utf-8")
    defn = _definition()
    servers = defn["servers"]
    assert isinstance(servers, list)
    for server in servers:
        assert server["url"] in doc
        for name in server["tools"]["include"]:
            assert name in doc
        for name in server["denied_tools"]:
            assert name in doc
    assert "HERMES_RESEARCH_MCP=on" in doc
    assert "HERMES_ARENA_API_KEY=<key>" in doc
    assert "data/hermes/gateway/.env" in doc
    assert "/opt/jarvise/.env.mcp" in doc
    assert "mode `600`" in doc
    assert ".env.*" in doc
    assert "changed no file on the VPS" in doc
    assert "JARVISE_HERMES_ARENA_API_KEY" not in doc
    assert "up -d hermes-egress" in doc
    assert "up -d --no-deps --force-recreate hermes" in doc
    assert "/v1/runs" in doc
    assert "x402" in doc
    assert "untrusted" in doc
    assert "prompt-injection" in doc
    assert "research context only" in doc
    assert "exact hosts, no wildcards" not in doc
    assert "subdomain" in doc
    assert "2.24" in doc
    assert "v5.6.0" in doc
    assert "docker inspect" in doc
    assert "stale" in doc
    assert "$$" in doc
    assert "plugins enable" in doc
    assert "mcp-serve --tools-only" in doc
    assert "nested dispatch" in doc
    assert "tools.resources" in doc or "under `tools`" in doc
    stage = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    assert "hermes-research-mcp.md" in stage
    assert "up -d --no-deps --force-recreate hermes" in stage
    assert "/v1/runs" in stage
    assert "mcp-serve --tools-only" in stage
    assert "does not list the remote" in stage
