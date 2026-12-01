"""Branch coverage for the snapshot builder and reader. No network."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _build,
    _issued,
    _position,
    _settings,
    _stop,
)

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    MARKER_NAME,
    AccountSnapshotError,
    SnapshotNumberError,
    _bytes_match_digest,
    _check_digest,
    _DuplicateKey,
    _marker_reason,
    _open_anchor,
    _positions_follow_orders,
    _scan,
    _spread_exceeds,
    _spread_stamps,
    _text,
    bind_snapshot_limits,
    build_unusable_marker,
    default_snapshot_dir,
    load_account_context,
    load_and_assess,
    refresh_body_sha256,
    write_account_marker,
    write_account_snapshot,
)
from jarvise_trader.account_source import AccountSnapshotBuild

OLD = NOW - 400 * 60 * 1000


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _payload(**overrides: object) -> dict[str, object]:
    built = _issued(**overrides)
    document = built.document
    assert document is not None
    return json.loads(json.dumps(document))


def _write(folder: Path, payload: dict[str, object]) -> None:
    refresh_body_sha256(payload)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")


def test_relative_catalog_dir_and_anchor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "jarvise_trader.account_snapshot.catalog_str",
        lambda *_args, **_kwargs: "data/hermes",
    )
    with pytest.raises(AccountSnapshotError, match="bad_path"):
        default_snapshot_dir()
    monkeypatch.setattr(
        "jarvise_trader.account_snapshot.catalog_str",
        lambda *_args, **_kwargs: "/var/lib/../jarvise",
    )
    with pytest.raises(AccountSnapshotError, match="bad_path"):
        default_snapshot_dir()
    opened, _parts = _open_anchor(Path("."))
    os.close(opened)


def test_digest_bytes_reject_non_objects() -> None:
    assert _bytes_match_digest(b"{", "a" * 64) is False
    assert _bytes_match_digest(b"[]", "b" * 64) is False
    assert _bytes_match_digest(b"\xff", "c" * 64) is False
    loose = AccountSnapshotBuild(document={"schema": "nope"}, reason="ok")
    assert loose.document == {"schema": "nope"}
    assert loose.usable is True


def test_write_maps_validator_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built = _issued()
    folder = _folder(tmp_path, "validate")

    def _type_error(*_args: object, **_kwargs: object) -> tuple[None, str]:
        raise TypeError("x")

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _type_error)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(built, folder, settings=_settings())

    def _empty(*_args: object, **_kwargs: object) -> tuple[None, str]:
        return None, "bad_document"

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _empty)
    with pytest.raises(AccountSnapshotError, match="bad_document"):
        write_account_snapshot(built, folder, settings=_settings())


def test_reader_file_and_marker_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path, "read-fail")
    built = _issued()
    write_account_snapshot(built, folder, settings=_settings())
    real_fstat = os.fstat

    def _fail_stat(_fd: int) -> os.stat_result:
        raise OSError("stat")

    monkeypatch.setattr(os, "fstat", _fail_stat)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    monkeypatch.setattr(os, "fstat", real_fstat)
    marker = build_unusable_marker("clock_skew", written_at_ms=NOW)
    write_account_marker(marker, folder, settings=_settings())
    (folder / MARKER_NAME).chmod(0o666)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
    (folder / MARKER_NAME).chmod(0o640)
    real_unlink = os.unlink

    def _fail_unlink(name: str, **kwargs: object) -> None:
        if name == MARKER_NAME:
            raise PermissionError("marker")
        real_unlink(name, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "unlink", _fail_unlink)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(built, folder, settings=_settings())
    monkeypatch.setattr(os, "unlink", real_unlink)
    calls = {"n": 0}
    real_fsync = os.fsync

    def _fail_late(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] >= 3:
            raise OSError("dir")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_late)
    with pytest.raises(AccountSnapshotError, match="dir_sync_failed"):
        write_account_snapshot(built, folder, settings=_settings())


def test_marker_reason_rejects_bad_bodies() -> None:
    assert _marker_reason(b"\xef\xbb\xbf{}", NOW) == "bad_document"
    assert _marker_reason(b"[1]", NOW) == "bad_document"
    assert _marker_reason(b'{"schema":"x"}', NOW) == "bad_document"
    wrong_schema = {
        "schema": "nope",
        "version": 2,
        "reason": "clock_skew",
        "generated_at_ms": NOW,
        "body_sha256": "a" * 64,
    }
    assert _marker_reason(json.dumps(wrong_schema).encode(), NOW) == "bad_document"
    bad_reason = dict(wrong_schema, schema="jarvise.hermes.account_snapshot_marker", reason="nope")
    assert _marker_reason(json.dumps(bad_reason).encode(), NOW) == "bad_document"
    marker = build_unusable_marker("writer_failed", written_at_ms=NOW)
    flipped = marker._body.replace(b'"body_sha256":"', b'"body_sha256":"0', 1)
    assert _marker_reason(flipped, NOW) == "bad_document"
    with pytest.raises(ValueError, match="bad_time"):
        build_unusable_marker("writer_failed", written_at_ms=-1)
    stolen = replace(marker, _seal=("nope", marker._digest))
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_marker(stolen, Path("/tmp"), settings=_settings())
    mismatch = replace(marker, _body=b"{}")
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_marker(mismatch, Path("/tmp"), settings=_settings())
    with pytest.raises(AccountSnapshotError, match="too_large"):
        write_account_marker(marker, Path("/tmp"), settings=_settings(ACCOUNT_SNAPSHOT_MAX_BYTES=10))


def test_marker_replace_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path, "marker-replace")
    marker = build_unusable_marker("rate_limited", written_at_ms=NOW)

    def _fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("replace")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_marker(marker, folder, settings=_settings())
    monkeypatch.undo()
    calls = {"n": 0}
    real_fsync = os.fsync

    def _fail_dir(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("dir")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _fail_dir)
    with pytest.raises(AccountSnapshotError, match="dir_sync_failed"):
        write_account_marker(marker, folder, settings=_settings())
    assert list(folder.glob("*.tmp")) == []


def test_planted_reader_edges(tmp_path: Path) -> None:
    generated = _folder(tmp_path, "generated")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    del payload["generated_at_ms"]
    _write(generated, payload)
    assert load_account_context(generated, _settings(), NOW).reason == "bad_document"
    future = _folder(tmp_path, "future-generated")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["generated_at_ms"] = NOW + 5_000
    _write(future, payload)
    assert load_account_context(future, _settings(), NOW).reason == "future_time"
    warnings = _folder(tmp_path, "warnings")
    payload = _payload()
    payload["warnings"] = "nope"
    _write(warnings, payload)
    assert load_account_context(warnings, _settings(), NOW).reason == "bad_type"
    token = _folder(tmp_path, "warning-token")
    payload = _payload()
    payload["warnings"] = ["not-a-warning"]
    _write(token, payload)
    assert load_account_context(token, _settings(), NOW).reason == "bad_document"
    duplicate = _folder(tmp_path, "warning-dup")
    payload = _payload()
    payload["warnings"] = ["liq_fee_estimated", "liq_fee_estimated"]
    _write(duplicate, payload)
    assert load_account_context(duplicate, _settings(), NOW).context is not None
    hidden = _folder(tmp_path, "positions-hidden")
    payload = _payload()
    payload["sections"]["positions"] = False
    del payload["fetched_at_ms"]["positions"]
    del payload["received_at_ms"]["positions"]
    payload["complete"] = False
    payload["incomplete_reasons"] = ["missing_positions"]
    _write(hidden, payload)
    assert load_account_context(hidden, _settings(), NOW).reason == "bad_document"
    pending = _folder(tmp_path, "pending-hidden")
    payload = _payload(open_order_rows=[_entry()], algo_order_rows=[])
    payload["sections"]["open_orders"] = False
    payload["sections"]["algo_orders"] = False
    for key in ("open_orders", "algo_orders"):
        del payload["fetched_at_ms"][key]
        del payload["received_at_ms"][key]
    payload["order_reread_ms"] = None
    payload["order_reread_recv_ms"] = None
    payload["complete"] = False
    payload["incomplete_reasons"] = ["missing_open_orders", "missing_algo_orders"]
    _write(pending, payload)
    assert load_account_context(pending, _settings(), NOW).reason == "bad_document"
    source = _folder(tmp_path, "pending-source")
    payload = _payload(open_order_rows=[_entry()], algo_order_rows=[])
    payload["sections"]["open_orders"] = False
    del payload["fetched_at_ms"]["open_orders"]
    del payload["received_at_ms"]["open_orders"]
    payload["complete"] = False
    payload["incomplete_reasons"] = ["missing_open_orders"]
    _write(source, payload)
    assert load_account_context(source, _settings(), NOW).context is None


def test_scan_depth_and_forbidden_keys(tmp_path: Path) -> None:
    with bind_snapshot_limits(_settings()):
        assert _scan({1: "x"}, 0) == "bad_type"
    folder = _folder(tmp_path, "deep")
    _write(folder, _payload(position_rows=[], open_order_rows=[], algo_order_rows=[]))
    assert load_account_context(folder, _settings(ACCOUNT_SNAPSHOT_MAX_DEPTH=1), NOW).reason == "bad_document"
    nested = _folder(tmp_path, "nested")
    payload = _payload()
    payload["positions"][0]["note"] = {"partner_id": "x"}
    _write(nested, payload)
    assert load_account_context(nested, _settings(), NOW).reason == "forbidden_field"
    listed = _folder(tmp_path, "listed")
    payload = _payload()
    payload["positions"][0]["partner_id"] = "x"
    _write(listed, payload)
    assert load_account_context(listed, _settings(), NOW).reason == "forbidden_field"
    with bind_snapshot_limits(_settings()):
        with pytest.raises(SnapshotNumberError):
            _text(Decimal("1e100"))
    assert _spread_exceeds([1], 10) is False
    assert _positions_follow_orders({}, {}) is True
    assert _spread_stamps(
        {
            "balance": True,
            "positions": False,
            "open_orders": True,
            "algo_orders": True,
            "symbol_config": False,
            "leverage_brackets": False,
        },
        {"balance": 1, "open_orders": 2, "algo_orders": 2},
        None,
        {"balance": 1, "open_orders": 2, "algo_orders": 2},
    ) == [1, 1, 2, 2, 2, 2]


def test_window_and_short_stop_reach_the_reader(tmp_path: Path) -> None:
    stop = _stop()
    equal = NOW - 1
    window = _build(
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
    folder = _folder(tmp_path, "window")
    write_account_snapshot(window, folder, settings=_settings())
    assert load_account_context(folder, _settings(), NOW).context is not None
    short_row = _position(
        positionAmt="-0.01", entryPrice="40000", markPrice="39000", liquidationPrice="60000"
    )
    through = _build(position_rows=[short_row], open_order_rows=[_stop(side="BUY", stopPrice="39000")])
    short_folder = _folder(tmp_path, "short-through")
    write_account_snapshot(through, short_folder, settings=_settings())
    assert load_account_context(short_folder, _settings(), NOW).context is not None
    unmarked = _position()
    del unmarked["markPrice"]
    no_mark = _build(position_rows=[unmarked])
    mark_folder = _folder(tmp_path, "no-mark")
    write_account_snapshot(no_mark, mark_folder, settings=_settings())
    assert load_account_context(mark_folder, _settings(), NOW).context is not None


def test_fee_wallet_and_trailing_edges() -> None:
    assert _build(liquidation_fee_rate=1.1).reason == "bad_status"
    assert _build(settings=_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_DEFAULT=0.0)).reason == "bad_liq_fee"
    assert (
        _build(
            settings=_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL=(("ETHUSDT", float("nan")),))
        ).reason
        == "bad_liq_fee"
    )
    assert (
        _build(
            open_order_rows_after=None,
            algo_order_rows_after=None,
            open_orders_after_recv_ms=NOW - 1,
        ).reason
        == "bad_time"
    )
    assert (
        _build(
            open_order_rows_after=[_stop()],
            algo_order_rows_after=[],
            open_orders_after_ms=NOW - 1,
            algo_orders_after_ms=NOW - 1,
            open_orders_after_recv_ms=NOW + 1,
        ).reason
        == "bad_time"
    )
    sealed = _issued()
    stolen = replace(sealed, _seal=("jarvise.account_snapshot.seal.v2", "0" * 64))
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(stolen, Path("/tmp"), settings=_settings())
    passing = _build(
        account_summary={
            "totalWalletBalance": "10000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "9000",
        }
    )
    assert passing.document is not None
    assert "balance_check_warn" not in passing.document["warnings"]
    assert (
        _build(account_summary={"totalWalletBalance": "1", "totalUnrealizedProfit": "0"}).reason
        == "bad_balance"
    )
    assert (
        _build(
            account_summary={
                "totalWalletBalance": "10000",
                "totalUnrealizedProfit": "0",
                "availableBalance": "nope",
            }
        ).reason
        == "bad_balance"
    )
    assert (
        _build(open_order_rows=[_stop(type="TRAILING_STOP_MARKET", activated="maybe")]).document["complete"]
        is False
    )
    assert (
        _build(
            open_order_rows=[_stop(type="TRAILING_STOP_MARKET", activated=True, symbol="ETHUSDT")]
        ).document["complete"]
        is False
    )
    marked = _position(markPrice="49000")
    assert (
        _build(
            position_rows=[marked],
            open_order_rows=[_stop(type="TRAILING_STOP_MARKET", activated=True, stopPrice="49500")],
        ).document["complete"]
        is False
    )
    deep = _position(liquidationPrice="49000")
    assert (
        _build(
            position_rows=[deep],
            open_order_rows=[_stop(type="TRAILING_STOP_MARKET", activated=True, stopPrice="48000")],
        ).document["complete"]
        is False
    )
    short = _position(positionAmt="-0.01", entryPrice="40000", markPrice="45000", liquidationPrice="60000")
    assert (
        _build(
            position_rows=[short],
            open_order_rows=[
                _stop(side="BUY", type="TRAILING_STOP_MARKET", activated=True, stopPrice="40000")
            ],
        ).document["complete"]
        is False
    )
    assert (
        _build(
            position_rows=[short],
            open_order_rows=[
                _stop(side="BUY", type="TRAILING_STOP_MARKET", activated=True, stopPrice="44000")
            ],
        ).document["complete"]
        is False
    )
    rich = _position(positionAmt="-0.01", entryPrice="40000", markPrice="41000", liquidationPrice="50000")
    assert (
        _build(
            position_rows=[rich],
            open_order_rows=[
                _stop(side="BUY", type="TRAILING_STOP_MARKET", activated=True, stopPrice="50000")
            ],
        ).document["complete"]
        is False
    )
    covered = _build(
        position_rows=[rich],
        open_order_rows=[_stop(side="BUY", type="TRAILING_STOP_MARKET", activated=True, stopPrice="45000")],
    )
    assert covered.document is not None
    assert covered.document["complete"] is True
    assert covered.document["positions"][0]["stop"] == "45000"


def test_load_and_assess_stale_kinds(tmp_path: Path) -> None:
    equity = _folder(tmp_path, "equity")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["as_of_ms"] = NOW
    payload["equity_as_of_ms"] = OLD
    _write(equity, payload)
    assert load_and_assess(equity, _settings(), NOW).assessment.reason == "equity_stale"
    position = _folder(tmp_path, "position")
    payload = _payload()
    payload["as_of_ms"] = NOW
    payload["equity_as_of_ms"] = NOW
    payload["positions"][0]["last_seen_ms"] = OLD
    _write(position, payload)
    assert load_and_assess(position, _settings(), NOW).assessment.reason == "position_stale"
    unknown = _folder(tmp_path, "unknown")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["wallet_usdt"] = "0"
    payload["available_usdt"] = "0"
    payload["as_of_ms"] = NOW
    payload["equity_as_of_ms"] = NOW
    _write(unknown, payload)
    assert load_and_assess(unknown, _settings(), NOW).assessment.reason == "unknown_risk"
    incomplete = _folder(tmp_path, "incomplete")
    built = _build(open_order_rows_after=None, algo_order_rows_after=None)
    write_account_snapshot(built, incomplete, settings=_settings())
    assessed = load_and_assess(incomplete, _settings(), NOW)
    assert assessed.assessment.reason == "incomplete"


def test_remaining_reader_and_builder_branches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built = _issued()
    folder = _folder(tmp_path, "duplicate")

    def _duplicate(*_args: object, **_kwargs: object) -> tuple[None, str]:
        raise _DuplicateKey("dup")

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _duplicate)
    with pytest.raises(AccountSnapshotError, match="duplicate_key"):
        write_account_snapshot(built, folder, settings=_settings())
    monkeypatch.undo()
    write_account_snapshot(built, folder, settings=_settings())
    calls = {"n": 0}
    real_fstat = os.fstat

    def _second_stat(fd: int) -> os.stat_result:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("stat")
        return real_fstat(fd)

    monkeypatch.setattr(os, "fstat", _second_stat)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    assert _check_digest({"body_sha256": "g" * 64}) == "bad_document"
    assert _check_digest({"body_sha256": "a" * 64, "nested": {1}}) == "bad_document"
    with bind_snapshot_limits(_settings()):
        assert _scan({"a": {"b": 1}}, 100) == "bad_document"
    blank = _folder(tmp_path, "blank-generated")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["generated_at_ms"] = None
    _write(blank, payload)
    assert load_account_context(blank, _settings(), NOW).context is None
    bad_recv = _folder(tmp_path, "bad-reread-recv")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["order_reread_recv_ms"] = "nope"
    _write(bad_recv, payload)
    assert load_account_context(bad_recv, _settings(), NOW).reason == "bad_type"
    mismatch = _folder(tmp_path, "reread-mismatch")
    payload = _payload(position_rows=[], open_order_rows=[], algo_order_rows=[])
    payload["order_reread_recv_ms"] = None
    _write(mismatch, payload)
    mismatch_load = load_account_context(mismatch, _settings(), NOW)
    assert mismatch_load.context is not None
    assert mismatch_load.context.complete is False
    assert mismatch_load.reason == "incomplete"
    assert _build(received_at_ms={"balance": -1}).reason == "bad_time"
    stamps = _spread_stamps(
        {
            "balance": True,
            "positions": True,
            "open_orders": True,
            "algo_orders": True,
            "symbol_config": True,
            "leverage_brackets": True,
        },
        {
            "balance": 1,
            "positions": 1,
            "open_orders": 1,
            "algo_orders": 1,
            "symbol_config": 1,
            "leverage_brackets": 1,
        },
        None,
        {"balance": 1},
    )
    assert stamps[0] == 1 and len(stamps) == 7


def _entry() -> dict[str, object]:
    return {
        "symbol": "BTCUSDT",
        "type": "LIMIT",
        "side": "BUY",
        "reduceOnly": False,
        "price": "50000",
        "origQty": "0.01",
        "executedQty": "0",
        "status": "NEW",
        "orderId": 1,
    }
