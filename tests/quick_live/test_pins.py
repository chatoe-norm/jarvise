"""PR-1 pins: existing Quick flag, inert registry, and callback length."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_adapter import _INFO
from tests.quick_live.test_transport_rf1 import _dispatch, _world

from jarvise_assist.quick_config import (
    GROUP_LABELS,
    QUICK_CONFIG,
    ConfigEntry,
    canonical_string,
    get_quick_config,
    set_quick_config,
)
from jarvise_assist.quick_config_ui import (
    apply_quick_config_change,
    handle_quick_config_callback,
    handle_quick_config_text,
    handle_reset,
    render_group,
    render_key,
    render_settings_home,
)
from jarvise_assist.quick_execute import quick_execute_enabled
from jarvise_assist.quick_live.client import ADAPTER_PROBE_REFUSED, DispatchContext, QuickTransportError
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY, inert_by_name
from jarvise_assist.quick_live.transport import DEMO_FAPI_BASE
from jarvise_assist.store import ensure_settings
from jarvise_assist.venue_window import PROBE_NAME, BlockedWrite
from jarvise_ingest.db import open_db

_QUICK_VALUES = (None, "off", "on", "dryrun", "testnet", "live", "junk")
_ASSIST_VALUES = (None, "off", "on", "dryrun", "testnet", "live", "junk")
_CALLBACK_PREFIXES = ("xr:", "xc:", "xx:", "ms:", "ey:", "ec:", "qk:", "qr:", "qc:")
_NOW = 1_700_000_000_000
_LARGE_TS = 10**13 - 1


def _keyboard_callbacks(keyboard: dict[str, Any] | None) -> list[str]:
    if not keyboard:
        return []
    found: list[str] = []
    for row in keyboard.get("inline_keyboard", ()):
        for button in row:
            data = button.get("callback_data")
            if isinstance(data, str):
                found.append(data)
    return found


def _confirm_value(entry: ConfigEntry) -> str | None:
    """Legal value that asks for a confirm card while the key is still at its default."""
    if entry.confirm_dir == "up" and entry.hard_max is not None:
        return canonical_string(entry.key, entry.hard_max)
    if entry.confirm_dir == "down" and entry.hard_min is not None:
        return canonical_string(entry.key, entry.hard_min)
    if entry.confirm_dir == "toward_any":
        return "any"
    return None


def _max_value_raw(entry: ConfigEntry) -> str | None:
    if entry.type == "enum":
        values = entry.enum_values or ()
        return max(values, key=len) if values else None
    if entry.type == "list_pct":
        # Four distinct in-range stops, the longest list the registry accepts.
        return "19.6,19.7,19.8,19.9"
    if entry.hard_max is None:
        return None
    return canonical_string(entry.key, entry.hard_max)


def _assert_callback_budget(collected: list[str]) -> None:
    assert collected, "no production callbacks collected"
    stamp = str(_LARGE_TS)
    longest = max((entry.alias for entry in QUICK_CONFIG), key=len)
    assert any(data.startswith("qc:ok:") and stamp in data for data in collected)
    assert any(longest in data for data in collected)
    assert any(data.startswith("qc:ok:far:50:") for data in collected)
    for data in collected:
        assert len(data.encode("utf-8")) <= 64, data
        folded = data.casefold()
        assert "dbbusy" not in folded, data
        assert "quick_db_busy_ms" not in folded, data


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
    assert [entry.key for entry in INERT_REGISTRY] == [
        "quick_db_busy_ms",
        "quick_guard_lease_s",
        "quick_lease_renew_s",
        "quick_dispatch_valid_ms",
        "quick_fence_margin_ms",
        "quick_takeover_budget_s",
        "quick_protective_dup_max",
        "quick_close_dup_max",
        "quick_unknown_poll_s",
        "quick_unknown_alert_s",
        "quick_reject_codes",
        "quick_ledger_snapshot_max_age_s",
        "quick_ledger_retry_max",
        "quick_ledger_snapshot_pair_retries",
        "quick_ledger_shared_admission",
        "quick_main_headroom_risk_u",
        "quick_main_headroom_algo",
        "quick_weight_budget_pct",
        "quick_protect_reserve_pct",
        "quick_rate_trust_mode",
        "quick_backoff_s",
        "quick_backoff_mult",
        "quick_backoff_max_s",
        "quick_ratelimit_refresh_min",
        "quick_algo_cap",
        "quick_algo_headroom",
        "quick_ban_default_s",
        "quick_backoff_reset_s",
        "account_risk_cap_u",
        "quick_ledger_reconcile_max_symbols",
        "quick_ledger_trade_pages_max",
        "quick_ledger_qty_epsilon",
        "quick_ledger_unresolved_scope",
        "quick_ledger_quarantine_mode",
        "quick_ledger_quarantine_scope",
        "quick_ledger_open_exposure",
        "quick_ledger_resolve_retry_s",
        "quick_ledger_funding_attribution",
        "quick_ledger_hedge_mode_action",
        "quick_ledger_algo_flag_missing_action",
        "quick_ledger_plan_no_attempt_ttl_s",
        "quick_ledger_flat_settle_s",
        "quick_ledger_algo_parent_query_s",
        "quick_ledger_parent_query_keep",
        "quick_ledger_settle_known_ids_max",
        "quick_main_sweep_exempt",
        "shared_reservation_ttl_s",
        "venue_window_hold_alert_min",
        "quick_recv_window_ms",
        "quick_write_recv_window_ms",
        "quick_time_sync_min",
        "quick_max_clock_skew_ms",
        "quick_http_timeout_s",
        "quick_write_timeout_s",
        "quick_probe_limit_dev_pct",
        "quick_protect_stale_exinfo_max_min",
        "quick_protect_stale_clock_max_min",
        "quick_protect_stale_alert_min",
        "quick_exchange_info_fail_backoff_s",
        "quick_day_loss_cap_r",
        "quick_day_loss_cap_pct",
        "quick_cap_tol_pct",
        "quick_day_reset_time",
        "quick_max_consec_losses",
        "quick_streak_min_r",
        "quick_max_concurrent",
        "quick_corr_groups",
        "quick_group_same_dir_cap",
        "quick_cost_notional_per_u",
        "quick_funding_horizon_h",
        "quick_funding_est_bps_per_8h",
        "quick_feed_interval_s",
        "quick_equity_sample_interval_s",
        "quick_feed_stale_mult",
        "quick_alert_fail_passes",
        "quick_guard_interval_s",
        "quick_guard_interval_max_s",
        "quick_trades_max_pages",
        "quick_trades_page_limit",
        "quick_id_resolve_budget_s",
        "quick_guard_stretch_mult",
        "quick_guard_grace_s",
        "quick_guard_symbol_budget_s",
        "quick_guard_read_timeout_s",
        "quick_guard_parallel",
        "quick_guard_pass_reserve",
        "quick_restore_max_parallel",
        "quick_reread_budget_s",
        "quick_protect_write_budget_s",
        "quick_verify_reads",
        "quick_verify_gap_ms",
        "quick_dispatch_horizon_s",
        "quick_sla_detect_s",
        "quick_sla_restore_s",
        "quick_sla_crash_s",
        "quick_hb_miss_mult",
        "quick_watchdog_poll_s",
        "quick_watchdog_scope",
        "quick_alert_repeat_min",
        "quick_alert_queue_max",
        "quick_last_price_max_age_ms",
        "quick_unarmed_alert_on",
        "quick_guard_accept_owner_stop",
        "quick_guard_accept_owner_trigger",
        "quick_guard_accept_price_protect",
        "quick_monitor_restart_backoff_s",
        "quick_monitor_restart_alert_after",
        "quick_monitor_healthy_passes_reset",
        "quick_monitor_restart_backoff_max_s",
        "quick_alert_flush_max",
        "quick_alert_send_timeout_s",
        "quick_guard_incomplete_grace_passes",
        "quick_spread_sampling_on",
        "quick_spread_sample_interval_s",
        "quick_spread_retention_days",
        "quick_confirm_sample_budget_ms",
        "quick_spread_bps_major",
        "quick_spread_bps_paxg",
        "quick_spread_pct_of_stop",
        "quick_spread_hard_bps",
        "quick_mark_last_dev_pct",
        "quick_mark_last_dev_pct_paxg",
        "quick_quote_max_age_rest_ms",
        "quick_candle_close_grace_s",
        "quick_candle_max_age_mult",
        "quick_candle_read_limit",
        "quick_guard_max_replace",
        "quick_reread_max",
        "quick_close_attempts",
        "quick_close_backoff_s",
        "quick_settle_alert_passes",
        "quick_settle_max_min",
        "quick_late_fill_action",
        "quick_tp2_r",
        "quick_tp_retry",
        "quick_reduction_alloc",
        "quick_be_after_tp1",
        "quick_be_after_partial",
        "quick_be_offset_mode",
        "quick_be_offset_max_r",
        "quick_stop_mark_buffer_pct",
        "quick_stop_mark_buffer_ticks",
        "quick_time_stop_on",
        "quick_time_stop_minutes",
        "quick_time_stop_tf",
        "quick_mark_sample_s",
        "quick_postfill_trim_pct",
        "quick_postfill_close_pct",
        "quick_postfill_atr_mult",
        "quick_postfill_atr_tf",
        "quick_postfill_atr_period",
        "quick_postfill_atr_missing_action",
        "quick_entry_slip_pct",
        "quick_entry_slip_pct_paxg",
        "quick_liq_buffer_pct",
        "quick_bot_enabled",
        "quick_soak_min_days",
        "quick_soak_min_trades",
    ]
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
    conn = open_db(tmp_path / "inert.db")
    try:
        ensure_settings(conn)
        before = dict(get_quick_config(conn).values)
        sent: list[str] = []
        collected: list[str] = []

        def send(text: str, reply_markup: object = None) -> None:
            sent.append(text)
            if isinstance(reply_markup, dict):
                collected.extend(_keyboard_callbacks(reply_markup))

        home, home_kb = render_settings_home(conn, now_ms=_LARGE_TS)
        assert "dbbusy" not in home
        assert "quick_db_busy_ms" not in home
        collected.extend(_keyboard_callbacks(home_kb))
        rendered = [home]
        for group in GROUP_LABELS:
            text, keyboard = render_group(conn, group, now_ms=_LARGE_TS)
            assert "dbbusy" not in text
            assert "quick_db_busy_ms" not in text
            rendered.append(text)
            collected.extend(_keyboard_callbacks(keyboard))
        for item in INERT_REGISTRY:
            for text in rendered:
                assert item.key not in text
                assert item.alias not in text
        for entry in QUICK_CONFIG:
            _text, keyboard = render_key(conn, entry.alias, now_ms=_LARGE_TS)
            collected.extend(_keyboard_callbacks(keyboard))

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

        # Confirm cards and max-value keyboards come from the real builders.
        # Do this after the inert snapshot so those handlers stay non-mutating.
        for entry in QUICK_CONFIG:
            raw = _confirm_value(entry)
            if raw is None:
                continue
            apply_quick_config_change(
                conn,
                entry.alias,
                raw,
                send=send,
                now_ms=_LARGE_TS,
                confirmed=False,
                source="text:set",
            )
        for entry in QUICK_CONFIG:
            if entry.alias not in {"risk", "cap"}:
                continue
            apply_quick_config_change(
                conn,
                entry.alias,
                canonical_string(entry.key, entry.hard_max),
                send=send,
                now_ms=_LARGE_TS,
                confirmed=False,
                source="qs:menu",
            )
        buffer = next(entry for entry in QUICK_CONFIG if entry.key == "quick_stop_buffer_pct")
        set_quick_config(
            conn,
            buffer.key,
            canonical_string(buffer.key, buffer.hard_max),
            source="test",
            now_ms=_LARGE_TS,
        )
        handle_reset(conn, "all", send=send, now_ms=_LARGE_TS, confirmed=False)
        # PR-5a: TP1 at its 5R maximum must stay below TP2, so TP2 goes to its own maximum first.
        from jarvise_assist.quick_live.repo import set_inert_override

        assert set_inert_override(conn, "quick_tp2_r", "10", _LARGE_TS).ok
        for entry in QUICK_CONFIG:
            raw = _max_value_raw(entry)
            if raw is not None:
                set_quick_config(conn, entry.key, raw, source="test", now_ms=_LARGE_TS)
            _text, keyboard = render_key(conn, entry.alias, now_ms=_LARGE_TS)
            collected.extend(_keyboard_callbacks(keyboard))
        _assert_callback_budget(collected)
    finally:
        conn.close()

    root = Path(__file__).resolve().parents[2]
    for rel in (
        "src/jarvise_assist/quick_config.py",
        "src/jarvise_assist/quick_config_ui.py",
        "src/jarvise_assist/quick_execute.py",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        if rel.endswith("quick_config.py"):
            # PR-5a: the one exception. The TP1 write must refuse a TP1 at or above
            # the stored TP2, so that validator alone reads the TP2 row by key. It
            # renders nothing and offers no callback; outside it the key is absent.
            head, sep, rest = text.partition("def _check_tp1_against_tp2(")
            assert sep, rel
            body, sep2, tail = rest.partition("\ndef ")
            assert sep2 and body.count("'quick_tp2_r'") == 1, rel
            text = head + tail
            # PR-5b: the same kind of exception for the time-stop grid. A candle-count
            # write re-derives the stored minutes row (candles x tf), so that one helper
            # names the two grid rows. It renders nothing and offers no callback.
            head, sep, rest = text.partition("def _sync_time_stop_minutes(")
            assert sep, rel
            body, sep2, tail = rest.partition("\ndef ")
            assert sep2 and "quick_time_stop_tf" in body and "quick_time_stop_minutes" in body, rel
            text = head + tail
        for item in INERT_REGISTRY:
            assert item.key not in text
            assert item.alias not in text
        assert "parse_quick_execute_mode" not in text
        assert "jarvise_assist.quick_live" not in text


_EXECUTE_SAMPLE_IMPORT = "from jarvise_assist.quick_live.sampler import schedule_confirm_sample"
_EXECUTE_SWEEP_IMPORT = """from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
    without_exempt_ids,
)"""
_WATCH_SWEEP_IMPORT = """from jarvise_assist.quick_live.main_sweep import (
    QuickSweepReadError,
    quick_sweep_exempt_ids,
    quick_sweep_exemption_on,
)"""


_LISTEN_OWNER_IMPORT = "from jarvise_assist.quick_live.owner_actions import handle_owner_callback"
_LISTEN_ENTRY_IMPORT = "from jarvise_assist.quick_live.entry import handle_dryrun_callback, handle_q_bot_text"
_LISTEN_DEMO_IMPORT = "from jarvise_assist.quick_live.demo_telegram import handle_demo_callback"
_LISTEN_GATE_IMPORT = (
    "from jarvise_assist.quick_live.protect_gate import assist_mode_from_env, quick_mode_from_environment"
)
_M1A1_ENTRY_IMPORT = "from jarvise_assist.quick_live.entry import dryrun_button_visible"
_M1A1_DEMO_IMPORT = "from jarvise_assist.quick_live.demo_telegram import testnet_button_visible"
_JOBS_MONITOR_IMPORT = "from jarvise_assist.quick_live.monitor import start_quick_monitor"
_WATCHDOG_IMPORTS = (
    "from jarvise_assist.quick_live.alerts import _claim, _mark_sent, _release, alert_key",
    "from jarvise_assist.quick_live.settings_inert import inert_int, inert_text, parse_stored_inert",
    "from jarvise_assist.quick_live.armed import armed_rows, ledger_settings_from_valid_overrides",
)


def _quick_live_refs(name: str) -> int:
    """execute.py: the sweep import plus the PR-4a-3 confirm-sample import (D11)."""
    return 2 if name == "execute.py" else 1


def _assert_sample_hook(name: str, text: str) -> None:
    if name != "execute.py":
        assert "schedule_confirm_sample" not in text, name
        return
    assert _EXECUTE_SAMPLE_IMPORT in text
    assert text.count("schedule_confirm_sample(") == 1
    assert "schedule_confirm_sample(conn, intent)" in text


_REVIEW_QUICK_LIVE_ALLOWLIST: dict[str, dict[str, frozenset[str]]] = {
    "quick_review_service.py": {
        "jarvise_assist.quick_live.policy": frozenset(
            {
                "cap_u",
                "concurrency_blocks",
                "cost_margin_c",
                "day_cap_blocks_usdt",
                "group_blocks",
                "load_policy_settings",
                "validate_invariants",
            }
        ),
        "jarvise_assist.quick_live.settings_inert": frozenset({"inert_by_name", "inert_default"}),
    },
    "quick_review_ledger.py": {
        "jarvise_assist.quick_live.day_record": frozenset({"_closed_rows", "policy_slot"}),
        "jarvise_assist.quick_live.identity": frozenset({"key_fingerprint"}),
        "jarvise_assist.quick_live.ledger": frozenset(
            {
                "_episodes",
                "_fills",
                "_funding_attributions",
                "_funding_settles",
                "_plan_rows",
                "_settling",
                "build_ledger_settings",
                "day_gross_loss_usdt",
                "fee_signed",
                "load_ledger_settings",
                "net_trade_amount",
                "project",
            }
        ),
        "jarvise_assist.quick_live.policy": frozenset({"day_window"}),
    },
}
_REVIEW_BANNED_MODULES = (
    "jarvise_assist.quick_live.client",
    "jarvise_assist.quick_live.transport",
    "jarvise_assist.quick_live.adapter",
)


def _review_quick_live_imports(path: Path) -> list[tuple[str, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "jarvise_assist.quick_live" or alias.name.startswith(
                    "jarvise_assist.quick_live."
                ):
                    found.append((alias.name, "*"))
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module == "jarvise_assist.quick_live" or node.module.startswith(
                "jarvise_assist.quick_live."
            ):
                for alias in node.names:
                    found.append((node.module, alias.name))
    return found


def _assert_review_allowlist(path: Path) -> None:
    allowed = _REVIEW_QUICK_LIVE_ALLOWLIST[path.name]
    text = path.read_text(encoding="utf-8")
    assert "import quick_live" not in text, path
    assert "from jarvise_assist import quick_live" not in text, path
    assert "importlib" not in text, path
    imports = _review_quick_live_imports(path)
    assert imports, path
    for module, name in imports:
        assert name != "*", (path, module)
        assert module in allowed, (path, module, name)
        assert name in allowed[module], (path, module, name)


def test_existing_src_does_not_import_quick_live() -> None:
    root = Path(__file__).resolve().parents[2] / "src"
    allowed = root / "jarvise" / "cli.py"
    jobs = root / "jarvise" / "jobs.py"
    sweep_imports = {
        root / "jarvise_assist" / "execute.py": _EXECUTE_SWEEP_IMPORT,
        root / "jarvise_assist" / "watch.py": _WATCH_SWEEP_IMPORT,
    }
    for path in root.rglob("*.py"):
        if "quick_live" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if path == allowed:
            assert text.count("jarvise_assist.quick_live") == 1
            assert "from jarvise_assist.quick_live.cli import register_quick_account" in text
            assert "quick_live.repo" not in text
            continue
        if path == jobs:
            assert text.count("jarvise_assist.quick_live") == 1, path
            assert _JOBS_MONITOR_IMPORT in text, path
            assert text.count("start_quick_monitor()") == 1, path
            assert "quick_live.repo" not in text, path
            assert "quick_live.ledger" not in text, path
            continue
        if path == root / "jarvise_assist" / "listen.py":
            # PR-4b ``qg:`` owner-release plus PR-E3 ``qe:`` dry-run entry. Two
            # narrow imports, no repo, ledger, transport or client name, and the
            # owner-chat gate precedes both prefixes.
            assert text.count("jarvise_assist.quick_live") == 4, path
            assert _LISTEN_OWNER_IMPORT in text, path
            assert _LISTEN_ENTRY_IMPORT in text, path
            assert _LISTEN_DEMO_IMPORT in text, path
            assert _LISTEN_GATE_IMPORT in text, path
            assert text.count("handle_owner_callback(") == 1, path
            assert text.count("handle_dryrun_callback(") == 1, path
            assert text.count("handle_demo_callback(") == 1, path
            assert text.count("handle_q_bot_text(") == 1, path
            for banned in (
                "quick_live.repo",
                "quick_live.ledger",
                "quick_live.transport",
                "quick_live.client",
            ):
                assert banned not in text, path
            assert text.index('data.startswith("qg:")') > text.index("foreign_chat"), path
            assert text.index('data.startswith("qe:")') > text.index("foreign_chat"), path
            assert text.index('data.startswith("qt:")') > text.index("foreign_chat"), path
            continue
        if path == root / "jarvise_assist" / "quick_m1a1.py":
            assert text.count("jarvise_assist.quick_live") == 2, path
            assert _M1A1_ENTRY_IMPORT in text, path
            assert _M1A1_DEMO_IMPORT in text, path
            for banned in (
                "quick_live.repo",
                "quick_live.ledger",
                "quick_live.transport",
                "quick_live.client",
                "paper_sim",
            ):
                assert banned not in text, path
            continue
        if path == root / "jarvise_web" / "quick_watchdog.py":
            assert text.count("jarvise_assist.quick_live") == len(_WATCHDOG_IMPORTS), path
            for line in _WATCHDOG_IMPORTS:
                assert line in text, path
            for banned in (
                "quick_live.transport",
                "quick_live.client",
                "quick_live.ledger",
                "quick_live.execute",
                "quick_live.repo",
                "signed_read",
                "deliver_signed",
            ):
                assert banned not in text, path
            continue
        if path in sweep_imports:
            assert text.count("jarvise_assist.quick_live") == _quick_live_refs(path.name), path
            assert sweep_imports[path] in text, path
            _assert_sample_hook(path.name, text)
            assert "quick_live.repo" not in text, path
            assert "quick_live.ledger" not in text, path
            assert "import quick_live" not in text, path
            assert "parse_quick_execute_mode" not in text, path
            for item in INERT_REGISTRY:
                assert item.key not in text, (path, item.key)
                assert item.alias not in text, (path, item.alias)
            continue
        if path.name in _REVIEW_QUICK_LIVE_ALLOWLIST and path.parent.name == "jarvise_assist":
            _assert_review_allowlist(path)
            assert "parse_quick_execute_mode" not in text, path
            continue
        assert "jarvise_assist.quick_live" not in text, path
        assert "import quick_live" not in text, path
        assert "parse_quick_execute_mode" not in text, path


def test_review_import_does_not_load_trade_transport() -> None:
    import os
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[2]
    script = """
import sys
import jarvise_assist.quick_review_ledger
import jarvise_assist.quick_review_service
banned = (
    "jarvise_assist.quick_live.client",
    "jarvise_assist.quick_live.transport",
    "jarvise_assist.quick_live.adapter",
)
loaded = [name for name in banned if name in sys.modules]
trade = [
    name
    for name, module in list(sys.modules.items())
    if name.startswith("jarvise_assist.quick_live")
    and module is not None
    and (
        "BinanceTradeClient" in getattr(module, "__dict__", {})
        or "build_trade_client" in getattr(module, "__dict__", {})
    )
]
print("BANNED", loaded)
print("TRADE", trade)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src")
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        cwd=str(root),
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "BANNED []" in result.stdout
    assert "TRADE []" in result.stdout


def test_main_paths_do_not_import_quick_repo() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist"
    sweep_imports = {
        "execute.py": _EXECUTE_SWEEP_IMPORT,
        "watch.py": _WATCH_SWEEP_IMPORT,
    }
    for name in ("execute.py", "watch.py", "store.py", "quick_execute.py"):
        text = (root / name).read_text(encoding="utf-8")
        if name in sweep_imports:
            assert text.count("jarvise_assist.quick_live") == _quick_live_refs(name), name
            assert sweep_imports[name] in text, name
            _assert_sample_hook(name, text)
            assert "quick_live.repo" not in text, name
            assert "quick_live.ledger" not in text, name
        else:
            assert "quick_live" not in text, name
        assert "acquire_symbol_lease" not in text, name
    store = (root / "store.py").read_text(encoding="utf-8")
    assert "def claim_exec_intent_for_recovery(" in store
    assert "def renew_exec_recovery_lease(" in store


def _private_execute_attrs(tree: ast.AST) -> list[str]:
    """Names like ``x._sign_params`` after ``import jarvise_assist.execute as x``."""
    module_aliases: set[str] = set()
    package_aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "jarvise_assist.execute":
                    if alias.asname:
                        module_aliases.add(alias.asname)
                    else:
                        package_aliases.add("jarvise_assist")
        if isinstance(node, ast.ImportFrom) and node.module == "jarvise_assist":
            for alias in node.names:
                if alias.name == "execute":
                    module_aliases.add(alias.asname or "execute")
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not node.attr.startswith("_"):
            continue
        value = node.value
        if isinstance(value, ast.Name) and value.id in module_aliases:
            found.append(node.attr)
        if (
            isinstance(value, ast.Attribute)
            and value.attr == "execute"
            and isinstance(value.value, ast.Name)
            and value.value.id in package_aliases
        ):
            found.append(node.attr)
    return found


def test_execute_alias_private_attribute_is_caught() -> None:
    tree = ast.parse("import jarvise_assist.execute as x\nvalue = x._sign_params\n")
    assert _private_execute_attrs(tree) == ["_sign_params"]
    direct = ast.parse("import jarvise_assist.execute\nvalue = jarvise_assist.execute._request\n")
    assert _private_execute_attrs(direct) == ["_request"]


def test_quick_live_imports_no_execute_private() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"
    assert (root / "transport.py").is_file()
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "BinanceTradeClient" not in text, path
        assert "_sign_params" not in text, path
        assert "execute._" not in text, path
        assert "ลองใหม่" not in text, path
        tree = ast.parse(text)
        assert _private_execute_attrs(tree) == [], path
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.module != "jarvise_assist.execute":
                continue
            for alias in node.names:
                assert not alias.name.startswith("_"), (path, alias.name)
                assert alias.name != "BinanceTradeClient"


def test_only_probe_calls_probe_allow() -> None:
    root = Path(__file__).resolve().parents[2] / "src"
    callers: list[str] = []
    constructors: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        relative = str(path.relative_to(root))
        if "probe_allow" in text:
            callers.append(relative)
        if "BlockedWrite(probe=" in text:
            constructors.append(relative)
    assert sorted(callers) == [
        "jarvise_assist/quick_live/probe.py",
        "jarvise_assist/venue_window.py",
    ]
    assert constructors == ["jarvise_assist/venue_window.py"]
    client = (root / "jarvise_assist/quick_live/client.py").read_text(encoding="utf-8")
    assert "dispatch.allow.probe == PROBE_NAME" in client


def test_adapter_refuses_a_probe_blocked_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A probe token passed to the adapter sends nothing, including on demo."""
    install_socket_guard(monkeypatch)
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posted.append(request.url.path)
        if request.url.path == "/fapi/v1/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if request.url.path == "/fapi/v1/exchangeInfo":
            return httpx.Response(200, json=_INFO)
        return httpx.Response(200, json={})

    box = _world(tmp_path, handler, base_url=DEMO_FAPI_BASE, venue="demo")
    spec = _dispatch(box, leg="close", attempt_id="probe-adapt", client_order_id="cidprobeadapt").spec
    allow = BlockedWrite(probe=PROBE_NAME, origin="quick", venue="demo")
    with pytest.raises(QuickTransportError) as raised:
        box.adapter.set_leverage("BTCUSDT", 5, dispatch=DispatchContext(spec=spec, allow=allow))
    assert raised.value.sent is False
    assert raised.value.reason_th == ADAPTER_PROBE_REFUSED
    assert posted == []
