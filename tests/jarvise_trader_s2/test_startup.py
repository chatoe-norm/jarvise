"""S2 startup check: names only, never values."""

from __future__ import annotations

import importlib
import logging
from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from envguard import strip_forbidden_process_env

from jarvise_trader.startup import (
    BOT_TOKEN_NAMES,
    StartupCheckError,
    check_trader_process_env,
    ensure_trader_process_env,
    main,
)

SECRET = "super-secret-value-do-not-echo"


@pytest.fixture(autouse=True)
def _strip_forbidden_env(monkeypatch: pytest.MonkeyPatch) -> None:
    strip_forbidden_process_env(monkeypatch)


class _KeysOnly(Mapping[str, str]):
    def __init__(self, keys: tuple[object, ...]) -> None:
        self._keys = keys

    def __iter__(self) -> Iterator[object]:
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def __getitem__(self, key: str) -> str:
        raise AssertionError("value read")


def test_clean_mapping_passes() -> None:
    result = check_trader_process_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/tmp",
            "VIRTUAL_ENV": "/venv",
            "HERMES_TRADER_MODE": "off",
            "HERMES_EGRESS_ALLOW": "openrouter.ai:443",
            "OPENROUTER_API_KEY_AGENTS": SECRET,
            "XBINANCE_API_KEY": SECRET,
        }
    )
    assert result.ok is True
    assert result.offending_names == ()
    assert SECRET not in repr(result)


def test_token_file_names_are_offending() -> None:
    result = check_trader_process_env({"TELEGRAM_BOT_TOKEN_FILE": SECRET, "PATH": "/usr/bin"})
    assert result.ok is False
    assert result.offending_names == ("TELEGRAM_BOT_TOKEN_FILE",)
    assert SECRET not in repr(result)
    custom = check_trader_process_env({"ACME_TOKEN_FILE": SECRET})
    assert custom.offending_names == ("ACME_TOKEN_FILE",)
    assert SECRET not in repr(custom)


@pytest.mark.parametrize(
    "name",
    [
        "BINANCE_API_KEY",
        "BINANCE_API_SECRET",
        "BINANCE_TRADE_API_KEY",
        "BINANCE_TRADE_PRIVATE_KEY_PATH",
        "binance_api_key",
        "BINANCE_",
        *sorted(BOT_TOKEN_NAMES),
        "telegram_bot_token",
        "Hermes_Bot_Token",
    ],
)
def test_forbidden_names_fail_without_echoing_values(name: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        result = check_trader_process_env({name: SECRET, "PATH": "/usr/bin"})
    assert result.ok is False
    assert result.offending_names == (name,)
    assert SECRET not in repr(result)
    assert SECRET not in caplog.text
    with pytest.raises(StartupCheckError) as exc:
        ensure_trader_process_env({name: ""})
    assert SECRET not in str(exc.value)
    assert name in str(exc.value)
    assert exc.value.offending_names == (name,)


def test_empty_and_multiple_names_are_sorted() -> None:
    result = check_trader_process_env({"TELEGRAM_TOKEN": "", "BINANCE_API_KEY": "0", "PATH": "/usr/bin"})
    assert result.offending_names == ("BINANCE_API_KEY", "TELEGRAM_TOKEN")
    code = main({"TG_BOT_TOKEN": SECRET, "BINANCE_API_KEY": SECRET})
    assert code == 1


def test_main_prints_names_not_values(capsys: pytest.CaptureFixture[str]) -> None:
    assert main({"PATH": "/usr/bin", "BOT_TOKEN": SECRET}) == 1
    out = capsys.readouterr().out
    assert out == "fail\nBOT_TOKEN\n"
    assert SECRET not in out
    assert main({"HOME": "/tmp"}) == 0
    assert capsys.readouterr().out == "ok\n"


def test_ensure_clean_mapping() -> None:
    result = ensure_trader_process_env({"PATH": "/bin"})
    assert result.ok is True


def test_non_mapping_is_rejected_before_iteration() -> None:
    with pytest.raises(TypeError, match="env must be a mapping") as exc:
        check_trader_process_env([SECRET])  # type: ignore[arg-type]
    assert SECRET not in str(exc.value)


def test_values_are_not_read_and_non_string_names_are_generic() -> None:
    result = check_trader_process_env(_KeysOnly((1, "PATH", "BINANCE_API_KEY")))
    assert result.ok is False
    assert result.offending_names == ("<non-string-name>", "BINANCE_API_KEY")
    assert SECRET not in repr(result)


def test_none_reads_the_module_environ_not_a_live_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    import jarvise_trader.startup as startup

    class _OS:
        environ = {"PATH": "/usr/bin", "BINANCE_API_SECRET": SECRET}

    monkeypatch.setattr(startup, "os", _OS)
    result = check_trader_process_env()
    assert result.ok is False
    assert result.offending_names == ("BINANCE_API_SECRET",)
    assert SECRET not in repr(result)
    code = main()
    assert code == 1


def test_package_import_does_not_open_a_store(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    import jarvise_trader

    importlib.reload(jarvise_trader)
    assert not (tmp_path / "data").exists()
    assert jarvise_trader.check_trader_process_env({"PATH": "/bin"}).ok is True
    root = Path(jarvise_trader.__path__[0])
    for name in ("startup.py", "store.py", "sources.py", "klines.py", "filter.py", "snapshot.py"):
        module_text = (root / name).read_text(encoding="utf-8")
        assert "import redis" not in module_text
        assert "jarvise_assist" not in module_text
        assert "jarvise_ingest" not in module_text
