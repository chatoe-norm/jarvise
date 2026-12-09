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
    "arena_batch",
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


def _run(home: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    env = {
        "PATH": "/usr/bin:/bin",
        "HERMES_HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    env.update(extra)
    return subprocess.run(
        [sys.executable, str(HELPER)],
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


def _on(home: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    payload = {
        "HERMES_RESEARCH_MCP": "on",
        "HERMES_RESEARCH_MCP_DEFINITION": str(DEFINITION),
    }
    payload.update(extra)
    return _run(home, **payload)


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
            "resources": False,
            "prompts": False,
            "tools": {"include": list(server["tools"]["include"])},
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
    result = _run(home, HERMES_RESEARCH_MCP_DEFINITION=str(fifo))
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert result.stderr == ""
    assert cfg.read_bytes() == original
    blank = _run(home, HERMES_RESEARCH_MCP="  ", HERMES_RESEARCH_MCP_DEFINITION=str(fifo))
    assert blank.returncode == 0
    assert blank.stdout == "[hermes-research-mcp] off\n"
    explicit = _run(home, HERMES_RESEARCH_MCP=" OFF ", HERMES_RESEARCH_MCP_DEFINITION=str(fifo))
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
    assert "resources: false" in text
    assert 'resources: "false"' not in text
    assert "prompts: false" in text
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
    removed = _run(
        home, HERMES_RESEARCH_MCP="off", HERMES_RESEARCH_MCP_DEFINITION=str(tmp_path / "missing.json")
    )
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
    turned_off = _run(home, HERMES_RESEARCH_MCP="off")
    assert turned_off.returncode == 0
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


def test_owner_key_beside_managed_block_is_not_merged(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    combined = cfg.read_bytes() + b"mcp_servers:\n  custom: {}\n"
    cfg.write_bytes(combined)
    result = _run(home, HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert "warning" in result.stderr
    assert cfg.read_bytes() == combined


def test_unknown_mode_is_off_without_echoing_the_value(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    result = _run(
        home,
        HERMES_RESEARCH_MCP="not-a-mode",
        HERMES_RESEARCH_MCP_DEFINITION=str(bad),
    )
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
    result = _run(home, HERMES_RESEARCH_MCP_DEFINITION=str(DEFINITION))
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert result.stderr == ""
    assert "headers:" not in cfg.read_text(encoding="utf-8")


def test_process_env_overrides_home_dotenv(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    _write_dotenv(home, "HERMES_RESEARCH_MCP=on\n")
    missing = tmp_path / "nope.json"
    off = _run(
        home,
        HERMES_RESEARCH_MCP="off",
        HERMES_RESEARCH_MCP_DEFINITION=str(missing),
    )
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
        HERMES_RESEARCH_MCP="",
        HERMES_ARENA_API_KEY="",
        HERMES_RESEARCH_MCP_DEFINITION=str(DEFINITION),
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
        HERMES_RESEARCH_MCP="  ",
        HERMES_RESEARCH_MCP_DEFINITION=str(tmp_path / "nope.json"),
    )
    assert blank.returncode == 0
    assert blank.stdout == "[hermes-research-mcp] off: removed\n"
    assert blank.stderr == ""
    assert file_secret not in blank.stdout
    assert file_secret not in blank.stderr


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
            'HERMES_ARENA_API_KEY="unterminated',
            f'export HERMES_RESEARCH_MCP="on" # {comment_tail}',
            "# HERMES_RESEARCH_MCP=off",
            f"HERMES_ARENA_API_KEY='{file_secret}' # {comment_tail}",
            'HERMES_ARENA_API_KEY="still-broken',
            f'HERMES_ARENA_API_KEY="{quoted_inside} # inside"',
            f"# HERMES_ARENA_API_KEY={comment_secret}",
            "",
        ]
    )
    _write_dotenv(home, body + "\n")
    result = _run(home, HERMES_RESEARCH_MCP_DEFINITION=str(DEFINITION))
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
    warned = _run(home, HERMES_RESEARCH_MCP_DEFINITION=str(tmp_path / "nope.json"))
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
    missing_defn = str(tmp_path / "nope.json")
    missing = _run(home, HERMES_RESEARCH_MCP_DEFINITION=missing_defn)
    assert missing.returncode == 0
    assert missing.stdout == "[hermes-research-mcp] off\n"
    assert missing.stderr == ""
    assert not (home / ".env").exists()
    assert cfg.read_bytes() == original
    blocked = home / ".env"
    blocked.write_bytes(b"HERMES_RESEARCH_MCP=on\n\xff\n")
    undecodable = _run(home, HERMES_RESEARCH_MCP_DEFINITION=missing_defn)
    assert undecodable.returncode == 0
    assert undecodable.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    blocked.write_text("HERMES_RESEARCH_MCP=on\n", encoding="utf-8")
    blocked.chmod(0)
    denied = None
    try:
        if not os.access(blocked, os.R_OK):
            denied = _run(home, HERMES_RESEARCH_MCP_DEFINITION=missing_defn)
    finally:
        blocked.chmod(0o600)
    if denied is not None:
        assert denied.returncode == 0
        assert denied.stdout == "[hermes-research-mcp] off\n"
        assert denied.stderr == ""
        assert cfg.read_bytes() == original
    blocked.unlink()
    (home / ".env").mkdir()
    directory = _run(home, HERMES_RESEARCH_MCP_DEFINITION=missing_defn)
    assert directory.returncode == 0
    assert directory.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original


def test_missing_and_corrupt_definition_fail_closed(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    missing = _on(home, HERMES_RESEARCH_MCP_DEFINITION=str(tmp_path / "nope.json"))
    assert missing.returncode == 1
    assert missing.stdout == ""
    assert "definition file is missing" in missing.stderr
    assert cfg.read_bytes() == original
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    corrupt = _on(home, HERMES_RESEARCH_MCP_DEFINITION=str(bad))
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
    refused = _on(home, HERMES_RESEARCH_MCP_DEFINITION=str(query))
    assert refused.returncode == 1
    assert cfg.read_bytes() == original
    overlap = json.loads(DEFINITION.read_text(encoding="utf-8"))
    overlap["servers"][1]["tools"]["include"].append("create_checkout")
    crossed = tmp_path / "overlap.json"
    crossed.write_text(json.dumps(overlap), encoding="utf-8")
    denied = _on(home, HERMES_RESEARCH_MCP_DEFINITION=str(crossed))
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
        module.atomic_write(target, b"new\n")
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


def test_init_invokes_helper_before_plugin_probe() -> None:
    init = INIT.read_text(encoding="utf-8")
    missing = init.index("missing research mcp helper")
    call = init.index('python3 "${RESEARCH_MCP_HELPER}"')
    probe = init.index("mcp-serve --help")
    enable = init.index("plugins enable mcp-serve")
    assert "HERMES_RESEARCH_MCP_HELPER" in init
    assert missing < call < probe < enable
    assert "set -eu" in init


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
    assert "up -d hermes" in doc
    assert "/v1/runs" in doc
    assert "x402" in doc
    assert "untrusted" in doc
    assert "prompt-injection" in doc
    assert "research context only" in doc
    stage = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    assert "hermes-research-mcp.md" in stage
