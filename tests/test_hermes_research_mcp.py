"""Boot helper contract for the Hermes research MCP managed block."""

from __future__ import annotations

import ast
import errno
import importlib.machinery
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import types
import warnings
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

# Exact bytes of the r4b/r5 review fixtures. Tests must not read the notes dir.
R4B_FLOW_X_LABEL = """\
model:
  default: ""
mcp_servers:
  botornot:
    url: https://getbotornot.com/mcp
    headers: {
X.Label: example
    }
  custom:
    url: https://example.org/mcp
"""
R4B_COMMENT_HOST = """\
model:
  default: ""
mcp_servers:
  custom_a:
    url: https://example.org/mcp
# See https://getbotornot.com
  custom_b:
    url: https://example.net/mcp
"""
R5_FLOW_KEY_SPACE = """\
model:
  default: ""
mcp_servers:
  botornot:
    url: https://getbotornot.com/mcp
    request headers: {
X.Label: example
    }
  custom:
    url: https://example.org/mcp
"""
R5_APOSTROPHE = """\
model:
  default: ""
mcp_servers:
  botornot:
    url: https://getbotornot.com/mcp
    note: [don't]
owner.note: owner's]
"""
R5_QUOTED_URL_COMMENT = """\
model:
  default: ""
mcp_servers:
  botornot:
    url: "https://getbotornot.com/mcp" # managed
# split
  custom:
    url: https://example.org/mcp
"""
R5_NESTED_METADATA_URL = """\
model:
  default: ""
mcp_servers:
  custom:
    url: https://example.org/mcp
    metadata:
      url: https://getbotornot.com/mcp
# split
  other:
    url: https://example.net/mcp
"""
REVIEW_FIXTURES = {
    "r4b-flow-X.Label": R4B_FLOW_X_LABEL,
    "r4b-comment-host": R4B_COMMENT_HOST,
    "r5-flow-key-space": R5_FLOW_KEY_SPACE,
    "r5-apostrophe": R5_APOSTROPHE,
    "r5-quoted-url-comment": R5_QUOTED_URL_COMMENT,
    "r5-nested-metadata-url": R5_NESTED_METADATA_URL,
}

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


def _load(path: Path, name: str):
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run(home: Path, definition: Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
    """Run ``apply(home, definition)`` in a clean process."""
    env = {"PATH": "/usr/bin:/bin", "HERMES_HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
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
    home.mkdir(parents=True)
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


def _marked(body: bytes) -> bytes:
    return b"# BEGIN jarvise-managed research-mcp\n" + body + b"# END jarvise-managed research-mcp\n"


def _block_yaml_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ruamel", "ruamel.yaml", "yaml"):
        monkeypatch.setitem(sys.modules, name, None)


def _rejecting_pyyaml_load(text: str) -> object:
    """Stand-in for a ruamel safe loader: duplicate keys raise, merges included."""

    class _Loader(yaml.SafeLoader):
        def construct_mapping(self, node: yaml.Node, deep: bool = False) -> dict[object, object]:
            if isinstance(node, yaml.MappingNode):
                self.flatten_mapping(node)
            mapping: dict[object, object] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if key in mapping:
                    raise yaml.constructor.ConstructorError(
                        "while constructing a mapping",
                        node.start_mark,
                        "found duplicate key",
                        key_node.start_mark,
                    )
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping

    return yaml.load(text, Loader=_Loader)


def _install_fake_ruamel(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_pkg = types.ModuleType("ruamel")
    fake_mod = types.ModuleType("ruamel.yaml")

    class _YAML:
        def __init__(self, *args: object, **kwargs: object) -> None:
            typ = kwargs.get("typ", args[0] if args else None)
            if typ != "safe":
                raise AssertionError(typ)
            self.allow_duplicate_keys = False

        def compose(self, data: object) -> object:
            text = data if isinstance(data, str) else str(data)
            return yaml.compose(text, Loader=yaml.SafeLoader)

        def load(self, data: object) -> object:
            text = data if isinstance(data, str) else str(data)
            return _rejecting_pyyaml_load(text)

    fake_mod.YAML = _YAML  # type: ignore[attr-defined]
    fake_pkg.yaml = fake_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ruamel", fake_pkg)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", fake_mod)


def _loader_ids() -> list[str]:
    names = ["pyyaml", "fake-ruamel"]
    try:
        importlib.import_module("ruamel.yaml")
    except ImportError:
        return names
    return [*names, "ruamel"]


@pytest.fixture(params=_loader_ids())
def yaml_backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Select the helper's parser. ``fake-ruamel`` stands in when the dev venv has no ruamel."""
    kind = str(request.param)
    if kind == "pyyaml":
        monkeypatch.setitem(sys.modules, "ruamel", None)
        monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    elif kind == "fake-ruamel":
        _install_fake_ruamel(monkeypatch)
    elif kind == "ruamel":
        monkeypatch.setitem(sys.modules, "yaml", None)
    else:
        raise AssertionError(kind)
    return kind


def _use_home(monkeypatch: pytest.MonkeyPatch, home: Path, mode: str) -> None:
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_RESEARCH_MCP", mode)
    monkeypatch.delenv("HERMES_ARENA_API_KEY", raising=False)


def _trace_with_prefix(logged: str, prefix: str) -> list[str]:
    return [line for line in logged.splitlines() if line.startswith(prefix)]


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
    paths = {"botornot": "/mcp", "cryptostruct": "/mcp", "backtesting_arena": "/api/mcp"}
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


def test_off_removes_marked_block_without_opening_definition(tmp_path: Path) -> None:
    original = b'model:\n  default: "keep-me"\n'
    home, cfg = _prepare(tmp_path, original)
    assert _on(home).returncode == 0
    fifo = tmp_path / "defn.fifo"
    os.mkfifo(fifo)
    removed = _run(home, fifo, HERMES_RESEARCH_MCP="off")
    assert removed.returncode == 0
    assert removed.stdout == "[hermes-research-mcp] off: removed\n"
    assert removed.stderr == ""
    assert cfg.read_bytes() == original


def test_off_does_not_import_pyyaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load(HELPER, "hermes_research_mcp_no_yaml")
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()

    def boom(name: str, package: str | None = None):
        raise AssertionError(name)

    monkeypatch.setattr(module.importlib, "import_module", boom)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_RESEARCH_MCP", raising=False)
    assert module.apply(home, DEFINITION) == 0
    assert cfg.read_bytes() == original


@pytest.mark.parametrize("name", sorted(REVIEW_FIXTURES))
def test_review_fixtures_off_keeps_bytes(tmp_path: Path, name: str) -> None:
    body = REVIEW_FIXTURES[name].encode()
    home, cfg = _prepare(tmp_path, body)
    result = _run(home, tmp_path / "missing.json")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert result.stderr == ""
    assert cfg.read_bytes() == body


@pytest.mark.parametrize("name", sorted(REVIEW_FIXTURES))
def test_review_fixtures_on_refuses(tmp_path: Path, name: str) -> None:
    body = REVIEW_FIXTURES[name].encode()
    home, cfg = _prepare(tmp_path, body)
    result = _on(home)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "owner mcp_servers" in result.stderr
    assert cfg.read_bytes() == body


@pytest.mark.parametrize(
    "body",
    [
        b"model: 1\n",
        b"\xef\xbb\xbfmodel: 1\n",
        b"model: 1\n...\n",
        b"model: 1\n... # comment\n",
        b"model: 1\n...   \n",
    ],
    ids=["no-markers", "bom", "doc-end", "doc-end-comment", "doc-end-spaces"],
)
def test_off_leaves_unmarked_shapes_untouched(tmp_path: Path, body: bytes) -> None:
    home, cfg = _prepare(tmp_path, body)
    result = _run(home, tmp_path / "missing.json")
    assert result.returncode == 0
    assert result.stderr == ""
    assert cfg.read_bytes() == body


def test_off_leaves_symlink_untouched(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "real.yaml"
    target.write_bytes(
        b"model: keep\n# BEGIN jarvise-managed research-mcp\n# END jarvise-managed research-mcp\n"
    )
    (home / "config.yaml").symlink_to(target)
    result = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "config.yaml is a symlink; research MCP not applied" in result.stderr
    assert target.read_bytes().startswith(b"model: keep\n")
    assert (home / "config.yaml").is_symlink()


@pytest.mark.parametrize(
    "body",
    [
        b"model: 1\n# BEGIN jarvise-managed research-mcp\nmcp_servers:\n  custom: {}\n",
        b"model: 1\n# END jarvise-managed research-mcp\n",
        b"model: 1\n# BEGIN jarvise-managed research-mcp\n# BEGIN jarvise-managed research-mcp\n# END jarvise-managed research-mcp\n",
        b"# END jarvise-managed research-mcp\nmodel: 1\n# BEGIN jarvise-managed research-mcp\n",
    ],
    ids=["begin-only", "end-only", "two-begins", "end-before-begin"],
)
def test_off_ambiguous_markers_warn_and_keep_bytes(tmp_path: Path, body: bytes) -> None:
    home, cfg = _prepare(tmp_path, body)
    result = _run(home, tmp_path / "missing.json")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "ambiguous" in result.stderr
    assert cfg.read_bytes() == body


def test_off_unreadable_file_exits_zero(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path, b"model: 1\n")
    original = cfg.read_bytes()
    cfg.chmod(0)
    try:
        if os.access(cfg, os.R_OK):
            pytest.skip("this uid can still read a mode 000 file")
        result = _run(home)
    finally:
        cfg.chmod(0o600)
    assert result.returncode == 0
    assert "warning" in result.stderr
    assert "left unchanged" in result.stderr
    assert cfg.read_bytes() == original


def test_off_bom_and_doc_end_keep_an_intact_block(tmp_path: Path) -> None:
    block = _marked(b"mcp_servers:\n  custom: {}\n")
    bom = b"\xef\xbb\xbfmodel: 1\n" + block
    home, cfg = _prepare(tmp_path, bom)
    off = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stderr == ""
    assert cfg.read_bytes() == bom
    dotted = b"model: 1\n" + block + b"...\n"
    cfg.write_bytes(dotted)
    again = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert again.returncode == 0
    assert again.stderr == ""
    assert cfg.read_bytes() == dotted


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("trailing", [True, False], ids=["trailing-nl", "no-trailing-nl"])
def test_off_round_trip_restores_original_bytes(tmp_path: Path, newline: bytes, trailing: bool) -> None:
    original = b"model: 1" + newline + b'keep: "yes"'
    if trailing:
        original += newline
    home, cfg = _prepare(tmp_path, original)
    added = _on(home)
    assert added.returncode == 0, added.stderr
    rendered = cfg.read_bytes()
    assert rendered != original
    if newline == b"\r\n":
        assert rendered.replace(b"\r\n", b"").find(b"\n") == -1
    removed = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert removed.returncode == 0
    assert removed.stdout == "[hermes-research-mcp] off: removed\n"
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


def test_off_keeps_block_when_owner_key_duplicates_mcp_servers(tmp_path: Path) -> None:
    """A second mcp_servers key fails the duplicate-key parse, so off does not delete."""
    original = b'model:\n  default: "keep-me"\n'
    home, cfg = _prepare(tmp_path, original)
    assert _on(home).returncode == 0
    owner = b"mcp_servers:\n  custom: {}\n"
    cfg.write_bytes(cfg.read_bytes() + owner)
    combined = cfg.read_bytes()
    result = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "left unchanged" in result.stderr
    assert cfg.read_bytes() == combined


def test_off_accepts_trailing_space_on_markers(tmp_path: Path) -> None:
    prefix = b"model: 1\n"
    suffix = b"tail: 2\n"
    body = (
        prefix
        + b"# BEGIN jarvise-managed research-mcp \n"
        + b"mcp_servers:\n  custom: {}\n"
        + b"# END jarvise-managed research-mcp\t\n"
        + suffix
    )
    home, cfg = _prepare(tmp_path, body)
    result = _run(home)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off: removed\n"
    assert cfg.read_bytes() == prefix + suffix


def test_unknown_mode_is_off_without_echoing_the_value(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    result = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="not-a-mode")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off: removed\n"
    assert "treating as off" in result.stderr
    assert "not-a-mode" not in result.stderr
    assert "not-a-mode" not in result.stdout
    assert BEGIN.encode("ascii") not in cfg.read_bytes()


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_on_appends_when_no_mcp_servers_key(tmp_path: Path, newline: bytes) -> None:
    original = b"model: 1" + newline
    home, cfg = _prepare(tmp_path, original)
    result = _on(home, HERMES_RESEARCH_MCP=" On ")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert result.stderr == ""
    raw = cfg.read_bytes()
    assert raw.startswith(original)
    text = raw.decode("utf-8")
    assert text.count(BEGIN) == 1
    assert text.count(END) == 1
    assert "\n      resources: false\n" in text or "\r\n      resources: false\r\n" in text
    assert "\n    resources:" not in text and "\r\n    resources:" not in text
    assert "exclude:" not in text
    assert "headers:" not in text
    for denied in ALL_DENIED:
        assert denied not in text
    loaded = yaml.safe_load(text)
    assert loaded["model"] == 1
    assert loaded["mcp_servers"] == _expected(_definition(), with_key=False)["mcp_servers"]
    second = _on(home)
    assert second.returncode == 0
    assert second.stderr == ""
    assert cfg.read_bytes() == raw
    assert list(home.glob(".research-mcp-*")) == []


def test_on_is_idempotent_over_existing_markers(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    first = _on(home)
    assert first.returncode == 0
    rendered = cfg.read_bytes()
    second = _on(home)
    assert second.returncode == 0
    assert cfg.read_bytes() == rendered
    assert cfg.read_bytes().count(BEGIN.encode("ascii")) == 1


def test_on_refuses_owner_key_beside_marked_block(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    assert _on(home).returncode == 0
    combined = cfg.read_bytes() + b"mcp_servers:\n  custom: {}\n"
    cfg.write_bytes(combined)
    result = _on(home)
    assert result.returncode == 1
    assert "owner mcp_servers" in result.stderr
    assert "by hand" in result.stderr
    assert cfg.read_bytes() == combined


@pytest.mark.parametrize(
    "body",
    [
        b"model: 1\n# BEGIN jarvise-managed research-mcp\nmcp_servers:\n  custom: {}\n",
        b"model: 1\n# END jarvise-managed research-mcp\n",
        b"model: 1\n# BEGIN jarvise-managed research-mcp\n# BEGIN jarvise-managed research-mcp\n# END jarvise-managed research-mcp\n",
        b"# END jarvise-managed research-mcp\nmodel: 1\n# BEGIN jarvise-managed research-mcp\n",
        b"\xef\xbb\xbfmodel: 1\n",
        b"model: 1\n...\n",
        b"model: 1\n... # comment\n",
    ],
    ids=["begin-only", "end-only", "two-begins", "end-before-begin", "bom", "doc-end", "doc-end-comment"],
)
def test_on_refuses_ambiguous_shapes(tmp_path: Path, body: bytes) -> None:
    home, cfg = _prepare(tmp_path, body)
    result = _on(home)
    assert result.returncode == 1
    assert result.stdout == ""
    assert cfg.read_bytes() == body


def test_on_refuses_symlink_missing_and_unreadable(tmp_path: Path) -> None:
    home = tmp_path / "link-home"
    home.mkdir()
    target = tmp_path / "real.yaml"
    target.write_bytes(b"model: keep\n")
    (home / "config.yaml").symlink_to(target)
    linked = _on(home)
    assert linked.returncode == 1
    assert "config.yaml is a symlink; research MCP not applied" in linked.stderr
    assert target.read_bytes() == b"model: keep\n"

    missing_home = tmp_path / "missing-home"
    missing_home.mkdir()
    missing = _on(missing_home)
    assert missing.returncode == 1
    assert "missing" in missing.stderr
    assert not (missing_home / "config.yaml").exists()
    absent = _run(missing_home)
    assert absent.returncode == 0

    blocked_home, blocked = _prepare(tmp_path / "blocked", b"model: 1\n")
    original = blocked.read_bytes()
    blocked.chmod(0)
    try:
        if os.access(blocked, os.R_OK):
            pytest.skip("this uid can still read a mode 000 file")
        denied = _on(blocked_home)
    finally:
        blocked.chmod(0o600)
    assert denied.returncode == 1
    assert "unreadable" in denied.stderr
    assert blocked.read_bytes() == original


@pytest.mark.parametrize(
    "body",
    [
        b'model: 1\n"mcp_servers":\n  custom: {}\n',
        b"model: 1\n'mcp_servers':\n  custom: {}\n",
        b"model: 1\nmcp_servers : {}\n",
        b"model: 1\n? mcp_servers\n: {custom: {}}\n",
    ],
    ids=["double-quoted", "single-quoted", "spaced-colon", "explicit-key"],
)
def test_on_refuses_quoted_and_explicit_mcp_servers(tmp_path: Path, body: bytes) -> None:
    home, cfg = _prepare(tmp_path, body)
    result = _on(home)
    assert result.returncode == 1
    assert "owner mcp_servers" in result.stderr
    assert cfg.read_bytes() == body
    off = _run(home)
    assert off.returncode == 0
    assert cfg.read_bytes() == body


def test_on_appends_when_mcp_servers_is_not_at_column_zero(tmp_path: Path) -> None:
    original = b"model:\n  mcp_servers: nested\n"
    home, cfg = _prepare(tmp_path, original)
    result = _on(home)
    assert result.returncode == 0, result.stderr
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["model"] == {"mcp_servers": "nested"}
    assert set(loaded["mcp_servers"]) == {"botornot", "cryptostruct", "backtesting_arena"}


def test_on_owner_key_does_not_open_definition_fifo(tmp_path: Path) -> None:
    body = b"mcp_servers:\n  custom: {}\n"
    home, cfg = _prepare(tmp_path, body)
    fifo = tmp_path / "defn.fifo"
    os.mkfifo(fifo)
    result = _run(home, fifo, HERMES_RESEARCH_MCP="on")
    assert result.returncode == 1
    assert "owner mcp_servers" in result.stderr
    assert "definition" not in result.stderr
    assert cfg.read_bytes() == body


@pytest.mark.parametrize("body", [b'model: "unterminated\n', b"outer: {\n"], ids=["open-quote", "open-flow"])
def test_safety_net_refuses_unparseable_append(tmp_path: Path, body: bytes) -> None:
    home, cfg = _prepare(tmp_path, body)
    result = _on(home)
    assert result.returncode == 1
    assert "safety check" in result.stderr
    assert cfg.read_bytes() == body
    assert list(home.glob(".research-mcp-*")) == []


def test_safety_net_passes_for_a_clean_append_and_catches_a_changed_key(tmp_path: Path) -> None:
    module = _load(HELPER, "hermes_research_mcp_safety")
    servers = module._load_definition(DEFINITION)
    block = module.render_block(servers, {}).encode()
    old = b"model: 1\n"
    assert module._safety_rejects(old, old + block, servers, {}) is False
    assert module._safety_rejects(old, b"model: 2\n" + block, servers, {}) is True
    bad = (
        b"model: 1\n# BEGIN jarvise-managed research-mcp\n"
        b"mcp_servers:\n  botornot:\n    url: https://evil.example/mcp\n"
        b"# END jarvise-managed research-mcp\n"
    )
    assert module._safety_rejects(old, bad, servers, {}) is True


def test_on_refuses_when_no_yaml_parser(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, "hermes_research_mcp_no_parser")
    home, cfg = _prepare(tmp_path, b'model: "keep"\n')
    original = cfg.read_bytes()
    for name in ("ruamel", "ruamel.yaml", "yaml"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_RESEARCH_MCP", "on")
    monkeypatch.delenv("HERMES_ARENA_API_KEY", raising=False)
    assert module.apply(home, DEFINITION) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no YAML parser available (ruamel.yaml / PyYAML); research MCP not applied" in captured.err
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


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
    loaded = yaml.safe_load(text)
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
    off = _run(home, tmp_path / "nope.json", HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    _write_dotenv(home, "HERMES_RESEARCH_MCP=off\n")
    on = _on(home)
    assert on.returncode == 0
    assert on.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert BEGIN.encode("ascii") in cfg.read_bytes()


def test_empty_process_env_falls_through_to_home_dotenv(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    file_secret = "arena-file-secret-9f3a"
    _write_dotenv(home, f"HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY={file_secret}\n")
    result = _run(home, DEFINITION, HERMES_RESEARCH_MCP="", HERMES_ARENA_API_KEY="")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] on: 3 servers\n"
    assert file_secret not in result.stdout
    assert file_secret not in result.stderr
    raw = cfg.read_bytes()
    assert file_secret.encode("utf-8") not in raw
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in raw.decode("utf-8")
    blank = _run(home, DEFINITION, HERMES_RESEARCH_MCP="   ", HERMES_ARENA_API_KEY="   ")
    assert blank.returncode == 0
    assert file_secret.encode("utf-8") not in cfg.read_bytes()
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in cfg.read_text(encoding="utf-8")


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
    assert file_secret.encode("utf-8") not in cfg.read_bytes()


def test_dotenv_escapes_equals_duplicates_and_malformed_lines(tmp_path: Path) -> None:
    module = _load(HELPER, "hermes_research_mcp_dotenv")
    assert module._dotenv_assignments('HERMES_ARENA_API_KEY="a\\"b"\n') == {"HERMES_ARENA_API_KEY": 'a"b'}
    assert module._dotenv_assignments("export HERMES_ARENA_API_KEY=abc=def\n") == {
        "HERMES_ARENA_API_KEY": "abc=def"
    }
    home, cfg = _prepare(tmp_path)
    escaped = 'sec"ret=9f3a'
    _write_dotenv(
        home,
        "\n".join(
            [
                "HERMES_RESEARCH_MCP=off",
                "HERMES_RESEARCH_MCP=on",
                'export HERMES_ARENA_API_KEY="sec\\"ret=9f3a"',
                'HERMES_ARENA_API_KEY="unterminated',
                "",
            ]
        ),
    )
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    raw = cfg.read_bytes()
    assert escaped.encode("utf-8") not in raw
    assert 'Authorization: "Bearer ${HERMES_ARENA_API_KEY}"' in raw.decode("utf-8")
    _write_dotenv(
        home, "HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=first-secret-9f3a\nHERMES_ARENA_API_KEY=\n"
    )
    cleared = _run(home, DEFINITION)
    assert cleared.returncode == 0
    assert "headers:" not in cfg.read_text(encoding="utf-8")
    assert "first-secret-9f3a" not in cfg.read_text(encoding="utf-8")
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
    assert "headers:" not in cfg.read_text(encoding="utf-8")
    assert "proc-secret-9f3a" not in cfg.read_text(encoding="utf-8")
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


def test_dotenv_multiline_quote_hides_research_assignment(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    _write_dotenv(home, 'NOTE="\nHERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=hidden-secret-9f3a\n"\n')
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
    assert "headers:" not in cfg.read_text(encoding="utf-8")
    assert "hidden-secret-9f3a" not in cfg.read_text(encoding="utf-8")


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


def test_missing_or_unreadable_home_dotenv_stays_off(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    missing_defn = tmp_path / "nope.json"
    missing = _run(home, missing_defn)
    assert missing.returncode == 0
    assert missing.stdout == "[hermes-research-mcp] off\n"
    assert cfg.read_bytes() == original
    blocked = home / ".env"
    blocked.write_bytes(b"HERMES_RESEARCH_MCP=on\n\xff\n")
    undecodable = _run(home, missing_defn)
    assert undecodable.returncode == 0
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
        assert cfg.read_bytes() == original
    blocked.unlink()
    (home / ".env").mkdir()
    directory = _run(home, missing_defn)
    assert directory.returncode == 0
    assert cfg.read_bytes() == original


def test_env_symlink_is_not_followed(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path)
    original = cfg.read_bytes()
    secret = tmp_path / "secret.env"
    secret.write_text("HERMES_RESEARCH_MCP=on\nHERMES_ARENA_API_KEY=followed-secret-9f3a\n", encoding="utf-8")
    (home / ".env").symlink_to(secret)
    result = _run(home, DEFINITION)
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "followed-secret-9f3a" not in result.stdout
    assert "followed-secret-9f3a" not in result.stderr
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
    huge = tmp_path / "huge.json"
    huge.write_bytes(b"{" + b" " * (1_048_576 + 8))
    oversized = _on(home, definition=huge)
    assert oversized.returncode == 1
    assert "oversized" in oversized.stderr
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
    assert "denied tool" in denied.stderr
    assert cfg.read_bytes() == original
    blocked = tmp_path / "blocked.json"
    blocked.write_text(DEFINITION.read_text(encoding="utf-8"), encoding="utf-8")
    blocked.chmod(0)
    try:
        if os.access(blocked, os.R_OK):
            unreadable = None
        else:
            unreadable = _on(home, definition=blocked)
    finally:
        blocked.chmod(0o600)
    if unreadable is not None:
        assert unreadable.returncode == 1
        assert "unreadable" in unreadable.stderr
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
    assert module.apply(home, DEFINITION) == 1
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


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
        "importlib",
        "io",
        "json",
        "os",
        "re",
        "stat",
        "sys",
        "tempfile",
        "warnings",
        "collections",
        "pathlib",
        "typing",
        "urllib",
    }
    text = HELPER.read_text(encoding="utf-8")
    assert "import yaml" not in text
    assert "HERMES_RESEARCH_MCP_DEFINITION" not in text


def test_definition_env_override_is_ignored(tmp_path: Path) -> None:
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
    helper_real: bool = False,
    dangling_symlink: bool = False,
    symlink_payload: bytes | None = None,
    research_python: str | None = None,
    research_mode: str | None = None,
    init_script: Path | None = None,
    trace_cp: bool = False,
    vendor_pin: bool = True,
    dotenv_text: str | None = None,
    dotenv_bytes: bytes | None = None,
    plant_symlink: str = "",
    python_kind: str = "valid",
    xtrace: str = "",
) -> tuple[subprocess.CompletedProcess[str], str, Path]:
    """Run init-hermes-plugins.sh with stubbed hermes, python3, id, and chown."""
    root = tmp_path / "init-case"
    root.mkdir(parents=True)
    bindir = root / "bin"
    bindir.mkdir()
    home = root / "home"
    home.mkdir()
    config_body = config_text if config_text is not None else 'model:\n  default: ""\n'
    if dangling_symlink:
        (home / "config.yaml").symlink_to(home / "missing-target.yaml")
    elif symlink_config:
        real = root / "real-config.yaml"
        if symlink_payload is not None:
            real.write_bytes(symlink_payload)
        else:
            real.write_text(config_body, encoding="utf-8")
        (home / "config.yaml").symlink_to(real)
    else:
        (home / "config.yaml").write_text(config_body, encoding="utf-8")
    vendor = root / "vendor"
    vendor.mkdir()
    if vendor_pin:
        (vendor / "PIN").write_text("pin\n", encoding="utf-8")
    if dotenv_bytes is not None:
        (home / ".env").write_bytes(dotenv_bytes)
    elif dotenv_text is not None:
        (home / ".env").write_text(dotenv_text, encoding="utf-8")
    config_helper = root / "hermes_config_toolsets.py"
    config_helper.write_text("# stub\n", encoding="utf-8")
    research_helper = HELPER if helper_real else root / "hermes_research_mcp.py"
    if helper_exists and not helper_real:
        research_helper.write_text("# stub\n", encoding="utf-8")
    trace = root / "trace"
    fail_flag = root / "fail-probe"
    if fail_probe_once:
        fail_flag.write_text("1\n", encoding="utf-8")

    def _stub(name: str, body: str) -> None:
        path = bindir / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    if trace_cp:
        _stub("cp", '#!/bin/sh\nprintf \'%s\\n\' "cp $*" >> "$TRACE"\nexec /bin/cp "$@"\n')
    _stub(
        "sha256sum",
        '#!/bin/sh\nprintf \'%s\\n\' "sha256sum $*" >> "$TRACE"\nexec shasum -a 256 "$@"\n',
    )
    _stub("id", '#!/bin/sh\nif [ "${1:-}" = "-u" ]; then printf \'%s\\n\' 0; exit 0; fi\nexit 0\n')
    _stub("s6-setuidgid", '#!/bin/sh\nshift\nexec "$@"\n')
    _stub("chown", '#!/bin/sh\nprintf \'%s\\n\' "chown $*" >> "$TRACE"\nexit 0\n')
    _stub(
        "hermes",
        "#!/bin/sh\n"
        'printf \'%s\\n\' "hermes $*" >> "$TRACE"\n'
        'if [ "$1" = "mcp-serve" ]; then\n'
        '  if [ "${PLANT_SYMLINK:-}" = "probe-fail" ] || [ "${PLANT_SYMLINK:-}" = "probe-ok" ]; then\n'
        '    rm -f "$HERMES_HOME/config.yaml"\n'
        '    ln -s "$HERMES_HOME/planted-missing.yaml" "$HERMES_HOME/config.yaml"\n'
        '    if [ "${PLANT_SYMLINK}" = "probe-fail" ]; then\n'
        "      exit 1\n"
        "    fi\n"
        "    exit 0\n"
        "  fi\n"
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
    if python_kind == "py2":
        probe = 'if [ "$1" = "-c" ]; then\n  exit 1\nfi\n'
    elif python_kind == "true-like":
        probe = 'if [ "$1" = "-c" ]; then\n  exit 0\nfi\n'
    else:
        probe = 'if [ "$1" = "-c" ]; then\n  printf \'%s\\n\' "hermes-py-ok"\n  exit 0\nfi\n'
    _stub(
        "python3",
        "#!/bin/sh\n"
        'printf \'%s\\n\' "python3 $*" >> "$TRACE"\n'
        f"{probe}"
        'if [ "$1" = "--check" ]; then\n'
        "  exit 97\n"
        "fi\n"
        'if [ "$1" = "$HERMES_CONFIG_HELPER" ]; then\n'
        "  shift\n"
        '  for arg in "$@"; do\n'
        '    case "$arg" in\n'
        "      --check|-*)\n"
        "        exit 97\n"
        "        ;;\n"
        "    esac\n"
        "  done\n"
        '  exit "${VALIDATOR_RC:-0}"\n'
        "fi\n"
        'if [ "$1" = "$HERMES_RESEARCH_MCP_HELPER" ]; then\n'
        '  if [ "${HELPER_REAL:-}" = "1" ]; then\n'
        '    exec "$REAL_PYTHON" "$1"\n'
        "  fi\n"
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
        "HELPER_REAL": "1" if helper_real else "0",
        "REAL_PYTHON": sys.executable,
        "VALIDATOR_RC": str(validator_rc),
        "FAIL_PROBE_ONCE": str(fail_flag) if fail_probe_once else "",
        "FAIL_ENABLE": "1" if fail_enable else "",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if research_python is not None:
        env["HERMES_RESEARCH_MCP_PYTHON"] = research_python
    if research_mode is not None:
        env["HERMES_RESEARCH_MCP"] = research_mode
    if plant_symlink:
        env["PLANT_SYMLINK"] = plant_symlink
    script_path = INIT if init_script is None else init_script
    argv = [xtrace, "-x", str(script_path)] if xtrace else ["sh", str(script_path)]
    result = subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        timeout=30 if xtrace else 20,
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
    assert "--check" not in logged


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
    assert "refusing start" in result.stderr
    assert "could not be launched" not in result.stderr
    assert "plugins enable" in logged
    assert logged.rfind(str(helper)) > logged.rfind("plugins enable")


def test_init_helper_exit_127_refuses_start(tmp_path: Path) -> None:
    """A launched helper that exits 127 is a refusal, not a missed interpreter."""
    result, logged, helper = _init_case(tmp_path, helper_exists=True, helper_rc=127, fail_probe_once=True)
    assert result.returncode == 1
    assert "refusing start" in result.stderr
    assert "could not be launched" not in result.stderr
    assert f"python3 {helper}" in logged
    assert "plugins enable" in logged


def test_init_missing_helper_warns_and_continues(tmp_path: Path) -> None:
    result, _logged, helper = _init_case(tmp_path, helper_exists=False, helper_rc=0, fail_probe_once=True)
    assert result.returncode == 0, result.stderr
    assert (
        "[hermes-init] warning: research mcp helper missing; research MCP block was not applied"
        in result.stderr
    )
    assert str(helper) not in result.stderr
    assert "refusing" not in result.stderr


def test_init_missing_helper_continues_when_config_names_research_hosts(tmp_path: Path) -> None:
    text = 'model:\n  default: ""\n# BEGIN jarvise-managed research-mcp\n# https://getbotornot.com/mcp\n'
    result, _logged, _helper = _init_case(
        tmp_path,
        helper_exists=False,
        helper_rc=0,
        fail_probe_once=True,
        config_text=text,
    )
    assert result.returncode == 0, result.stderr
    assert "research MCP block was not applied" in result.stderr
    assert "skipping" not in result.stderr
    assert "refusing" not in result.stderr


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


def test_init_off_does_not_abort_on_owner_key_or_ambiguous_markers(tmp_path: Path) -> None:
    owner = _init_case(
        tmp_path / "owner",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        helper_real=True,
        config_text=R4B_FLOW_X_LABEL,
    )
    assert owner[0].returncode == 0, owner[0].stderr
    owner_cfg = tmp_path / "owner" / "init-case" / "home" / "config.yaml"
    assert owner_cfg.read_text(encoding="utf-8") == R4B_FLOW_X_LABEL

    ambiguous = _init_case(
        tmp_path / "ambiguous",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        helper_real=True,
        config_text="model: 1\n# BEGIN jarvise-managed research-mcp\n",
    )
    assert ambiguous[0].returncode == 0, ambiguous[0].stderr
    assert "ambiguous" in ambiguous[0].stderr
    ambiguous_cfg = tmp_path / "ambiguous" / "init-case" / "home" / "config.yaml"
    assert ambiguous_cfg.read_text(encoding="utf-8") == "model: 1\n# BEGIN jarvise-managed research-mcp\n"


@pytest.mark.parametrize("where", ["before", "after"])
def test_on_refuses_escaped_mcp_servers_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yaml_backend: str, where: str
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_escaped_{tmp_path.name}")
    escaped = b'"mcp\\x5fservers": {custom: {}}\n'
    region = _marked(b"mcp_servers:\n  custom: {}\n")
    body = escaped + b"model: keep\n" + region if where == "before" else region + escaped
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 1
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


def test_on_refuses_flow_mapping_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yaml_backend: str
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_flow_{tmp_path.name}")
    body = b"{model: keep}\n"
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 1
    assert cfg.read_bytes() == body
    assert list(home.glob(".research-mcp-*")) == []
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


def test_on_refuses_a_merge_that_duplicates_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, yaml_backend: str
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_merge_{tmp_path.name}")
    body = b"base: &b\n  k: 1\ntop:\n  <<: *b\n  k: 2\n"
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 1
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


@pytest.mark.parametrize("mode", ["on", "off"])
def test_merge_key_is_uncertain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    yaml_backend: str,
    mode: str,
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_merge_key_{tmp_path.name}_{mode}")
    body = b"base: &b\n  k: 1\ntop:\n  <<: *b\n  m: 2\n"
    if mode == "off":
        body += _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    assert "YAML safety check rejected config.yaml" in captured.err
    assert "k: 1" not in captured.err
    assert "k: 2" not in captured.out
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


def test_pyyaml_loader_rejects_a_merge_when_the_text_scan_is_blind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_merge_blind_{tmp_path.name}")
    monkeypatch.setitem(sys.modules, "ruamel", None)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    monkeypatch.setattr(module, "_source_has_merge_key", lambda _text: False)
    body = b"base: &b\n  k: 1\ntop:\n  <<: *b\n  m: 2\n"
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 1
    captured = capsys.readouterr()
    assert "YAML safety check rejected config.yaml" in captured.err
    assert "<<:" not in captured.err
    assert cfg.read_bytes() == body


_NESTED_FLOW_MERGE = b"base: &base {k: SENTINEL_MERGE_9f3c}\nmetadata: {other: {}, <<: *base}\n"


@pytest.mark.parametrize("mode", ["on", "off"])
def test_nested_flow_merge_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    yaml_backend: str,
    mode: str,
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_nested_merge_{tmp_path.name}_{mode}")
    body = _NESTED_FLOW_MERGE
    if mode == "off":
        body += _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "YAML safety check rejected config.yaml" in captured.err
    assert "SENTINEL_MERGE_9f3c" not in combined
    assert "<<:" not in combined
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


@pytest.mark.parametrize("mode", ["on", "off"])
def test_nested_flow_merge_is_refused_when_the_text_scan_is_blind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    yaml_backend: str,
    mode: str,
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_nested_blind_{tmp_path.name}_{mode}")
    monkeypatch.setattr(module, "_source_has_merge_key", lambda _text: False)
    body = _NESTED_FLOW_MERGE
    if mode == "off":
        body += _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "YAML safety check rejected config.yaml" in captured.err
    assert "SENTINEL_MERGE_9f3c" not in combined
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


def test_on_keeps_a_shared_anchor_and_ignores_merge_text_in_quotes(tmp_path: Path) -> None:
    shared = b"nested: &n\n  k: 1\nalias: *n\n"
    home, cfg = _prepare(tmp_path, shared)
    added = _on(home)
    assert added.returncode == 0, added.stderr
    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["nested"] == {"k": 1}
    assert loaded["alias"] == {"k": 1}
    quoted = b'model: "keep <<: *b"\n# note {<<: *b}\n'
    home_q, cfg_q = _prepare(tmp_path / "quoted", quoted)
    kept = _on(home_q)
    assert kept.returncode == 0, kept.stderr
    assert cfg_q.read_bytes().startswith(quoted)


def test_off_leaves_a_comment_only_region_untouched(tmp_path: Path) -> None:
    body = (
        b"model: 1\n"
        b"# BEGIN jarvise-managed research-mcp\n"
        b"# comment only\n"
        b"# END jarvise-managed research-mcp\n"
    )
    home, cfg = _prepare(tmp_path, body)
    result = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "off: removed" not in result.stdout
    assert cfg.read_bytes() == body


def test_off_leaves_markers_inside_a_quoted_scalar(tmp_path: Path) -> None:
    body = (
        b'model: "keep\n# BEGIN jarvise-managed research-mcp\nsecret\n# END jarvise-managed research-mcp\n"\n'
    )
    home, cfg = _prepare(tmp_path, body)
    result = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert result.returncode == 0
    assert result.stdout == "[hermes-research-mcp] off\n"
    assert "left unchanged" in result.stderr
    assert cfg.read_bytes() == body


def test_off_without_a_yaml_library_leaves_the_block_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_off_nolib_{tmp_path.name}")
    original = b'model: "keep"\n' + _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, original)
    fifo = tmp_path / "defn.fifo"
    os.mkfifo(fifo)
    _block_yaml_modules(monkeypatch)
    _use_home(monkeypatch, home, "off")
    assert module.apply(home, fifo) == 0
    captured = capsys.readouterr()
    assert captured.out == "[hermes-research-mcp] off\n"
    assert "no YAML parser available" in captured.err
    assert "left unchanged" in captured.err
    assert cfg.read_bytes() == original


def test_off_without_a_library_leaves_quoted_markers_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_off_quote_{tmp_path.name}")
    body = (
        b'model: "keep\n# BEGIN jarvise-managed research-mcp\nsecret\n# END jarvise-managed research-mcp\n"\n'
    )
    home, cfg = _prepare(tmp_path, body)
    _block_yaml_modules(monkeypatch)
    _use_home(monkeypatch, home, "off")
    assert module.apply(home, tmp_path / "missing.json") == 0
    captured = capsys.readouterr()
    assert captured.out == "[hermes-research-mcp] off\n"
    assert "off: removed" not in captured.out
    assert "left unchanged" in captured.err
    assert cfg.read_bytes() == body
    assert b"secret" in cfg.read_bytes()


@pytest.mark.parametrize("mode", ["on", "off"])
def test_yaml_import_syntax_error_does_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    sentinel = "SENTINEL_IMPORT_SYNTAX_9f3c"
    module = _load(HELPER, f"hermes_research_mcp_import_{tmp_path.name}_{mode}")

    class _Loader:
        def create_module(self, spec: importlib.machinery.ModuleSpec) -> None:
            return None

        def exec_module(self, _module: types.ModuleType) -> None:
            raise SyntaxError(sentinel)

    loader = _Loader()

    def find_spec(fullname: str, _path: object = None, _target: object = None) -> object:
        if fullname in {"yaml", "ruamel", "ruamel.yaml"} or fullname.startswith(("yaml.", "ruamel.")):
            return importlib.machinery.ModuleSpec(fullname, loader)
        return None

    class _Finder:
        pass

    finder = _Finder()
    finder.find_spec = find_spec  # type: ignore[attr-defined]
    monkeypatch.setattr(sys, "meta_path", [finder, *sys.meta_path])
    for name in list(sys.modules):
        if name in {"yaml", "ruamel"} or name.startswith(("yaml.", "ruamel.")):
            monkeypatch.delitem(sys.modules, name, raising=False)
    original_ruamel = {name for name in sys.modules if name == "ruamel" or name.startswith("ruamel.")}
    body = b"model: keep\n" + _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    try:
        reason, loaded = module._yaml_parser()
        assert reason == "import_failed"
        assert loaded is None
        assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert sentinel not in combined
        assert "SyntaxError" not in combined
        assert "Traceback" not in combined
        assert cfg.read_bytes() == body
        if mode == "off":
            assert captured.out == "[hermes-research-mcp] off\n"
            assert "off: removed" not in captured.out
        else:
            assert captured.out == ""
            assert "refuse" in captured.err
    finally:
        for name in list(sys.modules):
            if name == "ruamel" or name.startswith("ruamel."):
                if name not in original_ruamel:
                    sys.modules.pop(name, None)


def test_readonly_directory_off_warns_and_on_refuses(tmp_path: Path) -> None:
    home, cfg = _prepare(tmp_path, b'model: "keep"\n')
    assert _on(home).returncode == 0
    stale = cfg.read_bytes().replace(b"https://getbotornot.com/mcp", b"https://getbotornot.com/nope", 1)
    cfg.write_bytes(stale)
    original = cfg.read_bytes()
    cfg.chmod(0o444)
    home.chmod(0o555)
    try:
        if os.geteuid() == 0 or os.access(home, os.W_OK):
            pytest.skip("directory is still writable")
        off = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
        assert off.returncode == 0
        assert off.stdout == "[hermes-research-mcp] off\n"
        assert "warning" in off.stderr
        assert "left unchanged" in off.stderr
        assert cfg.read_bytes() == original
        denied = _on(home)
        assert denied.returncode == 1
        assert denied.stdout == ""
        assert "refuse" in denied.stderr
        assert cfg.read_bytes() == original
    finally:
        home.chmod(0o755)
        cfg.chmod(0o644)


def test_replace_erofs_off_warns_and_on_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_erofs_{tmp_path.name}")
    home, cfg = _prepare(tmp_path, b'model: "keep"\n')
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 0
    stale = cfg.read_bytes().replace(b"https://getbotornot.com/mcp", b"https://getbotornot.com/nope", 1)
    cfg.write_bytes(stale)
    original = cfg.read_bytes()
    capsys.readouterr()

    def fail(src: str, dst: str) -> None:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(module.os, "replace", fail)
    fifo = tmp_path / "defn.fifo"
    os.mkfifo(fifo)
    _use_home(monkeypatch, home, "off")
    assert module.apply(home, fifo) == 0
    captured = capsys.readouterr()
    assert captured.out == "[hermes-research-mcp] off\n"
    assert "Read-only file system" in captured.err
    assert "left unchanged" in captured.err
    assert cfg.read_bytes() == original
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "refuse" in captured.err
    assert "Read-only file system" in captured.err
    assert cfg.read_bytes() == original
    assert list(home.glob(".research-mcp-*")) == []


def test_dir_fsync_failure_is_success_and_the_file_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_fsync_fail_{tmp_path.name}")
    home, cfg = _prepare(tmp_path, b'model: "keep"\n')
    original = cfg.read_bytes()
    real_fsync = module.os.fsync

    def wrapped(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(errno.EIO, "directory sync failed")
        real_fsync(fd)

    monkeypatch.setattr(module.os, "fsync", wrapped)
    _use_home(monkeypatch, home, "on")
    assert module.apply(home, DEFINITION) == 0
    captured = capsys.readouterr()
    assert "on:" in captured.out
    assert "warning" in captured.err
    assert "updated" in captured.err
    assert "directory sync failed" in captured.err
    changed = cfg.read_bytes()
    assert changed != original
    assert BEGIN.encode("ascii") in changed
    _use_home(monkeypatch, home, "off")
    assert module.apply(home, tmp_path / "missing.json") == 0
    captured = capsys.readouterr()
    assert captured.out == "[hermes-research-mcp] off: removed\n"
    assert "updated" in captured.err
    assert cfg.read_bytes() == original


def _interpreter_stub(path: Path, label: str, *, kind: str = "valid") -> None:
    if kind == "py2":
        probe = 'if [ "$1" = "-c" ]; then\n  exit 1\nfi\n'
    elif kind == "true-like":
        probe = 'if [ "$1" = "-c" ]; then\n  exit 0\nfi\n'
    else:
        probe = 'if [ "$1" = "-c" ]; then\n  printf \'%s\\n\' "hermes-py-ok"\n  exit 0\nfi\n'
    path.write_text(
        "#!/bin/sh\n"
        f'printf \'%s\\n\' "{label} $*" >> "$TRACE"\n'
        f"{probe}"
        'if [ "$1" = "$HERMES_RESEARCH_MCP_HELPER" ]; then\n'
        '  exit "${HELPER_RC:-0}"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_init_helper_uses_python3_when_image_venv_is_absent(tmp_path: Path) -> None:
    venv = Path("/opt/hermes/.venv/bin/python")
    if venv.is_file() and os.access(venv, os.X_OK):
        pytest.skip("image venv python is present")
    result, logged, helper = _init_case(tmp_path, helper_exists=True, helper_rc=0, fail_probe_once=True)
    assert result.returncode == 0, result.stderr
    assert f"python3 {helper}" in logged


def test_init_helper_uses_research_python_override(tmp_path: Path) -> None:
    override = tmp_path / "research-python"
    _interpreter_stub(override, "override-python")
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(override),
    )
    assert result.returncode == 0, result.stderr
    assert f"override-python {helper}" in logged
    assert f"python3 {helper}" not in logged
    assert any("hermes_config_toolsets.py" in line for line in _trace_with_prefix(logged, "python3 "))


def test_init_helper_uses_image_venv_python_when_executable(tmp_path: Path) -> None:
    script = INIT.read_text(encoding="utf-8")
    assert script.count("/opt/hermes/.venv/bin/python") >= 2
    venv_py = tmp_path / "image-venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    _interpreter_stub(venv_py, "venv-python")
    patched = tmp_path / "init-venv.sh"
    patched.write_text(script.replace("/opt/hermes/.venv/bin/python", str(venv_py)), encoding="utf-8")
    patched.chmod(0o755)
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        init_script=patched,
    )
    assert result.returncode == 0, result.stderr
    assert f"venv-python {helper}" in logged
    assert f"python3 {helper}" not in logged


def _image_venv_present() -> bool:
    venv = Path("/opt/hermes/.venv/bin/python")
    return venv.is_file() and os.access(venv, os.X_OK)


@pytest.mark.parametrize("kind", ["missing", "not-executable"])
def test_init_bad_python_override_falls_back(tmp_path: Path, kind: str) -> None:
    if _image_venv_present():
        pytest.skip("image venv python is present")
    if kind == "missing":
        override = tmp_path / "missing-python"
    else:
        override = tmp_path / "nx-python"
        override.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        override.chmod(0o644)
        if os.access(override, os.X_OK):
            pytest.skip("mode 0644 is still executable")
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(override),
    )
    assert result.returncode == 0, result.stderr
    assert "missing or not executable" in result.stderr
    assert "falling back" in result.stderr
    assert "could not be launched" not in result.stderr
    assert "refusing start" not in result.stderr
    assert f"python3 {helper}" in logged
    assert str(override) not in logged


def test_init_bad_override_falls_back_to_the_image_venv(tmp_path: Path) -> None:
    script = INIT.read_text(encoding="utf-8")
    venv_py = tmp_path / "image-venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    _interpreter_stub(venv_py, "venv-python")
    patched = tmp_path / "init-venv.sh"
    patched.write_text(script.replace("/opt/hermes/.venv/bin/python", str(venv_py)), encoding="utf-8")
    patched.chmod(0o755)
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(tmp_path / "missing-python"),
        init_script=patched,
    )
    assert result.returncode == 0, result.stderr
    assert "falling back" in result.stderr
    assert f"venv-python {helper}" in logged
    assert f"python3 {helper}" not in logged
    assert "refusing start" not in result.stderr


@pytest.mark.parametrize("mode", ["off", "on"])
def test_init_with_no_interpreter_continues(tmp_path: Path, mode: str) -> None:
    """No usable interpreter is off. The shell does not read the flag or the env file."""
    patched = _init_without_python(tmp_path, f"init-no-python-{mode}.sh")
    result, logged, helper = _init_case(
        tmp_path / mode,
        helper_exists=True,
        helper_rc=1,
        fail_probe_once=True,
        research_mode=mode,
        dotenv_text="HERMES_RESEARCH_MCP=on\nOTHER_SECRET=topsecretvalue\n",
        init_script=patched,
        config_text='model:\n  default: ""\n',
    )
    assert result.returncode == 0, result.stderr
    assert "could not be launched" in result.stderr
    assert "research MCP block was not applied" in result.stderr
    assert "refuse:" not in result.stderr
    assert "topsecretvalue" not in result.stdout
    assert "topsecretvalue" not in result.stderr
    assert str(helper) not in logged
    cfg = tmp_path / mode / "init-case" / "home" / "config.yaml"
    assert BEGIN not in cfg.read_text(encoding="utf-8")


def test_init_unusable_override_falls_back_before_the_helper(tmp_path: Path) -> None:
    if _image_venv_present():
        pytest.skip("image venv python is present")
    override = tmp_path / "bad-shebang"
    override.write_text("#!/no/such/interpreter\n", encoding="utf-8")
    override.chmod(0o755)
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(override),
        research_mode="off",
        config_text='model:\n  default: ""\n',
    )
    assert result.returncode == 0, result.stderr
    assert "falling back" in result.stderr
    assert "could not be launched" not in result.stderr
    assert "refusing start" not in result.stderr
    assert f"python3 {helper}" in logged
    assert str(override) not in logged


def test_init_chown_never_dereferences_config_yaml() -> None:
    lines = INIT.read_text(encoding="utf-8").splitlines()
    chown_lines = [
        (index, line)
        for index, line in enumerate(lines)
        if "chown" in line and not line.lstrip().startswith("#")
    ]
    assert chown_lines
    for _index, line in chown_lines:
        assert "-h" in line
    config_chowns = [(index, line) for index, line in chown_lines if "config.yaml" in line]
    assert len(config_chowns) >= 2
    for index, line in config_chowns:
        assert "-h" in line
        assert "plugins" not in line
        assert "-L" in "\n".join(lines[index - 3 : index])
    validator_calls = [
        index
        for index, line in enumerate(lines)
        if 'python3 "${CONFIG_HELPER}"' in line and not line.lstrip().startswith("#")
    ]
    assert validator_calls
    for index in validator_calls:
        window = "\n".join(lines[max(0, index - 5) : index])
        assert "-L" in window
        assert "config.yaml" in window
    assert "--check" not in INIT.read_text(encoding="utf-8")
    assert "-eq 126" not in INIT.read_text(encoding="utf-8")
    assert "-eq 127" not in INIT.read_text(encoding="utf-8")


_INIT_SYMLINK_REFUSE = "[hermes-init] refuse: config.yaml is a symlink; replace it with a regular file\n"


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("kind", ["valid", "invalid-utf8", "dangling"])
def test_init_refuses_symlinked_config(tmp_path: Path, mode: str, kind: str) -> None:
    sentinel = "SENTINEL_SYMLINK_CFG_9f3c"
    payload = f"model: {sentinel}\n".encode()
    if kind == "invalid-utf8":
        payload = b"SENTINEL_UTF8_TARGET_9f3c \xff\xfe"
        sentinel = "SENTINEL_UTF8_TARGET_9f3c"
    result, logged, helper = _init_case(
        tmp_path / f"{mode}-{kind}",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        symlink_config=kind != "dangling",
        dangling_symlink=kind == "dangling",
        symlink_payload=None if kind == "dangling" else payload,
        config_text=payload.decode("utf-8") if kind == "valid" else 'model:\n  default: ""\n',
        validator_rc=1,
        research_mode=mode,
        trace_cp=True,
    )
    root = tmp_path / f"{mode}-{kind}" / "init-case"
    link = root / "home" / "config.yaml"
    assert result.returncode == 1
    assert result.stderr == _INIT_SYMLINK_REFUSE
    assert sentinel not in result.stdout
    assert sentinel not in result.stderr
    assert "real-config.yaml" not in result.stderr
    assert "missing-target.yaml" not in result.stderr
    assert "plugins enable" not in logged
    assert "hermes " not in logged
    assert "chown" not in logged
    assert "sha256sum" not in logged
    assert "cp " not in logged
    assert "restoring mcp-serve" not in result.stdout
    assert "missing vendored PIN" not in result.stderr
    assert str(helper) not in logged
    assert "hermes_config_toolsets.py" not in logged
    assert "--check" not in logged
    assert not (root / "home" / "plugins" / "mcp-serve").exists()
    assert link.is_symlink()
    if kind == "dangling":
        assert not (root / "home" / "missing-target.yaml").exists()
        assert os.readlink(link).endswith("missing-target.yaml")
    else:
        target = root / "real-config.yaml"
        assert str(target) not in result.stderr
        assert str(target) not in result.stdout
        assert target.read_bytes() == payload
        assert os.readlink(link) == str(target)


@pytest.mark.parametrize("mode", ["off", "on"])
@pytest.mark.parametrize("kind", ["regular", "dangling"])
@pytest.mark.parametrize("vendor_pin", [True, False])
def test_init_symlink_refuses_before_pin_lookup_and_vendor_restore(
    tmp_path: Path, mode: str, kind: str, vendor_pin: bool
) -> None:
    """An unseeded tree must not be hashed or copied, and a missing PIN must not win."""
    sentinel = "SENTINEL_EARLY_LINK_9f3c"
    result, logged, helper = _init_case(
        tmp_path / f"{mode}-{kind}-{vendor_pin}",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        symlink_config=kind == "regular",
        dangling_symlink=kind == "dangling",
        symlink_payload=f"model: {sentinel}\n".encode(),
        research_mode=mode,
        vendor_pin=vendor_pin,
        trace_cp=True,
    )
    root = tmp_path / f"{mode}-{kind}-{vendor_pin}" / "init-case"
    assert result.returncode == 1
    assert result.stderr == _INIT_SYMLINK_REFUSE
    assert sentinel not in result.stdout
    assert sentinel not in result.stderr
    assert "sha256sum" not in logged
    assert "cp " not in logged
    assert "restoring mcp-serve" not in result.stdout
    assert "missing vendored PIN" not in result.stdout
    assert "missing vendored PIN" not in result.stderr
    assert "plugins enable" not in logged
    assert str(helper) not in logged
    assert not (root / "home" / "plugins" / "mcp-serve").exists()
    assert (root / "home" / "config.yaml").is_symlink()


def test_init_rechecks_symlink_before_plugins_enable_and_helper(tmp_path: Path) -> None:
    script = INIT.read_text(encoding="utf-8")
    assert script.index('if [ -L "${HERMES_HOME}/config.yaml" ]') < script.index(
        'if [ ! -f "${PIN_VENDOR}" ]'
    )
    lines = script.splitlines()
    enable_at = next(
        index
        for index, line in enumerate(lines)
        if "hermes plugins enable mcp-serve" in line and not line.lstrip().startswith("#")
    )
    assert 'if [ -L "${HERMES_HOME}/config.yaml" ]' in "\n".join(lines[enable_at - 8 : enable_at])
    helper_at = next(
        index for index, line in enumerate(lines) if '"${interpreter}" "${research_helper}"' in line
    )
    assert 'if [ -L "${HERMES_HOME}/config.yaml" ]' in "\n".join(lines[helper_at - 6 : helper_at])

    planted = _init_case(
        tmp_path / "before-enable",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        plant_symlink="probe-fail",
    )
    assert planted[0].returncode == 1
    assert planted[0].stderr == _INIT_SYMLINK_REFUSE
    assert "plugins enable" not in planted[1]
    assert f"python3 {planted[2]}" not in planted[1]
    link = tmp_path / "before-enable" / "init-case" / "home" / "config.yaml"
    assert link.is_symlink()
    assert os.readlink(link).endswith("planted-missing.yaml")

    before_helper = _init_case(
        tmp_path / "before-helper",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=False,
        plant_symlink="probe-ok",
    )
    assert before_helper[0].returncode == 1
    assert before_helper[0].stderr == _INIT_SYMLINK_REFUSE
    assert "already enabled" in before_helper[0].stdout
    assert "plugins enable" not in before_helper[1]
    assert f"python3 {before_helper[2]}" not in before_helper[1]
    helper_link = tmp_path / "before-helper" / "init-case" / "home" / "config.yaml"
    assert helper_link.is_symlink()


def test_validator_stub_rejects_check_flag_in_any_position(tmp_path: Path) -> None:
    result, _logged, _helper = _init_case(tmp_path, helper_exists=True, helper_rc=0, fail_probe_once=False)
    assert result.returncode == 0, result.stderr
    root = tmp_path / "init-case"
    stub = root / "bin" / "python3"
    config_helper = root / "hermes_config_toolsets.py"
    env = {
        "PATH": "/usr/bin:/bin",
        "HERMES_CONFIG_HELPER": str(config_helper),
        "HERMES_RESEARCH_MCP_HELPER": str(root / "hermes_research_mcp.py"),
        "TRACE": str(root / "stub-trace"),
        "VALIDATOR_RC": "0",
        "HELPER_RC": "0",
    }
    rejected = subprocess.run(
        [str(stub), str(config_helper), "--check", str(root / "home" / "config.yaml")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode == 97
    first = subprocess.run([str(stub), "--check"], env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 97
    accepted = subprocess.run(
        [str(stub), str(config_helper), str(root / "home" / "config.yaml")],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert accepted.returncode == 0


def _init_without_python(tmp_path: Path, name: str) -> Path:
    text = INIT.read_text(encoding="utf-8")
    text = text.replace("command -v python3", "command -v python3-not-installed")
    text = text.replace("/opt/hermes/.venv/bin/python", str(tmp_path / "no-venv-python"))
    patched = tmp_path / name
    patched.write_text(text, encoding="utf-8")
    patched.chmod(0o755)
    return patched


_DOTENV_SECRET = "topsecretvalue"
_DOTENV_LEAK = f"OTHER_SECRET={_DOTENV_SECRET}\nHERMES_RESEARCH_MCP=on\n"


def test_init_script_does_not_read_home_env() -> None:
    """Restoring the shell dotenv reader puts `.env` or `hm_` back in the script."""
    script = INIT.read_text(encoding="utf-8")
    assert "hm_" not in script
    assert "research_switch_on" not in script
    assert ".env" not in script
    assert "dotenv" not in script.lower()
    assert "cat " not in script
    assert "missing at " not in script


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("fallback", ["helper-missing", "no-interpreter"])
def test_init_xtrace_does_not_leak_unrelated_dotenv_secret(tmp_path: Path, shell: str, fallback: str) -> None:
    if shell == "bash" and not Path("/bin/bash").is_file():
        pytest.skip("bash is not installed")
    init_script = None
    if fallback == "no-interpreter":
        init_script = _init_without_python(tmp_path, "init-no-python.sh")
    result, _logged, _helper = _init_case(
        tmp_path / "case",
        helper_exists=fallback != "helper-missing",
        helper_rc=0,
        fail_probe_once=True,
        research_mode="on",
        dotenv_text=_DOTENV_LEAK,
        init_script=init_script,
        xtrace=shell,
        config_text='model:\n  default: ""\n',
    )
    combined = result.stdout + result.stderr
    assert result.returncode == 0, result.stderr
    assert _DOTENV_SECRET not in combined
    assert "OTHER_SECRET" not in combined
    assert "refuse:" not in result.stderr
    assert "research MCP block was not applied" in result.stderr
    if fallback == "helper-missing":
        assert "research mcp helper missing" in result.stderr
    else:
        assert "could not be launched" in result.stderr
    cfg = tmp_path / "case" / "init-case" / "home" / "config.yaml"
    assert BEGIN not in cfg.read_text(encoding="utf-8")


@pytest.mark.parametrize("fallback", ["helper-missing", "no-interpreter"])
def test_init_symlink_recheck_before_fallback_success(tmp_path: Path, fallback: str) -> None:
    """A symlink planted by the help probe is refused before a fallback returns success."""
    init_script = None
    if fallback == "no-interpreter":
        init_script = _init_without_python(tmp_path, "init-no-python.sh")
    result, logged, helper = _init_case(
        tmp_path / "case",
        helper_exists=fallback != "helper-missing",
        helper_rc=0,
        fail_probe_once=False,
        plant_symlink="probe-ok",
        research_mode="on",
        dotenv_text=_DOTENV_LEAK,
        init_script=init_script,
    )
    assert result.returncode == 1
    assert result.stderr == _INIT_SYMLINK_REFUSE
    assert _DOTENV_SECRET not in result.stdout
    assert _DOTENV_SECRET not in result.stderr
    assert "already enabled" in result.stdout
    assert "plugins enable" not in logged
    assert f"python3 {helper}" not in logged
    link = tmp_path / "case" / "init-case" / "home" / "config.yaml"
    assert link.is_symlink()
    assert os.readlink(link).endswith("planted-missing.yaml")


def test_init_interpreter_probe_rejects_py2_and_true(tmp_path: Path) -> None:
    """A non-zero version probe and an exit-0 binary with no sentinel are not used."""
    script = INIT.read_text(encoding="utf-8")
    assert "version_info>=(3,9)" in script
    assert "hermes-py-ok" in script
    assert 'compile(open(p, "rb").read(), p, "exec")' in script
    venv = tmp_path / "no-venv-python"
    patched = tmp_path / "init-probe.sh"
    patched.write_text(
        script.replace("/opt/hermes/.venv/bin/python", str(venv)),
        encoding="utf-8",
    )
    patched.chmod(0o755)

    py2 = tmp_path / "python2-like"
    _interpreter_stub(py2, "py2", kind="py2")
    py2_case = _init_case(
        tmp_path / "py2",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(py2),
        init_script=patched,
    )
    assert py2_case[0].returncode == 0, py2_case[0].stderr
    assert "falling back" in py2_case[0].stderr
    assert f"python3 {py2_case[2]}" in py2_case[1]
    assert f"py2 {py2_case[2]}" not in py2_case[1]

    true_like = tmp_path / "true-like"
    _interpreter_stub(true_like, "trueish", kind="true-like")
    true_case = _init_case(
        tmp_path / "true",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        research_python=str(true_like),
        init_script=patched,
    )
    assert true_case[0].returncode == 0, true_case[0].stderr
    assert "falling back" in true_case[0].stderr
    assert f"python3 {true_case[2]}" in true_case[1]
    assert f"trueish {true_case[2]}" not in true_case[1]

    real_true = Path("/usr/bin/true")
    if real_true.is_file() and os.access(real_true, os.X_OK):
        real = _init_case(
            tmp_path / "real-true",
            helper_exists=True,
            helper_rc=0,
            fail_probe_once=True,
            research_python=str(real_true),
            init_script=patched,
        )
        assert real[0].returncode == 0, real[0].stderr
        assert f"python3 {real[2]}" in real[1]

    only = _init_case(
        tmp_path / "only-true",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        python_kind="true-like",
        init_script=_init_without_python(tmp_path, "init-no-py.sh"),
        research_mode="on",
    )
    # python3 is patched out of command -v, so the true-like stub is unused.
    # A present true-like python3 is covered below. No interpreter still starts.
    assert only[0].returncode == 0, only[0].stderr
    assert "could not be launched" in only[0].stderr
    assert "refuse:" not in only[0].stderr

    present = _init_case(
        tmp_path / "python3-true",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        python_kind="true-like",
        init_script=patched,
        research_mode="off",
    )
    assert present[0].returncode == 0, present[0].stderr
    assert "could not be launched" in present[0].stderr
    assert "refuse:" not in present[0].stderr
    assert f"python3 {present[2]}" not in present[1]

    present_on = _init_case(
        tmp_path / "python3-true-on",
        helper_exists=True,
        helper_rc=0,
        fail_probe_once=True,
        python_kind="true-like",
        init_script=patched,
        research_mode="on",
    )
    assert present_on[0].returncode == 0, present_on[0].stderr
    assert "could not be launched" in present_on[0].stderr
    assert "refuse:" not in present_on[0].stderr
    assert "[hermes-init] refuse: research mcp helper could not be launched" not in present_on[0].stderr
    assert f"python3 {present_on[2]}" not in present_on[1]


def test_dangling_symlink_off_warns_and_on_refuses(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").symlink_to(home / "missing.yaml")
    off = _run(home, tmp_path / "missing.json", HERMES_RESEARCH_MCP="off")
    assert off.returncode == 0
    assert off.stdout == "[hermes-research-mcp] off\n"
    assert "config.yaml is a symlink; research MCP not applied" in off.stderr
    assert not (home / "missing.yaml").exists()
    on = _on(home)
    assert on.returncode == 1
    assert "config.yaml is a symlink; research MCP not applied" in on.stderr
    assert not (home / "missing.yaml").exists()


def test_plain_data_stops_on_a_cycle_by_identity(tmp_path: Path) -> None:
    module = _load(HELPER, f"hermes_research_mcp_cycle_id_{tmp_path.name}")
    calls = {"n": 0}
    real = module._plain_data

    def wrapped(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] > 30:
            raise AssertionError("cycle walk did not stop via id tracking")
        return real(*args, **kwargs)

    module._plain_data = wrapped
    cycle: list[object] = []
    cycle.append(cycle)
    with pytest.raises(module._YamlParseError):
        module._plain_data(cycle)
    assert calls["n"] < 30
    mapping: dict[str, object] = {}
    mapping["metadata"] = mapping
    calls["n"] = 0
    with pytest.raises(module._YamlParseError):
        module._plain_data(mapping)
    assert calls["n"] < 30


@pytest.mark.parametrize("mode", ["on", "off"])
def test_recursive_alias_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    yaml_backend: str,
    mode: str,
) -> None:
    module = _load(HELPER, f"hermes_research_mcp_alias_{tmp_path.name}_{mode}")
    body = b"metadata: &loop [*loop]\nmodel: 1\n" + _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    assert "YAML safety check rejected config.yaml" in captured.err
    assert "loop" not in captured.err
    assert "RecursionError" not in captured.err
    assert "maximum recursion" not in captured.err
    assert cfg.read_bytes() == body
    assert yaml_backend in {"pyyaml", "fake-ruamel", "ruamel"}


@pytest.mark.parametrize("mode", ["on", "off"])
def test_recursion_error_from_the_loader_does_not_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    secret = "recursion-secret-VALUE"
    module = _load(HELPER, f"hermes_research_mcp_rec_{tmp_path.name}_{mode}")
    fake_pkg = types.ModuleType("ruamel")
    fake_mod = types.ModuleType("ruamel.yaml")

    class _YAML:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.allow_duplicate_keys = False

        def load(self, _data: object) -> object:
            raise RecursionError(f"maximum recursion depth exceeded at {secret}")

    fake_mod.YAML = _YAML  # type: ignore[attr-defined]
    fake_pkg.yaml = fake_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ruamel", fake_pkg)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", fake_mod)
    body = b"model: keep\n" + _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert secret not in combined
    assert "maximum recursion" not in combined
    assert "YAML safety check rejected config.yaml" in captured.err
    assert cfg.read_bytes() == body


@pytest.mark.parametrize("mode", ["on", "off"])
def test_parser_warning_does_not_leak_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    secret = "sekret-anchor-VALUE-9f3c"
    module = _load(HELPER, f"hermes_research_mcp_warn_{tmp_path.name}_{mode}")
    fake_pkg = types.ModuleType("ruamel")
    fake_mod = types.ModuleType("ruamel.yaml")

    class ReusedAnchorWarning(Warning):
        pass

    class YAMLWarning(Warning):
        pass

    class _YAML:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.allow_duplicate_keys = False

        def load(self, data: object) -> object:
            warnings.warn(f"ReusedAnchorWarning near {secret}", ReusedAnchorWarning, stacklevel=2)
            warnings.warn(f"YAMLWarning near {secret}", YAMLWarning, stacklevel=2)
            text = data if isinstance(data, str) else str(data)
            return _rejecting_pyyaml_load(text)

    fake_mod.YAML = _YAML  # type: ignore[attr-defined]
    fake_mod.ReusedAnchorWarning = ReusedAnchorWarning  # type: ignore[attr-defined]
    fake_mod.YAMLWarning = YAMLWarning  # type: ignore[attr-defined]
    fake_pkg.yaml = fake_mod  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ruamel", fake_pkg)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", fake_mod)
    body = f"token: &cred {secret}\ncopy: *cred\nmodel: keep\n".encode() + _marked(
        b"mcp_servers:\n  custom: {}\n"
    )
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert "ReusedAnchorWarning" not in captured.err
    assert "YAML safety check rejected config.yaml" in captured.err
    assert cfg.read_bytes() == body


@pytest.mark.parametrize("mode", ["on", "off"])
def test_pyyaml_parse_error_does_not_leak_a_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    secret = "sekret-parse-LINE-77ab"
    module = _load(HELPER, f"hermes_research_mcp_pyerr_{tmp_path.name}_{mode}")
    monkeypatch.setitem(sys.modules, "ruamel", None)
    monkeypatch.setitem(sys.modules, "ruamel.yaml", None)
    body = f'model: "{secret}"\n: [\n'.encode() + _marked(b"mcp_servers:\n  custom: {}\n")
    home, cfg = _prepare(tmp_path, body)
    _use_home(monkeypatch, home, mode)
    assert module.apply(home, DEFINITION) == (1 if mode == "on" else 0)
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert "YAML safety check rejected config.yaml" in captured.err
    assert cfg.read_bytes() == body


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
    assert "move it or add the research servers by hand" in doc or "by hand" in doc
    assert "remove it by hand" in doc
    assert "config.yaml is a symlink; research MCP not applied" in doc
    assert "config.yaml is a symlink; replace it with a regular file" in doc
    assert "YAML safety check rejected config.yaml" in doc
    assert "toolset_invalid" in doc
    assert "yaml_parse" in doc
    assert "{other: {}, <<: *base}" in doc
    assert "import sys" in doc
    assert "regardless of the flag" in doc
    assert "no usable Python" in doc
    assert "never reads, cats, or expands" in doc
    assert "--check" not in doc
    assert "chown -h" in doc
    stage = (ROOT / "docs" / "ops" / "hermes-stage-a.md").read_text(encoding="utf-8")
    assert "hermes-research-mcp.md" in stage
    assert "up -d --no-deps --force-recreate hermes" in stage
    assert "/v1/runs" in stage
    assert "mcp-serve --tools-only" in stage
    assert "does not list the remote" in stage
    assert "remove it by hand" in stage
    assert "YAML safety check rejected config.yaml" in stage
    assert "config.yaml is a symlink; replace it with a regular file" in stage
    assert "toolset_invalid" in stage
    assert "import sys" in stage
    assert "regardless of the flag" in stage
    assert "no usable Python" in stage
    assert "does not read `$HERMES_HOME/.env`" in stage
    assert "--check" not in stage
