"""Round-8 regressions: Codex r7 H1 and M2, Claude r2 M1, L1, L2, and Nit 1."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    NOW,
    _build,
    _document,
    _issued,
    _position,
    _settings,
    _stop,
    _times,
)
from tests.jarvise_trader_s2b.test_account_snapshot_r4 import _algo
from tests.jarvise_trader_s2b.test_account_snapshot_r7 import _flow, _position_row

from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import AccountSnapshotError, load_account_context, write_account_snapshot
from jarvise_trader.account_source import AccountSnapshotBuild

_BAD_TIME_IN_FORCE = [None, [], "", "GTD", "DAY", "gtc", " GTC", 1, False]
_BAD_NUMBERS = [
    ("goodTillDate", None),
    ("goodTillDate", ""),
    ("goodTillDate", False),
    ("activatePrice", None),
    ("activatePrice", "nope"),
    ("callbackRate", False),
    ("callbackRate", []),
    ("priceRate", ""),
    ("priceRate", "0e"),
]
_ZERO_NUMBERS = [
    ("goodTillDate", 0),
    ("goodTillDate", "0"),
    ("goodTillDate", "0.00"),
    ("activatePrice", "0E-8"),
    ("callbackRate", "0.00"),
    ("priceRate", "0.00000000"),
]


def _later_orders(**overrides: object) -> dict[str, object]:
    """Flat book whose second order read is after the position read."""
    base = NOW - 300
    args: dict[str, object] = {
        "position_rows": [],
        "open_order_rows": [],
        "algo_order_rows": [],
        "open_order_rows_after": [],
        "algo_order_rows_after": [],
        "open_orders_after_ms": NOW - 50,
        "algo_orders_after_ms": NOW - 50,
        "fetched_at_ms": _times(
            balance=base,
            open_orders=base,
            algo_orders=base,
            positions=base + 150,
            symbol_config=base,
        ),
    }
    args.update(overrides)
    return args


def _orders(source: str, **fields: object) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    if source == "regular":
        return [_stop(orderId=98101, **fields)], []
    return [], [_algo(algoId=98102, **fields)]


@pytest.mark.parametrize(("first", "second"), [("CANCELED", "NEW"), ("NEW", "CANCELED")])
def test_r8_h1_second_read_status_conflict_is_not_sizeable(tmp_path: Path, first: str, second: str) -> None:
    rows = [
        _stop(orderId=98001, status=status, origQty="0.01", executedQty="0") for status in (first, second)
    ]
    document, context, verdict = _flow(
        tmp_path,
        "status-conflict",
        **_later_orders(open_order_rows_after=rows),
    )
    assert "conflicting_order" in document["incomplete_reasons"]
    assert context.complete is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("read", ["first", "second"])
def test_r8_h1_terminal_alias_conflict_is_not_sizeable(tmp_path: Path, read: str) -> None:
    row = _stop(orderId=98011, status="CANCELED", orderType="LIMIT")
    if read == "first":
        args: dict[str, object] = {"position_rows": [], "open_order_rows": [row], "algo_order_rows": []}
    else:
        args = _later_orders(open_order_rows_after=[row])
    document, context, verdict = _flow(tmp_path, "alias", **args)
    assert "conflicting_alias" in document["incomplete_reasons"]
    assert context.complete is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r8_h1_terminal_price_protect_in_the_second_read_is_not_sizeable(tmp_path: Path) -> None:
    row = _stop(orderId=98021, status="CANCELED", priceProtect=True)
    document, context, verdict = _flow(
        tmp_path,
        "protect",
        **_later_orders(open_order_rows_after=[row]),
    )
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.complete is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize("value", _BAD_TIME_IN_FORCE)
def test_r8_m2_bad_time_in_force_is_not_sizeable(tmp_path: Path, source: str, value: object) -> None:
    orders, algo = _orders(source, timeInForce=value)
    document, context, verdict = _flow(
        tmp_path,
        "tif",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize("value", ["GTC", "IOC", "FOK", "GTX"])
def test_r8_m2_supported_time_in_force_stays_sizeable(tmp_path: Path, source: str, value: str) -> None:
    orders, algo = _orders(source, timeInForce=value)
    document, _context, verdict = _flow(
        tmp_path,
        "tif-ok",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop_qty"] == "0.01"
    assert "unknown_order_shape" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize(("field", "value"), _BAD_NUMBERS)
def test_r8_m2_invalid_numeric_controls_are_not_sizeable(
    tmp_path: Path,
    source: str,
    field: str,
    value: object,
) -> None:
    orders, algo = _orders(source, **{field: value})
    document, context, verdict = _flow(
        tmp_path,
        "number",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize(("field", "value"), _ZERO_NUMBERS)
def test_r8_m2_numeric_zero_controls_still_cover(
    tmp_path: Path,
    source: str,
    field: str,
    value: object,
) -> None:
    orders, algo = _orders(source, **{field: value})
    document, _context, verdict = _flow(
        tmp_path,
        "zero",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop_qty"] == "0.01"
    assert "unknown_order_shape" not in document["incomplete_reasons"]
    assert verdict.sizeable is True


@pytest.mark.parametrize("source", ["regular", "algo"])
def test_r8_m2_negative_trigger_is_not_sizeable(tmp_path: Path, source: str) -> None:
    if source == "regular":
        orders, algo = _orders(source, stopPrice="-1")
    else:
        orders, algo = _orders(source, triggerPrice="-1")
    document, _context, verdict = _flow(
        tmp_path,
        "negative-trigger",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop"] is None
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r8_m2_zero_trigger_aliases_are_not_a_price(tmp_path: Path) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "zero-trigger",
        open_order_rows=[_stop(orderId=98121, stopPrice="0", triggerPrice="0E-8")],
        algo_order_rows=[],
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_stop_trigger" in document["incomplete_reasons"]
    assert "unknown_order_shape" not in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r8_m2_negative_limit_price_is_not_sizeable(tmp_path: Path) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "negative-price",
        position_rows=[],
        open_order_rows=[
            _stop(
                orderId=98111,
                type="LIMIT",
                side="BUY",
                reduceOnly="false",
                price="-1",
                origQty="1",
                executedQty="0",
            )
        ],
        algo_order_rows=[],
    )
    assert document["pending_orders"] == []
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert verdict.sizeable is False


@pytest.mark.parametrize("raw", ["0.00", "0E-8"])
def test_r8_m2_zero_liquidation_price_publishes(tmp_path: Path, raw: str) -> None:
    document, context, verdict = _flow(
        tmp_path,
        "liquidation",
        position_rows=[_position(liquidationPrice=raw)],
    )
    assert _position_row(document)["liquidation_price"] is None
    assert context.positions[0].liquidation_price is None
    assert verdict.sizeable is False
    assert verdict.reason == "unknown_risk"


def test_r8_m2_blank_liquidation_price_publishes_nothing() -> None:
    built = _build(position_rows=[_position(liquidationPrice="")])
    assert built.document is None
    assert built.reason == "bad_position"
    built = _build(position_rows=[_position(liquidationPrice=None)])
    assert built.document is None
    assert built.reason == "bad_position"


@pytest.mark.parametrize(
    ("positions", "open_ms", "algo_ms", "sizeable"),
    [
        (NOW - 1, NOW, NOW, False),
        (NOW, NOW, NOW, False),
        (NOW, NOW - 1, NOW, False),
        (NOW - 1, NOW - 2, NOW - 2, True),
    ],
    ids=["before", "equal", "equal-to-later-order", "orders-first"],
)
def test_r8_m1_position_read_must_follow_both_order_reads(
    tmp_path: Path,
    positions: int,
    open_ms: int,
    algo_ms: int,
    sizeable: bool,
) -> None:
    """Fetch stamps are request-send times.

    With no second order read, the position request must be strictly later
    than both order requests. An equal stamp is ``order_window``.
    """
    document, context, verdict = _flow(
        tmp_path,
        "order",
        fetched_at_ms=_times(positions=positions, open_orders=open_ms, algo_orders=algo_ms),
    )
    assert context.complete is sizeable
    assert verdict.sizeable is sizeable
    if sizeable:
        assert "order_window" not in document["incomplete_reasons"]
        assert verdict.reason == "ok"
    else:
        assert "order_window" in document["incomplete_reasons"]
        assert verdict.reason == "incomplete"


def test_r8_m1_reader_recomputes_positions_before_orders(tmp_path: Path) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "recompute",
        fetched_at_ms=_times(positions=NOW - 1, open_orders=NOW, algo_orders=NOW),
    )
    assert verdict.reason == "incomplete"
    payload = json.loads(json.dumps(document))
    payload["incomplete_reasons"] = [item for item in payload["incomplete_reasons"] if item != "order_window"]
    payload["complete"] = True
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "planted"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert assess_account(loaded.context, _settings(), NOW).reason == "incomplete"


def test_r8_m1_second_read_keeps_a_strict_position_window(tmp_path: Path) -> None:
    stop = _stop(orderId=98201)
    base = NOW - 200
    document, _context, verdict = _flow(
        tmp_path,
        "strict",
        open_order_rows=[stop],
        algo_order_rows=[],
        open_order_rows_after=[stop],
        algo_order_rows_after=[],
        open_orders_after_ms=base + 100,
        algo_orders_after_ms=base + 100,
        fetched_at_ms=_times(
            balance=base + 100,
            open_orders=base,
            algo_orders=base,
            positions=base + 50,
            symbol_config=base + 100,
        ),
    )
    assert "order_window" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r8_l1_raw_dict_refused(tmp_path: Path) -> None:
    folder = tmp_path / "raw"
    folder.mkdir()
    with pytest.raises(AccountSnapshotError, match="bad_type") as caught:
        write_account_snapshot(_document(), folder)
    assert caught.value.reason == "bad_type"
    assert not (folder / ACCOUNT_SNAPSHOT_NAME).exists()


def test_r8_l1_hand_made_document_refused(tmp_path: Path) -> None:
    folder = tmp_path / "hand"
    folder.mkdir()
    forged = AccountSnapshotBuild(document=_document(), reason="ok")
    with pytest.raises(AccountSnapshotError, match="bad_type") as caught:
        write_account_snapshot(forged, folder)
    assert caught.value.reason == "bad_type"
    empty = _build(
        balance_rows=None,
        fetched_at_ms={"positions": NOW, "open_orders": NOW, "algo_orders": NOW},
    )
    assert empty.document is None
    with pytest.raises(AccountSnapshotError, match="bad_type") as missing:
        write_account_snapshot(empty, folder)
    assert missing.value.reason == "bad_type"
    assert not (folder / ACCOUNT_SNAPSHOT_NAME).exists()


@pytest.mark.parametrize("mode", [0o660, 0o670, 0o770, 0o644])
def test_r8_l2_group_write_and_loose_modes_are_rejected(tmp_path: Path, mode: int) -> None:
    folder = tmp_path / "mode"
    folder.mkdir()
    with pytest.raises(AccountSnapshotError, match="bad_mode") as caught:
        write_account_snapshot(_issued(), folder, mode=mode)
    assert caught.value.reason == "bad_mode"
    assert not (folder / ACCOUNT_SNAPSHOT_NAME).exists()


@pytest.mark.parametrize("mode", [0o600, 0o640])
def test_r8_l2_accepted_modes_are_exact(tmp_path: Path, mode: int) -> None:
    folder = tmp_path / "exact"
    folder.mkdir()
    previous = os.umask(0o777)
    try:
        path = write_account_snapshot(_issued(), folder, mode=mode)
        assert path.stat().st_mode & 0o777 == mode
    finally:
        os.umask(previous)
