"""PR-7a write-path invariant. No network."""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_config import get_quick_config
from jarvise_assist.quick_live.policy import PolicyInvalid, load_policy_settings, validate_invariants
from jarvise_assist.quick_live.repo import clear_inert_override, inert_overrides, set_inert_override
from jarvise_ingest.db import open_db

_RUNNER = CliRunner()

_NOW = 1_700_000_000_000


def _open(tmp_path: Path, *, risk: str | None = None) -> sqlite3.Connection:
    conn = open_db(tmp_path / "policy.db")
    if risk is not None:
        conn.execute("UPDATE assist_quick_settings SET risk_pct = ? WHERE id = 1", (risk,))
        conn.commit()
    return conn


def _count(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) FROM assist_quick_inert_setting").fetchone()
    assert row is not None
    return int(row[0])


def _risk_and_fee(conn: sqlite3.Connection) -> tuple[Decimal, Decimal]:
    values = get_quick_config(conn).values
    return Decimal(str(values["quick_risk_pct"])), Decimal(str(values["quick_fee_bps_per_side"]))


def test_seeded_risk_is_one_and_registry_half_passes(tmp_path: Path) -> None:
    fresh = _open(tmp_path)
    try:
        risk, fee = _risk_and_fee(fresh)
        assert risk == Decimal(1)
        assert fee == Decimal(6)
        assert validate_invariants(load_policy_settings(None), risk, fee) != ()
    finally:
        fresh.close()
    half = _open(tmp_path, risk="0.5")
    try:
        risk, fee = _risk_and_fee(half)
        assert risk == Decimal("0.5")
        assert validate_invariants(load_policy_settings(None), risk, fee) == ()
    finally:
        half.close()


def test_policy_write_refuses_a_broken_invariant_and_writes_nothing(tmp_path: Path) -> None:
    conn = _open(tmp_path, risk="0.5")
    try:
        before = _count(conn)
        with pytest.raises(ValueError, match="^policy_invalid$"):
            set_inert_override(conn, "qcaptol", "0", _NOW)
        assert _count(conn) == before
        assert "quick_cap_tol_pct" not in inert_overrides(conn)
        with pytest.raises(ValueError, match="^policy_invalid$"):
            set_inert_override(conn, "quick_cap_tol_pct", "0", _NOW, apply=False)
        assert _count(conn) == before
    finally:
        conn.close()


def test_legal_policy_write_and_clear_round_trip(tmp_path: Path) -> None:
    conn = _open(tmp_path, risk="0.5")
    try:
        preview = set_inert_override(conn, "qdreset", "07:30", _NOW, apply=False)
        assert preview.ok is True and preview.reason == "preview" and preview.value == "07:30"
        assert "quick_day_reset_time" not in inert_overrides(conn)
        stored = set_inert_override(conn, "quick_day_reset_time", "07:30", _NOW)
        assert stored.ok is True and stored.reason == "set" and stored.value == "07:30"
        assert inert_overrides(conn)["quick_day_reset_time"] == "07:30"
        cleared = clear_inert_override(conn, "qdreset", _NOW)
        assert cleared.ok is True and cleared.reason == "clear" and cleared.value == "00:00"
        assert "quick_day_reset_time" not in inert_overrides(conn)
    finally:
        conn.close()


def test_clear_that_restores_a_broken_default_is_refused(tmp_path: Path) -> None:
    conn = _open(tmp_path)
    try:
        risk, fee = _risk_and_fee(conn)
        assert validate_invariants(load_policy_settings(None), risk, fee) != ()
        stored = set_inert_override(conn, "qconc", "1", _NOW)
        assert stored.ok is True and stored.value == "1"
        assert validate_invariants(load_policy_settings(inert_overrides(conn)), risk, fee) == ()
        before = dict(inert_overrides(conn))
        with pytest.raises(ValueError, match="^policy_invalid$"):
            clear_inert_override(conn, "quick_max_concurrent", _NOW)
        assert inert_overrides(conn) == before
        with pytest.raises(ValueError, match="^policy_invalid$"):
            clear_inert_override(conn, "qconc", _NOW, apply=False)
        assert inert_overrides(conn) == before
    finally:
        conn.close()


def test_clearing_the_broken_override_is_allowed(tmp_path: Path) -> None:
    conn = _open(tmp_path, risk="0.5")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
            VALUES ('quick_cap_tol_pct', '0', 'test', 1)
            """
        )
        conn.commit()
        risk, fee = _risk_and_fee(conn)
        assert validate_invariants(load_policy_settings(inert_overrides(conn)), risk, fee) == ("cap_margin",)
        cleared = clear_inert_override(conn, "qcaptol", _NOW)
        assert cleared.ok is True and cleared.value == "2"
        assert "quick_cap_tol_pct" not in inert_overrides(conn)
        assert validate_invariants(load_policy_settings(None), risk, fee) == ()
    finally:
        conn.close()


def test_non_invariant_keys_still_write_when_the_defaults_fail(tmp_path: Path) -> None:
    conn = _open(tmp_path)
    try:
        risk, fee = _risk_and_fee(conn)
        assert validate_invariants(load_policy_settings(None), risk, fee) != ()
        stored = set_inert_override(conn, "quick_db_busy_ms", 4000, _NOW)
        assert stored == stored.__class__(True, "set", "quick_db_busy_ms", "4000")
        assert inert_overrides(conn)["quick_db_busy_ms"] == "4000"
        reset = set_inert_override(conn, "qdreset", "07:30", _NOW)
        assert reset.ok is True and reset.reason == "set" and reset.value == "07:30"
        groups = set_inert_override(conn, "qgroups", "crypto=BTCUSDT;gold=PAXGUSDT", _NOW)
        assert groups.ok is True and groups.value == "crypto=BTCUSDT;gold=PAXGUSDT"
        streak = set_inert_override(conn, "qstreak", "4", _NOW)
        assert streak.ok is True and streak.value == "4"
        group_cap = set_inert_override(conn, "qgrpcap", "2", _NOW)
        assert group_cap.ok is True and group_cap.value == "2"
        assert inert_overrides(conn)["quick_day_reset_time"] == "07:30"
        assert inert_overrides(conn)["quick_corr_groups"] == "crypto=BTCUSDT;gold=PAXGUSDT"
        with pytest.raises(PolicyInvalid, match="^policy_invalid$") as caught:
            set_inert_override(conn, "qcaptol", "2", _NOW)
        assert str(caught.value) == "policy_invalid"
        assert caught.value.reasons == ("cap_below_concurrent", "cap_margin")
        assert caught.value.risk_pct == risk
        assert caught.value.fee_bps_per_side == fee
        assert "quick_cap_tol_pct" not in inert_overrides(conn)
        cleared = clear_inert_override(conn, "dbbusy", _NOW)
        assert cleared.ok is True and cleared.value == "3000"
        assert "quick_db_busy_ms" not in inert_overrides(conn)
        cleared_reset = clear_inert_override(conn, "qdreset", _NOW)
        assert cleared_reset.ok is True and cleared_reset.value == "00:00"
    finally:
        conn.close()


def test_setting_command_adds_policy_invalid_detail(tmp_path: Path) -> None:
    db = tmp_path / "cli.db"
    open_db(db).close()
    refused = _RUNNER.invoke(
        app,
        ["assist", "quick-account", "setting", "set", "qcaptol", "2", "--yes", "--db", str(db)],
    )
    assert refused.exit_code == 2
    payload = json.loads(refused.stdout)
    assert payload["ok"] is False
    assert payload["reason"] == "policy_invalid"
    assert payload["detail"] == ["cap_below_concurrent", "cap_margin"]
    assert payload["risk_pct"] == "1"
    assert payload["fee_bps_per_side"] == "6"
    bounds = _RUNNER.invoke(
        app,
        ["assist", "quick-account", "setting", "set", "qdcapr", "11", "--yes", "--db", str(db)],
    )
    assert bounds.exit_code == 2
    assert json.loads(bounds.stdout) == {"ok": False, "reason": "quick_day_loss_cap_r"}
    conn = open_db(db)
    try:
        assert "quick_cap_tol_pct" not in inert_overrides(conn)
        assert "quick_day_loss_cap_r" not in inert_overrides(conn)
    finally:
        conn.close()


def test_seed_risk_refuses_a_higher_r_leg_and_accepts_percent_leg_two(tmp_path: Path) -> None:
    conn = _open(tmp_path)
    try:
        risk, fee = _risk_and_fee(conn)
        assert risk == Decimal(1)
        assert fee == Decimal(6)
        raised_r = load_policy_settings({"quick_day_loss_cap_r": "10"})
        assert validate_invariants(raised_r, risk, fee) != ()
        with pytest.raises(PolicyInvalid, match="^policy_invalid$"):
            set_inert_override(conn, "quick_day_loss_cap_r", "10", _NOW)
        assert "quick_day_loss_cap_r" not in inert_overrides(conn)
        stored = set_inert_override(conn, "quick_day_loss_cap_pct", "2", _NOW)
        assert stored.ok is True and stored.reason == "set"
        merged = load_policy_settings(inert_overrides(conn))
        assert validate_invariants(merged, risk, fee) == ()
        assert merged.day_loss_cap_pct == Decimal(2)
    finally:
        conn.close()


def test_bounds_still_fail_as_the_key_before_the_invariant(tmp_path: Path) -> None:
    conn = _open(tmp_path, risk="0.5")
    try:
        with pytest.raises(ValueError, match="^quick_day_loss_cap_r$"):
            set_inert_override(conn, "qdcapr", "11", _NOW)
        assert "quick_day_loss_cap_r" not in inert_overrides(conn)
    finally:
        conn.close()
