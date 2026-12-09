"""Codex round-6 regressions: priceProtect and context-independent quantities."""

from __future__ import annotations

import json
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _build, _config, _position, _settings, _stop
from tests.jarvise_trader_s2b.test_account_snapshot_r4 import _algo, _entry

from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    SnapshotNumberError,
    _cmp,
    _exact_sub,
    _exact_sum,
    load_account_context,
    write_account_snapshot,
)

_ABSENT = object()
_HUGE = "100000000.000000001"
_SCALE_8 = "10000000000000000.20000001"


def _sided(
    source: str,
    raw: object,
    **overrides: object,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    if source == "regular":
        row = _stop(**overrides)
        orders: list[dict[str, object]] = [row]
        algo: list[dict[str, object]] = []
    else:
        row = _algo(**overrides)
        orders = []
        algo = [row]
    if raw is not _ABSENT:
        row["priceProtect"] = raw
    return orders, algo


def _flow(tmp_path: Path, name: str, **overrides: object) -> tuple[dict[str, object], object, object]:
    built = _build(**overrides)
    document = built.document
    assert isinstance(document, dict)
    folder = tmp_path / name
    folder.mkdir()
    write_account_snapshot(built, folder)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    verdict = assess_account(loaded.context, _settings(), NOW)
    return document, loaded.context, verdict


def _position_row(document: dict[str, object]) -> dict[str, object]:
    position = document["positions"][0]
    assert isinstance(position, dict)
    return position


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize(
    "raw",
    [pytest.param(_ABSENT, id="absent"), False, "false", "FALSE"],
)
def test_r6_h1_unprotected_stop_still_covers(tmp_path: Path, source: str, raw: object) -> None:
    orders, algo = _sided(source, raw, orderId=96101, algoId=96102)
    document, context, verdict = _flow(
        tmp_path,
        "cover",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert document["complete"] is True
    assert position["stop"] is not None
    assert position["stop_qty"] == "0.01"
    assert context.positions[0].stop_covered is True
    assert verdict.sizeable is True
    assert verdict.reason == "ok"
    assert "priceProtect" not in json.dumps(document)


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize("raw", [True, "true", "TRUE", "True"])
def test_r6_h1_price_protected_stop_is_unknown(tmp_path: Path, source: str, raw: object) -> None:
    orders, algo = _sided(source, raw, orderId=96111, algoId=96112)
    document, context, verdict = _flow(
        tmp_path,
        "protected",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert document["complete"] is False
    assert document["pending_orders"] == []
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert context.positions[0].stop is None
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    assert "priceProtect" not in json.dumps(document)


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize(
    "raw",
    ["", "   ", None, 0, 1, 1.5, "no", "False", " TRUE "],
)
def test_r6_h1_malformed_price_protect_is_unknown(tmp_path: Path, source: str, raw: object) -> None:
    orders, algo = _sided(source, raw, orderId=96121, algoId=96122)
    document, context, verdict = _flow(
        tmp_path,
        "malformed",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert document["pending_orders"] == []
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("source", ["regular", "algo"])
def test_r6_h1_price_protect_mismatch_is_a_conflict(tmp_path: Path, source: str) -> None:
    if source == "regular":
        orders = [
            _stop(orderId=96131, priceProtect=False),
            _stop(orderId=96131, priceProtect=True),
        ]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [
            _algo(algoId=96132, priceProtect="false"),
            _algo(algoId=96132, priceProtect="true"),
        ]
    document, context, verdict = _flow(
        tmp_path,
        "conflict",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert "conflicting_order" in document["incomplete_reasons"]
    assert "unknown_order_shape" not in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize(
    ("left", "right"),
    [(False, "false"), ("false", "FALSE"), (_ABSENT, False)],
)
def test_r6_h1_same_unprotected_value_is_not_a_conflict(
    tmp_path: Path,
    left: object,
    right: object,
) -> None:
    first = _stop(orderId=96141)
    second = _stop(orderId=96141)
    if left is not _ABSENT:
        first["priceProtect"] = left
    if right is not _ABSENT:
        second["priceProtect"] = right
    document, _context, verdict = _flow(
        tmp_path,
        "same",
        open_order_rows=[first, second],
        algo_order_rows=[],
    )
    position = _position_row(document)
    assert position["stop_qty"] == "0.01"
    assert "conflicting_order" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r6_h1_matching_true_strings_stay_unknown(tmp_path: Path) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "both-on",
        open_order_rows=[
            _stop(orderId=96151, priceProtect=True),
            _stop(orderId=96151, priceProtect="TRUE"),
        ],
        algo_order_rows=[],
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert "conflicting_order" not in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("source", ["regular", "algo"])
def test_r6_h1_protected_row_clears_a_valid_stop(tmp_path: Path, source: str) -> None:
    if source == "regular":
        orders = [
            _stop(orderId=96161, priceProtect=False, origQty="0.01"),
            _stop(orderId=96162, priceProtect=True, origQty="0.01"),
        ]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [
            _algo(algoId=96163, priceProtect="FALSE", quantity="0.01"),
            _algo(algoId=96164, priceProtect="true", quantity="0.01"),
        ]
    document, context, verdict = _flow(
        tmp_path,
        "cleared",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_partial_stop_is_not_full_cover(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        document, context, verdict = _flow(
            tmp_path,
            "partial",
            position_rows=[_position(positionAmt="0.0144")],
            open_order_rows=[_stop(origQty="0.014", orderId=97001)],
            algo_order_rows=[],
        )
        position = _position_row(document)
        assert position["qty"] == "0.0144"
        assert position["stop_qty"] == "0.014"
        assert context.positions[0].stop_covered is False
        assert verdict.sizeable is False
        assert verdict.reason == "incomplete"
        stored = (tmp_path / "partial" / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8")
        assert '"qty":"0.0144"' in stored


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_exact_cover_stays_exact(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        document, context, verdict = _flow(
            tmp_path,
            "exact",
            position_rows=[_position(positionAmt="0.0144")],
            open_order_rows=[_stop(origQty="0.0144", orderId=97011)],
            algo_order_rows=[],
        )
        position = _position_row(document)
        assert position["qty"] == "0.0144"
        assert position["stop_qty"] == "0.0144"
        assert context.positions[0].stop_covered is True
        assert verdict.sizeable is True
        assert verdict.reason == "ok"


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_negative_position_keeps_exact_quantity(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        document, context, verdict = _flow(
            tmp_path,
            "short",
            position_rows=[_position(positionAmt="-0.0144", markPrice="40000", liquidationPrice="60000")],
            open_order_rows=[_stop(side="BUY", origQty="0.0144", orderId=97021)],
            algo_order_rows=[],
        )
        position = _position_row(document)
        assert position["qty"] == "0.0144"
        assert position["side"] == "short"
        assert position["stop_qty"] == "0.0144"
        assert context.positions[0].stop_covered is True
        assert verdict.sizeable is True


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_partial_fill_subtraction_stays_exact(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        covered, covered_context, covered_verdict = _flow(
            tmp_path,
            "fill-cover",
            position_rows=[_position(positionAmt="1.0004")],
            open_order_rows=[
                _stop(
                    status="PARTIALLY_FILLED",
                    origQty="1.0005",
                    executedQty="0.0001",
                    orderId=97031,
                )
            ],
            algo_order_rows=[],
        )
        short, short_context, short_verdict = _flow(
            tmp_path,
            "fill-short",
            position_rows=[_position(positionAmt="1.0004")],
            open_order_rows=[
                _stop(
                    status="PARTIALLY_FILLED",
                    origQty="1.0004",
                    executedQty="0.0001",
                    orderId=97032,
                )
            ],
            algo_order_rows=[],
        )
        assert _position_row(covered)["qty"] == "1.0004"
        assert _position_row(covered)["stop_qty"] == "1.0004"
        assert covered_context.positions[0].stop_covered is True
        assert covered_verdict.sizeable is True
        assert _position_row(short)["qty"] == "1.0004"
        assert _position_row(short)["stop_qty"] == "1.0003"
        assert short_context.positions[0].stop_covered is False
        assert short_verdict.sizeable is False


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_multi_stop_sum_stays_exact(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        covered, covered_context, covered_verdict = _flow(
            tmp_path,
            "sum-cover",
            position_rows=[_position(positionAmt="1.0004")],
            open_order_rows=[
                _stop(origQty="0.5002", stopPrice="49000", orderId=97041),
                _stop(origQty="0.5002", stopPrice="47000", orderId=97042),
            ],
            algo_order_rows=[],
        )
        short, short_context, short_verdict = _flow(
            tmp_path,
            "sum-short",
            position_rows=[_position(positionAmt="1.0004")],
            open_order_rows=[
                _stop(origQty="0.5001", stopPrice="49000", orderId=97043),
                _stop(origQty="0.5002", stopPrice="47000", orderId=97044),
            ],
            algo_order_rows=[],
        )
        assert _position_row(covered)["qty"] == "1.0004"
        assert _position_row(covered)["stop"] == "49000"
        assert _position_row(covered)["stop_qty"] == "0.5002"
        assert "stop_partial_qty" in covered["incomplete_reasons"]
        assert covered_context.positions[0].stop_covered is False
        assert covered_verdict.sizeable is False
        assert _position_row(short)["qty"] == "1.0004"
        assert _position_row(short)["stop"] == "49000"
        assert _position_row(short)["stop_qty"] == "0.5001"
        assert short_context.positions[0].stop_covered is False
        assert short_verdict.sizeable is False


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_stop_distance_stays_exact(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        document, _context, _verdict = _flow(
            tmp_path,
            "distance",
            position_rows=[_position(positionAmt="1", entryPrice="100")],
            open_order_rows=[
                _stop(origQty="1", stopPrice="999.5", orderId=97051),
                _stop(origQty="1", stopPrice="1000.4", orderId=97052),
            ],
            algo_order_rows=[],
        )
        position = _position_row(document)
        assert position["stop"] == "1000.4"
        assert position["stop_qty"] == "1"


@pytest.mark.parametrize("prec", [2, 3])
def test_r6_m2_reserved_margin_unchanged(tmp_path: Path, prec: int) -> None:
    with localcontext() as ctx:
        ctx.prec = prec
        huge, huge_context, _huge_verdict = _flow(
            tmp_path,
            "huge",
            position_rows=[],
            open_order_rows=[_entry(price=_HUGE, origQty=_HUGE, orderId=97061)],
            algo_order_rows=[],
            symbol_config_rows=[_config(leverage="1")],
        )
        small, small_context, _small_verdict = _flow(
            tmp_path,
            "small",
            position_rows=[],
            open_order_rows=[_entry(price="50000", origQty="0.0144", orderId=97062)],
            algo_order_rows=[],
            symbol_config_rows=[_config(leverage="5")],
        )
        huge_pending = huge["pending_orders"][0]
        small_pending = small["pending_orders"][0]
        assert isinstance(huge_pending, dict)
        assert isinstance(small_pending, dict)
        assert huge_pending["qty"] == _HUGE
        assert huge_pending["reserved_margin_usdt"] == _SCALE_8
        assert small_pending["qty"] == "0.0144"
        assert small_pending["reserved_margin_usdt"] == "144"
        assert huge_context.pending_orders[0].reserved_margin_usdt == float(Decimal(_SCALE_8))
        assert small_context.pending_orders[0].reserved_margin_usdt == 144.0
        assert small_context.pending_orders[0].qty == float(Decimal("0.0144"))


def test_r6_m2_non_finite_arithmetic_fails_closed() -> None:
    with localcontext() as ctx:
        ctx.prec = 2
        assert _exact_sub(Decimal("0"), Decimal("0")) == 0
        assert _exact_sum(()) == 0
        assert _exact_sub(Decimal("1.0004"), Decimal("0.0001")) == Decimal("1.0003")
        assert _exact_sum((Decimal("0.5002"), Decimal("0.5002"))) == Decimal("1.0004")
        assert Decimal("-0.0144").copy_abs() == Decimal("0.0144")
        assert _cmp(Decimal("0.014"), Decimal("0.0144")) < 0
    with pytest.raises(SnapshotNumberError):
        _exact_sub(Decimal("NaN"), Decimal("1"))
    with pytest.raises(SnapshotNumberError):
        _exact_sum((Decimal("Infinity"),))
    with pytest.raises(SnapshotNumberError):
        _cmp(Decimal("NaN"), Decimal("1"))
