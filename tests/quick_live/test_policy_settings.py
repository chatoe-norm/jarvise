"""PR-7a inert kinds, bounds, and alias pins. No network."""

from __future__ import annotations

import pytest

from jarvise_assist import ASSIST_SYMBOLS
from jarvise_assist.quick_config import QUICK_CONFIG
from jarvise_assist.quick_live.policy import load_policy_settings
from jarvise_assist.quick_live.settings_inert import (
    INERT_REGISTRY,
    INVARIANT_KEYS,
    POLICY_KEYS,
    canonical_inert_text,
    default_corr_groups_text,
    default_inert_text,
    inert_by_name,
    parse_clock_text,
    parse_groups_text,
    parse_stored_inert,
)

_CALLBACK_PREFIXES = ("xr:", "xc:", "xx:", "ms:", "ey:", "ec:", "qk:", "qr:", "qc:")
_NEW_ALIASES = {
    "quick_day_loss_cap_r": "qdcapr",
    "quick_day_loss_cap_pct": "qdcapp",
    "quick_cap_tol_pct": "qcaptol",
    "quick_day_reset_time": "qdreset",
    "quick_max_consec_losses": "qstreak",
    "quick_streak_min_r": "qstrmin",
    "quick_max_concurrent": "qconc",
    "quick_corr_groups": "qgroups",
    "quick_group_same_dir_cap": "qgrpcap",
    "quick_cost_notional_per_u": "qcostu",
    "quick_funding_horizon_h": "qfundh",
    "quick_funding_est_bps_per_8h": "qfundb",
}
_DEFAULT_GROUPS = "crypto=ADAUSDT,BNBUSDT,BTCUSDT,DOGEUSDT,ETHUSDT,SOLUSDT,XRPUSDT;gold=PAXGUSDT"


def test_policy_keys_are_appended_in_order() -> None:
    keys = [entry.key for entry in INERT_REGISTRY]
    tail = (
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
    )
    # PR-4b appends its protective keys after everything above. They are pinned
    # as their own trailing block so the policy keys and the older tail keep
    # their exact relative order and position.
    protective = (
        "quick_guard_max_replace",
        "quick_reread_max",
        "quick_close_attempts",
        "quick_close_backoff_s",
        "quick_settle_alert_passes",
        "quick_settle_max_min",
        "quick_late_fill_action",
    )
    # PR-5 appends the ladder keys and the reduction allocation after the protective block.
    ladder = ("quick_tp2_r", "quick_tp_retry", "quick_reduction_alloc")
    # PR-5b appends break-even, time-stop and post-fill keys after the ladder block.
    manage = (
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
    )
    paper_gates = (
        "quick_entry_slip_pct",
        "quick_entry_slip_pct_paxg",
        "quick_liq_buffer_pct",
        "quick_bot_enabled",
    )
    soak = (
        "quick_soak_min_days",
        "quick_soak_min_trades",
    )
    assert tuple(keys[-len(soak) :]) == soak
    keys = keys[: -len(soak)]
    assert tuple(keys[-len(paper_gates) :]) == paper_gates
    keys = keys[: -len(paper_gates)]
    assert tuple(keys[-len(manage) :]) == manage
    keys = keys[: -len(manage)]
    assert tuple(keys[-len(ladder) :]) == ladder
    keys = keys[: -len(ladder)]
    assert tuple(keys[-len(protective) :]) == protective
    older = keys[: -len(protective)]
    assert older[-len(POLICY_KEYS) - len(tail) : -len(tail)] == list(POLICY_KEYS)
    assert tuple(older[-len(tail) :]) == tail
    assert INVARIANT_KEYS == (
        "quick_day_loss_cap_r",
        "quick_day_loss_cap_pct",
        "quick_cap_tol_pct",
        "quick_max_concurrent",
        "quick_cost_notional_per_u",
        "quick_funding_horizon_h",
        "quick_funding_est_bps_per_8h",
    )


def test_new_aliases_do_not_collide() -> None:
    quick_names = {item.alias.lower() for item in QUICK_CONFIG}
    quick_names |= {item.key.lower() for item in QUICK_CONFIG}
    inert_aliases = [item.alias.lower() for item in INERT_REGISTRY]
    assert len(inert_aliases) == len(set(inert_aliases))
    for key, alias in _NEW_ALIASES.items():
        entry = inert_by_name(alias)
        assert entry is not None and entry.key == key
        assert inert_by_name(key) == entry
        assert alias.lower() not in quick_names
        assert key.lower() not in quick_names
        for prefix in _CALLBACK_PREFIXES:
            assert not alias.startswith(prefix)
            assert not key.startswith(prefix)


def test_default_groups_are_the_seven_symbols_and_paxg() -> None:
    assert default_corr_groups_text() == _DEFAULT_GROUPS
    parsed = parse_groups_text(_DEFAULT_GROUPS)
    groups = dict(parsed)
    assert set(groups["crypto"]) == set(ASSIST_SYMBOLS)
    assert groups["gold"] == ("PAXGUSDT",)
    assert groups["crypto"] == tuple(sorted(groups["crypto"]))
    assert default_inert_text("quick_corr_groups") == _DEFAULT_GROUPS
    assert default_inert_text("quick_day_loss_cap_pct") == "1"
    assert default_inert_text("quick_day_reset_time") == "00:00"


def test_watchdog_scope_is_armed_or_always() -> None:
    entry = inert_by_name("quick_watchdog_scope")
    assert entry is not None
    assert entry.kind == "enum"
    assert entry.default == "armed"
    assert entry.choices == ("armed", "always")
    assert canonical_inert_text("quick_watchdog_scope", "armed") == "armed"
    assert canonical_inert_text("quick_watchdog_scope", "always") == "always"
    with pytest.raises(ValueError):
        canonical_inert_text("quick_watchdog_scope", "off")
    with pytest.raises(ValueError):
        canonical_inert_text("quick_watchdog_scope", "ARMED")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("quick_max_consec_losses", -1),
        ("quick_max_consec_losses", 21),
        ("quick_max_consec_losses", "x"),
        ("quick_max_consec_losses", True),
        ("quick_max_concurrent", 0),
        ("quick_max_concurrent", 6),
        ("quick_group_same_dir_cap", 0),
        ("quick_group_same_dir_cap", 4),
        ("quick_funding_horizon_h", -1),
        ("quick_funding_horizon_h", 25),
        ("quick_day_loss_cap_r", "11"),
        ("quick_day_loss_cap_r", "x"),
        ("quick_day_loss_cap_r", "-1"),
        ("quick_day_loss_cap_pct", "11"),
        ("quick_day_loss_cap_pct", "nope"),
        ("quick_cap_tol_pct", "10.1"),
        ("quick_cap_tol_pct", "1e1"),
        ("quick_streak_min_r", "1.1"),
        ("quick_streak_min_r", "x"),
        ("quick_cost_notional_per_u", "0"),
        ("quick_cost_notional_per_u", "101"),
        ("quick_funding_est_bps_per_8h", "51"),
        ("quick_funding_est_bps_per_8h", "x"),
        ("quick_day_reset_time", "24:00"),
        ("quick_day_reset_time", "23:60"),
        ("quick_day_reset_time", "7:30"),
        ("quick_day_reset_time", ""),
        ("quick_day_reset_time", "00:00:00"),
        ("quick_day_reset_time", " 00:00"),
        ("quick_corr_groups", ""),
        ("quick_corr_groups", "crypto=btcusdt"),
        ("quick_corr_groups", "Crypto=BTCUSDT"),
        ("quick_corr_groups", "crypto=BTCUSDT,BTCUSDT"),
        ("quick_corr_groups", "crypto=BTCUSDT;gold=BTCUSDT"),
        ("quick_corr_groups", "crypto="),
        ("quick_corr_groups", "crypto=BTCUSDT;"),
        ("quick_corr_groups", "crypto=BTCUSDT;;gold=PAXGUSDT"),
        ("quick_corr_groups", "crypto = BTCUSDT"),
    ],
)
def test_new_keys_reject_out_of_range_and_garbage(key: str, value: object) -> None:
    with pytest.raises(ValueError):
        canonical_inert_text(key, value)


@pytest.mark.parametrize(
    ("key", "value", "stored"),
    [
        ("quick_day_loss_cap_r", "0", "0"),
        ("quick_day_loss_cap_r", "10", "10"),
        ("quick_day_loss_cap_pct", "1.0", "1"),
        ("quick_day_loss_cap_pct", "0", "0"),
        ("quick_cap_tol_pct", "0", "0"),
        ("quick_cap_tol_pct", "10", "10"),
        ("quick_streak_min_r", "0", "0"),
        ("quick_streak_min_r", "1", "1"),
        ("quick_cost_notional_per_u", "1", "1"),
        ("quick_cost_notional_per_u", "100", "100"),
        ("quick_funding_est_bps_per_8h", "0", "0"),
        ("quick_funding_est_bps_per_8h", "50", "50"),
        ("quick_max_consec_losses", 0, "0"),
        ("quick_max_consec_losses", 20, "20"),
        ("quick_max_concurrent", 1, "1"),
        ("quick_max_concurrent", 5, "5"),
        ("quick_group_same_dir_cap", 1, "1"),
        ("quick_group_same_dir_cap", 3, "3"),
        ("quick_funding_horizon_h", 0, "0"),
        ("quick_funding_horizon_h", 24, "24"),
        ("quick_day_reset_time", "00:00", "00:00"),
        ("quick_day_reset_time", "23:59", "23:59"),
        ("quick_day_reset_time", "07:30", "07:30"),
    ],
)
def test_new_keys_accept_the_bounds(key: str, value: object, stored: str) -> None:
    assert canonical_inert_text(key, value) == stored
    assert parse_stored_inert(key, stored) is not None


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("00:00", "00:00"),
        ("23:59", "23:59"),
        ("07:30", "07:30"),
    ],
)
def test_clock_accepts_canonical_edges(raw: str, canonical: str) -> None:
    assert parse_clock_text(raw) == canonical
    assert parse_stored_inert("quick_day_reset_time", raw) == canonical


@pytest.mark.parametrize(
    "raw",
    ["24:00", "23:60", "7:30", "", "00:00:00", "0000", " 00:00", "00:00 ", "-1:00"],
)
def test_clock_rejects_edges(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_clock_text(raw)
    with pytest.raises(ValueError):
        parse_stored_inert("quick_day_reset_time", raw)


def test_groups_canonical_sorts_names_and_symbols() -> None:
    raw = "gold=PAXGUSDT;crypto=ETHUSDT,BTCUSDT"
    assert canonical_inert_text("quick_corr_groups", raw) == "crypto=BTCUSDT,ETHUSDT;gold=PAXGUSDT"
    assert parse_stored_inert("quick_corr_groups", raw) == parse_groups_text(
        "crypto=BTCUSDT,ETHUSDT;gold=PAXGUSDT"
    )


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "crypto=btcusdt",
        "Crypto=BTCUSDT",
        "crypto=BTCUSDT,BTCUSDT",
        "crypto=BTCUSDT;gold=BTCUSDT",
        "crypto=",
        "crypto=BTCUSDT;",
        ";crypto=BTCUSDT",
        "crypto=BTCUSDT;;gold=PAXGUSDT",
        "crypto=BTCUSDT,ETHUSDT,",
        "crypto=BTCUSD",
        "crypto-gold=BTCUSDT",
        "crypto=BTCUSDT;crypto=ETHUSDT",
        "crypto=BTCUSDT gold=ETHUSDT",
    ],
)
def test_groups_reject_edges(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_groups_text(raw)
    with pytest.raises(ValueError):
        parse_stored_inert("quick_corr_groups", raw)


@pytest.mark.parametrize(
    "overrides",
    [
        {"quick_day_reset_time": "7:30"},
        {"quick_corr_groups": "crypto=btcusdt"},
        {"quick_day_loss_cap_r": "nope"},
        {"quick_max_concurrent": "0"},
        {"qdcapr": "2"},
    ],
)
def test_garbled_override_does_not_fall_back_to_the_default(overrides: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        load_policy_settings(overrides)


def test_single_group_is_enough() -> None:
    assert parse_groups_text("gold=PAXGUSDT") == (("gold", ("PAXGUSDT",)),)
