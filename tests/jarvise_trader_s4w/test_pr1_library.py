"""PR-1 library tests for the Hermes account snapshot. No network and no keys."""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _build,
    _document,
    _issued,
    _position,
    _settings,
    _stop,
)

from jarvise_assist.execute import BinanceTradeClient
from jarvise_trader.account import AccountPosition, assess_account, resolve_risk_pct
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    MARKER_NAME,
    AccountSnapshotError,
    build_unusable_marker,
    clear_account_marker,
    default_snapshot_dir,
    load_account_context,
    load_and_assess,
    refresh_body_sha256,
    seal_token,
    write_account_marker,
    write_account_snapshot,
)
from jarvise_trader.account_source import AccountSnapshotBuild, build_account_snapshot
from jarvise_trader.portfolio import coverage_label, suggest_management
from jarvise_trader.regime import TimeframeRegime

FIXTURES = Path(__file__).parent / "fixtures"
_SECRET_TEXT = re.compile(r"(?i)(api[_-]?key|secret|private[_-]?key|BEGIN |BINANCE_|sk-|eyJ)")
# A decimal fraction is a balance, not an id. The dot keeps those digits out of this run.
_LONG_ID = re.compile(r"(?<!\.)\d{8,}")


def _fixture(name: str) -> list[dict[str, object]]:
    payload = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    assert isinstance(payload, list)
    return payload


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _save(folder: Path, **overrides: object) -> AccountSnapshotBuild:
    built = _issued(**overrides)
    write_account_snapshot(built, folder, settings=_settings())
    return built


def _plant(folder: Path, mutate) -> None:
    built = _issued()
    payload = json.loads(json.dumps(built.document))
    mutate(payload)
    refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _frame(direction: str, *, high_vol: bool = False) -> TimeframeRegime:
    return TimeframeRegime(
        symbol="BTCUSDT",
        interval="4h",
        label=direction,
        direction=direction,
        high_vol=high_vol,
        incomplete=False,
        stale=False,
        mixed=False,
        tradable=True,
        adx=30.0,
        plus_di=20.0,
        minus_di=10.0,
        ema_slope=1.0,
        ema_distance=1.0,
        atr=100.0,
        atr_pct=1.0,
        close=50000.0,
        source="test",
    )


def _held(
    *,
    side: str = "long",
    stop: float | None = 49000.0,
    covered: bool = True,
    liq: float | None = 40000.0,
    mark: float | None = 50100.0,
    entry: float = 50000.0,
    resting: bool = False,
) -> AccountPosition:
    return AccountPosition(
        symbol="BTCUSDT",
        side=side,
        qty=0.01,
        entry=entry,
        last_seen_ms=NOW,
        stop=stop,
        stop_covered=covered,
        liquidation_price=liq,
        mark=mark,
        has_resting_entry=resting,
    )


def test_fixtures_use_placeholders_only() -> None:
    names = sorted(path.name for path in FIXTURES.glob("*.json"))
    assert names == [
        "fapi_v1_leverageBracket.one.json",
        "fapi_v1_multiAssetsMargin.off.json",
        "fapi_v1_openAlgoOrders.empty.json",
        "fapi_v1_openAlgoOrders.otoco.json",
        "fapi_v1_openOrders.empty.json",
        "fapi_v1_openOrders.entry.json",
        "fapi_v1_openOrders.otoco_before.json",
        "fapi_v1_openOrders.stop.json",
        "fapi_v1_positionSide.dual_off.json",
        "fapi_v1_symbolConfig.one.json",
        "fapi_v1_time.sample.json",
        "fapi_v3_account.flat.json",
        "fapi_v3_account.full.json",
        "fapi_v3_positionRisk.empty.json",
        "fapi_v3_positionRisk.hedge.json",
        "fapi_v3_positionRisk.one.json",
        "sapi_v1_apiRestrictions.read_only.json",
    ]
    for path in FIXTURES.glob("*.json"):
        text = path.read_text(encoding="utf-8")
        assert _SECRET_TEXT.search(text) is None
        assert _LONG_ID.search(text) is None
        assert "fapi_v" in path.name or "sapi_v" in path.name


def test_complete_false_with_empty_reasons_is_never_sizeable(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "complete-flag")
    _plant(folder, lambda payload: payload.update(complete=False, incomplete_reasons=[]))
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_document"
    assert assess_account(loaded.context, _settings(), NOW).sizeable is False


def test_order_sections_false_with_empty_reasons_is_never_sizeable(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "sections-flag")
    _plant(folder, lambda payload: payload.__setitem__("order_sections_present", False))
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.orders_complete is False
    assert assess_account(loaded.context, _settings(), NOW).sizeable is False


def test_resealed_stop_that_disagrees_with_the_order_is_rejected(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "reader-liq")

    def _mutate(payload: dict[str, object]) -> None:
        position = payload["positions"][0]
        assert isinstance(position, dict)
        position["stop"] = position["liquidation_price"]
        payload["complete"] = True
        payload["incomplete_reasons"] = []

    _plant(folder, _mutate)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_document"
    assert assess_account(loaded.context, _settings(), NOW).sizeable is False


def test_stop_beyond_liquidation_long_and_short() -> None:
    long_eq = _build(
        position_rows=[_position()],
        open_order_rows=[_stop(stopPrice="40000")],
    )
    assert long_eq.document is not None
    assert "stop_beyond_liquidation" in long_eq.document["incomplete_reasons"]
    long_past = _build(
        position_rows=[_position()],
        open_order_rows=[_stop(stopPrice="39999.9")],
    )
    assert long_past.document is not None
    assert "stop_beyond_liquidation" in long_past.document["incomplete_reasons"]
    long_inside = _build(
        position_rows=[_position()],
        open_order_rows=[_stop(stopPrice="40000.1")],
    )
    assert long_inside.document is not None
    assert "stop_beyond_liquidation" not in long_inside.document["incomplete_reasons"]
    short_row = _position(
        positionAmt="-0.01", entryPrice="40000", markPrice="39000", liquidationPrice="50000"
    )
    short_eq = _build(position_rows=[short_row], open_order_rows=[_stop(side="BUY", stopPrice="50000")])
    short_past = _build(position_rows=[short_row], open_order_rows=[_stop(side="BUY", stopPrice="50000.1")])
    short_inside = _build(position_rows=[short_row], open_order_rows=[_stop(side="BUY", stopPrice="49999.9")])
    assert short_eq.document is not None and short_past.document is not None
    assert "stop_beyond_liquidation" in short_eq.document["incomplete_reasons"]
    assert "stop_beyond_liquidation" in short_past.document["incomplete_reasons"]
    assert short_inside.document is not None
    assert "stop_beyond_liquidation" not in short_inside.document["incomplete_reasons"]


def test_coverage_labels_buffer_edge_and_missing_atr() -> None:
    settings = _settings()
    long_edge = _held(stop=40400.0)
    long_inside_buffer = _held(stop=40399.0)
    assert coverage_label(long_edge, settings, 100.0) == "covered"
    assert coverage_label(long_inside_buffer, settings, 100.0) == "thin"
    assert coverage_label(_held(stop=40000.0), settings, 100.0) == "uncovered"
    assert coverage_label(_held(stop=39999.9), settings, 100.0) == "uncovered"
    assert coverage_label(_held(stop=40000.1), settings, 100.0) == "thin"
    assert coverage_label(_held(stop=45000.0), settings, None) == "thin"
    assert coverage_label(_held(liq=None, stop=45000.0), settings, 100.0) == "thin"
    short_edge = _held(side="short", entry=40000.0, mark=39000.0, liq=50000.0, stop=49500.0)
    short_thin = _held(side="short", entry=40000.0, mark=39000.0, liq=50000.0, stop=49500.1)
    assert coverage_label(short_edge, settings, 100.0) == "covered"
    assert coverage_label(short_thin, settings, 100.0) == "thin"
    assert coverage_label(
        _held(side="short", entry=40000.0, mark=39000.0, liq=50000.0, stop=50000.0), settings, 100.0
    ) == ("uncovered")
    assert coverage_label(_held(stop=None, covered=False), settings, 100.0) == "uncovered"
    assert coverage_label(_held(mark=49000.0, stop=49000.0), settings, 100.0) == "uncovered"


def test_stop_through_mark_long_and_short() -> None:
    through = _build(open_order_rows=[_stop(stopPrice="50100")])
    assert through.document is not None
    assert "stop_through_mark" in through.document["incomplete_reasons"]
    short_row = _position(
        positionAmt="-0.01", entryPrice="40000", markPrice="39000", liquidationPrice="50000"
    )
    short = _build(position_rows=[short_row], open_order_rows=[_stop(side="BUY", stopPrice="39000")])
    assert short.document is not None
    assert "stop_through_mark" in short.document["incomplete_reasons"]
    unmarked = _position()
    del unmarked["markPrice"]
    missing = _build(position_rows=[unmarked])
    assert missing.document is not None
    assert "stop_through_mark" not in missing.document["incomplete_reasons"]


def test_cover_criteria_multiple_orphan_partial_and_none() -> None:
    tight = _build(
        open_order_rows=[
            _stop(stopPrice="48000", orderId=11),
            _stop(stopPrice="49000", orderId=12),
        ]
    )
    assert tight.document is not None
    assert tight.document["complete"] is True
    assert tight.document["positions"][0]["stop"] == "49000"
    short_row = _position(
        positionAmt="-0.01", entryPrice="40000", markPrice="30000", liquidationPrice="60000"
    )
    short = _build(
        position_rows=[short_row],
        open_order_rows=[
            _stop(side="BUY", stopPrice="47000", orderId=13),
            _stop(side="BUY", stopPrice="49000", orderId=14),
        ],
    )
    assert short.document is not None
    assert short.document["positions"][0]["stop"] == "47000"
    orphan = _build(open_order_rows=[_stop(), _stop(symbol="ETHUSDT", orderId=15)])
    assert orphan.document is not None
    assert orphan.document["complete"] is True
    assert "orphan_stop" in orphan.document["warnings"]
    assert orphan.document["positions"][0]["stop"] == "49000"
    assert [row["symbol"] for row in orphan.document["positions"]] == ["BTCUSDT"]
    partial = _build(open_order_rows=[_stop(origQty="0.004")])
    assert partial.document is not None
    assert "stop_partial_qty" in partial.document["incomplete_reasons"]
    bare = _build(open_order_rows=[], algo_order_rows=[])
    assert bare.document is not None
    assert bare.document["complete"] is True
    assert bare.document["positions"][0]["stop"] is None


def test_resting_entry_holds_and_protective_orders_do_not(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "advice")
    _save(folder)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.positions[0].has_resting_entry is False
    opposed = suggest_management(
        loaded.context.positions,
        {"BTCUSDT": (_frame("TREND_DOWN"),)},
        _settings(),
        atr_1h_by_symbol={"BTCUSDT": 100.0},
    )
    assert opposed[0].action == "early_close"
    assert opposed[0].coverage == "covered"
    assert opposed[0].warnings == ()
    volatile = suggest_management(
        loaded.context.positions,
        {"BTCUSDT": (_frame("TREND_UP", high_vol=True),)},
        _settings(),
        atr_1h_by_symbol={"BTCUSDT": 100.0},
    )
    assert volatile[0].action == "reduce"
    entry = _fixture("fapi_v1_openOrders.otoco_before.json")
    resting = _build(open_order_rows=entry, algo_order_rows=[])
    assert resting.document is not None
    assert resting.document["positions"][0]["stop"] is None
    resting_folder = _folder(tmp_path, "resting")
    write_account_snapshot(resting, resting_folder, settings=_settings())
    resting_load = load_account_context(resting_folder, _settings(), NOW)
    assert resting_load.context is not None
    assert resting_load.context.positions[0].has_resting_entry is True
    held = suggest_management(
        resting_load.context.positions,
        {"BTCUSDT": (_frame("TREND_DOWN"),)},
        _settings(),
        atr_1h_by_symbol={"BTCUSDT": 100.0},
    )
    assert held[0].action == "hold"
    assert held[0].coverage == "uncovered"
    assert "uncovered" in held[0].warnings


def test_otoco_before_entry_rests_and_after_stop_covers_without_hold(tmp_path: Path) -> None:
    before = _build(
        open_order_rows=_fixture("fapi_v1_openOrders.otoco_before.json"),
        algo_order_rows=[],
    )
    assert before.document is not None
    assert before.document["positions"][0]["stop"] is None
    assert before.document["pending_orders"]
    after_rows = _fixture("fapi_v1_openAlgoOrders.otoco.json")
    after = _build(open_order_rows=[], algo_order_rows=after_rows)
    assert after.document is not None
    assert after.document["incomplete_reasons"] == []
    assert after.document["complete"] is True
    assert after.document["positions"][0]["stop"] == "49000"
    assert after.document["pending_orders"] == []
    folder = _folder(tmp_path, "otoco-after")
    write_account_snapshot(after, folder, settings=_settings())
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.positions[0].has_resting_entry is False
    advice = suggest_management(
        loaded.context.positions,
        {"BTCUSDT": (_frame("TREND_DOWN"),)},
        _settings(),
        atr_1h_by_symbol={"BTCUSDT": 100.0},
    )
    assert advice[0].action == "early_close"
    hedge = _build(
        position_rows=_fixture("fapi_v3_positionRisk.hedge.json"),
        open_order_rows=[_stop()],
    )
    assert hedge.document is not None
    assert hedge.document["complete"] is False
    assert "hedge_mode" in hedge.document["incomplete_reasons"]


def test_execute_stop_params_cover_as_regular_and_algo() -> None:
    client = BinanceTradeClient.__new__(BinanceTradeClient)
    seen: dict[str, object] = {}

    def _signed_post(path: str, params: dict[str, object]) -> dict[str, int]:
        seen["path"] = path
        seen["params"] = dict(params)
        return {"algoId": 1}

    client.signed_post = _signed_post  # type: ignore[method-assign]
    client.place_algo_stop(
        symbol="btcusdt",
        side="SELL",
        qty=Decimal("0.01"),
        trigger=Decimal("49000"),
        order_type="STOP_MARKET",
        client_id="s4w-stop",
    )
    params = seen["params"]
    assert isinstance(params, dict)
    assert seen["path"] == "/fapi/v1/algoOrder"
    assert params["workingType"] == "MARK_PRICE"
    assert params["reduceOnly"] == "true"
    assert params["positionSide"] == "BOTH"
    assert params["type"] == "STOP_MARKET"
    algo = {
        "algoId": 1,
        "clientAlgoId": params["clientAlgoId"],
        "algoType": params["algoType"],
        "symbol": params["symbol"],
        "side": params["side"],
        "positionSide": params["positionSide"],
        "orderType": params["type"],
        "algoStatus": "NEW",
        "triggerPrice": params["triggerPrice"],
        "quantity": params["quantity"],
        "reduceOnly": True,
        "workingType": params["workingType"],
        "updateTime": 1,
    }
    regular = {
        "symbol": params["symbol"],
        "side": params["side"],
        "positionSide": params["positionSide"],
        "type": params["type"],
        "status": "NEW",
        "stopPrice": params["triggerPrice"],
        "origQty": params["quantity"],
        "executedQty": "0",
        "reduceOnly": True,
        "workingType": params["workingType"],
        "orderId": 1,
        "updateTime": 1,
    }
    from_algo = _build(open_order_rows=[], algo_order_rows=[algo])
    from_regular = _build(open_order_rows=[regular], algo_order_rows=[])
    assert from_algo.document is not None and from_regular.document is not None
    assert from_algo.document["complete"] is True
    assert from_regular.document["complete"] is True
    assert from_algo.document["positions"][0]["stop"] == "49000"
    assert from_regular.document["positions"][0]["stop"] == "49000"
    assert from_algo.document["positions"][0]["stop_qty"] == "0.01"
    assert from_regular.document["positions"][0]["stop_qty"] == "0.01"


def test_read_window_is_strict_and_orders_changed_is_one_way(tmp_path: Path) -> None:
    stop = _stop(workingType="MARK_PRICE")
    equal = NOW - 1
    same_time = _build(
        fetched_at_ms={
            "balance": NOW,
            "positions": equal,
            "open_orders": equal,
            "algo_orders": equal,
            "symbol_config": NOW,
        },
        open_order_rows=[stop],
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=equal,
        algo_orders_after_ms=equal,
    )
    assert same_time.document is not None
    assert "order_window" in same_time.document["incomplete_reasons"]
    base = NOW - 20
    overlap = _build(
        fetched_at_ms={
            "balance": NOW,
            "positions": base + 10,
            "open_orders": base,
            "algo_orders": base,
            "symbol_config": NOW,
        },
        open_order_rows=[stop],
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=base + 5,
        algo_orders_after_ms=base + 5,
    )
    assert overlap.document is not None
    assert "order_window" in overlap.document["incomplete_reasons"]
    changed = dict(stop)
    changed["stopPrice"] = "48000"
    disagree = _build(
        open_order_rows=[stop],
        open_order_rows_after=[changed],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 1,
        algo_orders_after_ms=NOW - 1,
    )
    assert disagree.document is not None
    assert "orders_changed" in disagree.document["incomplete_reasons"]
    assert disagree.document["complete"] is False
    trigger = dict(stop)
    trigger["workingType"] = "CONTRACT_PRICE"
    trigger_change = _build(
        open_order_rows=[stop],
        open_order_rows_after=[trigger],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 1,
        algo_orders_after_ms=NOW - 1,
    )
    assert trigger_change.document is not None
    assert "orders_changed" in trigger_change.document["incomplete_reasons"]
    missing = _build(open_order_rows_after=None, algo_order_rows_after=None)
    assert missing.document is not None
    assert "missing_second_read" in missing.document["incomplete_reasons"]
    optional = _build(
        settings=_settings(ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ=False),
        open_order_rows_after=None,
        algo_order_rows_after=None,
    )
    assert optional.document is not None
    assert optional.document["complete"] is True
    assert "orders_changed" not in optional.document["incomplete_reasons"]
    folder = _folder(tmp_path, "stored-changed")

    def _keep(payload: dict[str, object]) -> None:
        payload["incomplete_reasons"] = ["orders_changed"]
        payload["complete"] = False

    _plant(folder, _keep)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert assess_account(loaded.context, _settings(), NOW).sizeable is False


def test_position_side_and_working_type() -> None:
    blank = _build(open_order_rows=[_stop(positionSide="")])
    null = _build(open_order_rows=[_stop(positionSide=None)])
    assert blank.document is not None and null.document is not None
    assert "unknown_order_shape" in blank.document["incomplete_reasons"]
    assert "unknown_order_shape" in null.document["incomplete_reasons"]
    absent = _stop()
    del absent["positionSide"]
    allowed = _build(open_order_rows=[absent])
    assert allowed.document is not None
    assert allowed.document["complete"] is True
    bad_trigger = _build(open_order_rows=[_stop(workingType="LAST_PRICE")])
    empty_trigger = _build(open_order_rows=[_stop(workingType="")])
    assert bad_trigger.document is not None and empty_trigger.document is not None
    assert "unknown_stop_trigger" in bad_trigger.document["incomplete_reasons"]
    assert "unknown_stop_trigger" in empty_trigger.document["incomplete_reasons"]
    contract = _build(open_order_rows=[_stop(workingType="CONTRACT_PRICE")])
    assert contract.document is not None
    assert contract.document["complete"] is True
    assert "contract_price_trigger" in contract.document["warnings"]
    algo = {
        "algoId": 4,
        "symbol": "BTCUSDT",
        "side": "SELL",
        "positionSide": None,
        "orderType": "STOP_MARKET",
        "algoStatus": "NEW",
        "triggerPrice": "49000",
        "quantity": "0.01",
        "reduceOnly": True,
        "workingType": "MARK_PRICE",
    }
    algo_blank = _build(open_order_rows=[], algo_order_rows=[algo])
    assert algo_blank.document is not None
    assert "unknown_order_shape" in algo_blank.document["incomplete_reasons"]
    left = _stop(orderId=21, workingType="MARK_PRICE")
    right = dict(left)
    right["workingType"] = "CONTRACT_PRICE"
    conflict = _build(open_order_rows=[left, right])
    assert conflict.document is not None
    assert conflict.document["complete"] is False


def test_trailing_stop_counts_only_when_activation_and_trigger_are_proven() -> None:
    good = _stop(type="TRAILING_STOP_MARKET", activated=True, workingType="MARK_PRICE")
    covered = _build(open_order_rows=[good])
    assert covered.document is not None
    assert covered.document["complete"] is True
    assert covered.document["positions"][0]["stop"] == "49000"
    hidden = _stop(type="TRAILING_STOP_MARKET", workingType="MARK_PRICE")
    unknown = _build(open_order_rows=[hidden])
    assert unknown.document is not None
    assert unknown.document["complete"] is False
    inactive = _stop(type="TRAILING_STOP_MARKET", activated=False, workingType="MARK_PRICE")
    assert _build(open_order_rows=[inactive]).document["complete"] is False
    unsafe = _stop(
        type="TRAILING_STOP_MARKET",
        activated=True,
        workingType="MARK_PRICE",
        stopPrice="51000",
    )
    assert _build(open_order_rows=[unsafe]).document["complete"] is False


def test_writer_seals_bytes_and_ignores_document_mutation(tmp_path: Path) -> None:
    built = _issued()
    nested = built.document
    assert nested is not None
    nested["positions"][0]["symbol"] = "ETHUSDT"
    folder = _folder(tmp_path, "seal")
    write_account_snapshot(built, folder, settings=_settings())
    raw = (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes()
    assert raw == built._body
    assert b"ETHUSDT" not in raw
    copied = replace(built, _seal=seal_token(built._digest or ""))
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(copied, folder, settings=_settings())
    other = _issued(position_rows=[_position(positionAmt="0.02")])
    stolen = replace(other, _seal=built._seal, _digest=built._digest)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(stolen, folder, settings=_settings())
    loose = AccountSnapshotBuild(document={"schema": "nope"}, reason="ok")
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(loose, folder, settings=_settings())
    assert AccountSnapshotBuild(reason="bad_number").document is None
    assert AccountSnapshotBuild(reason="ok", _body=b"[]", _digest="x", _seal=("a", "b")).document is None


def test_liquidation_fee_rates_and_wallet_warning() -> None:
    assert _build(liquidation_fee_rate=0).reason == "bad_liq_fee"
    assert _build(liquidation_fee_rate=-0.01).reason == "bad_liq_fee"
    assert _build(liquidation_fee_rate=float("nan")).reason == "bad_liq_fee"
    unused = _build(settings=_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL=(("ETHUSDT", 0.0),)))
    assert unused.reason == "bad_liq_fee"
    mapped = _build(settings=_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL=(("BTCUSDT", 0.02),)))
    assert mapped.document is not None
    assert Decimal(mapped.document["liquidation_fee_rate"]) == Decimal("0.0125")
    assert Decimal(mapped.document["positions"][0]["liq_fee_rate"]) == Decimal("0.02")
    assert "liq_fee_estimated" not in mapped.document["warnings"]
    estimated = _document()
    assert "liq_fee_estimated" in estimated["warnings"]
    assert estimated["complete"] is True
    flat = _document(position_rows=[], open_order_rows=[], algo_order_rows=[])
    assert "liq_fee_estimated" not in flat["warnings"]
    warned = _build(
        account_summary={
            "totalWalletBalance": "8000",
            "totalUnrealizedProfit": "10",
            "availableBalance": "9000",
        }
    )
    assert warned.document is not None
    assert warned.document["complete"] is True
    assert Decimal(warned.document["wallet_usdt"]) == Decimal("8000")
    assert "balance_check_warn" in warned.document["warnings"]
    skipped = _build(
        account_summary={
            "totalWalletBalance": "8000",
            "totalUnrealizedProfit": "10",
            "availableBalance": "9000",
        },
        multi_assets_mode=True,
    )
    assert skipped.document is not None
    assert "multi_assets_mode" in skipped.document["incomplete_reasons"]
    assert "balance_check_warn" not in skipped.document["warnings"]
    assert _build(multi_assets_mode="yes").reason == "bad_status"  # type: ignore[arg-type]
    extra = _build(
        account_summary={
            "totalWalletBalance": "10000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "9000",
            "extra": "1",
        }
    )
    assert extra.document is not None
    assert extra.reason == "ok"
    assert "extra" not in json.dumps(extra.document)


def test_snapshot_risk_pct_is_bounds_checked_and_ignored_at_use(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "risk")

    def _store(payload: dict[str, object]) -> None:
        payload["risk_pct"] = "2"

    _plant(folder, _store)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.risk_pct is None
    assert resolve_risk_pct(loaded.context, _settings()) == 1.0
    high = _folder(tmp_path, "risk-high")

    def _too_high(payload: dict[str, object]) -> None:
        payload["risk_pct"] = "9"

    _plant(high, _too_high)
    rejected = load_account_context(high, _settings(), NOW)
    assert rejected.context is None
    assert rejected.reason == "risk_pct"


@pytest.mark.raw_reader
def test_reader_refuses_relative_paths_bad_owner_and_writable_bits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert str(default_snapshot_dir()) == "/var/lib/jarvise/account-snapshot"
    assert load_account_context("data/hermes", _settings(), NOW).reason == "bad_path"
    folder = _folder(tmp_path, "owner")
    _save(folder)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
    wrong = load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_EXPECTED_UID=os.getuid() + 1), NOW)
    assert wrong.reason == "bad_owner"
    path = folder / ACCOUNT_SNAPSHOT_NAME
    path.chmod(0o666)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
    path.chmod(0o640)
    folder.chmod(0o555)
    try:
        assert load_account_context(folder, _settings(), NOW).context is not None
        folder.chmod(0o755)
        raw = path.read_bytes()
        path.write_bytes(raw.replace(b"10000", b"10001", 1))
        folder.chmod(0o555)
        assert load_account_context(folder, _settings(), NOW).reason == "bad_digest"
        folder.chmod(0o755)
        path.write_bytes(raw)
        folder.chmod(0o555)
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
        assert load_account_context(folder, _settings(), NOW).context is not None
        folder.chmod(0o755)
        assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
    finally:
        folder.chmod(0o755)


def test_marker_is_read_first_and_cleared_only_after_a_good_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path, "marker")
    built = _save(folder)
    for reason in ("writer_failed", "clock_skew", "rate_limited", "key_unsafe"):
        marker = build_unusable_marker(reason, written_at_ms=NOW)
        write_account_marker(marker, folder, settings=_settings())
        loaded = load_account_context(folder, _settings(), NOW)
        assert loaded.context is None
        assert loaded.reason == reason
    write_account_snapshot(built, folder, settings=_settings())
    assert not (folder / MARKER_NAME).exists()
    assert load_account_context(folder, _settings(), NOW).context is not None
    write_account_marker(build_unusable_marker("clock_skew", written_at_ms=NOW), folder, settings=_settings())
    clear_account_marker(folder)
    assert not (folder / MARKER_NAME).exists()
    assert load_account_context(folder, _settings(), NOW).context is not None
    (folder / MARKER_NAME).write_text("not-json", encoding="utf-8")
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    future = build_unusable_marker("writer_failed", written_at_ms=NOW + 1)
    write_account_marker(future, folder, settings=_settings())
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    write_account_marker(build_unusable_marker("clock_skew", written_at_ms=NOW), folder, settings=_settings())
    with pytest.raises(ValueError, match="bad_reason"):
        build_unusable_marker("nope", written_at_ms=NOW)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_marker(object(), folder, settings=_settings())
    real_replace = os.replace

    def _fail_replace(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(built, folder, settings=_settings())
    monkeypatch.setattr(os, "replace", real_replace)
    assert (folder / MARKER_NAME).is_file()
    assert load_account_context(folder, _settings(), NOW).reason == "clock_skew"


def test_writer_crash_leaves_the_old_file_and_drops_the_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path, "crash")
    first = _save(folder)
    original = (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes()
    second = _issued(position_rows=[_position(positionAmt="0.02")])
    real_replace = os.replace

    def _fail_replace(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, "io")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(second, folder, settings=_settings())
    monkeypatch.setattr(os, "replace", real_replace)
    assert (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes() == original
    assert list(folder.glob("*.tmp")) == []
    real_write = os.write

    def _enospc(fd: int, data: bytes) -> int:
        if data.startswith(b"{"):
            raise OSError(errno.ENOSPC, "enospc")
        return real_write(fd, data)

    monkeypatch.setattr(os, "write", _enospc)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(second, folder, settings=_settings())
    monkeypatch.setattr(os, "write", real_write)
    assert (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes() == original
    assert list(folder.glob("*.tmp")) == []
    seen: list[str] = []

    def _qty(name: str) -> str:
        payload = json.loads((folder / name).read_text(encoding="utf-8"))
        return str(payload["positions"][0]["qty"])

    def _watch(src: str, dst: str, **kwargs: object) -> None:
        seen.append(_qty(dst))
        real_replace(src, dst, **kwargs)
        seen.append(_qty(dst))

    monkeypatch.setattr(os, "replace", _watch)
    write_account_snapshot(second, folder, settings=_settings())
    assert seen == ["0.01", "0.02"]
    assert (
        json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))["positions"][0]["qty"]
        == "0.02"
    )
    calls = {"n": 0}
    real_fsync = os.fsync

    def _spy(fd: int) -> None:
        calls["n"] += 1
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy)
    write_account_snapshot(first, folder, settings=_settings())
    assert calls["n"] >= 2


def test_directory_fsync_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path, "fsync")
    built = _issued()
    calls = {"n": 0}
    real_fsync = os.fsync

    def _flaky(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError(errno.EIO, "dir")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _flaky)
    with pytest.raises(AccountSnapshotError, match="dir_sync_failed"):
        write_account_snapshot(built, folder, settings=_settings())
    assert list(folder.glob("*.tmp")) == []
    assert (folder / ACCOUNT_SNAPSHOT_NAME).is_file()


def test_load_and_assess_age_edges_and_coverage(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "age")
    _save(folder, position_rows=[], open_order_rows=[], algo_order_rows=[])
    opened = load_and_assess(folder, _settings(), NOW)
    assert opened.load.context is not None
    assert opened.load.generated_at_ms is not None
    oldest = min(opened.load.context.as_of_ms, opened.load.generated_at_ms)
    fresh = load_and_assess(folder, _settings(), oldest + 120_000)
    assert fresh.load.context is not None
    assert fresh.assessment.reason == "ok"
    assert fresh.assessment.snapshot_stale is False
    stale = load_and_assess(folder, _settings(), oldest + 120_001)
    assert stale.assessment.reason == "snapshot_stale"
    assert stale.assessment.sizeable is False
    future = load_and_assess(folder, _settings(), NOW - 1)
    assert future.load.context is None
    assert future.load.reason == "future_written"
    assert future.coverage == {}
    with pytest.raises(ValueError, match="bad_time"):
        load_and_assess(folder, _settings(), True)  # type: ignore[arg-type]
    covered = _folder(tmp_path, "covered")
    _save(covered)
    use = load_and_assess(covered, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 100.0})
    assert use.coverage["BTCUSDT"] == "covered"
    thin = load_and_assess(covered, _settings(), NOW)
    assert thin.coverage["BTCUSDT"] == "thin"


def test_defaults_do_not_depend_on_cwd_or_timezone() -> None:
    root = Path(__file__).resolve().parents[2]
    child_env = os.environ.copy()
    child_env["PYTHONPATH"] = str(root / "src")
    for name in list(child_env):
        if name.startswith("BINANCE_"):
            del child_env[name]
    script = (
        "from jarvise_trader.account_snapshot import default_snapshot_dir\nprint(default_snapshot_dir())\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd="/tmp",
        env=child_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "/var/lib/jarvise/account-snapshot"

    compare = (
        "import json\n"
        "from jarvise_trader.account_source import build_account_snapshot\n"
        "now = 1700000000000\n"
        "times = {\n"
        "    'balance': now,\n"
        "    'positions': now - 2,\n"
        "    'open_orders': now - 4,\n"
        "    'algo_orders': now - 4,\n"
        "    'symbol_config': now,\n"
        "}\n"
        "built = build_account_snapshot(\n"
        "    balance_rows=[{'asset': 'USDT', 'balance': '10000', 'availableBalance': '9000'}],\n"
        "    position_rows=[],\n"
        "    open_order_rows=[],\n"
        "    algo_order_rows=[],\n"
        "    fetched_at_ms=times,\n"
        "    received_at_ms=dict(times),\n"
        "    written_at_ms=now,\n"
        "    symbol_config_rows=[{'symbol': 'BTCUSDT', 'leverage': '5', 'marginType': 'isolated'}],\n"
        "    open_order_rows_after=[],\n"
        "    algo_order_rows_after=[],\n"
        "    open_orders_after_ms=now - 1,\n"
        "    algo_orders_after_ms=now - 1,\n"
        "    open_orders_after_recv_ms=now - 1,\n"
        "    algo_orders_after_recv_ms=now - 1,\n"
        "    multi_assets_mode=False,\n"
        ")\n"
        "doc = built.document\n"
        "if doc is None:\n"
        "    raise SystemExit(built.reason)\n"
        "print(json.dumps({'complete': doc['complete'], 'wallet': doc['wallet_usdt'],"
        " 'as_of': doc['as_of_ms']}, sort_keys=True))\n"
    )

    def _run(tz: str) -> str:
        env = dict(child_env)
        env["TZ"] = tz
        completed = subprocess.run(
            [sys.executable, "-c", compare],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        return completed.stdout

    assert _run("Asia/Bangkok") == _run("UTC")


def test_data_errors_return_and_programmer_errors_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TypeError):
        build_account_snapshot(
            balance_rows=[],
            position_rows=[],
            open_order_rows=[],
            algo_order_rows=[],
            fetched_at_ms={},
            written_at_ms=NOW,
            settings="nope",  # type: ignore[arg-type]
        )
    with pytest.raises(AccountSnapshotError, match="bad_setting"):
        _build(settings=_settings(ACCOUNT_SNAPSHOT_REQUIRE_SECOND_READ="nope"))
    data = _build(balance_rows=[{"asset": "USDT", "balance": "nope", "availableBalance": "1"}])
    assert data.document is None
    assert data.reason != "ok"

    def _settings_type(*_args: object, **_kwargs: object) -> bool:
        raise TypeError("settings_type")

    monkeypatch.setattr("jarvise_trader.account_source.catalog_bool", _settings_type)
    with pytest.raises(TypeError, match="settings_type"):
        _build()
