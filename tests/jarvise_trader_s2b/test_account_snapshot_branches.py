"""Branch coverage for the S2b snapshot builder and reader."""

from __future__ import annotations

import json
import os
import stat
from decimal import Decimal
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _balance,
    _build,
    _config,
    _document,
    _issued,
    _position,
    _settings,
    _stop,
    _times,
)

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    AccountSnapshotError,
    load_account_context,
    refresh_body_sha256,
    write_account_snapshot,
)
from jarvise_trader.account_source import build_account_snapshot


def _raw(document: dict[str, object]) -> dict[str, object]:
    return json.loads(json.dumps(document))


def _plant(folder: Path, payload: object) -> str:
    folder.mkdir()
    if isinstance(payload, dict) and "body_sha256" in payload:
        from jarvise_trader.account_snapshot import refresh_body_sha256

        refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert "snapshot-secret-value" not in repr(loaded)
    return loaded.reason


def _flat() -> dict[str, object]:
    return _raw(_document(position_rows=[], open_order_rows=[]))


def _held() -> dict[str, object]:
    return _raw(_document())


def test_builder_rejects_bad_inputs() -> None:
    assert _build(balance_rows="USDT").reason == "bad_type"  # type: ignore[arg-type]
    assert _build(balance_rows=["USDT"]).reason == "bad_type"  # type: ignore[arg-type]
    assert _build(fetched_at_ms=["nope"]).reason == "bad_time"  # type: ignore[arg-type]
    assert _build(fetched_at_ms={"balance": NOW, "extra": 1}).reason == "bad_time"
    assert _build(fetched_at_ms={**_times(), "balance": True}).reason == "bad_time"
    assert _build(fetched_at_ms={**_times(), "balance": -1}).reason == "bad_time"
    assert _build(written_at_ms=True).reason == "bad_time"  # type: ignore[arg-type]
    assert _build(written_at_ms=-1).reason == "bad_time"
    assert (
        _build(balance_rows=[{"asset": 1, "balance": "1", "availableBalance": "1"}]).reason == "missing_usdt"
    )
    assert _build(balance_rows=[{"asset": "usdt", "balance": "1"}]).reason == "bad_balance"
    assert (
        _build(balance_rows=[{"asset": "USDT", "balance": True, "availableBalance": "1"}]).reason
        == "bad_balance"
    )
    assert (
        _build(balance_rows=[{"asset": "USDT", "balance": "-1", "availableBalance": "0"}]).reason
        == "bad_balance"
    )
    assert _build(
        open_order_rows=[_stop(), _stop()], settings=_settings(ACCOUNT_SNAPSHOT_MAX_ROWS=1)
    ).reason == ("too_many_rows")
    with pytest.raises(TypeError, match="settings_type"):
        build_account_snapshot(
            balance_rows=[_balance()],
            position_rows=[],
            open_order_rows=[],
            algo_order_rows=[],
            fetched_at_ms=_times(),
            written_at_ms=NOW,
            settings=object(),  # type: ignore[arg-type]
        )


def test_balance_zero_and_lowercase_asset_are_usable() -> None:
    built = _build(balance_rows=[{"asset": " usdt ", "balance": "0.0", "availableBalance": "0"}])
    assert built.usable is True
    assert built.document is not None
    assert built.document["wallet_usdt"] == "0"
    assert built.document["available_usdt"] == "0"
    assert "snapshot-secret-value" not in repr(built)


def test_caller_status_and_risk_bounds() -> None:
    assert _build(pause_active="yes").reason == "bad_status"  # type: ignore[arg-type]
    assert _build(pause_reason="").reason == "bad_status"
    assert _build(pause_reason="café").reason == "bad_status"
    assert _build(x4_mode="nope").reason == "bad_status"
    assert _build(x4_remaining=True).reason == "bad_status"  # type: ignore[arg-type]
    assert _build(x4_remaining=-1).reason == "bad_status"
    assert _build(maintenance_margin_rate=0).reason == "bad_status"
    assert _build(maintenance_margin_rate=1.1).reason == "bad_status"
    assert _build(liquidation_fee_rate=-0.1).reason == "bad_liq_fee"
    assert _build(liquidation_fee_rate="nope").reason == "bad_status"  # type: ignore[arg-type]
    assert _build(new_margin_mode=1).reason == "bad_status"  # type: ignore[arg-type]
    assert _build(new_margin_mode="nope").reason == "bad_status"
    assert _build(risk_pct=0).reason == "risk_pct"
    assert _build(risk_pct="nope").reason == "risk_pct"  # type: ignore[arg-type]
    assert _build(risk_pct=3.1).reason == "risk_pct"
    crossed = _build(
        new_margin_mode="CROSSED", maintenance_margin_rate=1, liquidation_fee_rate=0.0125, risk_pct=0.5
    )
    assert crossed.document is not None
    assert crossed.document["new_margin_mode"] == "cross"
    assert crossed.document["maintenance_margin_rate"] == "1"
    assert crossed.document["risk_pct"] == "0.5"
    paused = _build(pause_active=True, pause_reason="week_loss", x4_mode="warn", x4_remaining=2)
    assert paused.document is not None
    assert paused.document["pause_active"] is True
    assert paused.document["x4_mode"] == "warn"
    assert paused.document["x4_remaining"] == 2


def test_position_rows_fail_closed_or_skip_flat() -> None:
    cases = (
        ({"symbol": "BTCUSDT"}, "bad_position"),
        (_position(positionAmt="nope"), "bad_position"),
        (_position(symbol="x"), "bad_position"),
        (_position(entryPrice="0"), "bad_position"),
        (_position(markPrice="-1"), "bad_position"),
        (_position(markPrice=""), "bad_position"),
        (_position(markPrice=None), "bad_position"),
        (_position(liquidationPrice="nope"), "bad_position"),
        (_position(liquidationPrice=False), "bad_position"),
        (_position(isolatedMargin="-1"), "bad_position"),
        (_position(positionSide=1), "bad_position"),
        (_position(positionSide="HEDGE"), "bad_position"),
        (_position(marginAsset=1), "bad_position"),
        (_position(marginAsset="??"), "bad_position"),
    )
    for row, reason in cases:
        assert _build(position_rows=[row]).reason == reason
    skipped = _build(
        position_rows=[_position(positionAmt="0"), _position(symbol="ETHUSDT", positionAmt="-0.2")]
    )
    assert skipped.document is not None
    assert skipped.document["positions"][0]["side"] == "short"
    assert skipped.document["positions"][0]["symbol"] == "ETHUSDT"
    blank_row = _position(
        liquidationPrice="0",
        isolatedMargin="",
        isolatedWallet="",
        positionSide="",
        marginAsset="",
        leverage="5",
        marginType="isolated",
    )
    del blank_row["markPrice"]
    blank = _build(
        position_rows=[blank_row],
        symbol_config_rows=None,
        fetched_at_ms=_times(),
    )
    assert blank.document is not None
    position = blank.document["positions"][0]
    assert position["mark"] is None
    assert position["liquidation_price"] is None
    assert position["isolated_margin"] is None
    assert position["leverage"] == 5
    assert "missing_position_side" in blank.document["incomplete_reasons"]
    assert "missing_margin_asset" in blank.document["incomplete_reasons"]


def test_leverage_and_margin_mode_do_not_fall_through() -> None:
    bad_explicit = _build(position_rows=[_position(leverage="0")], symbol_config_rows=[_config(leverage="5")])
    assert bad_explicit.document is not None
    assert bad_explicit.document["positions"][0]["leverage"] is None
    assert "bad_leverage" in bad_explicit.document["incomplete_reasons"]
    bad_mode = _build(
        position_rows=[_position(marginType="nope")],
        symbol_config_rows=[_config(margin="isolated")],
    )
    assert bad_mode.document is not None
    assert bad_mode.document["positions"][0]["margin_mode"] is None
    assert "bad_margin_mode" in bad_mode.document["incomplete_reasons"]
    mode_conflict = _build(
        position_rows=[_position(marginType="isolated")],
        symbol_config_rows=[_config(margin="crossed")],
    )
    assert mode_conflict.document is not None
    assert "margin_mode_conflict" in mode_conflict.document["incomplete_reasons"]
    from_config = _build(symbol_config_rows=[_config(leverage="7", margin="cross")])
    assert from_config.document["positions"][0]["leverage"] == 7
    assert from_config.document["positions"][0]["margin_mode"] == "cross"
    disagree = _build(
        symbol_config_rows=[
            _config(leverage="5", margin="isolated"),
            _config(leverage="6", margin="isolated"),
        ]
    )
    assert disagree.document["positions"][0]["leverage"] is None
    assert "leverage_conflict" in disagree.document["incomplete_reasons"]
    filled = _build(
        symbol_config_rows=[
            {"symbol": "BTCUSDT", "marginType": "isolated"},
            {"symbol": "BTCUSDT", "leverage": "4"},
        ]
    )
    assert filled.document["positions"][0]["leverage"] == 4
    assert filled.document["positions"][0]["margin_mode"] == "isolated"
    same = _build(symbol_config_rows=[_config(), _config()])
    assert same.document["positions"][0]["leverage"] == 5
    assert _build(symbol_config_rows=[{"symbol": "x"}]).reason == "bad_type"
    assert (
        _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": True}]).document["positions"][0][
            "leverage"
        ]
        is None
    )
    assert (
        "bad_leverage"
        in _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": "nope"}]).document[
            "incomplete_reasons"
        ]
    )
    assert (
        "bad_leverage"
        in _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": 0}]).document["incomplete_reasons"]
    )
    assert (
        "bad_leverage"
        in _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": 1.5}]).document["incomplete_reasons"]
    )
    assert (
        _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": 8}]).document["positions"][0]["leverage"]
        == 8
    )


def test_brackets_and_order_shapes() -> None:
    empty = _build(leverage_bracket_rows=[], fetched_at_ms=_times(leverage_brackets=NOW))
    assert empty.document["maintenance_margin_rate"] == "0.004"
    assert "bad_brackets" not in empty.document["incomplete_reasons"]
    flat = _build(
        leverage_bracket_rows=[{"maintMarginRatio": "0.01"}],
        fetched_at_ms=_times(leverage_brackets=NOW),
        maintenance_margin_rate=0.004,
    )
    assert flat.document["maintenance_margin_rate"] == "0.01"
    bad_shapes = (
        [{"brackets": "nope"}],
        [{"brackets": []}],
        [{"brackets": ["nope"]}],
        [{"brackets": [{"notionalCap": "1"}]}],
        [{"brackets": [{"maintMarginRatio": "0"}]}],
        [{"maintMarginRatio": "2"}],
        [{"maintMarginRatio": "nope"}],
    )
    for rows in bad_shapes:
        built = _build(leverage_bracket_rows=rows, fetched_at_ms=_times(leverage_brackets=NOW))
        assert built.document["maintenance_margin_rate"] is None
        assert "bad_brackets" in built.document["incomplete_reasons"]
    for status in ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "FILLED", "REJECTED"):
        done = _build(open_order_rows=[_stop(status=status, reduceOnly="false", price="1", origQty="1")])
        assert done.document is not None
        assert done.document["pending_orders"] == []
        assert done.document["complete"] is True
    for status in ("CANCELLED", "FINISHED", "TRIGGERED"):
        unknown = _build(
            position_rows=[],
            open_order_rows=[
                _stop(status=status, reduceOnly="false", price="1", origQty="1", executedQty="0")
            ],
        )
        assert unknown.document is not None
        assert unknown.document["pending_orders"] == []
        assert unknown.document["complete"] is False
        assert "unknown_order_state" in unknown.document["incomplete_reasons"]
    working = _build(
        position_rows=[],
        open_order_rows=[
            _stop(
                status="PARTIALLY_FILLED",
                type="LIMIT",
                side="SELL",
                reduceOnly="false",
                price="3",
                origQty="1",
                executedQty="0.2",
            )
        ],
    )
    assert working.document is not None
    assert working.document["pending_orders"][0]["side"] == "short"
    for status in ("ACCEPTED", "PENDING_NEW", "WORKING"):
        refused = _build(
            position_rows=[],
            open_order_rows=[
                _stop(
                    status=status,
                    type="LIMIT",
                    side="SELL",
                    reduceOnly="false",
                    price="3",
                    origQty="1",
                    executedQty="0",
                )
            ],
        )
        assert refused.document is not None
        assert refused.document["pending_orders"] == []
        assert refused.document["complete"] is False
    for overrides in (
        {"status": "MYSTERY"},
        {"status": 1},
        {"status": ""},
        {"symbol": "x"},
        {"side": "HOLD"},
        {"positionSide": "HEDGE"},
        {"positionSide": 1},
        {"origQty": "-1"},
        {"executedQty": "nope"},
        {"executedQty": "2", "origQty": "1"},
    ):
        shaped = _build(open_order_rows=[_stop(**overrides)])
        assert shaped.document is not None
        assert shaped.reason == "incomplete"
    invalid_trigger = _build(open_order_rows=[_stop(stopPrice="nope")])
    assert invalid_trigger.document is not None
    assert invalid_trigger.document["positions"][0]["stop"] is None
    assert invalid_trigger.document["positions"][0]["stop_qty"] is None
    assert "unknown_stop_trigger" in invalid_trigger.document["incomplete_reasons"]
    assert _build(open_order_rows=[_stop(price="nope", stopPrice="")]).reason == "incomplete"
    naked = _build(open_order_rows=[{"type": "LIMIT", "reduceOnly": False}])
    assert naked.document is not None
    assert naked.reason == "incomplete"
    zero = _build(
        open_order_rows=[
            {"type": "LIMIT", "reduceOnly": False, "origQty": "0", "executedQty": "0", "status": "NEW"}
        ]
    )
    assert zero.document is not None
    assert zero.document["pending_orders"] == []
    qtyless_row = _stop()
    qtyless_row.pop("origQty")
    qtyless_row.pop("executedQty")
    qtyless = _build(open_order_rows=[qtyless_row])
    assert qtyless.document is not None
    assert qtyless.document["positions"][0]["stop"] is None
    assert qtyless.document["positions"][0]["stop_qty"] is None
    assert "unknown_order_qty" in qtyless.document["incomplete_reasons"]
    blank_price = _build(open_order_rows=[_stop(stopPrice="0", triggerPrice="")])
    assert blank_price.document["positions"][0]["stop"] is None
    typed = _build(open_order_rows=[_stop(type="STOP", stopPrice="46000", price="47000")])
    assert typed.document["positions"][0]["stop"] is None
    assert typed.document["positions"][0]["stop_qty"] is None
    assert "unverified_stop_type" in typed.document["incomplete_reasons"]
    trailing = _build(open_order_rows=[_stop(type="TRAILING_STOP_MARKET")])
    assert trailing.document["positions"][0]["stop"] is None
    other_side = _build(open_order_rows=[_stop(positionSide="SHORT")])
    assert other_side.document["positions"][0]["stop"] is None
    closed = _build(
        open_order_rows=[
            _stop(closePosition=True, reduceOnly=False, origQty="0", executedQty="0", stopPrice="45000")
        ]
    )
    assert closed.document["positions"][0]["close_position"] is True
    flags = _build(open_order_rows=[_stop(reduceOnly=False, closePosition=False, price="49000")])
    assert flags.document["pending_orders"] == []
    assert flags.document["positions"][0]["stop"] is None
    assert "unknown_order_shape" in flags.document["incomplete_reasons"]
    truthy = _build(open_order_rows=[_stop(reduceOnly="TRUE")])
    assert truthy.document["positions"][0]["stop"] == "49000"
    ignored = _build(open_order_rows=[_stop(reduceOnly=2)])
    assert ignored.document["positions"][0]["stop"] is None


def test_short_stop_tie_uses_the_higher_price() -> None:
    built = _build(
        position_rows=[_position(positionAmt="-1", entryPrice="100")],
        open_order_rows=[
            _stop(side="BUY", origQty="1", stopPrice="90"),
            _stop(side="BUY", origQty="1", stopPrice="110"),
        ],
    )
    assert built.document["positions"][0]["stop"] == "90"
    long_tie = _build(
        position_rows=[_position(positionAmt="1", entryPrice="100")],
        open_order_rows=[
            _stop(side="SELL", origQty="1", stopPrice="110"),
            _stop(side="SELL", origQty="1", stopPrice="90"),
        ],
    )
    assert long_tie.document["positions"][0]["stop"] == "110"
    algo_pending = _build(
        position_rows=[],
        open_order_rows=[],
        algo_order_rows=[
            {
                "symbol": "ETHUSDT",
                "orderType": "LIMIT",
                "side": "BUY",
                "algoStatus": "NEW",
                "algoId": 88002,
                "quantity": "2",
                "price": "10",
                "reduceOnly": "false",
                "updateTime": 1,
            }
        ],
        symbol_config_rows=[_config(symbol="ETHUSDT", leverage="5")],
        fetched_at_ms=_times(algo_orders=NOW - 5),
    )
    pending = algo_pending.document["pending_orders"][0]
    assert pending["source"] == "algo_orders"
    assert pending["last_seen_ms"] == NOW - 5
    assert pending["reserved_margin_usdt"] == "4"
    assert "updateTime" not in pending


def test_remaining_builder_branches() -> None:
    assert _build(risk_pct=None).document["risk_pct"] is None
    assert _build(
        fetched_at_ms={"positions": NOW, "open_orders": NOW, "algo_orders": NOW, "symbol_config": NOW}
    ).reason == ("bad_time")
    assert _build(fetched_at_ms={**_times(), "balance": "1"}).reason == "bad_time"  # type: ignore[dict-item]
    omitted = _position()
    del omitted["entryPrice"]
    del omitted["markPrice"]
    assert _build(position_rows=[omitted]).reason == "bad_position"
    marked = _position()
    del marked["markPrice"]
    assert _build(position_rows=[marked]).document["positions"][0]["mark"] is None
    bad_then_good = _build(
        symbol_config_rows=[
            {"symbol": "BTCUSDT", "leverage": "nope", "marginType": "isolated"},
            {"symbol": "BTCUSDT", "leverage": "4", "marginType": "isolated"},
        ]
    )
    assert bad_then_good.document["positions"][0]["leverage"] is None
    conflict_then = _build(
        symbol_config_rows=[_config(leverage="5"), _config(leverage="6"), _config(leverage="7")]
    )
    assert conflict_then.document["positions"][0]["leverage"] is None
    missing_pair = _build(symbol_config_rows=[{"symbol": "BTCUSDT"}, {"symbol": "BTCUSDT"}])
    assert missing_pair.document["positions"][0]["leverage"] is None
    assert missing_pair.document["positions"][0]["margin_mode"] is None
    typeless = {
        "symbol": "ETHUSDT",
        "side": "BUY",
        "status": "NEW",
        "origQty": "1",
        "executedQty": "0",
        "price": "10",
        "reduceOnly": False,
        "orderId": 88021,
    }
    pending = _build(
        position_rows=[],
        open_order_rows=[typeless],
        symbol_config_rows=[_config(symbol="ETHUSDT")],
    )
    assert pending.document is not None
    assert pending.document["pending_orders"] == []
    assert pending.document["complete"] is False
    assert "unknown_order_shape" in pending.document["incomplete_reasons"]
    uncovered = _stop()
    uncovered.pop("positionSide")
    covered = _build(open_order_rows=[uncovered])
    assert covered.document["positions"][0]["stop"] == "49000"
    assert _build(position_rows=[_position(symbol=1)]).reason == "bad_position"  # type: ignore[arg-type]
    negative_zero = _build(balance_rows=[{"asset": "USDT", "balance": "-0", "availableBalance": "0"}])
    assert negative_zero.document["wallet_usdt"] == "0"
    other = object()
    assert (
        _build(balance_rows=[{"asset": "USDT", "balance": other, "availableBalance": "1"}]).reason
        == "bad_balance"
    )


def test_decimal_inputs_and_config_margin_text() -> None:
    built = _build(
        balance_rows=[{"asset": "USDT", "balance": Decimal("10.50"), "availableBalance": 9}],
        maintenance_margin_rate=Decimal("0.004"),
        liquidation_fee_rate=0.0125,
    )
    assert built.document["wallet_usdt"] == "10.5"
    assert built.document["available_usdt"] == "9"
    assert _build(
        balance_rows=[{"asset": "USDT", "balance": float("nan"), "availableBalance": "1"}]
    ).reason == ("bad_balance")
    assert _build(
        balance_rows=[{"asset": "USDT", "balance": Decimal("NaN"), "availableBalance": "1"}]
    ).reason == ("bad_balance")
    assert (
        _build(symbol_config_rows=[{"symbol": "BTCUSDT", "marginType": None}]).document["positions"][0][
            "margin_mode"
        ]
        is None
    )
    assert (
        "bad_margin_mode"
        in _build(symbol_config_rows=[{"symbol": "BTCUSDT", "marginType": 1}]).document["incomplete_reasons"]
    )


def test_writer_and_reader_reject_each_bad_shape(tmp_path: Path) -> None:
    document = _issued()
    plain = tmp_path / "plain"
    plain.mkdir()
    write_account_snapshot(document, plain)
    assert (tmp_path / "plain" / ACCOUNT_SNAPSHOT_NAME).is_file()
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(["nope"], tmp_path / "list")  # type: ignore[arg-type]
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    partial = _issued()
    assert partial.document is not None
    sealed = partial._body
    del partial.document["schema"]
    write_account_snapshot(partial, partial_dir)
    assert (partial_dir / ACCOUNT_SNAPSHOT_NAME).read_bytes() == sealed
    big = tmp_path / "big"
    big.mkdir()
    huge = _issued(position_rows=[], open_order_rows=[])
    assert huge.document is not None
    huge.document["pause_reason"] = "a" * 64
    with pytest.raises(AccountSnapshotError, match="too_large"):
        write_account_snapshot(huge, big, settings=_settings(ACCOUNT_SNAPSHOT_MAX_BYTES=128))
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        with pytest.raises(AccountSnapshotError, match="write_failed"):
            write_account_snapshot(document, locked)
    finally:
        locked.chmod(0o700)
    with pytest.raises(AccountSnapshotError, match="not_a_directory"):
        write_account_snapshot(document, tmp_path / "plain" / ACCOUNT_SNAPSHOT_NAME)
    with pytest.raises(AccountSnapshotError, match="not_a_directory"):
        write_account_snapshot(document, "  ")
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(document, True)  # type: ignore[arg-type]
    leaked = AccountSnapshotError("secret value")
    assert str(leaked) == "bad_document"
    assert "secret" not in repr(leaked)
    assert str(AccountSnapshotError(object())) == "bad_document"  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="bad_time"):
        load_account_context(tmp_path / "plain", _settings(), -1)
    with pytest.raises(ValueError, match="bad_time"):
        load_account_context(tmp_path / "plain", _settings(), True)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="settings_type"):
        load_account_context(tmp_path / "plain", object(), NOW)
    assert load_account_context(tmp_path / "plain" / ACCOUNT_SNAPSHOT_NAME, _settings(), NOW).reason == (
        "not_a_directory"
    )
    assert load_account_context(" ", _settings(), NOW).reason == "not_a_directory"
    assert load_account_context(True, _settings(), NOW).reason == "bad_type"  # type: ignore[arg-type]
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    (occupied / ACCOUNT_SNAPSHOT_NAME).mkdir()
    assert load_account_context(occupied, _settings(), NOW).reason == "bad_document"
    bom = tmp_path / "bom"
    bom.mkdir()
    (bom / ACCOUNT_SNAPSHOT_NAME).write_bytes(b"\xef\xbb\xbf{}")
    assert load_account_context(bom, _settings(), NOW).reason == "bad_json"
    assert _plant(tmp_path / "array", []) == "bad_type"
    nested: object = "x"
    for _ in range(10):
        nested = [nested]
    deep = _flat()
    deep["pause_reason"] = nested  # type: ignore[assignment]
    assert _plant(tmp_path / "deep", deep) == "bad_document"
    keyed = _issued()
    assert keyed.document is not None
    sealed_key = keyed._body
    keyed.document[1] = "x"  # type: ignore[index]
    intkey = tmp_path / "intkey"
    intkey.mkdir()
    write_account_snapshot(keyed, intkey)
    assert (intkey / ACCOUNT_SNAPSHOT_NAME).read_bytes() == sealed_key


def test_reader_field_rejections(tmp_path: Path) -> None:
    base = _held()

    def plant(name: str, payload: dict[str, object]) -> str:
        return _plant(tmp_path / name, payload)

    missing = dict(base)
    del missing["schema"]
    assert plant("missing", missing) == "bad_document"
    sections = dict(base)
    sections["sections"] = []
    assert plant("sections", sections) == "bad_type"
    extra_section = _raw(base)
    extra_section["sections"]["note"] = False
    assert plant("section-extra", extra_section) == "unknown_field"
    short_section = _raw(base)
    del short_section["sections"]["balance"]
    assert plant("section-short", short_section) == "bad_document"
    flag = _raw(base)
    flag["sections"]["balance"] = 1
    assert plant("flag", flag) == "bad_type"
    fetch_extra = _raw(base)
    fetch_extra["fetched_at_ms"]["note"] = NOW
    assert plant("fetch-extra", fetch_extra) == "unknown_field"
    mismatch = _raw(base)
    del mismatch["fetched_at_ms"]["balance"]
    assert plant("mismatch", mismatch) == "bad_document"
    bad_stamp = _raw(base)
    bad_stamp["fetched_at_ms"]["balance"] = True
    assert plant("stamp", bad_stamp) == "bad_type"
    negative = _raw(base)
    negative["written_at_ms"] = -1
    assert plant("negative", negative) == "bad_number"
    text_time = _raw(base)
    text_time["as_of_ms"] = "1"
    assert plant("text-time", text_time) == "bad_type"
    reasons = _raw(base)
    reasons["incomplete_reasons"] = "hedge_mode"
    assert plant("reasons", reasons) == "bad_type"
    bad_reason = _raw(base)
    bad_reason["incomplete_reasons"] = ["nope"]
    assert plant("bad-reason", bad_reason) == "bad_document"
    duplicate = _raw(base)
    duplicate["incomplete_reasons"] = ["hedge_mode", "hedge_mode"]
    duplicate["complete"] = False
    duplicate["positions"][0]["position_side"] = "LONG"
    assert plant("duplicate", duplicate) == "incomplete"
    positions = _raw(base)
    positions["positions"] = {}
    assert plant("positions", positions) == "bad_type"
    ghost = _raw(_document(position_rows=[], open_order_rows=[]))
    ghost["sections"]["positions"] = False
    del ghost["fetched_at_ms"]["positions"]
    ghost["positions"] = base["positions"]
    ghost["complete"] = True
    assert plant("ghost", ghost) == "bad_document"
    pending = _raw(base)
    pending["pending_orders"] = {}
    assert plant("pending-type", pending) == "bad_type"
    both_missing = _flat()
    both_missing["sections"]["open_orders"] = False
    both_missing["sections"]["algo_orders"] = False
    del both_missing["fetched_at_ms"]["open_orders"]
    del both_missing["fetched_at_ms"]["algo_orders"]
    both_missing["order_sections_present"] = False
    del both_missing["received_at_ms"]["open_orders"]
    del both_missing["received_at_ms"]["algo_orders"]
    both_missing["complete"] = False
    both_missing["incomplete_reasons"] = ["missing_open_orders", "missing_algo_orders"]
    both_missing["pending_orders"] = [
        {
            "entry": "1",
            "last_seen_ms": NOW,
            "leverage": None,
            "qty": "1",
            "reserved_margin_usdt": None,
            "side": "long",
            "source": "open_orders",
            "symbol": "ETHUSDT",
        }
    ]
    assert plant("both-missing", both_missing) == "bad_document"


def test_reader_repairs_and_clamps(tmp_path: Path) -> None:
    payload = _held()
    payload["positions"][0]["last_seen_ms"] = NOW
    payload["as_of_ms"] = NOW
    payload["equity_as_of_ms"] = NOW
    payload["positions"][0]["leverage"] = "5"
    payload["positions"][0]["margin_mode"] = "CROSSED"
    payload["positions"][0]["position_side"] = "both"
    payload["positions"][0]["margin_asset"] = "usdt"
    payload["positions"][0]["isolated_margin"] = "0"
    payload["new_margin_mode"] = "CROSSED"
    payload["x4_mode"] = "block"
    payload["x4_remaining"] = 0
    payload["pause_active"] = False
    payload["pause_reason"] = "week_loss"
    payload["maintenance_margin_rate"] = 0.004
    payload["liquidation_fee_rate"] = "0.0125"
    payload["risk_pct"] = 3
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "clamp"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.as_of_ms == NOW - 4
    assert loaded.context.equity_as_of_ms == NOW
    assert loaded.context.positions[0].last_seen_ms == NOW - 2
    assert loaded.context.positions[0].margin_mode == "cross"
    assert loaded.context.new_margin_mode == "cross"
    assert loaded.context.x4_mode == "block"
    assert loaded.context.risk_pct is None
    uncovered = _held()
    uncovered["positions"][0]["close_position"] = True
    uncovered["positions"][0]["stop_qty"] = "0"
    refresh_body_sha256(uncovered)
    other = tmp_path / "close"
    other.mkdir()
    (other / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(uncovered), encoding="utf-8")
    closed = load_account_context(other, _settings(), NOW)
    assert closed.context is not None
    assert closed.context.positions[0].stop_covered is False
    assert closed.context.positions[0].has_resting_entry is False
    assert closed.reason == "incomplete"
    assert closed.context.complete is False
    blank = _held()
    blank["positions"][0]["position_side"] = None
    blank["positions"][0]["margin_asset"] = None
    blank["incomplete_reasons"] = []
    blank["complete"] = True
    refresh_body_sha256(blank)
    blank_dir = tmp_path / "blank-side"
    blank_dir.mkdir()
    (blank_dir / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(blank), encoding="utf-8")
    repaired = load_account_context(blank_dir, _settings(), NOW)
    assert repaired.reason == "incomplete"
    assert repaired.context is not None
    assert repaired.context.complete is False
    twins = _held()
    second = dict(twins["positions"][0])
    second["symbol"] = "ETHUSDT"
    twins["positions"] = [twins["positions"][0], dict(twins["positions"][0])]
    twins["positions"][1]["symbol"] = "BTCUSDT"
    twin_dir = tmp_path / "twins"
    assert _plant(twin_dir, twins) == "duplicate_symbol"


def test_reader_numeric_edges(tmp_path: Path) -> None:
    payload = _flat()
    payload["wallet_usdt"] = True
    assert _plant(tmp_path / "bool", payload) == "bad_type"
    payload = _flat()
    payload["wallet_usdt"] = ""
    assert _plant(tmp_path / "empty", payload) == "bad_number"
    payload = _flat()
    payload["wallet_usdt"] = "1" * 129
    assert _plant(tmp_path / "long", payload) == "bad_number"
    payload = _flat()
    payload["wallet_usdt"] = "abc"
    assert _plant(tmp_path / "abc", payload) == "bad_number"
    payload = _flat()
    payload["wallet_usdt"] = 10.5
    payload["available_usdt"] = 1
    assert _plant(tmp_path / "float", payload) == "ok"
    payload = _flat()
    payload["positions"] = []
    payload["risk_pct"] = True
    assert _plant(tmp_path / "risk-bool", payload) == "bad_type"
    payload = _flat()
    payload["maintenance_margin_rate"] = "0"
    assert _plant(tmp_path / "mm-zero", payload) == "bad_number"
    payload = _flat()
    payload["liquidation_fee_rate"] = "1.1"
    assert _plant(tmp_path / "fee", payload) == "bad_liq_fee"
    payload = _flat()
    payload["pause_active"] = 1
    assert _plant(tmp_path / "pause", payload) == "bad_type"
    payload = _flat()
    payload["pause_reason"] = "café"
    assert _plant(tmp_path / "cafe", payload) == "bad_document"
    payload = _flat()
    payload["pause_reason"] = "a" * 65
    assert _plant(tmp_path / "long-reason", payload) == "bad_document"
    payload = _flat()
    payload["x4_mode"] = "WARN"
    assert _plant(tmp_path / "x4", payload) == "bad_document"
    payload = _flat()
    payload["x4_remaining"] = True
    assert _plant(tmp_path / "x4-bool", payload) == "bad_type"
    payload = _flat()
    payload["new_margin_mode"] = 1
    assert _plant(tmp_path / "mode", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["note"] = "x"
    assert _plant(tmp_path / "note", payload) == "unknown_field"
    payload = _held()
    del payload["positions"][0]["qty"]
    assert _plant(tmp_path / "qty", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["symbol"] = "x"
    assert _plant(tmp_path / "symbol", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["side"] = "flat"
    assert _plant(tmp_path / "side", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["qty"] = "0"
    assert _plant(tmp_path / "zero-qty", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["mark"] = "0"
    assert _plant(tmp_path / "mark", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["leverage"] = True
    assert _plant(tmp_path / "lev-bool", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["leverage"] = "nope"
    assert _plant(tmp_path / "lev-text", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["leverage"] = 0
    assert _plant(tmp_path / "lev-zero", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["leverage"] = 1.5
    assert _plant(tmp_path / "lev-float", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["margin_mode"] = "hedge"
    assert _plant(tmp_path / "mode-name", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["isolated_margin"] = "-1"
    assert _plant(tmp_path / "isolated", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["stop"] = "0"
    assert _plant(tmp_path / "stop", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["stop_qty"] = "-1"
    assert _plant(tmp_path / "stop-qty", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["close_position"] = "true"
    assert _plant(tmp_path / "close-flag", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["position_side"] = 1
    assert _plant(tmp_path / "pside", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["position_side"] = "HEDGE"
    assert _plant(tmp_path / "pside-name", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["margin_asset"] = 1
    assert _plant(tmp_path / "asset", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["margin_asset"] = "??"
    assert _plant(tmp_path / "asset-name", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["margin_asset"] = ""
    payload["incomplete_reasons"] = []
    payload["complete"] = True
    assert _plant(tmp_path / "asset-blank", payload) == "incomplete"
    payload = _held()
    payload["positions"][0]["last_seen_ms"] = True
    assert _plant(tmp_path / "seen", payload) == "bad_type"
    payload = _held()
    payload["pending_orders"] = [
        {
            "entry": "1",
            "last_seen_ms": NOW,
            "leverage": "5",
            "qty": "2",
            "reserved_margin_usdt": "1",
            "side": "short",
            "source": "open_orders",
            "symbol": "ethusdt",
        }
    ]
    folder = tmp_path / "pending-ok"
    folder.mkdir()
    refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.pending_orders[0].symbol == "ETHUSDT"
    assert loaded.context.pending_orders[0].reserved_margin_usdt == 0.4
    assert loaded.context.pending_orders[0].last_seen_ms == NOW - 4
    assert loaded.context.pending_orders[0].reduce_only is False
    payload = _held()
    payload["pending_orders"] = [
        {
            "entry": "1",
            "last_seen_ms": NOW,
            "leverage": None,
            "qty": "1",
            "reserved_margin_usdt": None,
            "side": "flat",
            "source": "open_orders",
            "symbol": "ETHUSDT",
        }
    ]
    assert _plant(tmp_path / "pending-side", payload) == "bad_document"
    payload = _held()
    payload["pending_orders"] = [
        {
            "entry": "1",
            "last_seen_ms": NOW,
            "leverage": None,
            "note": "x",
            "qty": "1",
            "reserved_margin_usdt": None,
            "side": "long",
            "source": "open_orders",
            "symbol": "ETHUSDT",
        }
    ]
    assert _plant(tmp_path / "pending-note", payload) == "unknown_field"
    payload = _held()
    order = {
        "entry": "1",
        "last_seen_ms": NOW,
        "leverage": None,
        "qty": "1",
        "reserved_margin_usdt": None,
        "side": "long",
        "source": "algo_orders",
        "symbol": "ETHUSDT",
    }
    payload["pending_orders"] = [order]
    payload["sections"]["algo_orders"] = False
    del payload["fetched_at_ms"]["algo_orders"]
    assert _plant(tmp_path / "pending-source", payload) == "bad_document"
    order = dict(order)
    order["source"] = "book"
    payload = _held()
    payload["pending_orders"] = [order]
    assert _plant(tmp_path / "pending-book", payload) == "bad_document"


def test_reader_remaining_lines(tmp_path: Path) -> None:
    payload = _flat()
    payload["equity_as_of_ms"] = "now"
    assert _plant(tmp_path / "equity-time", payload) == "bad_type"
    payload = _flat()
    payload["available_usdt"] = "-1"
    assert _plant(tmp_path / "available", payload) == "bad_number"
    payload = _flat()
    payload["maintenance_margin_rate"] = "nope"
    assert _plant(tmp_path / "mm-text", payload) == "bad_number"
    payload = _flat()
    payload["liquidation_fee_rate"] = "nope"
    assert _plant(tmp_path / "fee-text", payload) == "bad_number"
    payload = _flat()
    payload["risk_pct"] = None
    assert _plant(tmp_path / "risk-null", payload) == "ok"
    payload = _flat()
    payload["risk_pct"] = "0"
    assert _plant(tmp_path / "risk-zero", payload) == "risk_pct"
    payload = _flat()
    payload["maintenance_margin_rate"] = None
    assert _plant(tmp_path / "mm-null", payload) == "ok"
    payload = _flat()
    payload["maintenance_margin_rate"] = "1.1"
    assert _plant(tmp_path / "mm-high", payload) == "bad_number"
    payload = _flat()
    payload["new_margin_mode"] = None
    assert _plant(tmp_path / "mode-null", payload) == "ok"
    payload = _held()
    payload["positions"] = ["nope"]
    assert _plant(tmp_path / "pos-item", payload) == "bad_type"
    payload = _held()
    payload["positions"][0]["symbol"] = 1
    assert _plant(tmp_path / "pos-symbol", payload) == "bad_document"
    payload = _held()
    payload["positions"][0]["entry"] = "0"
    assert _plant(tmp_path / "entry", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["liquidation_price"] = "-1"
    assert _plant(tmp_path / "liq", payload) == "bad_number"
    payload = _held()
    payload["positions"][0]["margin_asset"] = "BUSD"
    payload["incomplete_reasons"] = []
    payload["complete"] = True
    assert _plant(tmp_path / "busd", payload) == "incomplete"
    payload = _held()
    payload["pending_orders"] = ["nope"]
    assert _plant(tmp_path / "pend-item", payload) == "bad_type"
    order = {
        "entry": "1",
        "last_seen_ms": NOW,
        "leverage": None,
        "qty": "1",
        "reserved_margin_usdt": None,
        "side": "long",
        "source": "open_orders",
        "symbol": "ETHUSDT",
    }
    missing = dict(order)
    del missing["qty"]
    payload = _held()
    payload["pending_orders"] = [missing]
    assert _plant(tmp_path / "pend-key", payload) == "bad_document"
    bad_symbol = dict(order)
    bad_symbol["symbol"] = 1
    payload = _held()
    payload["pending_orders"] = [bad_symbol]
    assert _plant(tmp_path / "pend-symbol", payload) == "bad_document"
    bad_qty = dict(order)
    bad_qty["qty"] = "0"
    payload = _held()
    payload["pending_orders"] = [bad_qty]
    assert _plant(tmp_path / "pend-qty", payload) == "bad_number"
    bad_entry = dict(order)
    bad_entry["entry"] = "nope"
    payload = _held()
    payload["pending_orders"] = [bad_entry]
    assert _plant(tmp_path / "pend-entry", payload) == "bad_number"
    bad_leverage = dict(order)
    bad_leverage["leverage"] = "nope"
    payload = _held()
    payload["pending_orders"] = [bad_leverage]
    assert _plant(tmp_path / "pend-lev", payload) == "bad_number"
    bad_reserved = dict(order)
    bad_reserved["reserved_margin_usdt"] = "nope"
    payload = _held()
    payload["pending_orders"] = [bad_reserved]
    assert _plant(tmp_path / "pend-reserved", payload) == "bad_number"
    bad_seen = dict(order)
    bad_seen["last_seen_ms"] = "now"
    payload = _held()
    payload["pending_orders"] = [bad_seen]
    assert _plant(tmp_path / "pend-seen", payload) == "bad_type"
    pending_doc = _issued(
        position_rows=[],
        open_order_rows=[_stop(type="LIMIT", side="BUY", reduceOnly="false", price="100", origQty="2")],
    )
    folder = tmp_path / "pending-write"
    folder.mkdir()
    written = write_account_snapshot(pending_doc, folder)
    assert '"reserved_margin_usdt":"40"' in written.read_text(encoding="utf-8")
    assert pending_doc.document is not None
    pending_row = pending_doc.document["pending_orders"][0]
    assert isinstance(pending_row, dict)
    pending_row["leverage"] = None
    pending_row["reserved_margin_usdt"] = None
    bare = tmp_path / "pending-bare"
    bare.mkdir()
    bare_text = write_account_snapshot(pending_doc, bare).read_text(encoding="utf-8")
    assert '"leverage":null' not in bare_text
    assert bare_text == written.read_text(encoding="utf-8")
    zeroed = _issued(position_rows=[], open_order_rows=[])
    assert zeroed.document is not None
    zeroed.document["wallet_usdt"] = Decimal("-0")
    zeroed.document["available_usdt"] = Decimal("0.0")
    zero_dir = tmp_path / "negzero"
    zero_dir.mkdir()
    text = write_account_snapshot(zeroed, zero_dir).read_text(encoding="utf-8")
    assert text == zeroed._body.decode("utf-8")


def test_oserror_while_reading_stays_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "book"
    folder.mkdir()
    write_account_snapshot(_issued(position_rows=[], open_order_rows=[]), folder)
    target = folder / ACCOUNT_SNAPSHOT_NAME
    original_stat = os.fstat

    def _boom(fd: int) -> os.stat_result:
        raise OSError("hidden")

    monkeypatch.setattr(os, "fstat", _boom)
    failed = load_account_context(folder, _settings(), NOW)
    assert failed.reason == "bad_document"
    assert "hidden" not in repr(failed)
    monkeypatch.setattr(os, "fstat", original_stat)

    def _unreadable(fd: int, size: int) -> bytes:
        raise OSError("hidden-bytes")

    monkeypatch.setattr(os, "read", _unreadable)
    failed = load_account_context(folder, _settings(), NOW)
    assert failed.reason == "bad_document"
    assert "hidden-bytes" not in repr(failed)
    mode = target.stat().st_mode
    assert stat.S_ISREG(mode)


def test_writer_accepts_decimal_and_rejects_non_finite(tmp_path: Path) -> None:
    issued = _issued(position_rows=[], open_order_rows=[])
    payload = issued.document
    assert payload is not None
    sealed = issued._body
    payload["wallet_usdt"] = Decimal("10.00")
    payload["available_usdt"] = Decimal("1.2300")
    decimal_dir = tmp_path / "decimal"
    decimal_dir.mkdir()
    path = write_account_snapshot(issued, decimal_dir)
    assert path.read_bytes() == sealed
    payload["wallet_usdt"] = Decimal("NaN")
    rejected = tmp_path / "rejected"
    rejected.mkdir()
    write_account_snapshot(issued, rejected)
    assert rejected.joinpath(ACCOUNT_SNAPSHOT_NAME).read_bytes() == sealed
