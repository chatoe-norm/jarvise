"""Codex round-4 regressions: strict order allowlist, duplicate JSON keys, exact margin."""

from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation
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

from jarvise_trader import account_snapshot as snapshot_mod
from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    _reserved_margin,
    bind_snapshot_limits,
    load_account_context,
    write_account_snapshot,
)

_HUGE = "100000000.000000001"
_HUGE_MARGIN = "10000000000000000.20000001"


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _entry(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "type": "LIMIT",
        "side": "BUY",
        "reduceOnly": False,
        "closePosition": False,
        "price": "100",
        "origQty": "1",
        "executedQty": "0",
        "status": "NEW",
        "orderId": 93001,
    }
    row.update(overrides)
    return row


def _algo(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": True,
        "triggerPrice": "48000",
        "quantity": "0.01",
        "algoStatus": "NEW",
        "algoId": 93002,
        "algoType": "CONDITIONAL",
    }
    row.update(overrides)
    return row


def _refuse(tmp_path: Path, name: str, built: object) -> dict[str, object]:
    document = getattr(built, "document", None)
    assert isinstance(document, dict)
    assert document["complete"] is False
    assert document["pending_orders"] == []
    folder = _folder(tmp_path, name)
    write_account_snapshot(built, folder)
    loaded = load_account_context(folder, _settings(), NOW)
    verdict = assess_account(loaded.context, _settings(), NOW)
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    return document


def test_r4_h1_algo_close_all_with_executed_qty_is_unknown(tmp_path: Path) -> None:
    built = _build(
        open_order_rows=[],
        algo_order_rows=[_algo(closePosition=True, reduceOnly=False, executedQty="0.001")],
    )
    document = _refuse(tmp_path, "h1", built)
    position = document["positions"][0]
    assert isinstance(position, dict)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_order_qty" in document["incomplete_reasons"]


def test_r4_h2_triggered_entry_is_unknown(tmp_path: Path) -> None:
    clean = _build(position_rows=[], open_order_rows=[], algo_order_rows=[])
    assert clean.document is not None
    clean_dir = _folder(tmp_path, "h2-clean")
    write_account_snapshot(clean, clean_dir)
    clean_load = load_account_context(clean_dir, _settings(), NOW)
    assert assess_account(clean_load.context, _settings(), NOW).sizeable is True
    triggered = _entry(status="TRIGGERED", orderId=93011)
    built = _build(position_rows=[], open_order_rows=[triggered], algo_order_rows=[])
    document = _refuse(tmp_path, "h2", built)
    assert document["positions"] == []
    assert "unknown_order_state" in document["incomplete_reasons"]
    assert "unknown_order_qty" in document["incomplete_reasons"]


def test_r4_h3_close_position_on_a_non_stop_is_unknown(tmp_path: Path) -> None:
    cases = (
        ("limit", [_entry(closePosition=True, orderId=93021)], []),
        ("market", [_entry(type="MARKET", closePosition=True, orderId=93022)], []),
        (
            "algo-limit",
            [],
            [_algo(orderType="LIMIT", side="BUY", closePosition=True, price="10", algoId=93023)],
        ),
        (
            "algo-market",
            [],
            [_algo(orderType="MARKET", side="BUY", closePosition=True, price="10", algoId=93024)],
        ),
    )
    for name, orders, algo in cases:
        built = _build(position_rows=[], open_order_rows=orders, algo_order_rows=algo)
        document = _refuse(tmp_path, f"h3-{name}", built)
        assert "unknown_order_shape" in document["incomplete_reasons"]


def test_r4_m4_duplicate_json_keys_are_rejected(tmp_path: Path) -> None:
    samples = {
        "positions": '{"positions":[],"positions":[]}',
        "section-flag": '{"sections":{"positions":true,"positions":false}}',
        "position-field": '{"positions":[{"symbol":"BTCUSDT","symbol":"ETHUSDT"}]}',
    }
    for name, text in samples.items():
        folder = _folder(tmp_path, name)
        (folder / ACCOUNT_SNAPSHOT_NAME).write_text(text, encoding="utf-8")
        loaded = load_account_context(folder, _settings(), NOW)
        assert loaded.context is None
        assert loaded.reason == "duplicate_key"
        assert "BTCUSDT" not in (loaded.reason or "")


def test_r4_l5_reserved_margin_uses_an_exact_ceiling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def ceiling(qty: str, entry: str, leverage: int) -> Decimal:
        exact = Fraction(Decimal(qty)) * Fraction(Decimal(entry)) / leverage
        units = math.ceil(exact * (10**8))
        return Decimal(units).scaleb(-8)

    huge = ceiling(_HUGE, _HUGE, 1)
    assert format(huge, "f") == _HUGE_MARGIN
    assert huge != Decimal("10000000000000000.20000000")
    built = _build(
        position_rows=[],
        open_order_rows=[_entry(price=_HUGE, origQty=_HUGE, orderId=93031)],
        algo_order_rows=[],
        symbol_config_rows=[_config(leverage="1")],
    )
    assert built.document is not None
    pending = built.document["pending_orders"][0]
    assert isinstance(pending, dict)
    assert pending["reserved_margin_usdt"] == _HUGE_MARGIN
    assert Decimal(str(pending["reserved_margin_usdt"])) == huge
    with bind_snapshot_limits(_settings()):
        assert _reserved_margin(Decimal(_HUGE), Decimal(_HUGE), 1) == huge
    assert float(huge) == float(Decimal("10000000000000000.20000000"))
    for leverage in (3, 7, 9):
        published = _build(
            position_rows=[],
            open_order_rows=[_entry(price="100", origQty="2", orderId=93040 + leverage)],
            algo_order_rows=[],
            symbol_config_rows=[_config(leverage=str(leverage))],
        )
        assert published.document is not None
        row = published.document["pending_orders"][0]
        assert isinstance(row, dict)
        assert Decimal(str(row["reserved_margin_usdt"])) == ceiling("2", "100", leverage)
    folder = _folder(tmp_path, "planted")
    write_account_snapshot(built, folder)
    payload = json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))
    payload["pending_orders"][0]["reserved_margin_usdt"] = "1"
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.pending_orders[0].reserved_margin_usdt == float(huge)
    assert loaded.context.pending_orders[0].reserved_margin_usdt != 1.0

    def _raise(*_args: object) -> int:
        raise InvalidOperation

    monkeypatch.setattr(snapshot_mod, "_scaled_units", _raise)
    failed = _build(
        position_rows=[],
        open_order_rows=[_entry(price=_HUGE, origQty=_HUGE, orderId=93032)],
        algo_order_rows=[],
        symbol_config_rows=[_config(leverage="1")],
    )
    assert failed.document is None
    assert failed.reason == "bad_number"


def test_r4_allowlist_accepts_recognised_shapes() -> None:
    position = [_position()]
    accepted = (
        ("algo-stop", position, [], [_algo()], "stop"),
        ("algo-stop-zero", position, [], [_algo(executedQty="0", algoId=93102)], "stop"),
        (
            "algo-close",
            position,
            [],
            [_algo(closePosition=True, reduceOnly=False, quantity="0", algoId=93103)],
            "close",
        ),
        ("regular-stop", position, [_stop(orderId=93104)], [], "stop"),
        (
            "regular-partial-stop",
            position,
            [_stop(status="PARTIALLY_FILLED", origQty="0.01", executedQty="0.004", orderId=93105)],
            [],
            "partial",
        ),
        (
            "regular-close",
            position,
            [_stop(closePosition=True, reduceOnly=False, origQty="0", executedQty="0", orderId=93106)],
            [],
            "close",
        ),
        ("limit", [], [_entry(orderId=93107)], [], "pending"),
        (
            "limit-partial",
            [],
            [_entry(status="PARTIALLY_FILLED", origQty="1", executedQty="0.25", orderId=93108)],
            [],
            "pending",
        ),
        ("market", [], [_entry(type="MARKET", orderId=93109)], [], "pending"),
        (
            "int-zero-executed",
            [],
            [_entry(executedQty=0, orderId=93110)],
            [],
            "pending",
        ),
        (
            "agreeing-executed",
            [],
            [_entry(executedQty="0", cumQty="0.00", orderId=93111)],
            [],
            "pending",
        ),
        (
            "algo-limit",
            [],
            [],
            [_algo(orderType="LIMIT", side="BUY", reduceOnly=False, price="10", quantity="2", algoId=93112)],
            "pending",
        ),
        (
            "algo-market",
            [],
            [],
            [_algo(orderType="MARKET", side="BUY", reduceOnly=False, price="10", quantity="2", algoId=93113)],
            "pending",
        ),
        (
            "algo-limit-partial",
            [],
            [],
            [
                _algo(
                    orderType="LIMIT",
                    side="BUY",
                    reduceOnly=False,
                    price="10",
                    quantity="2",
                    algoStatus="PARTIALLY_FILLED",
                    executedQty="0.5",
                    algoId=93114,
                )
            ],
            "algo-partial",
        ),
    )
    terminals = ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "FILLED", "REJECTED")
    for status in terminals:
        accepted = (
            *accepted,
            (
                f"terminal-{status}",
                [],
                [_entry(status=status, orderId=93200)],
                [],
                "terminal",
            ),
        )
    for status in (*terminals, "CANCELLED", "FINISHED"):
        accepted = (
            *accepted,
            (
                f"algo-terminal-{status}",
                [],
                [],
                [
                    _algo(
                        orderType="LIMIT",
                        side="BUY",
                        reduceOnly=False,
                        price="10",
                        quantity="1",
                        algoStatus=status,
                        algoId=93300,
                    )
                ],
                "terminal",
            ),
        )
    for name, positions, orders, algo, kind in accepted:
        built = _build(
            position_rows=positions,
            open_order_rows=orders,
            algo_order_rows=algo,
            symbol_config_rows=[_config()],
        )
        assert built.document is not None, name
        if kind == "partial":
            assert built.document["complete"] is False, name
            assert "stop_partial_qty" in built.document["incomplete_reasons"]
        else:
            assert built.document["complete"] is True, name
        if kind == "stop":
            assert built.document["positions"][0]["stop"] is not None
        elif kind == "partial":
            assert built.document["positions"][0]["stop_qty"] == "0.006"
        elif kind == "close":
            assert built.document["positions"][0]["close_position"] is True
            assert built.document["positions"][0]["stop_qty"] == "0.01"
        elif kind == "pending":
            assert built.document["pending_orders"]
        elif kind == "algo-partial":
            assert built.document["pending_orders"][0]["qty"] == "1.5"
        else:
            assert built.document["pending_orders"] == []
            assert built.document["positions"] == []


def test_r4_allowlist_unknown_shapes_are_unsizeable(tmp_path: Path) -> None:
    missing = _stop(orderId=93401)
    missing.pop("status")
    refused = (
        ("stop-limit", True, [_stop(type="STOP", stopPrice="46000", price="47000", orderId=93402)], []),
        ("take-profit", True, [_stop(type="TAKE_PROFIT", orderId=93403)], []),
        ("take-profit-market", True, [_stop(type="TAKE_PROFIT_MARKET", orderId=93404)], []),
        ("trailing", True, [_stop(type="TRAILING_STOP_MARKET", orderId=93405)], []),
        ("triggered-stop", True, [_stop(status="TRIGGERED", orderId=93406)], []),
        ("triggered-entry", False, [_entry(status="TRIGGERED", orderId=93407)], []),
        ("mystery-status", True, [_stop(status="MYSTERY", orderId=93408)], []),
        ("missing-status", True, [missing], []),
        ("reduce-limit", False, [_entry(reduceOnly=True, orderId=93409)], []),
        ("reduce-market", False, [_entry(type="MARKET", reduceOnly=True, orderId=93410)], []),
        (
            "partial-zero",
            False,
            [_entry(status="PARTIALLY_FILLED", executedQty="0", orderId=93411)],
            [],
        ),
        ("executed-over-orig", True, [_stop(executedQty="2", origQty="1", orderId=93412)], []),
        ("new-nonzero", True, [_stop(executedQty="0.004", orderId=93413)], []),
        ("algo-new-nonzero", True, [], [_algo(executedQty="0.001", algoId=93414)]),
        ("wrong-side", True, [_stop(side="BUY", stopPrice="51000", orderId=93415)], []),
        ("bad-executed", True, [_stop(executedQty="nope", orderId=93416)], []),
        ("bad-type", True, [_stop(type=1, orderId=93417)], []),
        ("disagreed-cum", False, [_entry(executedQty="0", cumQty="1", orderId=93418)], []),
        ("negative-executed", False, [_entry(executedQty="-1", orderId=93419)], []),
        ("regular-finished", False, [_entry(status="FINISHED", orderId=93420)], []),
        ("regular-cancelled", False, [_entry(status="CANCELLED", orderId=93421)], []),
        (
            "algo-partial-stop",
            True,
            [],
            [_algo(algoStatus="PARTIALLY_FILLED", executedQty="0.004", algoId=93422)],
        ),
        (
            "algo-partial-absent",
            False,
            [],
            [
                _algo(
                    orderType="LIMIT",
                    side="BUY",
                    reduceOnly=False,
                    price="10",
                    quantity="2",
                    algoStatus="PARTIALLY_FILLED",
                    algoId=93427,
                )
            ],
        ),
        ("zero-entry", False, [_entry(origQty="0", executedQty="0", orderId=93424)], []),
        ("market-without-price", False, [_entry(type="MARKET", price="", orderId=93425)], []),
        ("algo-take-profit", False, [], [_algo(orderType="TAKE_PROFIT", side="SELL", algoId=93426)]),
    )
    for name, held, orders, algo in refused:
        built = _build(
            position_rows=[_position()] if held else [],
            open_order_rows=orders,
            algo_order_rows=algo,
        )
        document = _refuse(tmp_path, name, built)
        if held:
            position = document["positions"][0]
            assert isinstance(position, dict)
            assert position["stop"] is None, name
            assert position["stop_qty"] is None, name
            assert position["close_position"] is False, name

    orphan = _build(position_rows=[], open_order_rows=[_stop(orderId=93423)])
    assert orphan.document is not None
    assert orphan.document["complete"] is True
    assert "orphan_stop" in orphan.document["warnings"]


def test_r4_allowlist_protective_unknown_clears_only_that_coverage(tmp_path: Path) -> None:
    blocked = _build(
        open_order_rows=[
            _stop(orderId=93501),
            _entry(closePosition=True, orderId=93502),
        ]
    )
    document = _refuse(tmp_path, "blocked", blocked)
    assert document["positions"][0]["stop"] is None
    kept = _build(
        open_order_rows=[
            _stop(orderId=93503),
            _entry(reduceOnly=True, orderId=93504),
        ]
    )
    kept_document = _refuse(tmp_path, "kept", kept)
    assert kept_document["positions"][0]["stop"] == "49000"
    assert "unknown_order_shape" in kept_document["incomplete_reasons"]
