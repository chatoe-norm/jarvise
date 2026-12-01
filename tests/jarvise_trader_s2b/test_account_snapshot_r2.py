"""Codex round-2 regressions for the account snapshot. One test name per finding."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import sys
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _build,
    _config,
    _document,
    _issued,
    _settings,
    _stop,
    _times,
)

from jarvise_trader import account_snapshot as snapshot_mod
from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    AccountSnapshotError,
    load_account_context,
    write_account_snapshot,
)
from jarvise_trader.account_source import build_account_snapshot
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import load_trader_settings

_HUGE_DIGITS = "9" * (sys.get_int_max_str_digits() + 1)
_BAD_INTEGERS = ("²", "١٢", _HUGE_DIGITS)


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _algo_stop(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "orderType": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": "true",
        "triggerPrice": "48000",
        "quantity": "0.01",
        "algoStatus": "NEW",
        "algoId": 88051,
        "algoType": "CONDITIONAL",
    }
    row.update(overrides)
    return row


def _ceiling(qty: str, entry: str, leverage: int, scale: int = 8) -> Decimal:
    raw = Decimal(qty) * Decimal(entry) / Decimal(leverage)
    return raw.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_CEILING)


def _run_bounded(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    root = Path(__file__).resolve().parents[2]
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "src") + os.pathsep + env.get("PYTHONPATH", "")
    try:
        return subprocess.run(
            [sys.executable, "-c", script, *args],
            check=False,
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail("snapshot open blocked on a FIFO")
        del exc


def test_r2_h1_close_all_requires_a_verified_active_state() -> None:
    resting = _algo_stop(closePosition="true", reduceOnly="false", algoId=88061)
    covered = _build(open_order_rows=[], algo_order_rows=[resting])
    assert covered.document is not None
    assert covered.document["positions"][0]["close_position"] is True
    assert covered.document["positions"][0]["stop"] == "48000"
    triggered = _algo_stop(closePosition="true", algoStatus="TRIGGERED", algoId=88062)
    missing = _algo_stop(closePosition="true", algoId=88063)
    missing.pop("algoStatus")
    unknown = _algo_stop(closePosition="true", algoStatus="MYSTERY", algoId=88064)
    for row in (triggered, missing, unknown):
        built = _build(open_order_rows=[], algo_order_rows=[row])
        assert built.document is not None
        position = built.document["positions"][0]
        assert position["stop"] is None
        assert position["stop_qty"] is None
        assert position["close_position"] is False
        assert "unknown_order_state" in built.document["incomplete_reasons"]
    regular_triggered = _stop(
        closePosition="true",
        status="TRIGGERED",
        origQty="0",
        executedQty="0",
        stopPrice="45000",
    )
    blank_status = _stop(closePosition="true", origQty="0", executedQty="0", stopPrice="45000")
    blank_status.pop("status")
    for row in (regular_triggered, blank_status):
        regular = _build(open_order_rows=[row])
        assert regular.document is not None
        assert regular.document["positions"][0]["stop"] is None
        assert regular.document["positions"][0]["close_position"] is False
        assert "unknown_order_state" in regular.document["incomplete_reasons"]


def test_r2_h2_stop_limit_is_an_outstanding_reducer_not_coverage() -> None:
    limited = _stop(type="STOP", stopPrice="49000", price="50000")
    built = _build(open_order_rows=[limited])
    assert built.document is not None
    position = built.document["positions"][0]
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unverified_stop_type" in built.document["incomplete_reasons"]
    assert built.document["complete"] is False
    market = _build()
    assert market.document is not None
    assert market.document["positions"][0]["stop"] == "49000"
    assert "unverified_stop_type" not in market.document["incomplete_reasons"]
    algo = _build(open_order_rows=[], algo_order_rows=[_algo_stop()])
    assert algo.document is not None
    assert algo.document["positions"][0]["stop"] == "48000"
    flat = _build(position_rows=[], open_order_rows=[limited])
    assert flat.document is not None
    assert flat.document["pending_orders"] == []
    assert "unverified_stop_type" in flat.document["incomplete_reasons"]


def test_r2_h3_status_alias_cannot_size_a_flat_book(tmp_path: Path) -> None:
    settings = _settings()
    clean = _build(position_rows=[], open_order_rows=[], algo_order_rows=[])
    assert clean.document is not None
    clean_dir = _folder(tmp_path, "clean")
    write_account_snapshot(clean, clean_dir)
    clean_load = load_account_context(clean_dir, settings, NOW)
    assert assess_account(clean_load.context, settings, NOW).sizeable is True
    conflicted = {
        "symbol": "BTCUSDT",
        "orderType": "LIMIT",
        "side": "BUY",
        "positionSide": "BOTH",
        "reduceOnly": "false",
        "price": "100",
        "quantity": "1",
        "algoStatus": "NEW",
        "status": "FILLED",
        "algoId": 88071,
    }
    built = _build(position_rows=[], open_order_rows=[], algo_order_rows=[conflicted])
    assert built.document is not None
    assert built.document["positions"] == []
    assert built.document["pending_orders"] == []
    assert built.document["complete"] is False
    assert "conflicting_alias" in built.document["incomplete_reasons"]
    folder = _folder(tmp_path, "conflict")
    write_account_snapshot(built, folder)
    loaded = load_account_context(folder, settings, NOW)
    assert loaded.context is not None
    assert loaded.context.positions == ()
    assert loaded.context.pending_orders == ()
    verdict = assess_account(loaded.context, settings, NOW)
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    agreed = _algo_stop(status="NEW")
    same = _build(open_order_rows=[], algo_order_rows=[agreed])
    assert same.document is not None
    assert same.document["positions"][0]["stop"] == "48000"
    assert "conflicting_alias" not in same.document["incomplete_reasons"]


def test_r2_h3_type_alias_conflict_is_not_coverage() -> None:
    row = _stop(type="STOP_MARKET", orderType="LIMIT", stopPrice="49000")
    built = _build(open_order_rows=[row])
    assert built.document is not None
    assert built.document["positions"][0]["stop"] is None
    assert built.document["pending_orders"] == []
    assert "conflicting_alias" in built.document["incomplete_reasons"]
    entry = _stop(
        type="LIMIT",
        orderType="STOP",
        side="BUY",
        reduceOnly="false",
        price="100",
        origQty="1",
        executedQty="0",
    )
    entry.pop("stopPrice", None)
    flat = _build(position_rows=[], open_order_rows=[entry])
    assert flat.document is not None
    assert flat.document["pending_orders"] == []
    assert "conflicting_alias" in flat.document["incomplete_reasons"]


def test_r2_h3_qty_alias_conflict_is_not_a_pending_size() -> None:
    row = _stop(
        type="LIMIT",
        side="BUY",
        reduceOnly="false",
        price="100",
        origQty="1",
        quantity="2",
        executedQty="0",
    )
    row.pop("stopPrice", None)
    built = _build(position_rows=[], open_order_rows=[row])
    assert built.document is not None
    assert built.document["pending_orders"] == []
    assert built.document["complete"] is False
    assert "conflicting_alias" in built.document["incomplete_reasons"]
    agreed = dict(row)
    agreed["quantity"] = "1.0"
    same = _build(position_rows=[], open_order_rows=[agreed])
    assert same.document is not None
    assert same.document["pending_orders"][0]["qty"] == "1"


def test_r2_h3_trigger_alias_conflict_discards_both_prices() -> None:
    row = _stop(stopPrice="49000", triggerPrice="48000")
    built = _build(open_order_rows=[row])
    assert built.document is not None
    position = built.document["positions"][0]
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert "conflicting_alias" in built.document["incomplete_reasons"]
    rendered = json.dumps(position)
    assert "49000" not in rendered
    assert "48000" not in rendered
    agreed = _stop(stopPrice="49000", triggerPrice="49000")
    same = _build(open_order_rows=[agreed])
    assert same.document is not None
    assert same.document["positions"][0]["stop"] == "49000"


@pytest.mark.parametrize(
    ("first", "second"),
    [("NEW", "CANCELED"), ("CANCELED", "NEW")],
)
def test_r2_h4_terminal_duplicate_conflicts_before_filtering(first: str, second: str) -> None:
    rows = [
        _stop(orderId=4242, status=status, origQty="0.01", stopPrice="49000") for status in (first, second)
    ]
    built = _build(open_order_rows=rows)
    assert built.document is not None
    position = built.document["positions"][0]
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "conflicting_order" in built.document["incomplete_reasons"]
    assert built.document["complete"] is False
    lone = _build(open_order_rows=[_stop(orderId=4243, status="CANCELED")])
    assert lone.document is not None
    assert "conflicting_order" not in lone.document["incomplete_reasons"]


@pytest.mark.parametrize("raw", _BAD_INTEGERS)
def test_r2_m5_bad_integers_stay_inside_reader_writer_and_builder(
    tmp_path: Path,
    raw: str,
) -> None:
    folder = _folder(tmp_path, "ints")
    issued = _issued()
    document = issued.document
    assert document is not None
    row = document["positions"][0]
    assert isinstance(row, dict)
    sealed = issued._body
    row["leverage"] = raw
    write_account_snapshot(issued, folder)
    assert raw not in (folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8")
    planted = json.loads(sealed)
    planted["positions"][0]["leverage"] = raw
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(planted)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(planted), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "bad_number"
    assert raw not in repr(loaded)
    stamped = dict(planted)
    stamped["written_at_ms"] = raw
    refresh_body_sha256(stamped)
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(stamped), encoding="utf-8")
    timed = load_account_context(folder, _settings(), NOW)
    assert timed.context is None
    assert timed.reason == "bad_type"
    assert raw not in repr(timed)
    built = _build(symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": raw, "marginType": "isolated"}])
    assert raw not in built.reason
    assert raw not in repr(built)
    identified = _stop(orderId=raw)
    orders = _build(open_order_rows=[identified])
    assert raw not in orders.reason
    assert raw not in repr(orders)
    assert orders.document is None or raw not in json.dumps(orders.document)
    clock = build_account_snapshot(
        balance_rows=[{"asset": "USDT", "balance": "1", "availableBalance": "1"}],
        position_rows=[],
        open_order_rows=[],
        algo_order_rows=[],
        fetched_at_ms=_times(),
        written_at_ms=raw,  # type: ignore[arg-type]
    )
    assert clock.document is None
    assert clock.reason == "bad_time"
    assert raw not in clock.reason


def test_r2_m5_conversion_errors_do_not_escape_public_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_value(*_args: object, **_kwargs: object) -> object:
        raise ValueError("²secret")

    monkeypatch.setattr("jarvise_trader.account_source._leverage_field", _raise_value)
    built = _build()
    assert built.document is None
    assert built.reason == "bad_number"
    assert "²" not in repr(built)
    monkeypatch.undo()

    def _raise_empty(*_args: object, **_kwargs: object) -> object:
        raise ValueError()

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _raise_empty)
    folder = _folder(tmp_path, "boundary")
    with pytest.raises(AccountSnapshotError) as written:
        write_account_snapshot(_issued(), folder)
    assert written.value.reason == "bad_document"
    monkeypatch.undo()

    def _raise_type(*_args: object, **_kwargs: object) -> object:
        raise TypeError(7)

    monkeypatch.setattr("jarvise_trader.account_snapshot._convert_int", _raise_type)
    overflowed = _build(symbol_config_rows=[_config(leverage="12")])
    assert overflowed.document is not None
    assert overflowed.document["positions"][0]["leverage"] is None
    assert "bad_leverage" in overflowed.document["incomplete_reasons"]
    monkeypatch.undo()

    def _raise_identifier(*_args: object, **_kwargs: object) -> object:
        raise ValueError("bad_number")

    monkeypatch.setattr("jarvise_trader.account_snapshot._validate", _raise_identifier)
    _save = _document()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text("{}", encoding="utf-8")
    assert load_account_context(folder, _settings(), NOW).reason == "bad_number"
    del _save


def test_r2_m6_fifo_reader_and_writer_return_without_blocking(tmp_path: Path) -> None:
    source = _folder(tmp_path, "source")
    write_account_snapshot(_issued(), source)
    payload = str(source / ACCOUNT_SNAPSHOT_NAME)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from jarvise_trader.account_snapshot import (\n"
        "    AccountSnapshotError,\n"
        "    load_account_context,\n"
        "    write_account_snapshot,\n"
        ")\n"
        "from jarvise_trader.account_source import build_account_snapshot\n"
        "from jarvise_trader.settings import load_trader_settings\n"
        "folder = Path(sys.argv[1])\n"
        "settings = load_trader_settings(None, quiet=True)\n"
        "loaded = load_account_context(folder, settings, 1700000000000)\n"
        "if loaded.context is not None or loaded.reason != 'bad_document':\n"
        "    raise SystemExit(loaded.reason)\n"
        "now = 1700000000000\n"
        "built = build_account_snapshot(\n"
        "    balance_rows=[{'asset': 'USDT', 'balance': '1', 'availableBalance': '1'}],\n"
        "    position_rows=[],\n"
        "    open_order_rows=[],\n"
        "    algo_order_rows=[],\n"
        "    fetched_at_ms={\n"
        "        'balance': now,\n"
        "        'positions': now,\n"
        "        'open_orders': now - 1,\n"
        "        'algo_orders': now - 1,\n"
        "    },\n"
        "    written_at_ms=now,\n"
        ")\n"
        "try:\n"
        "    write_account_snapshot(built, folder)\n"
        "except AccountSnapshotError as exc:\n"
        "    if exc.reason != 'write_failed':\n"
        "        raise SystemExit(exc.reason)\n"
        "else:\n"
        "    raise SystemExit('writer accepted a fifo')\n"
    )
    for name in ("reader-fifo", "writer-fifo"):
        folder = _folder(tmp_path, name)
        os.mkfifo(folder / ACCOUNT_SNAPSHOT_NAME)
        completed = _run_bounded(script, str(folder), payload)
        assert completed.returncode == 0, completed.stderr


def test_r2_m6_nonblocking_open_failures_stay_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder(tmp_path, "flags")
    write_account_snapshot(_issued(), folder)
    real_open = os.open

    def _enxio(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == ACCOUNT_SNAPSHOT_NAME:
            raise OSError(errno.ENXIO, "no-writer")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", _enxio)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(_issued(), folder)
    monkeypatch.undo()
    write_account_snapshot(_issued(), folder)

    def _unblockable(_fd: int, _blocking: bool) -> None:
        raise OSError("hidden-block")

    monkeypatch.setattr(os, "set_blocking", _unblockable)
    blocked = load_account_context(folder, _settings(), NOW)
    assert blocked.reason == "bad_document"
    assert "hidden-block" not in repr(blocked)


def test_r2_m7_reserved_margin_rounds_up_at_the_storage_scale(tmp_path: Path) -> None:
    def _pending(leverage: str, scale: int | None = None) -> str:
        settings = None if scale is None else _settings(ACCOUNT_SNAPSHOT_MARGIN_SCALE=scale)
        built = _build(
            position_rows=[],
            open_order_rows=[
                _stop(
                    type="LIMIT",
                    side="BUY",
                    reduceOnly="false",
                    price="100",
                    origQty="2",
                    executedQty="0",
                    symbol="BTCUSDT",
                )
            ],
            symbol_config_rows=[_config(leverage=leverage)],
            settings=settings,
        )
        assert built.document is not None
        return str(built.document["pending_orders"][0]["reserved_margin_usdt"])

    for leverage in (3, 7, 9):
        published = Decimal(_pending(str(leverage)))
        ceiling = _ceiling("2", "100", leverage)
        floored = (Decimal(2) * Decimal(100) / Decimal(leverage)).quantize(
            Decimal("0.00000001"),
            rounding=ROUND_DOWN,
        )
        assert published == ceiling
        assert published > floored
    assert _pending("3", 2) == "66.67"
    built = _build(
        position_rows=[],
        open_order_rows=[
            _stop(
                type="LIMIT",
                side="BUY",
                reduceOnly="false",
                price="100",
                origQty="2",
                executedQty="0",
            )
        ],
        symbol_config_rows=[_config(leverage="3")],
    )
    assert built.document is not None
    folder = _folder(tmp_path, "margin")
    write_account_snapshot(built, folder)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.pending_orders[0].reserved_margin_usdt == float(_ceiling("2", "100", 3))
    limit = _stop(
        type="LIMIT",
        side="BUY",
        reduceOnly="false",
        price="100",
        origQty="2",
        executedQty="0",
    )
    limit.pop("stopPrice")
    tight = _build(
        balance_rows=[{"asset": "USDT", "balance": "10", "availableBalance": "9"}],
        position_rows=[],
        open_order_rows=[limit],
        symbol_config_rows=[_config(leverage="3")],
        maintenance_margin_rate=0.01,
        liquidation_fee_rate=0.01,
        risk_pct=1,
        settings=_settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP=2, ACCOUNT_SNAPSHOT_MARGIN_SCALE=8),
    )
    assert tight.document is None
    assert tight.reason == "bad_number"
    payload = json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))
    payload["wallet_usdt"] = "10"
    payload["available_usdt"] = "9"
    payload["risk_pct"] = "1"
    payload["maintenance_margin_rate"] = "0.01"
    payload["liquidation_fee_rate"] = "0.01"
    payload["pending_orders"][0]["reserved_margin_usdt"] = "1"
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    other = _folder(tmp_path, "recompute")
    (other / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    recomputed = load_account_context(
        other,
        _settings(ACCOUNT_SNAPSHOT_MAX_DECIMAL_EXP=2, ACCOUNT_SNAPSHOT_MARGIN_SCALE=8),
        NOW,
    )
    assert recomputed.context is None
    assert recomputed.reason == "bad_number"


def test_r2_m8_reason_length_matches_account_context(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_MAX_REASON_LEN")
    margin = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_MARGIN_SCALE")
    assert spec.default == 64
    assert spec.maximum == 64
    assert margin.default == 8
    caplog.set_level(logging.WARNING, logger="jarvise_trader.settings")
    loaded_settings = load_trader_settings(
        {"HERMES_ACCOUNT_SNAPSHOT_MAX_REASON_LEN": "65"},
        quiet=True,
    )
    assert loaded_settings.ACCOUNT_SNAPSHOT_MAX_REASON_LEN == 64
    assert any(
        "ACCOUNT_SNAPSHOT_MAX_REASON_LEN" in record.getMessage() and "out_of_range" in record.getMessage()
        for record in caplog.records
    )
    reason = "a" * 64
    built = _build(pause_active=True, pause_reason=reason)
    assert built.document is not None
    folder = _folder(tmp_path, "reason")
    write_account_snapshot(built, folder)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.pause_reason == reason

    class _Boom:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise ValueError("pause_reason")

    monkeypatch.setattr("jarvise_trader.account_snapshot.AccountContext", _Boom)
    paused = load_account_context(folder, _settings(), NOW)
    assert paused.context is None
    assert paused.reason == "pause_reason"
    monkeypatch.undo()

    class _Dirty:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise ValueError("²secret")

    monkeypatch.setattr("jarvise_trader.account_snapshot.AccountContext", _Dirty)
    dirty = load_account_context(folder, _settings(), NOW)
    assert dirty.context is None
    assert dirty.reason == "bad_document"
    assert "²" not in repr(dirty)
    monkeypatch.undo()

    class _Typed:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            raise TypeError("positions")

    monkeypatch.setattr("jarvise_trader.account_snapshot.AccountContext", _Typed)
    typed = load_account_context(folder, _settings(), NOW)
    assert typed.context is None
    assert typed.reason == "positions"


def test_r2_m5_writer_keeps_a_snapshot_error_and_rejects_slipped_numbers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = _folder(tmp_path, "writer-boundary")

    def _raise_snapshot(*_args: object, **_kwargs: object) -> object:
        raise AccountSnapshotError("bad_schema")

    monkeypatch.setattr(snapshot_mod, "_validate", _raise_snapshot)
    with pytest.raises(AccountSnapshotError) as caught:
        write_account_snapshot(_issued(), folder)
    assert caught.value.reason == "bad_schema"
    monkeypatch.undo()

    real = snapshot_mod._validate

    def _inflate(document: object, loaded: object, now_ms: object = None) -> object:
        parsed, reason = real(document, loaded, now_ms=now_ms)
        if parsed is None:
            return parsed, reason
        return replace(parsed, wallet=Decimal("1e40")), None

    monkeypatch.setattr(snapshot_mod, "_validate", _inflate)
    write_account_snapshot(_issued(), folder)
    assert "1e40" not in (folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8")


def test_r2_sibling_bad_aliases_and_blank_fields_fail_closed() -> None:
    both_bad = _stop(stopPrice="nope", triggerPrice="also-nope")
    refused = _build(open_order_rows=[both_bad])
    assert refused.document is not None
    assert refused.document["positions"][0]["stop"] is None
    assert "unknown_stop_trigger" in refused.document["incomplete_reasons"]
    left_bad = _stop(stopPrice="nope", triggerPrice="49000")
    right_bad = _stop(stopPrice="49000", triggerPrice="nope")
    for row in (left_bad, right_bad):
        built = _build(open_order_rows=[row])
        assert built.document is not None
        assert built.document["positions"][0]["stop"] is None
        assert "unknown_stop_trigger" in built.document["incomplete_reasons"]
    blank_vs_value = _stop(stopPrice="", triggerPrice="49000")
    disagreed = _build(open_order_rows=[blank_vs_value])
    assert disagreed.document is not None
    # A blank trigger is invalid, so this is an unknown shape, not an alias conflict.
    assert "unknown_order_shape" in disagreed.document["incomplete_reasons"]
    typed = _stop(type=1)
    assert _build(open_order_rows=[typed]).reason == "incomplete"
    blank_qty = _stop(origQty="")
    assert _build(open_order_rows=[blank_qty]).reason == "incomplete"
    filled = _stop(
        type="LIMIT",
        side="BUY",
        reduceOnly="false",
        price="100",
        origQty="1",
        executedQty="0",
        status="FILLED",
    )
    filled.pop("orderId", None)
    filled.pop("stopPrice", None)
    dropped = _build(position_rows=[], open_order_rows=[filled])
    assert dropped.document is not None
    assert dropped.document["pending_orders"] == []
    assert dropped.reason == "ok"
    zero_price = _stop(price="0")
    ignored = _build(open_order_rows=[zero_price])
    assert ignored.document is not None
    assert ignored.document["positions"][0]["stop"] == "49000"
    canceled = _stop(status="CANCELED")
    canceled.pop("orderId", None)
    terminal = _build(open_order_rows=[canceled])
    assert terminal.document is not None
    assert "missing_order_identity" not in terminal.document["incomplete_reasons"]
