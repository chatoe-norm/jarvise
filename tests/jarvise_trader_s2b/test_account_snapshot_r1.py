"""Codex round-1 regressions for the account snapshot. One test name per finding."""

from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    SECRET,
    _build,
    _config,
    _issued,
    _position,
    _settings,
    _stop,
    _times,
)

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    AccountSnapshotError,
    SnapshotNumberError,
    _os_flag,
    load_account_context,
    write_account_snapshot,
)
from jarvise_trader.account_source import AccountSnapshotBuild, build_account_snapshot

_CAP = 262144


def _folder(tmp_path: Path, name: str = "book") -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _save(folder: Path, build: AccountSnapshotBuild) -> None:
    write_account_snapshot(build, folder)


def _raw(folder: Path) -> dict[str, object]:
    return json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))


def _put(folder: Path, payload: object) -> None:
    if isinstance(payload, dict) and "body_sha256" in payload:
        from jarvise_trader.account_snapshot import refresh_body_sha256

        refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")


def _put_text(folder: Path, text: str) -> None:
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(text, encoding="utf-8")


def _limit(**overrides: object) -> dict[str, object]:
    row = _stop(
        type="LIMIT",
        side="BUY",
        reduceOnly="false",
        price="100",
        origQty="2",
        executedQty="0",
        status="NEW",
    )
    row.pop("stopPrice", None)
    row.update(overrides)
    return row


def test_r1_h1_triggerless_stop_is_not_merged_with_a_valid_stop(tmp_path: Path) -> None:
    valid = _stop(origQty="0.001", stopPrice="49000")
    triggerless = _stop(origQty="0.009", stopPrice="48000")
    triggerless.pop("stopPrice")
    built = _build(position_rows=[_position(positionAmt="0.01")], open_order_rows=[valid, triggerless])
    assert built.document is not None
    position = built.document["positions"][0]
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_stop_trigger" in built.document["incomplete_reasons"]
    folder = _folder(tmp_path)
    _save(folder, built)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert loaded.context.positions[0].stop is None
    assert loaded.context.positions[0].stop_covered is False


def test_r1_h1_triggerless_close_position_does_not_promote_a_partial_stop(tmp_path: Path) -> None:
    partial = _stop(origQty="0.001", stopPrice="47000")
    closing = _stop(closePosition="true", origQty="0", executedQty="0", stopPrice="45000")
    closing.pop("stopPrice")
    built = _build(open_order_rows=[partial, closing])
    assert built.document is not None
    position = built.document["positions"][0]
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_stop_trigger" in built.document["incomplete_reasons"]
    folder = _folder(tmp_path)
    _save(folder, built)
    payload = _raw(folder)
    positions = payload["positions"]
    assert isinstance(positions, list)
    positions[0]["stop"] = None
    positions[0]["stop_qty"] = "0.01"
    positions[0]["close_position"] = True
    payload["incomplete_reasons"] = []
    payload["complete"] = True
    _put(folder, payload)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert loaded.context.positions[0].stop is None
    assert loaded.context.positions[0].stop_covered is False
    assert loaded.context.positions[0].has_resting_entry is False


def test_r1_h2_exact_duplicate_counts_once_and_ids_are_not_persisted() -> None:
    row = _stop(orderId=424242, origQty="0.01", stopPrice="49000")
    twin = dict(row)
    twin["orderId"] = "424242"
    assert row["orderId"] != _stop()["orderId"]
    built = _build(open_order_rows=[row, twin])
    assert built.document is not None
    assert built.document["positions"][0]["stop_qty"] == "0.01"
    assert built.document["complete"] is True
    rendered = json.dumps(built.document)
    assert "424242" not in rendered
    assert SECRET not in rendered


def test_r1_h2_conflicting_duplicate_drops_both_prices() -> None:
    left = _stop(orderId=515151, stopPrice="49000", origQty="0.01")
    right = _stop(orderId="515151", stopPrice="47000", origQty="0.01")
    built = _build(open_order_rows=[left, right])
    assert built.document is not None
    assert built.document["positions"][0]["stop"] is None
    assert built.document["positions"][0]["stop_qty"] is None
    assert "conflicting_order" in built.document["incomplete_reasons"]
    assert "49000" not in json.dumps(built.document["positions"])
    pending = _build(
        position_rows=[], open_order_rows=[_limit(orderId=616161), _limit(orderId=616161, price="90")]
    )
    assert pending.document is not None
    assert pending.document["pending_orders"] == []
    assert "conflicting_order" in pending.document["incomplete_reasons"]


def test_r1_h2_missing_identity_leaves_coverage_unknown() -> None:
    protective = _stop(origQty="0.01", stopPrice="49000")
    protective.pop("orderId")
    built = _build(open_order_rows=[protective])
    assert built.document is not None
    assert built.document["positions"][0]["stop"] is None
    assert "missing_order_identity" in built.document["incomplete_reasons"]
    resting = _limit()
    resting.pop("orderId")
    missing = _build(position_rows=[], open_order_rows=[resting])
    assert missing.document is not None
    assert missing.document["pending_orders"] == []
    assert "missing_order_identity" in missing.document["incomplete_reasons"]
    repeated = _limit(orderId=717171, origQty="2", price="100")
    once = _build(position_rows=[], open_order_rows=[repeated, dict(repeated)])
    assert once.document is not None
    assert len(once.document["pending_orders"]) == 1
    assert once.document["pending_orders"][0]["qty"] == "2"


def test_r1_h3_partial_fill_without_executed_qty_is_unknown() -> None:
    partial = _stop(status="PARTIALLY_FILLED", origQty="0.01", stopPrice="49000")
    partial.pop("executedQty")
    built = _build(open_order_rows=[partial])
    assert built.document is not None
    assert built.document["positions"][0]["stop"] is None
    assert built.document["positions"][0]["stop_qty"] is None
    assert "unknown_order_qty" in built.document["incomplete_reasons"]
    explicit_zero = _stop(status="PARTIALLY_FILLED", executedQty="0", origQty="0.01")
    zeroed = _build(open_order_rows=[explicit_zero])
    assert zeroed.document is not None
    assert zeroed.document["positions"][0]["stop_qty"] is None
    fresh = _stop(status="NEW", origQty="0.01")
    fresh.pop("executedQty")
    absent = _build(open_order_rows=[fresh])
    assert absent.document is not None
    assert absent.document["positions"][0]["stop_qty"] is None


def test_r1_h3_algo_triggered_or_unknown_state_is_not_full_quantity() -> None:
    triggered = {
        "symbol": "BTCUSDT",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": "true",
        "triggerPrice": "49000",
        "quantity": "0.01",
        "algoStatus": "TRIGGERED",
        "algoId": 88011,
    }
    built = _build(open_order_rows=[], algo_order_rows=[triggered])
    assert built.document is not None
    assert built.document["positions"][0]["stop"] is None
    assert built.document["positions"][0]["stop_qty"] is None
    assert "unknown_order_qty" in built.document["incomplete_reasons"]
    mystery = dict(triggered)
    mystery["algoStatus"] = "MYSTERY"
    mystery["algoId"] = 88012
    unknown = _build(open_order_rows=[], algo_order_rows=[mystery])
    assert unknown.document is not None
    assert unknown.document["positions"][0]["stop_qty"] is None
    filled = dict(triggered)
    filled["algoStatus"] = "NEW"
    filled["algoId"] = 88013
    filled["executedQty"] = "0.01"
    moved = _build(open_order_rows=[], algo_order_rows=[filled])
    assert moved.document is not None
    assert moved.document["positions"][0]["stop_qty"] is None


def test_r1_m4_enum_containers_do_not_escape(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _save(folder, _issued())
    payload = _raw(folder)
    positions = payload["positions"]
    assert isinstance(positions, list)
    for key in ("side", "margin_mode", "position_side"):
        for bad in ([], {}):
            broken = json.loads(json.dumps(payload))
            broken["positions"][0][key] = bad
            _put(folder, broken)
            loaded = load_account_context(folder, _settings(), NOW)
            assert loaded.context is None
            assert loaded.reason in {"bad_document", "bad_type"}
            assert SECRET not in repr(loaded)
    pending_doc = _issued(position_rows=[], open_order_rows=[_limit()])
    _save(folder, pending_doc)
    pending_payload = _raw(folder)
    for key in ("side", "source"):
        for bad in ([], {}):
            broken = json.loads(json.dumps(pending_payload))
            broken["pending_orders"][0][key] = bad
            _put(folder, broken)
            loaded = load_account_context(folder, _settings(), NOW)
            assert loaded.context is None
    for key in ("x4_mode", "new_margin_mode", "pause_reason"):
        for bad in ([], {}):
            broken = json.loads(json.dumps(payload))
            broken[key] = bad
            _put(folder, broken)
            loaded = load_account_context(folder, _settings(), NOW)
            assert loaded.context is None
    for bad in ([], {}):
        broken = json.loads(json.dumps(payload))
        broken["incomplete_reasons"] = [bad]
        _put(folder, broken)
        loaded = load_account_context(folder, _settings(), NOW)
        assert loaded.context is None
        assert loaded.reason == "bad_document"
    for value in ([], {}):
        assert (
            build_account_snapshot(
                balance_rows=[{"asset": "USDT", "balance": "1", "availableBalance": "1"}],
                position_rows=[],
                open_order_rows=[],
                algo_order_rows=[],
                fetched_at_ms=_times(),
                written_at_ms=NOW,
                x4_mode=value,  # type: ignore[arg-type]
            ).reason
            == "bad_status"
        )
        assert _build(position_rows=[_position(positionSide=value)]).document is None
        shaped = _build(open_order_rows=[_stop(side=value)])
        assert shaped.document is not None
        assert shaped.document["complete"] is False
        assert shaped.document["pending_orders"] == []
        assert shaped.document["positions"][0]["stop"] is None
        margin = _build(symbol_config_rows=[_config(margin=value)])  # type: ignore[arg-type]
        assert margin.document is None or margin.document["complete"] is False
        assert _build(new_margin_mode=value).document is None  # type: ignore[arg-type]


def test_r1_m4_nested_json_is_rejected_without_escaping(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    _put_text(folder, '{"a":' * 9 + "1" + "}" * 9)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_document"
    _put_text(folder, "[" * 10_000 + "]" * 10_000)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_document"
    _put_text(folder, '{"note":"quote\\\\inside"}')
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason in {"bad_document", "bad_schema", "bad_type", "unknown_field"}
    assert "quote" not in repr(loaded)


def test_r1_m4_recursion_and_type_errors_stay_inside_the_reader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder(tmp_path)
    _save(folder, _issued())

    def _recurse(*_args: object, **_kwargs: object) -> object:
        raise RecursionError(SECRET)

    monkeypatch.setattr("jarvise_trader.account_snapshot.json.loads", _recurse)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_json"
    assert SECRET not in repr(loaded)
    monkeypatch.undo()

    def _typed(*_args: object, **_kwargs: object) -> object:
        raise TypeError(SECRET)

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _typed)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.reason == "bad_type"
    assert SECRET not in repr(loaded)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(_issued(), folder)
    monkeypatch.undo()

    def _number(*_args: object, **_kwargs: object) -> object:
        raise RecursionError(SECRET)

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _number)
    with pytest.raises(AccountSnapshotError, match="bad_document") as raised:
        write_account_snapshot(_issued(), folder)
    assert SECRET not in str(raised.value)


def test_r1_m5_extreme_exponents_are_rejected() -> None:
    tiny = _build(balance_rows=[{"asset": "USDT", "balance": "1e-1000000000", "availableBalance": "1"}])
    assert tiny.document is None
    assert tiny.reason == "bad_balance"
    qty = _build(position_rows=[_position(positionAmt="1e-400")])
    assert qty.document is None
    huge = _build(balance_rows=[{"asset": "USDT", "balance": "1e400", "availableBalance": "1"}])
    assert huge.document is None
    wide = _settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP=10_000)
    assert (
        _build(
            balance_rows=[{"asset": "USDT", "balance": "1e400", "availableBalance": "1"}],
            settings=wide,
        ).document
        is None
    )
    assert (
        _build(
            balance_rows=[{"asset": "USDT", "balance": "1e-400", "availableBalance": "1"}],
            settings=wide,
        ).document
        is None
    )
    assert (
        _build(
            balance_rows=[{"asset": "USDT", "balance": "1" + "0" * 20, "availableBalance": "1"}],
        ).document
        is None
    )
    assert (
        _build(
            balance_rows=[{"asset": "USDT", "balance": "1.0000000000000000001", "availableBalance": "1"}],
        ).document
        is None
    )


def test_r1_m5_overflowed_reserved_margin_is_not_formatted(tmp_path: Path) -> None:
    order = _limit(price="1e18", origQty="1e18")
    built = _build(position_rows=[], open_order_rows=[order])
    assert built.document is None
    assert built.reason == "bad_number"
    folder = _folder(tmp_path)
    _save(folder, _issued(position_rows=[], open_order_rows=[_limit(price="100", origQty="2")]))
    payload = _raw(folder)
    payload["pending_orders"][0]["qty"] = "1e18"
    payload["pending_orders"][0]["entry"] = "1e18"
    _put(folder, payload)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_number"
    assert "1e18" not in repr(loaded)


def test_r1_m6_ancestor_and_final_symlinks_are_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "child").mkdir(parents=True)
    link = tmp_path / "via"
    link.symlink_to(real, target_is_directory=True)
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET, encoding="utf-8")
    with pytest.raises(AccountSnapshotError, match="symlink"):
        write_account_snapshot(_issued(), link / "child")
    loaded = load_account_context(link / "child", _settings(), NOW)
    assert loaded.reason == "symlink"
    assert SECRET not in repr(loaded)
    folder = _folder(tmp_path, "final")
    (folder / ACCOUNT_SNAPSHOT_NAME).symlink_to(secret)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.reason == "symlink"
    assert SECRET not in repr(loaded)
    with pytest.raises(AccountSnapshotError, match="symlink"):
        write_account_snapshot(_issued(), folder)
    assert not any(path.name.endswith(".tmp") for path in folder.iterdir())


@pytest.mark.raw_reader
def test_r1_m6_symlink_swap_and_short_read_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder(tmp_path)
    _save(folder, _issued())
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET, encoding="utf-8")
    real_open = os.open

    def _swap(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == ACCOUNT_SNAPSHOT_NAME:
            target = folder / ACCOUNT_SNAPSHOT_NAME
            if target.is_file() and not target.is_symlink():
                target.unlink()
                target.symlink_to(secret)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _swap)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.reason == "symlink"
    assert SECRET not in repr(loaded)
    monkeypatch.undo()
    grown = _folder(tmp_path, "grown")
    _save(grown, _issued())
    real_read = os.read

    def _grow(fd: int, size: int) -> bytes:
        if size > _CAP:
            return b"x" * (_CAP + 1)
        return real_read(fd, size)

    monkeypatch.setattr(os, "read", _grow)
    grown.chmod(0o555)
    try:
        loaded = load_account_context(grown, _settings(), NOW)
        assert loaded.reason == "too_large"
        assert loaded.context is None
    finally:
        grown.chmod(0o755)


def test_r1_m6_missing_flag_relative_dir_and_non_regular_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder(tmp_path)
    monkeypatch.chdir(tmp_path)
    relative = Path("book")
    with pytest.raises(AccountSnapshotError, match="bad_path"):
        write_account_snapshot(_issued(), relative)
    assert load_account_context(relative, _settings(), NOW).reason == "bad_path"
    relative = folder
    monkeypatch.setattr("jarvise_trader.account_snapshot._os_flag", lambda _name: None)
    refused = load_account_context(relative, _settings(), NOW)
    assert refused.reason == "unsupported"
    with pytest.raises(AccountSnapshotError, match="unsupported"):
        write_account_snapshot(_issued(), relative)
    monkeypatch.undo()
    nested = _folder(tmp_path, "nested")
    (nested / ACCOUNT_SNAPSHOT_NAME).mkdir()
    loaded = load_account_context(nested, _settings(), NOW)
    assert loaded.reason == "bad_document"

    def _closed(*_args: object, **_kwargs: object) -> int:
        raise OSError("hidden-open")

    monkeypatch.setattr(os, "open", _closed)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.reason == "not_a_directory"
    assert "hidden-open" not in repr(loaded)

    def _zero(*_args: object, **_kwargs: object) -> int:
        return 0

    monkeypatch.undo()
    monkeypatch.setattr(os, "write", _zero)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(_issued(), folder)
    assert not any(path.name.endswith(".tmp") for path in folder.iterdir())


def test_r1_m7_future_section_times_publish_nothing_and_do_not_load(tmp_path: Path) -> None:
    future_orders = _build(fetched_at_ms=_times(open_orders=NOW + 1_000))
    assert future_orders.document is None
    assert future_orders.reason == "future_time"
    future_config = _build(fetched_at_ms=_times(symbol_config=NOW + 1))
    assert future_config.document is None
    assert future_config.reason == "future_time"
    future_brackets = _build(
        leverage_bracket_rows=[],
        fetched_at_ms=_times(leverage_brackets=NOW + 5),
    )
    assert future_brackets.document is None
    assert future_brackets.reason == "future_time"
    folder = _folder(tmp_path)
    _save(folder, _issued())
    payload = _raw(folder)
    fetched = payload["fetched_at_ms"]
    assert isinstance(fetched, dict)
    fetched["open_orders"] = NOW + 1_000
    _put(folder, payload)
    after_publication = load_account_context(folder, _settings(), NOW + 5_000)
    assert after_publication.context is None
    assert after_publication.reason == "future_time"
    payload = _raw(folder)
    fetched_again = payload["fetched_at_ms"]
    assert isinstance(fetched_again, dict)
    fetched_again["open_orders"] = NOW
    positions = payload["positions"]
    assert isinstance(positions, list)
    positions[0]["last_seen_ms"] = NOW + 1_000
    _put(folder, payload)
    ahead_of_reader = load_account_context(folder, _settings(), NOW)
    assert ahead_of_reader.context is None
    assert ahead_of_reader.reason == "future_time"


def test_r1_h2_h3_odd_identity_and_qty_stay_unknown() -> None:
    assert _os_flag("NO_SUCH_FLAG") is None
    assert _os_flag("path") is None
    bare = {
        "symbol": "BTCUSDT",
        "side": "BUY",
        "type": "LIMIT",
        "origQty": "1",
        "executedQty": "0",
        "price": "10",
        "reduceOnly": False,
        "orderId": 88031,
    }
    assert _build(position_rows=[], open_order_rows=[bare]).document is not None
    assert (
        _build(
            position_rows=[],
            open_order_rows=[],
            algo_order_rows=[
                {"symbol": "BTCUSDT", "side": "BUY", "quantity": "1", "price": "10", "algoId": 88041}
            ],
        ).document
        is not None
    )
    priced = _build(open_order_rows=[_stop(type="LIMIT", price="10", stopPrice="nope")])
    assert priced.document is not None
    assert priced.reason == "incomplete"
    assert "unknown_order_shape" in priced.document["incomplete_reasons"]
    assert (
        _build(
            position_rows=[],
            open_order_rows=[
                {
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "type": "LIMIT",
                    "status": "NEW",
                    "origQty": "1",
                    "executedQty": "0",
                    "reduceOnly": False,
                    "orderId": 88032,
                }
            ],
        ).reason
        == "incomplete"
    )
    algo = {
        "symbol": "BTCUSDT",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "reduceOnly": "true",
        "triggerPrice": "49000",
        "quantity": "0.01",
        "algoStatus": "NEW",
        "algoId": 88033,
        "algoType": "CONDITIONAL",
        "executedQty": "nope",
    }
    refused_algo = _build(open_order_rows=[], algo_order_rows=[algo])
    assert refused_algo.document is not None
    assert refused_algo.reason == "incomplete"
    zeroish = dict(algo)
    zeroish["executedQty"] = "0.00"
    zeroish["algoId"] = 88034
    counted = _build(open_order_rows=[], algo_order_rows=[zeroish])
    assert counted.document is not None
    assert counted.document["positions"][0]["stop_qty"] == "0.01"
    for bad_id in (True, None, 1.5, "04242", 0):
        row = _stop(orderId=bad_id)
        built = _build(open_order_rows=[row])
        assert built.document is not None
        assert built.document["positions"][0]["stop"] is None
    nameless = _stop()
    nameless.pop("symbol")
    nameless.pop("orderId")
    assert _build(open_order_rows=[nameless]).document is not None
    closing = _stop(closePosition="true", stopPrice="45000")
    closing.pop("origQty")
    closing.pop("executedQty")
    closed = _build(open_order_rows=[closing])
    assert closed.document is not None
    assert closed.document["positions"][0]["close_position"] is False
    assert closed.document["positions"][0]["stop"] is None
    assert "unknown_order_qty" in closed.document["incomplete_reasons"]
    resting = _limit()
    resting.pop("executedQty")
    unknown_qty = _build(position_rows=[], open_order_rows=[resting])
    assert unknown_qty.document is not None
    assert unknown_qty.document["pending_orders"] == []
    assert "unknown_order_qty" in unknown_qty.document["incomplete_reasons"]


def test_r1_m4_m6_m7_remaining_fail_closed_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path)
    nested: object = "x"
    for _ in range(10):
        nested = {"k": nested}
    deep_wallet = _issued()
    assert deep_wallet.document is not None
    sealed_wallet = deep_wallet._body
    deep_wallet.document["wallet_usdt"] = nested
    write_account_snapshot(deep_wallet, folder)
    assert (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes() == sealed_wallet
    listed: object = "x"
    for _ in range(10):
        listed = [listed]
    deep_rows = _issued()
    assert deep_rows.document is not None
    sealed_rows = deep_rows._body
    deep_rows.document["positions"] = listed
    write_account_snapshot(deep_rows, folder)
    assert (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes() == sealed_rows
    _save(folder, _issued())
    payload = _raw(folder)
    payload["as_of_ms"] = NOW + 1_000
    _put(folder, payload)
    assert load_account_context(folder, _settings(), NOW + 5_000).reason == "future_time"
    pending = _issued(position_rows=[], open_order_rows=[_limit()])
    _save(folder, pending)
    payload = _raw(folder)
    payload["pending_orders"][0]["last_seen_ms"] = NOW + 1_000
    _put(folder, payload)
    assert load_account_context(folder, _settings(), NOW).reason == "future_time"
    missing = load_account_context(tmp_path / "no-such-book", _settings(), NOW)
    assert missing.reason == "not_a_directory"
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")
    assert load_account_context(file_path, _settings(), NOW).reason == "not_a_directory"

    real_open = os.open

    def _eloop(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "eloop-dir":
            raise OSError(errno.ELOOP, "loop")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    loop_dir = tmp_path / "eloop-dir"
    loop_dir.mkdir()
    monkeypatch.setattr(os, "open", _eloop)
    assert load_account_context(loop_dir, _settings(), NOW).reason == "symlink"
    monkeypatch.undo()

    link = tmp_path / "link-stat"
    link.symlink_to(loop_dir, target_is_directory=True)
    link_stat = link.lstat()
    seen = {"n": 0}
    real_lstat = os.lstat

    def _second_link(path: str | Path, *, dir_fd: int | None = None) -> os.stat_result:
        if path == "eloop-dir":
            seen["n"] += 1
            if seen["n"] > 1:
                return link_stat
        return real_lstat(path, dir_fd=dir_fd)

    def _notdir(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "eloop-dir":
            raise OSError(errno.ENOTDIR, "notdir")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", _second_link)
    monkeypatch.setattr(os, "open", _notdir)
    assert load_account_context(loop_dir, _settings(), NOW).reason == "symlink"
    monkeypatch.undo()

    def _io(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == ACCOUNT_SNAPSHOT_NAME:
            raise OSError(errno.EIO, "io")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _io)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(_issued(), folder)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    monkeypatch.undo()

    def _raise_number(*_args: object, **_kwargs: object) -> object:
        raise SnapshotNumberError

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _raise_number)
    with pytest.raises(AccountSnapshotError, match="bad_number"):
        write_account_snapshot(_issued(), folder)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_number"
    monkeypatch.undo()

    def _raise_recursion(*_args: object, **_kwargs: object) -> object:
        raise RecursionError

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _raise_recursion)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    monkeypatch.undo()

    def _raise_read(*_args: object, **_kwargs: object) -> object:
        raise AccountSnapshotError("unsupported")

    monkeypatch.setattr("jarvise_trader.account_snapshot._read_named", _raise_read)
    assert load_account_context(folder, _settings(), NOW).reason == "unsupported"
    monkeypatch.undo()

    def _raise_bytes(*_args: object, **_kwargs: object) -> object:
        raise SnapshotNumberError

    monkeypatch.setattr("jarvise_trader.account_snapshot._check_digest", _raise_bytes)
    with pytest.raises(AccountSnapshotError, match="bad_number"):
        write_account_snapshot(_issued(), folder)
    monkeypatch.undo()

    def _raise_context(*_args: object, **_kwargs: object) -> object:
        raise SnapshotNumberError

    monkeypatch.setattr("jarvise_trader.account_snapshot._to_context", _raise_context)
    _save(folder, _issued())
    assert load_account_context(folder, _settings(), NOW).reason == "bad_number"


def test_r1_l8_coin_trend_import_does_not_load_snapshot_modules() -> None:
    script = (
        "import sys\n"
        "import jarvise_trader.coin_trend_gates\n"
        "assert 'jarvise_trader.account_snapshot' not in sys.modules\n"
        "assert 'jarvise_trader.account_source' not in sys.modules\n"
        "import jarvise_trader\n"
        "assert callable(jarvise_trader.load_account_context)\n"
    )
    import jarvise_trader as trader_pkg

    root = str(Path(trader_pkg.__file__).resolve().parents[1])
    inherited = os.environ.get("PYTHONPATH")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([root, *filter(None, [inherited])])}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    import jarvise_trader

    assert callable(jarvise_trader.load_account_context)
    missing = "not_an_account_snapshot_export"
    with pytest.raises(AttributeError):
        getattr(jarvise_trader, missing)


def test_r1_l9_catalog_defaults_change_each_bound() -> None:
    accepted = _build(symbol_config_rows=[_config(leverage="5")])
    assert accepted.document is not None
    assert accepted.document["positions"][0]["leverage"] == 5
    tight_leverage = _build(
        symbol_config_rows=[_config(leverage="5")],
        settings=_settings(ACCOUNT_SNAPSHOT_MAX_LEVERAGE=4),
    )
    assert tight_leverage.document is not None
    assert tight_leverage.document["positions"][0]["leverage"] is None
    assert "bad_leverage" in tight_leverage.document["incomplete_reasons"]
    assert _build(pause_reason="week_loss").document is not None
    assert _build(pause_reason="week_loss", settings=_settings(ACCOUNT_SNAPSHOT_MAX_REASON_LEN=4)).reason == (
        "bad_status"
    )
    assert _build().document is not None
    assert _build(settings=_settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN=4)).document is None
    assert _build(settings=_settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP=2)).document is None
    wide_text = _build(settings=_settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN=8))
    assert wide_text.document is not None


def test_r1_l9_reader_uses_the_same_catalog_bounds(tmp_path: Path) -> None:
    folder = _folder(tmp_path)
    paused = _build(pause_active=True, pause_reason="week_loss")
    assert paused.document is not None
    _save(folder, paused)
    assert load_account_context(folder, _settings(), NOW).context is not None
    assert (
        load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_LEVERAGE=4), NOW).reason == "bad_number"
    )
    assert load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_REASON_LEN=4), NOW).context is None
    assert load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_DEPTH=2), NOW).reason == "bad_document"
    assert (
        load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_LEN=4), NOW).reason
        == "bad_number"
    )
    assert (
        load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP=2), NOW).reason
        == "bad_number"
    )
    database = tmp_path / "jarvise.db"
    database.mkdir()
    with pytest.raises(AccountSnapshotError, match="refusing_database"):
        write_account_snapshot(_issued(), database, settings=_settings(ACCOUNT_SNAPSHOT_MAX_REASON_LEN=4))
