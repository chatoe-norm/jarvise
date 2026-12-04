"""PR-1 pins: existing Quick flag, inert registry, and Main file allow-list."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from jarvise_assist.quick_config import GROUP_LABELS, QUICK_CONFIG, get_quick_config, set_quick_config
from jarvise_assist.quick_config_ui import (
    handle_quick_config_callback,
    handle_quick_config_text,
    render_group,
    render_settings_home,
)
from jarvise_assist.quick_execute import quick_execute_enabled
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY, inert_by_name
from jarvise_assist.store import ensure_settings
from jarvise_ingest.db import open_db

_QUICK_VALUES = (None, "off", "on", "dryrun", "testnet", "live", "junk")
_ASSIST_VALUES = (None, "off", "on", "dryrun", "testnet", "live", "junk")
_CALLBACK_PREFIXES = ("xr:", "xc:", "xx:", "ms:", "ey:", "ec:", "qk:", "qr:", "qc:")
_NOW = 1_700_000_000_000
_TS = "9" * 13

_EXISTING_OK = {
    "src/jarvise_ingest/db.py",
    "tests/test_assist_cancel_owner.py",
    "tests/test_assist_card_sizing.py",
    "tests/test_assist_exit_log.py",
    "tests/test_assist_journal.py",
    "tests/test_assist_pause_reason.py",
    "tests/test_assist_quick.py",
    "tests/test_assist_quick_config.py",
    "tests/test_assist_quick_execute_a1.py",
    "tests/test_assist_quick_m1a1_round1.py",
    "tests/test_assist_week_loss_4r.py",
    "tests/test_partner_deposit_fx_hardening.py",
    "tests/test_partner_fx.py",
    "tests/test_partner_kyc.py",
    "tests/test_partner_ledger_l1.py",
    "tests/test_partner_settings.py",
    "tests/test_partner_store.py",
    "tests/test_partner_web_auth.py",
    "tests/test_db_durability.py",
    "data/analytics/mvas-schema.sql",
}
_NEW_PREFIXES = (
    "src/jarvise_assist/quick_live/",
    "tests/quick_live/",
)
_ADDENDUM = "docs/superpowers/specs/2026-12-04-quick-pr1-design-addendum.md"


def _enabled(quick: str | None, assist: str | None) -> bool:
    quick_norm = (quick or "off").strip().lower()
    assist_norm = (assist or "off").strip().lower()
    return quick_norm == "on" and assist_norm in {"testnet", "live"}


@pytest.mark.parametrize("quick", _QUICK_VALUES)
@pytest.mark.parametrize("assist", _ASSIST_VALUES)
def test_quick_execute_enabled_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    quick: str | None,
    assist: str | None,
) -> None:
    if quick is None:
        monkeypatch.delenv("JARVISE_QUICK_EXECUTE", raising=False)
    else:
        monkeypatch.setenv("JARVISE_QUICK_EXECUTE", quick)
    if assist is None:
        monkeypatch.delenv("JARVISE_ASSIST_EXECUTE", raising=False)
    else:
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", assist)
    assert quick_execute_enabled() is _enabled(quick, assist)


def test_inert_registry_hidden_from_settings_and_callbacks(tmp_path: Path) -> None:
    assert [entry.key for entry in INERT_REGISTRY] == ["quick_db_busy_ms"]
    entry = INERT_REGISTRY[0]
    assert entry.alias == "dbbusy"
    assert entry.default == 3000
    assert entry.minimum == 500
    assert entry.maximum == 15000
    assert entry.minimum <= entry.default <= entry.maximum
    assert inert_by_name("dbbusy") == entry
    assert inert_by_name("quick_db_busy_ms") == entry
    assert inert_by_name("risk") is None

    aliases = [item.alias.lower() for item in INERT_REGISTRY]
    assert len(aliases) == len(set(aliases))
    quick_aliases = {item.alias.lower() for item in QUICK_CONFIG}
    quick_keys = {item.key.lower() for item in QUICK_CONFIG}
    for item in INERT_REGISTRY:
        assert item.alias.lower() not in quick_aliases
        assert item.key.lower() not in quick_keys
        assert item.key.lower() not in quick_aliases
        for prefix in _CALLBACK_PREFIXES:
            assert not item.alias.startswith(prefix)
            assert not item.key.startswith(prefix)
        for ident in (item.alias, item.key):
            for template in (
                "qc:ok:{ident}:{maximum}:{ts}",
                "qc:v:{ident}:{maximum}",
                "qc:fx:{ident}:{maximum}",
                "qc:k:{ident}",
                "qc:e:{ident}",
                "qc:d:{ident}",
            ):
                data = template.format(ident=ident, maximum=item.maximum, ts=_TS)
                assert len(data.encode("utf-8")) <= 64, data

    conn = open_db(tmp_path / "inert.db")
    try:
        ensure_settings(conn)
        before = dict(get_quick_config(conn).values)
        sent: list[str] = []

        def send(text: str, reply_markup: object = None) -> None:
            sent.append(text)

        home, _home_kb = render_settings_home(conn, now_ms=_NOW)
        assert "dbbusy" not in home
        assert "quick_db_busy_ms" not in home
        for group in GROUP_LABELS:
            text, keyboard = render_group(conn, group, now_ms=_NOW)
            assert "dbbusy" not in text
            assert "quick_db_busy_ms" not in text
            for row in keyboard["inline_keyboard"]:
                for button in row:
                    data = button["callback_data"]
                    assert "dbbusy" not in data
                    assert "quick_db_busy_ms" not in data
                    assert len(data.encode("utf-8")) <= 64

        for data in (
            "qc:k:dbbusy",
            "qc:v:dbbusy:4000",
            "qc:d:dbbusy",
            "qc:e:dbbusy",
            f"qc:ok:dbbusy:4000:{_NOW}",
            "qc:k:quick_db_busy_ms",
            "qc:v:quick_db_busy_ms:4000",
            "qc:fx:dbbusy:4000",
        ):
            handle_quick_config_callback(conn, data, send=send, now_ms=_NOW)
        for key in ("dbbusy", "quick_db_busy_ms"):
            parsed = {"action": "set", "key": key, "raw": "4000"}
            result = handle_quick_config_text(conn, parsed, send=send, now_ms=_NOW)
            assert result.get("ok") is False
        assert dict(get_quick_config(conn).values) == before
        with pytest.raises(ValueError, match="unknown key"):
            set_quick_config(conn, "quick_db_busy_ms", 4000, source="test", now_ms=_NOW)
        with pytest.raises(ValueError, match="unknown key"):
            set_quick_config(conn, "dbbusy", 4000, source="test", now_ms=_NOW)
    finally:
        conn.close()

    root = Path(__file__).resolve().parents[2]
    for rel in (
        "src/jarvise_assist/quick_config.py",
        "src/jarvise_assist/quick_config_ui.py",
        "src/jarvise_assist/quick_execute.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert "quick_db_busy_ms" not in text
        assert "dbbusy" not in text
        assert "parse_quick_execute_mode" not in text
        assert "jarvise_assist.quick_live" not in text


def test_existing_src_does_not_import_quick_live() -> None:
    root = Path(__file__).resolve().parents[2] / "src"
    for path in root.rglob("*.py"):
        if "quick_live" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        assert "jarvise_assist.quick_live" not in text, path
        assert "import quick_live" not in text, path
        assert "parse_quick_execute_mode" not in text, path


def _allowed(path: str) -> bool:
    if path in _EXISTING_OK or path == _ADDENDUM:
        return True
    return path.startswith(_NEW_PREFIXES)


def test_main_diff_allowlist() -> None:
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    root = Path(__file__).resolve().parents[2]

    def run(args: list[str]) -> str:
        return subprocess.run(
            args,
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    try:
        base = run(["git", "merge-base", "HEAD", "origin/main"]).strip()
        diff = run(["git", "diff", "--name-only", base]).splitlines()
        untracked = run(["git", "ls-files", "--others", "--exclude-standard"]).splitlines()
    except (subprocess.CalledProcessError, FileNotFoundError):
        pytest.skip("git unavailable")
    changed = [line.strip() for line in [*diff, *untracked] if line.strip()]
    unexpected = [path for path in changed if not _allowed(path)]
    assert unexpected == []
