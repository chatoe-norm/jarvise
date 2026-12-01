"""Regressions for Hermes S4w PR-1 review round 1. Fixture data only."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace
from decimal import Decimal, Inexact, Rounded, localcontext
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    NOW,
    _balance,
    _build,
    _config,
    _issued,
    _position,
    _settings,
    _stop,
    _times,
)
from tests.jarvise_trader_s3.builders import AS_OF, short_market

from jarvise_trader.account import AccountContext, AccountPosition
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    MARKER_NAME,
    MARKER_SCHEMA,
    AccountSnapshotError,
    build_unusable_marker,
    load_account_context,
    load_and_assess,
    refresh_body_sha256,
    seal_token,
    sealed_document_bytes,
    write_account_marker,
    write_account_snapshot,
)
from jarvise_trader.account_source import AccountSnapshotBuild, build_account_snapshot
from jarvise_trader.analytics import analyze_market
from jarvise_trader.plan import TradePlan
from jarvise_trader.portfolio import coverage_label, suggest_management
from jarvise_trader.regime import TimeframeRegime
from jarvise_trader.risk_guard import apply_risk_guard
from jarvise_trader.settings import load_trader_settings
from jarvise_trader.size import size_position

_SPREAD = 5_000


def _folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _plant(folder: Path, payload: dict[str, object]) -> None:
    refresh_body_sha256(payload)
    path = folder / ACCOUNT_SNAPSHOT_NAME
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.chmod(0o640)


def _long_row() -> dict[str, object]:
    return _position(
        positionAmt="1",
        entryPrice="100",
        markPrice="100",
        liquidationPrice="80",
        isolatedMargin="20",
    )


def _short_row() -> dict[str, object]:
    return _position(
        positionAmt="-1",
        entryPrice="100",
        markPrice="100",
        liquidationPrice="120",
        isolatedMargin="20",
    )


def _regime(interval: str, atr: float | None) -> TimeframeRegime:
    return TimeframeRegime(
        symbol="BTCUSDT",
        interval=interval,
        label="RANGE",
        direction="RANGE",
        high_vol=False,
        incomplete=False,
        stale=False,
        mixed=False,
        tradable=False,
        adx=None,
        plus_di=None,
        minus_di=None,
        ema_slope=None,
        ema_distance=None,
        atr=atr,
        atr_pct=None,
        close=100.0,
        source="test",
    )


def test_h1_split_partials_are_not_full_cover_long_and_short(tmp_path: Path) -> None:
    long_book = _build(
        position_rows=[_long_row()],
        open_order_rows=[
            _stop(origQty="0.5", stopPrice="99"),
            _stop(origQty="0.5", stopPrice="79"),
        ],
    )
    assert long_book.document is not None
    assert long_book.document["complete"] is False
    assert "stop_partial_qty" in long_book.document["incomplete_reasons"]
    assert long_book.document["positions"][0]["stop_qty"] == "0.5"
    long_dir = _folder(tmp_path, "h1-long")
    write_account_snapshot(long_book, long_dir, settings=_settings())
    long_use = load_and_assess(long_dir, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert long_use.assessment.sizeable is False
    assert long_use.load.context is not None
    assert long_use.load.context.positions[0].stop_covered is False
    assert long_use.coverage["BTCUSDT"] != "covered"

    short_book = _build(
        position_rows=[_short_row()],
        open_order_rows=[
            _stop(side="BUY", origQty="0.5", stopPrice="101"),
            _stop(side="BUY", origQty="0.5", stopPrice="121"),
        ],
    )
    assert short_book.document is not None
    assert "stop_partial_qty" in short_book.document["incomplete_reasons"]
    short_dir = _folder(tmp_path, "h1-short")
    write_account_snapshot(short_book, short_dir, settings=_settings())
    short_use = load_and_assess(short_dir, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert short_use.assessment.sizeable is False
    assert short_use.coverage["BTCUSDT"] != "covered"


def test_h1_tight_partial_plus_loose_full_and_two_full_stops(tmp_path: Path) -> None:
    mixed = _build(
        position_rows=[_long_row()],
        open_order_rows=[
            _stop(origQty="0.5", stopPrice="99"),
            _stop(origQty="1", stopPrice="80.5"),
        ],
    )
    assert mixed.document is not None
    assert mixed.document["complete"] is True
    assert mixed.document["positions"][0]["stop"] == "80.5"
    mixed_dir = _folder(tmp_path, "h1-loose")
    write_account_snapshot(mixed, mixed_dir, settings=_settings())
    mixed_use = load_and_assess(mixed_dir, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert mixed_use.load.context is not None
    assert mixed_use.load.context.positions[0].stop == 80.5
    assert mixed_use.coverage["BTCUSDT"] == "thin"

    pair = _build(
        position_rows=[_long_row()],
        open_order_rows=[_stop(origQty="1", stopPrice="90"), _stop(origQty="1", stopPrice="95")],
    )
    assert pair.document is not None
    assert pair.document["positions"][0]["stop"] == "95"
    short_pair = _build(
        position_rows=[_short_row()],
        open_order_rows=[
            _stop(side="BUY", origQty="1", stopPrice="110"),
            _stop(side="BUY", origQty="1", stopPrice="105"),
        ],
    )
    assert short_pair.document is not None
    assert short_pair.document["positions"][0]["stop"] == "105"


def test_h1_hand_edit_cannot_restore_cover(tmp_path: Path) -> None:
    built = _build(
        position_rows=[_long_row()],
        open_order_rows=[
            _stop(origQty="0.5", stopPrice="99"),
            _stop(origQty="0.5", stopPrice="79"),
        ],
    )
    assert built.document is not None
    folder = _folder(tmp_path, "h1-edit")
    payload = json.loads(json.dumps(built.document))
    position = payload["positions"][0]
    position["stop"] = "99"
    position["stop_qty"] = "1"
    position["close_position"] = False
    payload["complete"] = True
    payload["incomplete_reasons"] = []
    _plant(folder, payload)
    loaded = load_and_assess(folder, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert loaded.load.context is not None
    assert loaded.load.context.complete is False
    assert loaded.load.context.positions[0].stop_covered is False
    assert loaded.assessment.sizeable is False
    assert loaded.coverage["BTCUSDT"] != "covered"


def test_h2_fresh_generated_old_reads_and_stale_generated_stay_unsizeable(tmp_path: Path) -> None:
    base = NOW - 121_000
    fetched = {
        "balance": base,
        "open_orders": base + 10,
        "algo_orders": base + 10,
        "positions": base + 40,
        "symbol_config": base + 50,
    }
    aged = _build(
        position_rows=[_long_row()],
        open_order_rows=[_stop(origQty="1", stopPrice="90")],
        fetched_at_ms=fetched,
        written_at_ms=NOW,
    )
    assert aged.document is not None
    assert aged.document["complete"] is True
    held = _folder(tmp_path, "h2-held")
    write_account_snapshot(aged, held, settings=_settings())
    held_use = load_and_assess(held, _settings(), NOW)
    assert held_use.assessment.reason == "snapshot_stale"
    assert held_use.assessment.sizeable is False

    flat = _build(
        position_rows=[],
        open_order_rows=[],
        algo_order_rows=[],
        fetched_at_ms=fetched,
        written_at_ms=NOW,
    )
    assert flat.document is not None
    assert flat.document["complete"] is True
    flat_dir = _folder(tmp_path, "h2-flat")
    write_account_snapshot(flat, flat_dir, settings=_settings())
    flat_use = load_and_assess(flat_dir, _settings(), NOW)
    assert flat_use.assessment.reason == "snapshot_stale"
    assert flat_use.assessment.sizeable is False

    fresh = _issued(position_rows=[], open_order_rows=[], algo_order_rows=[])
    assert fresh.document is not None
    stale_generated = json.loads(json.dumps(fresh.document))
    stale_generated["generated_at_ms"] = NOW - 121_000
    generated_dir = _folder(tmp_path, "h2-generated")
    _plant(generated_dir, stale_generated)
    generated_use = load_and_assess(generated_dir, _settings(), NOW)
    assert generated_use.assessment.reason == "snapshot_stale"
    assert generated_use.assessment.sizeable is False


def test_m3_overlapping_missing_reversed_and_wide_reread_recv(tmp_path: Path) -> None:
    stop = _stop(origQty="1", stopPrice="90")
    overlap = _build(
        position_rows=[_long_row()],
        open_order_rows=[stop],
        fetched_at_ms={
            "balance": NOW - 100,
            "positions": NOW - 80,
            "open_orders": NOW - 80,
            "algo_orders": NOW - 80,
            "symbol_config": NOW - 70,
        },
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 40,
        algo_orders_after_ms=NOW - 40,
    )
    assert overlap.document is not None
    assert "order_window" in overlap.document["incomplete_reasons"]

    missing = build_account_snapshot(
        balance_rows=[_balance()],
        position_rows=[_long_row()],
        open_order_rows=[stop],
        algo_order_rows=[],
        fetched_at_ms=_times(),
        written_at_ms=NOW,
        symbol_config_rows=[_config()],
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 1,
        algo_orders_after_ms=NOW - 1,
        settings=_settings(),
    )
    assert missing.document is not None
    assert "order_window" in missing.document["incomplete_reasons"]

    sends = _times()
    reversed_recv = {key: value for key, value in sends.items()}
    reversed_recv["open_orders"] = sends["open_orders"] - 1
    reversed_book = _build(
        position_rows=[_long_row()],
        open_order_rows=[stop],
        received_at_ms=reversed_recv,
    )
    assert reversed_book.document is not None
    assert reversed_book.reason != "bad_time"
    assert "order_window" in reversed_book.document["incomplete_reasons"]

    base = NOW - 6_000
    wide = _build(
        position_rows=[_long_row()],
        open_order_rows=[stop],
        fetched_at_ms={
            "balance": base,
            "open_orders": base + 10,
            "algo_orders": base + 10,
            "positions": base + 30,
            "symbol_config": base + 40,
        },
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=base + 50,
        algo_orders_after_ms=base + 50,
        open_orders_after_recv_ms=base + 50,
        algo_orders_after_recv_ms=base + 50 + _SPREAD + 1,
    )
    assert wide.document is not None
    assert "fetch_spread" in wide.document["incomplete_reasons"]
    lied = json.loads(json.dumps(wide.document))
    lied["complete"] = True
    lied["incomplete_reasons"] = []
    folder = _folder(tmp_path, "m3-wide")
    _plant(folder, lied)
    loaded = load_and_assess(folder, _settings(), NOW)
    assert loaded.load.context is not None
    assert loaded.load.context.complete is False
    assert loaded.assessment.sizeable is False


@pytest.mark.raw_reader
def test_m4_same_uid_writable_dir_refused_readonly_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path, "m4")
    built = _issued(position_rows=[], open_order_rows=[], algo_order_rows=[])
    write_account_snapshot(built, folder, settings=_settings())
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
    folder.chmod(0o555)
    try:
        assert load_account_context(folder, _settings(), NOW).context is not None
    finally:
        folder.chmod(0o755)
    again = _folder(tmp_path, "m4-write")
    write_account_snapshot(built, again, settings=_settings())
    assert (again / ACCOUNT_SNAPSHOT_NAME).is_file()

    folder.chmod(0o570)
    try:
        assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
        folder.chmod(0o507)
        assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
        real_egid = os.getegid()
        monkeypatch.setattr(os, "getegid", lambda: real_egid + 1)
        folder.chmod(0o570)
        assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"
        monkeypatch.setattr(os, "getgroups", lambda: [])
        monkeypatch.setattr(os, "access", lambda *_args, **_kwargs: False)
        assert load_account_context(folder, _settings(), NOW).context is not None
    finally:
        folder.chmod(0o755)

    real_fstat = os.fstat

    def _directory_stat_fails(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            raise OSError("dir")
        return info

    monkeypatch.setattr(os, "fstat", _directory_stat_fails)
    folder.chmod(0o555)
    try:
        assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    finally:
        folder.chmod(0o755)


def test_m5_risk_guard_threads_atr_and_warns_when_unsizeable() -> None:
    market = short_market("XRPUSDT")
    settings = load_trader_settings(None, quiet=True)
    covered_position = AccountPosition(
        symbol="XRPUSDT",
        side="short",
        qty=50,
        entry=32.28,
        last_seen_ms=AS_OF,
        stop=32.72,
        stop_covered=True,
        leverage=5,
        margin_mode="isolated",
        isolated_margin=20.0,
        liquidation_price=150.0,
        stop_risk_usdt=23.95,
    )
    account = AccountContext(
        wallet_usdt=10_000,
        available_usdt=8_000,
        as_of_ms=AS_OF,
        equity_as_of_ms=AS_OF,
        positions=(covered_position,),
        complete=True,
        orders_complete=True,
        maintenance_margin_rate=0.004,
        liquidation_fee_rate=0.0,
        new_margin_mode="isolated",
    )
    picture = analyze_market(market, account=account, settings=settings, now_ms=AS_OF)
    view = picture.symbols[0]
    with_atr = replace(
        view,
        regimes=tuple(replace(item, atr=1.0) if item.interval == "1h" else item for item in view.regimes),
    )
    covered = apply_risk_guard(market, (with_atr,), settings, account, now_ms=AS_OF)
    assert covered.management
    assert covered.management[0].coverage == "covered"
    missing_atr = replace(
        view,
        regimes=tuple(replace(item, atr=None) if item.interval == "1h" else item for item in view.regimes),
    )
    thin = apply_risk_guard(market, (missing_atr,), settings, account, now_ms=AS_OF)
    assert thin.management[0].coverage == "thin"

    naked = AccountPosition(
        symbol="XRPUSDT",
        side="long",
        qty=1,
        entry=100,
        last_seen_ms=AS_OF,
        stop=None,
        stop_covered=False,
        leverage=5,
        margin_mode="isolated",
        isolated_margin=20,
        liquidation_price=80,
        mark=100,
        has_resting_entry=True,
    )
    resting = analyze_market(
        market,
        account=replace(account, positions=(naked,)),
        settings=settings,
        now_ms=AS_OF,
    )
    assert resting.admissions[0].qty is None
    assert resting.management[0].action == "hold"
    assert "uncovered" in resting.management[0].warnings
    refused = apply_risk_guard(
        market,
        (with_atr,),
        settings,
        replace(account, complete=False),
        now_ms=AS_OF,
    )
    assert refused.admissions[0].qty is None
    assert refused.management
    assert refused.management[0].coverage == "covered"


def test_m6_coverage_ignores_ambient_decimal_context() -> None:
    settings = load_trader_settings(None, quiet=True)
    cases = (
        ("long", 40000.0, 40400.0, 50000.0, 1.0, "covered"),
        ("long", 40000.0, 40399.9, 50000.0, 1.0, "thin"),
        ("long", 40000.0, 40400.1, 50000.0, 1.0, "covered"),
        ("long", 40000.0, 40500.0, 50000.0, 1000.0, "covered"),
        ("long", 40000.0, 40499.9, 50000.0, 1000.0, "thin"),
        ("long", 40000.0, 40500.1, 50000.0, 1000.0, "covered"),
        ("short", 50000.0, 49500.0, 40000.0, 1.0, "covered"),
        ("short", 50000.0, 49500.1, 40000.0, 1.0, "thin"),
        ("short", 50000.0, 49499.9, 40000.0, 1.0, "covered"),
        ("short", 50000.0, 49000.0, 40000.0, 2000.0, "covered"),
        ("short", 50000.0, 49000.1, 40000.0, 2000.0, "thin"),
        ("short", 50000.0, 48999.9, 40000.0, 2000.0, "covered"),
    )

    def _labels() -> list[str]:
        found: list[str] = []
        for side, liquidation, stop, mark, atr, _expected in cases:
            position = AccountPosition(
                symbol="BTCUSDT",
                side=side,
                qty=1,
                entry=100 if side == "short" else 50000,
                last_seen_ms=NOW,
                stop=stop,
                stop_covered=True,
                liquidation_price=liquidation,
                mark=mark,
            )
            found.append(coverage_label(position, settings, atr))
            actions = suggest_management(
                (position,),
                {"BTCUSDT": (_regime("4h", atr), _regime("1h", atr))},
                settings,
                atr_1h_by_symbol={"BTCUSDT": atr},
            )
            assert actions[0].coverage == found[-1]
        return found

    expected = [item[5] for item in cases]
    assert _labels() == expected
    with localcontext() as ctx:
        ctx.prec = 2
        ctx.traps[Inexact] = True
        ctx.traps[Rounded] = True
        assert _labels() == expected


def test_m7_malformed_marker_fields_do_not_raise(tmp_path: Path) -> None:
    folder = _folder(tmp_path, "m7")
    samples: list[object] = [
        {"reason": []},
        {"reason": {}},
        {"reason": 1},
        {"reason": None},
        {"reason": "x" * 400},
        {"reason": "not-a-marker"},
        {"extra": True},
        {"reason": "writer_failed", "drop": "generated_at_ms"},
    ]
    base = {
        "schema": MARKER_SCHEMA,
        "version": 2,
        "reason": "writer_failed",
        "generated_at_ms": NOW,
        "body_sha256": "a" * 64,
    }
    for sample in samples:
        payload = dict(base)
        if "drop" in sample:
            payload.pop(str(sample["drop"]))
        else:
            payload.update(sample)
        (folder / MARKER_NAME).write_text(json.dumps(payload), encoding="utf-8")
        loaded = load_account_context(folder, _settings(), NOW)
        assessed = load_and_assess(folder, _settings(), NOW)
        assert loaded.context is None
        assert loaded.reason == "bad_document"
        assert assessed.load.context is None
        assert assessed.assessment.sizeable is False


def test_m8_per_symbol_liq_fee_below_and_above_default() -> None:
    low = load_trader_settings(
        {"HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL": "BTCUSDT=0.001"},
        quiet=True,
    )
    below = _build(
        settings=low,
        position_rows=[_long_row(), _position(symbol="ETHUSDT", positionAmt="1")],
        open_order_rows=[
            _stop(origQty="1", stopPrice="90"),
            _stop(symbol="ETHUSDT", origQty="0.01", stopPrice="49000"),
        ],
        symbol_config_rows=[_config(), _config("ETHUSDT")],
    )
    assert below.document is not None
    assert Decimal(below.document["liquidation_fee_rate"]) == Decimal("0.0125")
    rates = {row["symbol"]: Decimal(row["liq_fee_rate"]) for row in below.document["positions"]}
    assert rates["BTCUSDT"] == Decimal("0.001")
    assert rates["ETHUSDT"] == Decimal("0.0125")
    assert "liq_fee_estimated" in below.document["warnings"]

    high = load_trader_settings(
        {"HERMES_ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL": "BTCUSDT=0.05"},
        quiet=True,
    )
    above = _build(
        settings=high, position_rows=[_long_row()], open_order_rows=[_stop(origQty="1", stopPrice="90")]
    )
    assert above.document is not None
    assert Decimal(above.document["liquidation_fee_rate"]) == Decimal("0.0125")
    assert Decimal(above.document["positions"][0]["liq_fee_rate"]) == Decimal("0.05")
    flat = _build(settings=high, position_rows=[], open_order_rows=[], algo_order_rows=[])
    assert flat.document is not None
    assert "liq_fee_estimated" not in flat.document["warnings"]
    from jarvise_trader.account_source import liq_fee_rate_for

    assert liq_fee_rate_for("BTCUSDT", high) == 0.05
    assert liq_fee_rate_for("ETHUSDT", high) == 0.0125
    assert _build(settings=_settings(ACCOUNT_SNAPSHOT_LIQ_FEE_RATE_BY_SYMBOL=(("ETHUSDT", 0.0),))).reason == (
        "bad_liq_fee"
    )

    now = NOW
    account = AccountContext(
        wallet_usdt=10_000,
        available_usdt=10_000,
        as_of_ms=now,
        equity_as_of_ms=now,
        positions=(),
        complete=True,
        orders_complete=True,
        maintenance_margin_rate=0.004,
        liquidation_fee_rate=0.0125,
        new_margin_mode="isolated",
    )
    plan = TradePlan(
        symbol="BTCUSDT",
        side="long",
        entry=100.0,
        entry_low=100.0,
        entry_high=100.0,
        stop=90.6,
        stop_model="atr4h",
        stop_distance=9.4,
        targets=(),
        target_r=2.0,
        rr_net=1.0,
        fee_share_pct=1.0,
        fee_blocks_size=False,
        tp1_close_pct=0,
        blocking_prices=(),
        atr_4h=1.0,
        atr_1h=1.0,
    )
    sized = size_position(plan, account, low, score=100, now_ms=now)
    other = size_position(plan, account, load_trader_settings(None, quiet=True), score=100, now_ms=now)
    assert sized.leverage == 5
    assert other.leverage == 4
    eth = replace(plan, symbol="ETHUSDT")
    assert size_position(eth, account, low, score=100, now_ms=now).leverage == 4


def test_l9_published_available_disagreement_warns() -> None:
    warned = _build(
        balance_rows=[_balance(wallet="8000", available="9000")],
        account_summary={
            "totalWalletBalance": "8000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "7000",
        },
    )
    assert warned.document is not None
    assert warned.document["available_usdt"] == "9000"
    assert warned.document["wallet_usdt"] == "8000"
    assert "balance_check_warn" in warned.document["warnings"]
    quiet = _build(
        balance_rows=[_balance(wallet="8000", available="7000")],
        account_summary={
            "totalWalletBalance": "8000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "7000",
        },
    )
    assert quiet.document is not None
    assert "balance_check_warn" not in quiet.document["warnings"]


def test_l10_recomputed_digest_seal_is_refused(tmp_path: Path) -> None:
    built = _issued()
    assert built.document is not None
    payload = json.loads(json.dumps(built.document))
    payload["wallet_usdt"] = "1"
    raw, digest = sealed_document_bytes(payload)
    forged = AccountSnapshotBuild(reason="ok", _body=raw, _digest=digest, _seal=seal_token(digest))
    folder = _folder(tmp_path, "l10")
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(forged, folder, settings=_settings())
    write_account_snapshot(built, folder, settings=_settings())
    assert (folder / ACCOUNT_SNAPSHOT_NAME).read_bytes() == built._body
    assert stat.S_ISREG((folder / ACCOUNT_SNAPSHOT_NAME).stat().st_mode)


def _load_plant(tmp_path: Path, name: str, payload: dict[str, object]):
    folder = _folder(tmp_path, name)
    _plant(folder, payload)
    return load_account_context(folder, _settings(), NOW)


def test_round1_reader_and_builder_edges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built = _issued()
    assert built.document is not None
    assert built._body is not None
    folder = _folder(tmp_path, "seal-digest")
    forged = replace(built, _digest="0" * 64)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_snapshot(forged, folder, settings=_settings())
    marker = build_unusable_marker("writer_failed", written_at_ms=NOW)
    with pytest.raises(AccountSnapshotError, match="bad_type"):
        write_account_marker(replace(marker, _digest="0" * 64), folder, settings=_settings())

    naked = _build(open_order_rows=[], algo_order_rows=[])
    naked_dir = _folder(tmp_path, "naked")
    write_account_snapshot(naked, naked_dir, settings=_settings())
    assert load_account_context(naked_dir, _settings(), NOW).context is not None
    for name, stop, qty in (("stop-blank", None, "1"), ("qty-blank", "49000", None)):
        edited = json.loads(json.dumps(built.document))
        edited["positions"][0]["stop"] = stop
        edited["positions"][0]["stop_qty"] = qty
        held = _load_plant(tmp_path, name, edited)
        assert held.context is not None
        assert held.context.positions[0].stop_covered is False

    missing_recv = json.loads(json.dumps(built.document))
    missing_recv["received_at_ms"] = None
    missing_recv["complete"] = False
    missing_recv["incomplete_reasons"] = ["order_window"]
    loaded = _load_plant(tmp_path, "recv-null", missing_recv)
    assert loaded.context is not None
    assert loaded.context.complete is False

    orphan_recv = json.loads(json.dumps(built.document))
    orphan_recv["order_reread_ms"] = None
    orphan_recv["order_reread_recv_ms"] = {"open_orders": NOW - 1, "algo_orders": NOW - 1}
    assert _load_plant(tmp_path, "reread-recv", orphan_recv).reason == "bad_document"

    position = json.loads(json.dumps(built.document))
    guards = position["positions"][0]["protective_stops"]
    samples = (
        ("stops-type", "nope", "bad_type"),
        ("stops-row", ["x"], "bad_type"),
        ("stops-extra", [{**guards[0], "extra": 1}], "unknown_field"),
        ("stops-missing", [{"price": "1"}], "bad_document"),
        ("stops-flag", [{**guards[0], "close_position": "yes"}], "bad_type"),
        ("stops-price", [{**guards[0], "price": "nope"}], "bad_number"),
        ("stops-qty", [{**guards[0], "qty": {}}], "bad_type"),
        ("fee-high", None, "bad_liq_fee"),
        ("fee-text", None, "bad_number"),
    )
    for name, stops, reason in samples:
        payload = json.loads(json.dumps(built.document))
        row = payload["positions"][0]
        if name == "fee-high":
            row["liq_fee_rate"] = "0.2"
        elif name == "fee-text":
            row["liq_fee_rate"] = "nope"
        else:
            row["protective_stops"] = stops
        assert _load_plant(tmp_path, name, payload).reason == reason

    stop = _stop(origQty="1", stopPrice="90")
    reversed_second = _build(
        position_rows=[_long_row()],
        open_order_rows=[stop],
        open_order_rows_after=[dict(stop)],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 1,
        algo_orders_after_ms=NOW - 1,
        open_orders_after_recv_ms=NOW - 2,
        algo_orders_after_recv_ms=NOW - 1,
    )
    assert reversed_second.document is not None
    assert "order_window" in reversed_second.document["incomplete_reasons"]
    partial_recv = dict(_times())
    del partial_recv["symbol_config"]
    omitted = _build(received_at_ms=partial_recv)
    assert omitted.document is not None
    assert "order_window" in omitted.document["incomplete_reasons"]

    write_account_marker(marker, folder, settings=_settings())

    def _boom(*_args: object, **_kwargs: object) -> str:
        raise TypeError("marker")

    monkeypatch.setattr("jarvise_trader.account_snapshot._check_digest", _boom)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_document"
    assessed = load_and_assess(folder, _settings(), NOW)
    assert assessed.load.context is None
    assert assessed.assessment.sizeable is False
