"""Codex round-5 regressions: strict execution quantities and exact margin text."""

from __future__ import annotations

import math
from decimal import Decimal, getcontext, localcontext
from fractions import Fraction
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _build,
    _config,
    _position,
    _settings,
    _stop,
)
from tests.jarvise_trader_s2b.test_account_snapshot_r4 import _algo, _entry

from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    _reserved_margin,
    bind_snapshot_limits,
    load_account_context,
    write_account_snapshot,
)
from jarvise_trader.catalog import settings_catalog

_HUGE = "100000000.000000001"
_SCALE_18 = "10000000000000000.200000000000000001"
_SCALE_8 = "10000000000000000.20000001"
_ROUNDED_DOWN = Decimal("10000000000000000.2")


def _ceiling(qty: str, entry: str, leverage: int, scale: int) -> Fraction:
    exact = Fraction(Decimal(qty)) * Fraction(Decimal(entry)) / leverage
    return Fraction(math.ceil(exact * (10**scale)), 10**scale)


def _rows(shape: str, executed: object, cum: object = ...) -> tuple[list[dict[str, object]], ...]:
    if shape == "regular_stop":
        row = _stop(executedQty=executed, orderId=95001)
        if cum is not ...:
            row["cumQty"] = cum
        return ([_position()], [row], [])
    if shape == "algo_close":
        row = _algo(closePosition=True, reduceOnly=False, executedQty=executed, algoId=95002)
        if cum is not ...:
            row["cumQty"] = cum
        return ([_position()], [], [row])
    row = _entry(executedQty=executed, orderId=95003)
    if cum is not ...:
        row["cumQty"] = cum
    return ([], [row], [])


def _publish(tmp_path: Path, name: str, built: object) -> tuple[dict[str, object], object]:
    document = getattr(built, "document", None)
    assert isinstance(document, dict)
    folder = tmp_path / name
    folder.mkdir()
    write_account_snapshot(document, folder)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    verdict = assess_account(loaded.context, _settings(), NOW)
    return document, verdict


@pytest.mark.parametrize("shape", ["regular_stop", "algo_close", "limit"])
@pytest.mark.parametrize(
    "raw",
    ["", "   ", None, True, False],
    ids=["blank", "whitespace", "none", "true", "false"],
)
def test_r5_h1_present_bad_execution_is_unknown(tmp_path: Path, shape: str, raw: object) -> None:
    positions, orders, algo = _rows(shape, raw)
    built = _build(position_rows=positions, open_order_rows=orders, algo_order_rows=algo)
    document, verdict = _publish(tmp_path, "bad", built)
    assert document["complete"] is False
    assert document["pending_orders"] == []
    assert "unknown_order_qty" in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    if shape == "limit":
        assert document["positions"] == []
        return
    position = document["positions"][0]
    assert isinstance(position, dict)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False


@pytest.mark.parametrize("shape", ["regular_stop", "algo_close", "limit"])
@pytest.mark.parametrize(
    ("executed", "cum"),
    [("", "0"), ("0", "   "), (None, "0"), ("0", False)],
    ids=["blank-and-zero", "zero-and-whitespace", "none-and-zero", "zero-and-false"],
)
def test_r5_h1_both_execution_fields_must_parse_and_agree(
    tmp_path: Path,
    shape: str,
    executed: object,
    cum: object,
) -> None:
    positions, orders, algo = _rows(shape, executed, cum)
    built = _build(position_rows=positions, open_order_rows=orders, algo_order_rows=algo)
    document, verdict = _publish(tmp_path, "pair", built)
    assert "unknown_order_qty" in document["incomplete_reasons"]
    assert document["pending_orders"] == []
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r5_h1_absent_executed_on_algo_new_still_covers(tmp_path: Path) -> None:
    row = _algo()
    assert "executedQty" not in row
    assert "cumQty" not in row
    built = _build(open_order_rows=[], algo_order_rows=[row])
    document, verdict = _publish(tmp_path, "absent-algo", built)
    assert document["complete"] is True
    position = document["positions"][0]
    assert isinstance(position, dict)
    assert position["stop"] == "48000"
    assert position["stop_qty"] == "0.01"
    assert position["close_position"] is False
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r5_h1_absent_executed_on_regular_stop_is_unknown(tmp_path: Path) -> None:
    row = _stop(orderId=95011)
    row.pop("executedQty")
    assert "executedQty" not in row
    assert "cumQty" not in row
    built = _build(open_order_rows=[row], algo_order_rows=[])
    document, verdict = _publish(tmp_path, "absent-regular", built)
    position = document["positions"][0]
    assert isinstance(position, dict)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert "unknown_order_qty" in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def _margin_text(scale: int) -> str:
    return _SCALE_18 if scale == 18 else _SCALE_8


def _assert_exact_margin(got: Decimal, scale: int) -> None:
    exact = Fraction(Decimal(_HUGE)) * Fraction(Decimal(_HUGE))
    ceiling = _ceiling(_HUGE, _HUGE, 1, scale)
    assert format(got, "f") == _margin_text(scale)
    assert Fraction(got) == ceiling
    assert Fraction(got) >= exact
    assert got > _ROUNDED_DOWN


def test_r5_l2_scale_18_matches_fraction_ceiling(tmp_path: Path) -> None:
    settings = _settings(ACCOUNT_SNAPSHOT_MARGIN_SCALE=18)
    with bind_snapshot_limits(settings):
        got = _reserved_margin(Decimal(_HUGE), Decimal(_HUGE), 1)
    _assert_exact_margin(got, 18)
    built = _build(
        position_rows=[],
        open_order_rows=[_entry(price=_HUGE, origQty=_HUGE, orderId=95021)],
        algo_order_rows=[],
        symbol_config_rows=[_config(leverage="1")],
        settings=settings,
    )
    assert built.document is not None
    pending = built.document["pending_orders"][0]
    assert isinstance(pending, dict)
    assert pending["reserved_margin_usdt"] == _SCALE_18
    folder = tmp_path / "scale18"
    folder.mkdir()
    write_account_snapshot(built.document, folder, settings=settings)
    stored = (folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8")
    assert _SCALE_18 in stored
    loaded = load_account_context(folder, settings, NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"
    assert loaded.context.pending_orders[0].reserved_margin_usdt == float(Decimal(_SCALE_18))


def _publish_margin(tmp_path: Path, name: str, scale_text: str, settings: object) -> None:
    built = _build(
        position_rows=[],
        open_order_rows=[_entry(price=_HUGE, origQty=_HUGE, orderId=95030)],
        algo_order_rows=[],
        symbol_config_rows=[_config(leverage="1")],
        settings=settings,  # type: ignore[arg-type]
    )
    assert built.document is not None
    pending = built.document["pending_orders"][0]
    assert isinstance(pending, dict)
    assert pending["reserved_margin_usdt"] == scale_text
    folder = tmp_path / name
    folder.mkdir()
    write_account_snapshot(built.document, folder, settings=settings)  # type: ignore[arg-type]
    assert scale_text in (folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8")
    loaded = load_account_context(folder, settings, NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"
    assert loaded.context.pending_orders[0].reserved_margin_usdt == float(Decimal(scale_text))


def test_r5_l2_low_precision_and_default_scale_never_round_down(tmp_path: Path) -> None:
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_MARGIN_SCALE")
    assert spec.default == 8
    wide = _settings(ACCOUNT_SNAPSHOT_MARGIN_SCALE=18)
    narrow = _settings()
    _publish_margin(tmp_path, "scale18", _SCALE_18, wide)
    _publish_margin(tmp_path, "scale8", _SCALE_8, narrow)
    with localcontext() as ctx:
        getcontext().prec = 6
        assert ctx.prec == 6
        with bind_snapshot_limits(wide):
            at_18 = _reserved_margin(Decimal(_HUGE), Decimal(_HUGE), 1)
        with bind_snapshot_limits(narrow):
            at_8 = _reserved_margin(Decimal(_HUGE), Decimal(_HUGE), 1)
        loaded_wide = load_account_context(tmp_path / "scale18", wide, NOW)
        loaded_narrow = load_account_context(tmp_path / "scale8", narrow, NOW)
    _assert_exact_margin(at_18, 18)
    _assert_exact_margin(at_8, 8)
    assert loaded_wide.context is not None and loaded_wide.reason == "ok"
    assert loaded_narrow.context is not None and loaded_narrow.reason == "ok"
    assert loaded_wide.context.pending_orders[0].reserved_margin_usdt == float(Decimal(_SCALE_18))
    assert loaded_narrow.context.pending_orders[0].reserved_margin_usdt == float(Decimal(_SCALE_8))
