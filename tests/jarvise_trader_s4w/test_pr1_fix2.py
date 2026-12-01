"""PR-1 fix round 2. Public paths only. No network and no keys."""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Context, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _balance, _build, _position, _settings, _stop
from tests.jarvise_trader_s3.builders import AS_OF, short_market
from tests.jarvise_trader_s3.test_branches import SETTINGS, _account
from tests.jarvise_trader_s3.test_branches import _position as _held
from tests.jarvise_trader_s4w.test_pr1_library import FIXTURES, _fixture, _folder, _save

from jarvise_assist.execute import BinanceTradeClient
from jarvise_trader.account import AccountPosition
from jarvise_trader.account_snapshot import load_account_context, load_and_assess, refresh_body_sha256
from jarvise_trader.account_source import build_account_snapshot
from jarvise_trader.analytics import analyze_market
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.portfolio import coverage_label
from jarvise_trader.risk_guard import apply_risk_guard
from jarvise_trader.settings import load_trader_settings

_DIRECTIONAL = frozenset({"early_close", "reduce", "tighten_stop"})


def _summary_clocks() -> dict[str, int]:
    return {"account_summary_ms": NOW, "account_summary_recv_ms": NOW}


def test_stale_market_atr_does_not_upgrade_coverage_or_advise() -> None:
    """A market-stale symbol keeps its warning and ignores a present 1h ATR."""
    market = short_market("XRPUSDT")
    preview = analyze_market(market, account=_account(), now_ms=AS_OF)
    regimes = tuple(
        replace(item, atr=1.0) if item.interval == "1h" else item for item in preview.symbols[0].regimes
    )
    view = replace(preview.symbols[0], regimes=regimes)
    later = AS_OF + 5 * 60_000 + 1
    held = _held(mark=80, last_seen_ms=later)
    book = _account(positions=(held,), as_of_ms=later, equity_as_of_ms=later)
    result = apply_risk_guard(market, (view,), SETTINGS, book, now_ms=later)
    assert result.admissions[0].reason == "market_stale"
    assert all(action.action not in _DIRECTIONAL for action in result.management)
    notes = [note for note in result.coverage if note.symbol == "XRPUSDT"]
    assert notes
    assert notes[0].label == "thin"
    assert "thin" in notes[0].warnings


def test_missing_4h_still_warns_and_withholds_directional_advice() -> None:
    """A fresh uncovered position with no 4h regime still emits its warning."""
    market = short_market("XRPUSDT")
    preview = analyze_market(market, account=_account(), now_ms=AS_OF)
    view = replace(preview.symbols[0], regimes=())
    held = _held(stop=None, stop_covered=False, has_resting_entry=True, mark=100)
    book = _account(positions=(held,))
    result = apply_risk_guard(market, (view,), SETTINGS, book, now_ms=AS_OF)
    assert all(action.action not in _DIRECTIONAL for action in result.management)
    notes = [note for note in result.coverage if note.symbol == "XRPUSDT"]
    assert notes
    assert notes[0].label == "uncovered"
    assert "uncovered" in notes[0].warnings


def test_exact_stop_and_liquidation_do_not_round_into_covered(tmp_path: Path) -> None:
    """Decimal strings that share one float stay thin on both sides."""
    long_stop = "40399.999999999999"
    long_folder = _folder(tmp_path, "exact-long")
    _save(
        long_folder,
        position_rows=[_position(liquidationPrice="40000")],
        open_order_rows=[_stop(stopPrice=long_stop)],
    )
    long_use = load_and_assess(long_folder, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert long_use.coverage["BTCUSDT"] == "thin"
    loaded = load_account_context(long_folder, _settings(), NOW)
    assert loaded.context is not None
    assert coverage_label(loaded.context.positions[0], _settings(), 1.0) == "thin"

    short_folder = _folder(tmp_path, "exact-short")
    _save(
        short_folder,
        position_rows=[
            _position(
                positionAmt="-0.01",
                entryPrice="50000",
                markPrice="39000",
                liquidationPrice="40000",
            )
        ],
        open_order_rows=[_stop(side="BUY", stopPrice="39600.000000000001")],
    )
    short_use = load_and_assess(short_folder, _settings(), NOW, atr_1h_by_symbol={"BTCUSDT": 1.0})
    assert short_use.coverage["BTCUSDT"] == "thin"


def test_old_account_summary_is_not_sizeable(tmp_path: Path) -> None:
    """A stale summary cannot publish a fresh equity clock."""
    old = NOW - 60_000
    built = _build(
        balance_rows=[_balance(wallet="100", available="100")],
        account_summary={
            "totalWalletBalance": "10000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "10000",
        },
        account_summary_ms=old,
        account_summary_recv_ms=old,
    )
    assert built.document is not None
    assert Decimal(str(built.document["wallet_usdt"])) == Decimal("10000")
    assert int(str(built.document["equity_as_of_ms"])) == old
    assert built.document["complete"] is False
    folder = _folder(tmp_path, "old-summary")
    from jarvise_trader.account_snapshot import write_account_snapshot

    write_account_snapshot(built, folder, settings=_settings())
    assessed = load_and_assess(folder, _settings(), NOW)
    assert assessed.assessment.sizeable is False


def test_summary_without_timestamps_is_incomplete() -> None:
    stop = _stop()
    built = build_account_snapshot(
        balance_rows=[_balance()],
        position_rows=[_position()],
        open_order_rows=[stop],
        algo_order_rows=[],
        fetched_at_ms={
            "balance": NOW,
            "positions": NOW - 2,
            "open_orders": NOW - 4,
            "algo_orders": NOW - 4,
            "symbol_config": NOW,
        },
        received_at_ms={
            "balance": NOW,
            "positions": NOW - 2,
            "open_orders": NOW - 4,
            "algo_orders": NOW - 4,
            "symbol_config": NOW,
        },
        written_at_ms=NOW,
        symbol_config_rows=[{"symbol": "BTCUSDT", "leverage": "5", "marginType": "isolated"}],
        open_order_rows_after=[stop],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 1,
        algo_orders_after_ms=NOW - 1,
        open_orders_after_recv_ms=NOW - 1,
        algo_orders_after_recv_ms=NOW - 1,
        account_summary={
            "totalWalletBalance": "10000",
            "totalUnrealizedProfit": "0",
            "availableBalance": "9000",
        },
        multi_assets_mode=False,
        settings=_settings(),
    )
    assert built.document is not None
    assert built.reason == "incomplete"
    assert "order_window" in built.document["incomplete_reasons"]


def test_wallet_tolerance_uses_private_decimal_context() -> None:
    with localcontext(Context(prec=2, traps=[Inexact, Rounded])):
        built = _build(
            account_summary={
                "totalWalletBalance": "8000",
                "totalUnrealizedProfit": "0",
                "availableBalance": "100",
            }
        )
    assert built.document is not None
    assert built.reason in {"ok", "incomplete"}


def test_multi_assets_unknown_none_true_and_false(tmp_path: Path) -> None:
    unknown = _build(multi_assets_mode=None)
    assert unknown.document is not None
    assert unknown.document["complete"] is False
    assert "multi_assets_unknown" in unknown.document["incomplete_reasons"]
    assert "balance_check_warn" not in unknown.document["warnings"]
    enabled = _build(
        multi_assets_mode=True,
        account_summary={
            "totalWalletBalance": "1",
            "totalUnrealizedProfit": "0",
            "availableBalance": "9000",
        },
        **_summary_clocks(),
    )
    assert enabled.document is not None
    assert "multi_assets_mode" in enabled.document["incomplete_reasons"]
    assert "balance_check_warn" not in enabled.document["warnings"]
    single = _build(multi_assets_mode=False)
    assert single.document is not None
    assert single.document["complete"] is True
    assert "multi_assets_unknown" not in single.document["incomplete_reasons"]
    assert "multi_assets_mode" not in single.document["incomplete_reasons"]

    planted = json.loads(json.dumps(unknown.document))
    planted["incomplete_reasons"] = []
    planted["complete"] = True
    refresh_body_sha256(planted)
    folder = _folder(tmp_path, "mode-recompute")
    (folder / "account_snapshot.json").write_text(json.dumps(planted), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert loaded.reason == "incomplete"


def test_full_fapi_v3_account_summary_ignores_extra_fields() -> None:
    payload = json.loads((FIXTURES / "fapi_v3_account.full.json").read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    built = _build(account_summary=payload, **_summary_clocks())
    assert built.document is not None
    assert built.reason == "ok"
    assert Decimal(str(built.document["wallet_usdt"])) == Decimal(payload["totalWalletBalance"])
    blob = json.dumps(built.document)
    assert "totalMarginBalance" not in blob
    assert "maxWithdrawAmount" not in blob
    assert "canTrade" not in blob
    assert '"assets"' not in blob


def test_zero_atr_and_zero_buffers_do_not_cover() -> None:
    wide = AccountPosition(
        symbol="BTCUSDT",
        side="long",
        qty=0.01,
        entry=50000,
        last_seen_ms=NOW,
        stop=45000,
        stop_covered=True,
        liquidation_price=40000,
        mark=50000,
    )
    assert coverage_label(wide, _settings(), 0) == "thin"
    assert coverage_label(wide, _settings(), float("nan")) == "thin"
    zero = _settings(STOP_LIQ_BUFFER_PCT=0, STOP_LIQ_BUFFER_ATR_MULT=0)
    one_tick = AccountPosition(
        symbol="BTCUSDT",
        side="long",
        qty=0.01,
        entry=50000,
        last_seen_ms=NOW,
        stop=40000.1,
        stop_covered=True,
        liquidation_price=40000,
        mark=50000,
    )
    assert coverage_label(one_tick, zero, 1.0, tick_size=Decimal("0.1")) == "thin"
    two_ticks = replace(one_tick, stop=40000.2)
    assert coverage_label(two_ticks, zero, 1.0, tick_size=Decimal("0.1")) == "covered"
    assert coverage_label(one_tick, zero, 1.0) == "thin"


def _tp_params() -> dict[str, object]:
    client = BinanceTradeClient.__new__(BinanceTradeClient)
    seen: dict[str, object] = {}

    def _signed_post(_path: str, params: dict[str, object]) -> dict[str, int]:
        seen["params"] = dict(params)
        return {"algoId": 1}

    client.signed_post = _signed_post  # type: ignore[method-assign]
    client.place_algo_stop(
        symbol="BTCUSDT",
        side="SELL",
        qty=Decimal("0.01"),
        trigger=Decimal("52000"),
        order_type="TAKE_PROFIT_MARKET",
        client_id="s4w-tp",
    )
    params = seen["params"]
    assert isinstance(params, dict)
    return params


def _algo_tp(params: dict[str, object], **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "algoId": 2,
        "algoType": params["algoType"],
        "symbol": params["symbol"],
        "side": params["side"],
        "positionSide": params["positionSide"],
        "orderType": params["type"],
        "algoStatus": "NEW",
        "triggerPrice": params["triggerPrice"],
        "quantity": params["quantity"],
        "reduceOnly": params["reduceOnly"],
        "workingType": params["workingType"],
    }
    row.update(overrides)
    return row


def _regular_tp(params: dict[str, object], **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "orderId": 8,
        "symbol": params["symbol"],
        "side": params["side"],
        "positionSide": params["positionSide"],
        "type": params["type"],
        "status": "NEW",
        "origQty": params["quantity"],
        "executedQty": "0",
        "stopPrice": params["triggerPrice"],
        "reduceOnly": params["reduceOnly"],
        "workingType": params["workingType"],
    }
    row.update(overrides)
    return row


def test_reduce_only_take_profit_is_allowed_and_is_not_cover() -> None:
    params = _tp_params()
    assert params["type"] == "TAKE_PROFIT_MARKET"
    assert params["reduceOnly"] == "true"
    assert params["workingType"] == "MARK_PRICE"
    stop = _stop()
    for rows_name, row in (
        ("algo_order_rows", _algo_tp(params)),
        ("open_order_rows", _regular_tp(params)),
    ):
        kwargs: dict[str, object] = {"open_order_rows": [stop], "algo_order_rows": []}
        kwargs[rows_name] = [row] if rows_name == "algo_order_rows" else [stop, row]
        if rows_name == "algo_order_rows":
            kwargs["algo_order_rows"] = [row]
        built = _build(**kwargs)
        assert built.document is not None
        assert built.document["incomplete_reasons"] == []
        assert built.document["complete"] is True
        assert built.document["positions"][0]["stop"] == "49000"
        assert built.document["pending_orders"] == []
    wrong = _build(algo_order_rows=[_algo_tp(params, side="BUY")])
    assert wrong.document is not None
    assert "unknown_order_shape" in wrong.document["incomplete_reasons"]
    plain = _build(algo_order_rows=[_algo_tp(params, reduceOnly=False)])
    assert plain.document is not None
    assert "unknown_order_shape" in plain.document["incomplete_reasons"]
    malformed = _build(algo_order_rows=[_algo_tp(params, workingType="LAST_PRICE")])
    assert malformed.document is not None
    assert "unknown_order_shape" in malformed.document["incomplete_reasons"]


def test_otoco_after_fill_stop_covers_and_tp_is_allowed() -> None:
    after = _build(open_order_rows=[], algo_order_rows=_fixture("fapi_v1_openAlgoOrders.otoco.json"))
    assert after.document is not None
    assert after.document["incomplete_reasons"] == []
    assert after.document["complete"] is True
    assert after.document["positions"][0]["stop"] == "49000"
    assert after.document["pending_orders"] == []


def test_orphan_stop_is_recorded_and_does_not_block_the_book() -> None:
    flat = _build(position_rows=[], open_order_rows=[_stop()])
    assert flat.document is not None
    assert flat.document["complete"] is True
    assert flat.document["incomplete_reasons"] == []
    assert "orphan_stop" in flat.document["warnings"]
    extra = _build(open_order_rows=[_stop(), _stop(symbol="ETHUSDT", orderId=15)])
    assert extra.document is not None
    assert extra.document["complete"] is True
    assert extra.document["positions"][0]["stop"] == "49000"
    assert "orphan_stop" in extra.document["warnings"]
    bad = _build(open_order_rows=[_stop(), _stop(symbol="ETHUSDT", orderId=16, reduceOnly="yes")])
    assert bad.document is not None
    assert "unknown_order_shape" in bad.document["incomplete_reasons"]


def _clock_build(**overrides: object) -> object:
    stop = _stop()
    args: dict[str, object] = {
        "balance_rows": [_balance()],
        "position_rows": [_position()],
        "open_order_rows": [stop],
        "algo_order_rows": [],
        "fetched_at_ms": {
            "balance": NOW,
            "positions": NOW - 2,
            "open_orders": NOW - 4,
            "algo_orders": NOW - 4,
            "symbol_config": NOW,
        },
        "received_at_ms": {
            "balance": NOW,
            "positions": NOW - 2,
            "open_orders": NOW - 4,
            "algo_orders": NOW - 4,
            "symbol_config": NOW,
        },
        "written_at_ms": NOW,
        "symbol_config_rows": [{"symbol": "BTCUSDT", "leverage": "5", "marginType": "isolated"}],
        "open_order_rows_after": [stop],
        "algo_order_rows_after": [],
        "open_orders_after_ms": NOW - 1,
        "algo_orders_after_ms": NOW - 1,
        "open_orders_after_recv_ms": NOW - 1,
        "algo_orders_after_recv_ms": NOW - 1,
        "multi_assets_mode": False,
        "settings": _settings(),
    }
    args.update(overrides)
    return build_account_snapshot(**args)  # type: ignore[arg-type]


def test_summary_clock_edges_fail_closed() -> None:
    """Bad summary stamps are unusable. A reversed pair is incomplete."""
    summary = {
        "totalWalletBalance": "10000",
        "totalUnrealizedProfit": "0",
        "availableBalance": "9000",
    }
    send_only = _clock_build(account_summary_ms=NOW)
    assert send_only.document is None
    assert send_only.reason == "bad_time"
    recv_only = _clock_build(account_summary_recv_ms=NOW)
    assert recv_only.document is None
    assert recv_only.reason == "bad_time"
    text = _clock_build(
        account_summary=summary,
        account_summary_ms="no",
        account_summary_recv_ms=NOW,
    )
    assert text.document is None
    assert text.reason == "bad_time"
    flagged = _clock_build(
        account_summary=summary,
        account_summary_ms=True,
        account_summary_recv_ms=NOW,
    )
    assert flagged.document is None
    assert flagged.reason == "bad_time"
    negative = _clock_build(
        account_summary=summary,
        account_summary_ms=-1,
        account_summary_recv_ms=NOW,
    )
    assert negative.document is None
    assert negative.reason == "bad_time"
    future = _clock_build(
        account_summary=summary,
        account_summary_ms=NOW + 1,
        account_summary_recv_ms=NOW + 1,
    )
    assert future.document is None
    assert future.reason == "future_time"
    reversed_pair = _clock_build(
        account_summary=summary,
        account_summary_ms=NOW,
        account_summary_recv_ms=NOW - 1,
    )
    assert reversed_pair.document is not None
    assert "order_window" in reversed_pair.document["incomplete_reasons"]
    missing_recv = _clock_build(account_summary=summary, account_summary_ms=NOW)
    assert missing_recv.document is not None
    assert "order_window" in missing_recv.document["incomplete_reasons"]
    missing_send = _clock_build(account_summary=summary, account_summary_recv_ms=NOW)
    assert missing_send.document is not None
    assert "order_window" in missing_send.document["incomplete_reasons"]


def _reload(tmp_path: Path, name: str, document: object, mutate) -> object:
    planted = json.loads(json.dumps(document))
    mutate(planted)
    refresh_body_sha256(planted)
    folder = _folder(tmp_path, name)
    (folder / "account_snapshot.json").write_text(json.dumps(planted), encoding="utf-8")
    return load_account_context(folder, _settings(), NOW)


def test_reader_recomputes_mode_and_summary_freshness(tmp_path: Path) -> None:
    """A stored complete flag cannot hide an unknown mode or a stale summary."""
    summary = {
        "totalWalletBalance": "10000",
        "totalUnrealizedProfit": "0",
        "availableBalance": "9000",
    }
    enabled = _build(multi_assets_mode=True, account_summary=summary, **_summary_clocks())
    assert enabled.document is not None
    hidden = _reload(
        tmp_path,
        "mode-true",
        enabled.document,
        lambda payload: payload.update(incomplete_reasons=[], complete=True),
    )
    assert hidden.context is not None
    assert hidden.context.complete is False
    fresh = _build(account_summary=summary, **_summary_clocks())
    assert fresh.document is not None
    bad_mode = _reload(
        tmp_path,
        "mode-text",
        fresh.document,
        lambda payload: payload.update(multi_assets_mode="yes"),
    )
    assert bad_mode.context is None
    assert bad_mode.reason == "bad_type"

    def _strip(payload: dict[str, object]) -> None:
        payload["incomplete_reasons"] = []
        payload["complete"] = True

    def _drop_recv(payload: dict[str, object]) -> None:
        received = payload["received_at_ms"]
        assert isinstance(received, dict)
        del received["account_summary"]
        _strip(payload)

    dropped = _reload(tmp_path, "summary-recv", fresh.document, _drop_recv)
    assert dropped.context is not None
    assert dropped.context.complete is False

    def _reverse(payload: dict[str, object]) -> None:
        fetched = payload["fetched_at_ms"]
        received = payload["received_at_ms"]
        assert isinstance(fetched, dict) and isinstance(received, dict)
        received["account_summary"] = int(fetched["account_summary"]) - 1
        _strip(payload)

    backward = _reload(tmp_path, "summary-order", fresh.document, _reverse)
    assert backward.context is not None
    assert backward.context.complete is False

    def _newer_equity(payload: dict[str, object]) -> None:
        fetched = payload["fetched_at_ms"]
        received = payload["received_at_ms"]
        assert isinstance(fetched, dict) and isinstance(received, dict)
        fetched["account_summary"] = NOW - 1000
        received["account_summary"] = NOW - 1000
        payload["equity_as_of_ms"] = NOW - 500
        _strip(payload)

    ahead = _reload(tmp_path, "summary-equity", fresh.document, _newer_equity)
    assert ahead.context is not None
    assert ahead.context.complete is False


def test_malformed_take_profit_fields_stay_unknown() -> None:
    params = _tp_params()
    bad_qty = _regular_tp(params, origQty="nope")
    missing_trigger = _regular_tp(params)
    missing_trigger.pop("stopPrice")
    missing_id = _regular_tp(params)
    missing_id.pop("orderId")
    for row in (bad_qty, missing_trigger, missing_id):
        built = _build(open_order_rows=[_stop(), row])
        assert built.document is not None
        assert "unknown_order_shape" in built.document["incomplete_reasons"]


def test_reader_mode_rejects_advice_and_dir_honours_settings() -> None:
    spec = next(item for item in settings_catalog() if item.key == "ACCOUNT_SNAPSHOT_READER_MODE")
    assert spec.allowed == ("off", "shadow")
    loaded = load_trader_settings({spec.env: "advice"}, quiet=True)
    assert loaded._values["ACCOUNT_SNAPSHOT_READER_MODE"] == "off"
    from jarvise_trader.account_snapshot import default_snapshot_dir

    override = _settings(ACCOUNT_SNAPSHOT_DIR="/var/lib/jarvise/account-snapshot-override")
    assert default_snapshot_dir(override).as_posix() == "/var/lib/jarvise/account-snapshot-override"
    assert default_snapshot_dir().as_posix() == "/var/lib/jarvise/account-snapshot"


def test_root_conftest_does_not_import_account_snapshot() -> None:
    root = Path(__file__).resolve().parents[2]
    text = (root / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "jarvise_trader.account_snapshot" not in text
    assert "account_snapshot" not in text
