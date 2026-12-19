"""PR-5 settings must maintain the ladder ordering through either settings surface."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
from tests.quick_live.support import connect

from jarvise_assist.quick_config import get_quick_config, reset_quick_config, set_quick_config
from jarvise_assist.quick_live.repo import clear_inert_override, inert_overrides, set_inert_override
from jarvise_assist.quick_live.settings_inert import inert_default

_NOW = 1_000_000


@pytest.mark.parametrize("invalid_tp2", ["0.49", "1", "10.01"])
def test_tp2_rejects_out_of_bounds_or_at_tp1(tmp_path: Path, invalid_tp2: str) -> None:
    conn = connect(tmp_path, "ladder-settings.db")
    try:
        assert Decimal(str(inert_default("quick_tp2_r"))) == Decimal("2")
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_tp2_r", invalid_tp2, _NOW)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM assist_quick_inert_setting WHERE key='quick_tp2_r'"
            ).fetchone()[0]
            == 0
        )
    finally:
        conn.close()


def test_a_visible_tp1_change_cannot_make_an_enabled_tp2_invalid(tmp_path: Path) -> None:
    conn = connect(tmp_path, "ladder-visible-settings.db")
    try:
        with pytest.raises(ValueError):
            set_quick_config(conn, "quick_tp1_r", "2", source="cli", now_ms=_NOW)
        assert get_quick_config(conn).values["quick_tp1_r"] == Decimal("1")
        assert set_inert_override(conn, "quick_tp2_r", "0", _NOW).ok
        set_quick_config(conn, "quick_tp1_r", "2", source="cli", now_ms=_NOW)
        assert get_quick_config(conn).values["quick_tp1_r"] == Decimal("2")
        with pytest.raises(ValueError):
            set_inert_override(conn, "quick_tp2_r", "2", _NOW + 1)
        assert set_inert_override(conn, "quick_tp2_r", "2.5", _NOW + 2).ok
    finally:
        conn.close()


def test_the_tp1_side_check_matches_the_registry_and_the_tp2_rule() -> None:
    # quick_config may not import quick_live, so it repeats the default; pin both.
    from jarvise_assist.quick_config import TP2_DEFAULT_R
    from jarvise_assist.quick_live.tp_rules import PROBLEM_NOT_ABOVE_TP1, tp2_problem

    assert Decimal(str(inert_default("quick_tp2_r"))) == TP2_DEFAULT_R
    assert tp2_problem(Decimal("1"), Decimal("1")) == PROBLEM_NOT_ABOVE_TP1
    assert tp2_problem(Decimal("5"), Decimal("0")) is None


def test_an_unreadable_stored_tp2_refuses_a_tp1_write(tmp_path: Path) -> None:
    conn = connect(tmp_path, "ladder-unreadable.db")
    try:
        conn.execute(
            "INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms) "
            "VALUES ('quick_tp2_r', 'abc', 'test', 1)"
        )
        conn.commit()
        with pytest.raises(ValueError):
            set_quick_config(conn, "quick_tp1_r", "0.5", source="cli", now_ms=_NOW)
        assert get_quick_config(conn).values["quick_tp1_r"] == Decimal("1")
    finally:
        conn.close()


def test_a_tp1_reset_cannot_leave_tp2_at_or_below_it(tmp_path: Path) -> None:
    conn = connect(tmp_path, "ladder-reset.db")
    try:
        set_quick_config(conn, "quick_tp1_r", "0.5", source="cli", now_ms=_NOW)
        assert set_inert_override(conn, "quick_tp2_r", "0.8", _NOW + 1).ok
        # The TP1 default is 1R, which is not below the stored 0.8R TP2.
        with pytest.raises(ValueError):
            reset_quick_config(conn, "quick_tp1_r", source="cli", now_ms=_NOW + 2)
        with pytest.raises(ValueError):
            reset_quick_config(conn, "all", source="cli", now_ms=_NOW + 3)
        assert get_quick_config(conn).values["quick_tp1_r"] == Decimal("0.5")
        assert inert_overrides(conn)["quick_tp2_r"] == "0.8"
    finally:
        conn.close()


def test_clearing_tp2_back_to_its_default_is_checked_against_tp1(tmp_path: Path) -> None:
    conn = connect(tmp_path, "ladder-clear.db")
    try:
        assert set_inert_override(conn, "quick_tp2_r", "3", _NOW).ok
        set_quick_config(conn, "quick_tp1_r", "2.5", source="cli", now_ms=_NOW + 1)
        # The TP2 default (2R) would sit below TP1 2.5R: refused, nothing written.
        with pytest.raises(ValueError):
            clear_inert_override(conn, "quick_tp2_r", _NOW + 2)
        assert inert_overrides(conn)["quick_tp2_r"] == "3"
        # Turning TP2 off is always allowed.
        assert set_inert_override(conn, "quick_tp2_r", "0", _NOW + 3).ok
    finally:
        conn.close()
