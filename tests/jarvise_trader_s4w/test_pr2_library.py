"""PR-2 deferred snapshot rules: order shape, hedge mode, and stop agreement."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _build,
    _issued,
    _settings,
    _stop,
)
from tests.jarvise_trader_s2b.test_account_snapshot_r4 import _algo

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    AccountSnapshotError,
    load_account_context,
    refresh_body_sha256,
    remove_account_snapshot,
)
from jarvise_trader.catalog import settings_catalog


def _plant(folder: Path, mutate) -> None:
    built = _issued()
    payload = json.loads(json.dumps(built.document))
    mutate(payload)
    refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _reasons(built: object) -> list[str]:
    document = getattr(built, "document", None)
    assert isinstance(document, dict)
    reasons = document["incomplete_reasons"]
    assert isinstance(reasons, list)
    return reasons


def test_zero_quantity_take_profit_is_unknown_on_both_books() -> None:
    regular = _stop(
        type="TAKE_PROFIT_MARKET",
        origQty="0",
        executedQty="0",
        workingType="MARK_PRICE",
        stopPrice="52000",
        orderId=4401,
    )
    algo = _algo(
        orderType="TAKE_PROFIT_MARKET",
        quantity="0",
        workingType="MARK_PRICE",
        triggerPrice="52000",
        algoId=4402,
    )
    for name, orders, algos in (
        ("regular", [regular], []),
        ("algo", [], [algo]),
    ):
        built = _build(open_order_rows=orders, algo_order_rows=algos)
        assert "unknown_order_shape" in _reasons(built), name
        assert built.document["pending_orders"] == []


def test_close_all_take_profit_with_zero_quantity_is_not_an_unknown_shape() -> None:
    regular = _stop(
        type="TAKE_PROFIT_MARKET",
        origQty="0",
        executedQty="0",
        reduceOnly="false",
        closePosition="true",
        workingType="MARK_PRICE",
        stopPrice="52000",
        orderId=4403,
    )
    algo = _algo(
        orderType="TAKE_PROFIT_MARKET",
        quantity="0",
        reduceOnly="false",
        closePosition="true",
        workingType="MARK_PRICE",
        triggerPrice="52000",
        algoId=4404,
    )
    for orders, algos in (([regular], []), ([], [algo])):
        built = _build(open_order_rows=orders, algo_order_rows=algos)
        assert "unknown_order_shape" not in _reasons(built)
        assert built.document["pending_orders"] == []
        assert built.document["positions"][0]["stop"] is None


def test_close_position_and_reduce_only_together_are_unknown() -> None:
    regular = _stop(reduceOnly="true", closePosition="true", orderId=4405)
    algo = _algo(reduceOnly="true", closePosition="true", algoId=4406)
    for orders, algos in (([regular], []), ([], [algo])):
        built = _build(open_order_rows=orders, algo_order_rows=algos)
        assert "unknown_order_shape" in _reasons(built)
        assert built.document["positions"][0]["stop"] is None


def test_missing_algo_type_is_unknown_for_stops_and_take_profits() -> None:
    stop = _algo()
    stop.pop("algoType")
    take = _algo(
        orderType="TAKE_PROFIT_MARKET",
        triggerPrice="52000",
        workingType="MARK_PRICE",
        algoId=4407,
    )
    take.pop("algoType")
    for row in (stop, take):
        built = _build(open_order_rows=[], algo_order_rows=[row])
        assert "unknown_order_shape" in _reasons(built)


def test_hedge_flag_names_a_flat_leftover_long_stop() -> None:
    leftover = _stop(positionSide="LONG", side="SELL", orderId=4408)
    hedge = _build(
        position_rows=[],
        open_order_rows=[leftover],
        dual_side_position=True,
    )
    assert hedge.document["complete"] is False
    assert "hedge_mode" in _reasons(hedge)
    assert "orphan_stop" in hedge.document["warnings"]
    assert "unknown_order_shape" not in _reasons(hedge)
    inferred = _build(position_rows=[], open_order_rows=[leftover])
    assert "unknown_order_shape" in _reasons(inferred)
    assert "hedge_mode" not in _reasons(inferred)
    one_way = _build(
        position_rows=[],
        open_order_rows=[dict(leftover)],
        dual_side_position=False,
    )
    assert "unknown_order_shape" in _reasons(one_way)


def test_dual_side_flag_must_be_a_bool() -> None:
    built = _build(dual_side_position="true")
    assert built.usable is False
    assert built.reason == "bad_status"


def test_builder_stores_the_same_stop_as_the_covering_order() -> None:
    document = _issued().document
    assert document is not None
    position = document["positions"][0]
    assert isinstance(position, dict)
    guards = position["protective_stops"]
    assert isinstance(guards, list) and guards
    assert position["stop"] == guards[0]["price"]


@pytest.mark.parametrize("price", ["48000", "50000"])
def test_resealed_stop_disagreement_rejects_the_file(tmp_path: Path, price: str) -> None:
    folder = tmp_path / price
    folder.mkdir()

    def _mutate(payload: dict[str, object]) -> None:
        positions = payload["positions"]
        assert isinstance(positions, list)
        row = positions[0]
        assert isinstance(row, dict)
        row["stop"] = price

    _plant(folder, _mutate)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_document"


def test_resealed_equal_stop_text_still_loads(tmp_path: Path) -> None:
    folder = tmp_path / "equal"
    folder.mkdir()

    def _mutate(payload: dict[str, object]) -> None:
        positions = payload["positions"]
        assert isinstance(positions, list)
        row = positions[0]
        assert isinstance(row, dict)
        row["stop"] = "49000.0"

    _plant(folder, _mutate)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


def test_stop_liq_min_ticks_note_says_strictly_more_than() -> None:
    spec = next(item for item in settings_catalog() if item.key == "STOP_LIQ_MIN_TICKS")
    assert spec.default == 1
    assert "strictly more than" in spec.notes


def test_remove_absent_snapshot_is_success(tmp_path: Path) -> None:
    folder = tmp_path / "absent"
    folder.mkdir()
    remove_account_snapshot(folder)


def test_remove_snapshot_file(tmp_path: Path) -> None:
    folder = tmp_path / "file"
    folder.mkdir()
    target = folder / ACCOUNT_SNAPSHOT_NAME
    target.write_text("{}", encoding="utf-8")
    remove_account_snapshot(folder)
    assert not target.exists()


def test_remove_symlink_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "link"
    folder.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("keep", encoding="utf-8")
    (folder / ACCOUNT_SNAPSHOT_NAME).symlink_to(outside)
    with pytest.raises(AccountSnapshotError) as exc:
        remove_account_snapshot(folder)
    assert exc.value.reason == "symlink"
    assert outside.read_text(encoding="utf-8") == "keep"


def test_remove_fifo_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "fifo"
    folder.mkdir()
    os.mkfifo(folder / ACCOUNT_SNAPSHOT_NAME)
    with pytest.raises(AccountSnapshotError) as exc:
        remove_account_snapshot(folder)
    assert exc.value.reason == "write_failed"


def test_remove_unlink_race_is_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "race"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text("{}", encoding="utf-8")

    def _missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(os, "unlink", _missing)
    remove_account_snapshot(folder)


def test_remove_unlink_oserror_is_write_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "unlink"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text("{}", encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError

    monkeypatch.setattr(os, "unlink", _boom)
    with pytest.raises(AccountSnapshotError) as exc:
        remove_account_snapshot(folder)
    assert exc.value.reason == "write_failed"


def test_remove_dir_sync_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "sync"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text("{}", encoding="utf-8")

    def _boom(_fd: int) -> None:
        raise OSError

    monkeypatch.setattr(os, "fsync", _boom)
    with pytest.raises(AccountSnapshotError) as exc:
        remove_account_snapshot(folder)
    assert exc.value.reason == "dir_sync_failed"
