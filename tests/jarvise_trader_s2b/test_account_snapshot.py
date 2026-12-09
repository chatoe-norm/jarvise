"""S2b account snapshot: builder, atomic file, and fail-closed reader."""

from __future__ import annotations

import ast
import json
import os
from collections.abc import Mapping
from types import MappingProxyType

import pytest
from tests.jarvise_trader_s3.builders import short_market

from jarvise_trader.account import assess_account
from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    ACCOUNT_SNAPSHOT_SCHEMA,
    AccountSnapshotError,
    default_snapshot_dir,
    load_account_context,
    write_account_snapshot,
)
from jarvise_trader.account_source import AccountSnapshotBuild, build_account_snapshot
from jarvise_trader.analytics import analyze_market
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import TraderSettings, load_trader_settings

NOW = 1_700_000_000_000
SECRET = "snapshot-secret-value"
_ORDER_IDS = iter(range(1000, 1_000_000))


def _settings(**overrides: object) -> TraderSettings:
    base = load_trader_settings(None, quiet=True)
    values = dict(base._values)
    values["ACCOUNT_SNAPSHOT_EXPECTED_UID"] = os.getuid()
    values.update(overrides)
    return TraderSettings(_values=MappingProxyType(values))


def _balance(wallet: str = "10000", available: str = "9000") -> dict[str, object]:
    return {
        "accountAlias": SECRET,
        "asset": "USDT",
        "balance": wallet,
        "availableBalance": available,
        "crossWalletBalance": "1",
    }


def _position(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "positionAmt": "0.01",
        "entryPrice": "50000",
        "markPrice": "50100",
        "liquidationPrice": "40000",
        "isolatedMargin": "100",
        "isolatedWallet": "100",
        "positionSide": "BOTH",
        "marginAsset": "USDT",
        "updateTime": 1,
        "notional": "501",
        "positionInitialMargin": "50.1",
    }
    row.update(overrides)
    return row


def _stop(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "symbol": "BTCUSDT",
        "type": "STOP_MARKET",
        "side": "SELL",
        "positionSide": "BOTH",
        "reduceOnly": "true",
        "stopPrice": "49000",
        "origQty": "0.01",
        "executedQty": "0",
        "status": "NEW",
        "orderId": next(_ORDER_IDS),
        "clientOrderId": SECRET,
    }
    row.update(overrides)
    return row


def _config(symbol: str = "BTCUSDT", leverage: str = "5", margin: str = "isolated") -> dict[str, object]:
    return {"symbol": symbol, "leverage": leverage, "marginType": margin}


def _times(**overrides: int) -> dict[str, int]:
    """Section send times. Orders, then positions, then a later second read.

    The position send is strictly after both order receives. The helper's
    second read is strictly after the position receive. Equal or overlapping
    stamps are ``order_window``.
    """
    base = {
        "balance": NOW,
        "positions": NOW - 2,
        "open_orders": NOW - 4,
        "algo_orders": NOW - 4,
        "symbol_config": NOW,
    }
    base.update(overrides)
    return base


def _build(**overrides: object) -> object:
    args: dict[str, object] = {
        "balance_rows": [_balance()],
        "position_rows": [_position()],
        "open_order_rows": [_stop()],
        "algo_order_rows": [],
        "fetched_at_ms": _times(),
        "written_at_ms": NOW,
        "symbol_config_rows": [_config()],
        "maintenance_margin_rate": 0.004,
        "new_margin_mode": "isolated",
        "risk_pct": 1.0,
    }
    args.update(overrides)
    if "multi_assets_mode" not in overrides:
        args["multi_assets_mode"] = False
    if args.get("account_summary") is not None and "account_summary_ms" not in overrides:
        stamp = NOW
        fetched = args.get("fetched_at_ms")
        if isinstance(fetched, dict):
            balance_at = fetched.get("balance")
            if isinstance(balance_at, int) and not isinstance(balance_at, bool):
                stamp = balance_at
        args["account_summary_ms"] = stamp
        if "account_summary_recv_ms" not in overrides:
            args["account_summary_recv_ms"] = stamp
    if "received_at_ms" not in overrides and isinstance(args.get("fetched_at_ms"), dict):
        args["received_at_ms"] = {
            key: value
            for key, value in args["fetched_at_ms"].items()
            if isinstance(value, int) and not isinstance(value, bool)
        }
    if (
        "open_order_rows_after" not in overrides
        and "algo_order_rows_after" not in overrides
        and isinstance(args.get("open_order_rows"), list)
        and isinstance(args.get("algo_order_rows"), list)
    ):
        times = args.get("fetched_at_ms")
        written = args.get("written_at_ms")
        if isinstance(times, dict) and isinstance(written, int) and not isinstance(written, bool):
            position_at = times.get("positions")
            if isinstance(position_at, int) and position_at + 1 <= written:
                args["open_order_rows_after"] = list(args["open_order_rows"])
                args["algo_order_rows_after"] = list(args["algo_order_rows"])
                args["open_orders_after_ms"] = position_at + 1
                args["algo_orders_after_ms"] = position_at + 1
    if "open_orders_after_ms" in args and "open_orders_after_recv_ms" not in overrides:
        args["open_orders_after_recv_ms"] = args["open_orders_after_ms"]
    if "algo_orders_after_ms" in args and "algo_orders_after_recv_ms" not in overrides:
        args["algo_orders_after_recv_ms"] = args["algo_orders_after_ms"]
    return build_account_snapshot(**args)  # type: ignore[arg-type]


def _issued(**overrides: object) -> AccountSnapshotBuild:
    built = _build(**overrides)
    assert isinstance(built, AccountSnapshotBuild)
    assert built.document is not None
    return built


def _document(**overrides: object) -> dict[str, object]:
    document = _issued(**overrides).document
    assert document is not None
    return document


def _no_secret(blob: str) -> None:
    assert SECRET not in blob


@pytest.fixture(autouse=True)
def _clear_live_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("BINANCE_") or name in {
            "JARVISE_LIVE_TRADING",
            "JARVISE_QUICK_EXECUTE",
            "JARVISE_ASSIST_REDUCE",
            "JARVISE_ASSIST_CANCEL_OWNER",
            "JARVISE_ASSIST_EXECUTE",
        }:
            monkeypatch.delenv(name, raising=False)


def test_catalog_caps_keep_plan_defaults() -> None:
    catalog = {spec.key: spec for spec in settings_catalog()}
    byte_cap = catalog["ACCOUNT_SNAPSHOT_MAX_BYTES"]
    row_cap = catalog["ACCOUNT_SNAPSHOT_MAX_ROWS"]
    assert byte_cap.default == 262144
    assert byte_cap.unit == "bytes"
    assert byte_cap.minimum == 1024
    assert byte_cap.maximum == 16_777_216
    assert row_cap.default == 500
    assert row_cap.unit == "rows"
    assert row_cap.minimum == 1
    assert row_cap.maximum == 100_000
    assert default_snapshot_dir().as_posix() == "/var/lib/jarvise/account-snapshot"


def test_builder_derives_a_covered_long_without_order_ids() -> None:
    built = _build()
    document = built.document
    assert built.reason == "ok"
    assert document is not None
    _no_secret(json.dumps(document))
    assert document["schema"] == ACCOUNT_SNAPSHOT_SCHEMA
    assert document["as_of_ms"] == NOW - 4
    assert document["equity_as_of_ms"] == NOW
    position = document["positions"][0]
    assert position["last_seen_ms"] == NOW - 2
    assert position["leverage"] == 5
    assert position["stop"] == "49000"
    assert position["stop_qty"] == "0.01"
    assert position["side"] == "long"
    assert document["wallet_usdt"] == "10000"
    assert document["order_sections_present"] is True
    assert SECRET not in repr(built)


def test_missing_usdt_balance_publishes_nothing() -> None:
    missing_section = _build(
        balance_rows=None,
        symbol_config_rows=None,
        fetched_at_ms={"positions": NOW, "open_orders": NOW, "algo_orders": NOW},
    )
    assert missing_section.document is None
    assert missing_section.reason == "missing_balance"
    btc_only = _build(balance_rows=[{"asset": "BTC", "balance": "1", "availableBalance": "1"}])
    assert btc_only.document is None
    assert btc_only.reason == "missing_usdt"
    assert btc_only.document != {}
    blank_available = _build(balance_rows=[{"asset": "USDT", "balance": "10", "availableBalance": ""}])
    assert blank_available.reason == "bad_balance"
    duplicate = _build(balance_rows=[_balance(), _balance(wallet="2", available="1")])
    assert duplicate.reason == "duplicate_usdt"


def test_each_missing_section_is_incomplete_and_not_guessed_flat() -> None:
    positions = _build(position_rows=None, fetched_at_ms=_times())
    assert positions.reason == "incomplete"
    assert positions.document is not None
    assert positions.document["positions"] == []
    assert positions.document["sections"]["positions"] is False
    assert "missing_positions" in positions.document["incomplete_reasons"]
    orders = _build(open_order_rows=None)
    assert orders.document is not None
    assert orders.document["order_sections_present"] is False
    assert "missing_open_orders" in orders.document["incomplete_reasons"]
    algo = _build(algo_order_rows=None)
    assert algo.document is not None
    assert algo.document["order_sections_present"] is False
    assert "missing_algo_orders" in algo.document["incomplete_reasons"]


def test_hedge_mode_and_non_usdt_margin_stay_in_the_book() -> None:
    hedge = _build(position_rows=[_position(positionSide="LONG")])
    assert hedge.document is not None
    assert hedge.document["complete"] is False
    assert hedge.document["positions"][0]["side"] == "long"
    assert "hedge_mode" in hedge.document["incomplete_reasons"]
    both = _build(
        position_rows=[
            _position(positionSide="LONG", positionAmt="0.01"),
            _position(positionSide="SHORT", positionAmt="-0.02"),
        ]
    )
    assert both.document is not None
    assert len(both.document["positions"]) == 2
    assert "hedge_mode" in both.document["incomplete_reasons"]
    other = _build(position_rows=[_position(marginAsset="BUSD")])
    assert other.document is not None
    assert other.document["positions"][0]["margin_asset"] == "BUSD"
    assert "non_usdt_margin" in other.document["incomplete_reasons"]


def test_stop_coverage_rules() -> None:
    closed = _build(
        open_order_rows=[
            _stop(
                closePosition="true",
                reduceOnly="false",
                origQty="0",
                executedQty="0",
                stopPrice="47000",
            )
        ]
    )
    assert closed.document is not None
    assert closed.document["positions"][0]["close_position"] is True
    assert closed.document["positions"][0]["stop_qty"] == "0.01"
    assert closed.document["positions"][0]["stop"] == "47000"
    partial = _build(
        open_order_rows=[
            _stop(origQty="0.004", stopPrice="49000"),
            _stop(origQty="0.004", stopPrice="48000"),
        ]
    )
    assert partial.document is not None
    assert partial.document["positions"][0]["stop"] == "49000"
    assert partial.document["positions"][0]["stop_qty"] == "0.004"
    assert "stop_partial_qty" in partial.document["incomplete_reasons"]
    split = _build(
        open_order_rows=[
            _stop(origQty="0.004", stopPrice="49000"),
            _stop(origQty="0.006", stopPrice="49500"),
        ]
    )
    assert split.document is not None
    assert split.document["positions"][0]["stop"] == "49500"
    assert split.document["positions"][0]["stop_qty"] == "0.006"
    assert "stop_partial_qty" in split.document["incomplete_reasons"]
    farthest = _build(
        open_order_rows=[
            _stop(origQty="0.01", stopPrice="49000"),
            _stop(origQty="0.01", stopPrice="47000"),
        ]
    )
    assert farthest.document["positions"][0]["stop"] == "49000"
    wrong = _build(open_order_rows=[_stop(side="BUY", stopPrice="51000")])
    assert wrong.document["positions"][0]["stop"] is None
    naked = _build(open_order_rows=[_stop(reduceOnly="false", price="49000")])
    assert naked.document["positions"][0]["stop"] is None
    assert naked.document["pending_orders"] == []
    assert "unknown_order_shape" in naked.document["incomplete_reasons"]
    executed = _build(open_order_rows=[_stop(status="PARTIALLY_FILLED", origQty="0.01", executedQty="0.004")])
    assert executed.document["positions"][0]["stop_qty"] == "0.006"


def test_algo_stop_counts_and_regular_section_is_still_required() -> None:
    algo = _build(
        open_order_rows=[],
        algo_order_rows=[
            {
                "symbol": "BTCUSDT",
                "orderType": "STOP_MARKET",
                "side": "SELL",
                "positionSide": "BOTH",
                "reduceOnly": True,
                "triggerPrice": "48000",
                "quantity": "0.01",
                "algoStatus": "NEW",
                "algoId": 88001,
                "algoType": "CONDITIONAL",
                "clientAlgoId": SECRET,
            }
        ],
    )
    assert algo.document is not None
    assert algo.document["positions"][0]["stop"] == "48000"
    assert algo.document["order_sections_present"] is True
    _no_secret(json.dumps(algo.document))


def test_leverage_comes_from_config_or_explicit_fields_only() -> None:
    implied = _build(symbol_config_rows=None, fetched_at_ms=_times())
    assert implied.document is not None
    assert implied.document["positions"][0]["leverage"] is None
    explicit = _build(
        position_rows=[_position(leverage="4", marginType="cross")],
        symbol_config_rows=[_config(leverage="4", margin="crossed")],
    )
    assert explicit.document["positions"][0]["leverage"] == 4
    assert explicit.document["positions"][0]["margin_mode"] == "cross"
    conflict = _build(
        position_rows=[_position(leverage="4")],
        symbol_config_rows=[_config(leverage="5")],
    )
    assert conflict.document["positions"][0]["leverage"] is None
    assert "leverage_conflict" in conflict.document["incomplete_reasons"]
    pending = _build(
        open_order_rows=[_stop(type="LIMIT", side="BUY", reduceOnly="false", price="100", origQty="2")],
        symbol_config_rows=None,
        fetched_at_ms=_times(),
    )
    assert pending.document["pending_orders"][0]["leverage"] is None
    assert pending.document["pending_orders"][0]["reserved_margin_usdt"] is None
    sized = _build(
        position_rows=[],
        open_order_rows=[
            _stop(type="LIMIT", side="BUY", reduceOnly="false", price="100", origQty="2", symbol="ETHUSDT")
        ],
        symbol_config_rows=[_config(symbol="ETHUSDT", leverage="5")],
    )
    assert sized.document["pending_orders"][0]["reserved_margin_usdt"] == "40"


def test_timestamps_use_fetch_times() -> None:
    built = _build(
        fetched_at_ms=_times(
            balance=3_000, positions=2_000, open_orders=2_500, algo_orders=2_800, symbol_config=1_000
        )
    )
    assert built.document["as_of_ms"] == 1_000
    assert built.document["equity_as_of_ms"] == 3_000
    assert built.document["positions"][0]["last_seen_ms"] == 2_000


def test_brackets_set_the_maintenance_rate_without_a_guess() -> None:
    rows = [
        {
            "symbol": "BTCUSDT",
            "brackets": [
                {"maintMarginRatio": "0.004", "notionalCap": "50000"},
                {"maintMarginRatio": "0.005"},
            ],
        }
    ]
    built = _build(
        leverage_bracket_rows=rows, fetched_at_ms=_times(leverage_brackets=NOW), maintenance_margin_rate=None
    )
    assert built.document["maintenance_margin_rate"] == "0.005"
    bad = _build(leverage_bracket_rows=[{"symbol": "BTCUSDT"}], fetched_at_ms=_times(leverage_brackets=NOW))
    assert bad.document["maintenance_margin_rate"] is None
    assert "bad_brackets" in bad.document["incomplete_reasons"]


def test_writer_round_trip_is_atomic(tmp_path) -> None:
    document = _issued()
    target = write_account_snapshot(document, tmp_path)
    names = sorted(path.name for path in tmp_path.iterdir() if not path.name.startswith("partner_"))
    assert names == [ACCOUNT_SNAPSHOT_NAME]
    assert target.name == ACCOUNT_SNAPSHOT_NAME
    loaded = load_account_context(tmp_path, _settings(), NOW)
    assert loaded.reason == "ok"
    assert loaded.context is not None
    assert loaded.context.wallet_usdt == 10000
    assert loaded.context.positions[0].stop_covered is True
    assert loaded.context.positions[0].last_seen_ms == NOW - 2
    assert SECRET not in repr(loaded)


def test_writer_refuses_database_paths_and_symlinks(tmp_path) -> None:
    document = _issued(position_rows=[], open_order_rows=[])
    database = tmp_path / "jarvise.db"
    database.mkdir()
    with pytest.raises(AccountSnapshotError, match="refusing_database") as refused:
        write_account_snapshot(document, database)
    assert SECRET not in str(refused.value)
    assert SECRET not in repr(refused.value)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(AccountSnapshotError, match="symlink"):
        write_account_snapshot(document, link)
    planted = real / ACCOUNT_SNAPSHOT_NAME
    planted.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(AccountSnapshotError, match="symlink"):
        write_account_snapshot(document, real)
    assert not any(path.name.startswith(".account-snapshot.") for path in real.iterdir())


def test_failed_replace_leaves_no_temp_file(tmp_path) -> None:
    document = _issued(position_rows=[], open_order_rows=[])
    (tmp_path / ACCOUNT_SNAPSHOT_NAME).mkdir()
    with pytest.raises(AccountSnapshotError, match="write_failed"):
        write_account_snapshot(document, tmp_path)
    names = [path.name for path in tmp_path.iterdir() if not path.name.startswith("partner_")]
    assert names == [ACCOUNT_SNAPSHOT_NAME]
    assert not any(name.startswith(".account-snapshot.") for name in names)


def test_reader_fail_closed_reasons(tmp_path) -> None:
    settings = _settings()
    missing = load_account_context(tmp_path, settings, NOW)
    assert missing.context is None
    assert missing.reason == "missing_file"
    database = tmp_path / "jarvise.db"
    database.mkdir()
    assert load_account_context(database, settings, NOW).reason == "refusing_database"
    folder = tmp_path / "book"
    folder.mkdir()
    target = folder / ACCOUNT_SNAPSHOT_NAME
    target.write_bytes(b"not-json " + SECRET.encode())
    bad = load_account_context(folder, settings, NOW)
    assert bad.reason == "bad_json"
    assert SECRET not in repr(bad)
    target.write_bytes(b"\xff\xfe" + SECRET.encode())
    assert load_account_context(folder, settings, NOW).reason == "bad_json"
    target.write_text('{"wallet_usdt": NaN}', encoding="utf-8")
    assert load_account_context(folder, settings, NOW).reason == "bad_json"
    link = tmp_path / "linked"
    link.mkdir()
    (link / ACCOUNT_SNAPSHOT_NAME).symlink_to(target)
    assert load_account_context(link, settings, NOW).reason == "symlink"
    huge = tmp_path / "huge"
    huge.mkdir()
    (huge / ACCOUNT_SNAPSHOT_NAME).write_bytes(b"x" * 50)
    oversized = load_account_context(huge, _settings(ACCOUNT_SNAPSHOT_MAX_BYTES=40), NOW)
    assert oversized.reason == "too_large"
    assert "x" * 10 not in repr(oversized)


def test_reader_rejects_forbidden_unknown_and_bad_values(tmp_path) -> None:
    document = _issued(position_rows=[], open_order_rows=[])
    write_account_snapshot(document, tmp_path)
    payload = json.loads((tmp_path / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))

    def _load(changed: Mapping[str, object], folder_name: str) -> str:
        folder = tmp_path / folder_name
        folder.mkdir()
        if isinstance(changed, dict) and "body_sha256" in changed:
            from jarvise_trader.account_snapshot import refresh_body_sha256

            refresh_body_sha256(changed)
        (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(changed), encoding="utf-8")
        loaded = load_account_context(folder, _settings(), NOW)
        assert SECRET not in repr(loaded)
        return loaded.reason

    with_order = dict(payload)
    with_order["orderId"] = SECRET
    assert _load(with_order, "order") == "forbidden_field"
    partner = dict(payload)
    partner["partner_kyc_name"] = SECRET
    assert _load(partner, "partner") == "forbidden_field"
    extra = dict(payload)
    extra["note"] = SECRET
    assert _load(extra, "extra") == "unknown_field"
    schema = dict(payload)
    schema["schema"] = "other"
    assert _load(schema, "schema") == "bad_schema"
    version = dict(payload)
    version["version"] = 1
    assert _load(version, "version") == "bad_version"
    future = dict(payload)
    future["written_at_ms"] = NOW + 1
    assert _load(future, "future") == "future_written"
    risky = dict(payload)
    risky["risk_pct"] = "4"
    assert _load(risky, "risk") == "risk_pct"
    low = dict(payload)
    low["risk_pct"] = "0.4"
    assert _load(low, "low-risk") == "risk_pct"
    wallet = dict(payload)
    wallet["wallet_usdt"] = "-1"
    assert _load(wallet, "wallet") == "bad_number"
    flagged = dict(payload)
    flagged["complete"] = SECRET
    assert _load(flagged, "flag") == "bad_type"


def test_reader_downgrades_a_false_complete_flag(tmp_path) -> None:
    document = _document()
    payload = json.loads(json.dumps(document))
    payload["complete"] = True
    payload["order_sections_present"] = True
    payload["incomplete_reasons"] = []
    payload["sections"]["algo_orders"] = False
    del payload["fetched_at_ms"]["algo_orders"]
    del payload["received_at_ms"]["algo_orders"]
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "downgrade"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "incomplete"
    assert loaded.context.complete is False
    assert loaded.context.orders_complete is False


def test_reader_recomputes_stop_coverage_and_reserved_margin(tmp_path) -> None:
    document = _document(
        open_order_rows=[_stop(type="LIMIT", side="BUY", reduceOnly="false", price="100", origQty="2")]
    )
    payload = json.loads(json.dumps(document))
    payload["positions"][0]["stop_qty"] = "0.01"
    payload["positions"][0]["close_position"] = False
    payload["pending_orders"][0]["reserved_margin_usdt"] = "1"
    payload["pending_orders"][0]["leverage"] = None
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "recompute"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.pending_orders[0].reserved_margin_usdt is None
    covered = _document()
    covered_payload = json.loads(json.dumps(covered))
    covered_payload["positions"][0]["stop_qty"] = "0.001"
    covered_payload["positions"][0]["close_position"] = False
    refresh_body_sha256(covered_payload)
    other = tmp_path / "partial"
    other.mkdir()
    (other / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(covered_payload), encoding="utf-8")
    partial = load_account_context(other, _settings(), NOW)
    assert partial.context is not None
    assert partial.context.positions[0].stop_covered is False


def test_too_many_rows_and_future_clock(tmp_path) -> None:
    rows = [_position(symbol="ETHUSDT", positionAmt="0")] * 2
    built = _build(position_rows=rows, settings=_settings(ACCOUNT_SNAPSHOT_MAX_ROWS=1))
    assert built.reason == "too_many_rows"
    document = _document(position_rows=[], open_order_rows=[])
    payload = json.loads(json.dumps(document))
    payload["positions"] = [payload["positions"][0]] if payload["positions"] else []
    filler = {
        "close_position": False,
        "entry": "1",
        "isolated_margin": "1",
        "last_seen_ms": NOW,
        "leverage": 1,
        "liquidation_price": "1",
        "margin_asset": "USDT",
        "margin_mode": "isolated",
        "mark": "1",
        "position_side": "BOTH",
        "qty": "1",
        "side": "long",
        "stop": "1",
        "stop_qty": "1",
        "symbol": "ETHUSDT",
    }
    payload["positions"] = [dict(filler, symbol="ETHUSDT"), dict(filler, symbol="SOLUSDT")]
    payload["sections"]["positions"] = True
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    (tmp_path / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(tmp_path, _settings(ACCOUNT_SNAPSHOT_MAX_ROWS=1), NOW)
    assert loaded.reason == "too_many_rows"
    assert loaded.context is None


def test_duplicate_hedge_does_not_collapse(tmp_path) -> None:
    document = _issued(
        position_rows=[
            _position(positionSide="LONG", positionAmt="0.01"),
            _position(positionSide="SHORT", positionAmt="-0.02"),
        ]
    )
    write_account_snapshot(document, tmp_path)
    loaded = load_account_context(tmp_path, _settings(), NOW)
    assert loaded.context is None
    assert loaded.reason == "hedge_mode"


def test_end_to_end_assessment_and_analytics(tmp_path) -> None:
    settings = _settings()
    fresh = _issued(position_rows=[], open_order_rows=[])
    write_account_snapshot(fresh, tmp_path)
    loaded = load_account_context(tmp_path, settings, NOW)
    assert loaded.context is not None
    verdict = assess_account(loaded.context, settings, NOW)
    assert verdict.sizeable is True
    assert verdict.reason == "ok"
    market = short_market("XRPUSDT")
    picture = analyze_market(market, account=loaded.context, settings=settings, now_ms=NOW)
    assert picture.size_status == "ok"
    stale_dir = tmp_path / "stale"
    stale_dir.mkdir()
    old = NOW - 120_001
    stale = _issued(
        position_rows=[],
        open_order_rows=[],
        fetched_at_ms=_times(
            balance=old,
            positions=old - 2,
            open_orders=old - 4,
            algo_orders=old - 4,
            symbol_config=old,
        ),
        written_at_ms=old,
    )
    write_account_snapshot(stale, stale_dir)
    stale_load = load_account_context(stale_dir, settings, NOW)
    stale_verdict = assess_account(stale_load.context, settings, NOW)
    assert stale_verdict.sizeable is False
    assert stale_verdict.reason == "snapshot_stale"
    stale_picture = analyze_market(market, account=stale_load.context, settings=settings, now_ms=NOW)
    assert stale_picture.size_status == "cannot_recommend_size"
    naked_dir = tmp_path / "naked"
    naked_dir.mkdir()
    naked = _issued(open_order_rows=[], algo_order_rows=[])
    write_account_snapshot(naked, naked_dir)
    naked_load = load_account_context(naked_dir, settings, NOW)
    naked_verdict = assess_account(naked_load.context, settings, NOW)
    assert naked_verdict.sizeable is False
    assert naked_verdict.reason == "unknown_risk"
    naked_picture = analyze_market(market, account=naked_load.context, settings=settings, now_ms=NOW)
    assert naked_picture.size_status == "cannot_recommend_size"
    empty = tmp_path / "missing"
    empty.mkdir()
    absent = load_account_context(empty, settings, NOW)
    assert absent.context is None
    assert absent.reason == "missing_file"
    assert assess_account(absent.context, settings, NOW).reason == "missing_account"
    absent_picture = analyze_market(market, account=absent.context, settings=settings, now_ms=NOW)
    assert absent_picture.size_status == "cannot_recommend_size"


def test_new_modules_do_not_import_live_clients() -> None:
    banned = {"jarvise_assist", "jarvise_exchange", "httpx", "requests", "redis", "socket"}
    root = os.path.join("src", "jarvise_trader")
    for name in ("account_snapshot.py", "account_source.py"):
        text = open(os.path.join(root, name), encoding="utf-8").read()
        assert "os.environ" not in text
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [(node.module or "").split(".")[0]]
            else:
                continue
            assert banned.isdisjoint(modules)
    import jarvise_trader.account_snapshot as snapshot
    import jarvise_trader.account_source as source

    assert snapshot.load_account_context is load_account_context
    assert source.build_account_snapshot is build_account_snapshot
