"""PR-1 fix round 3. Public paths only. No network and no keys."""

from __future__ import annotations

from decimal import Context, Decimal, Inexact, Rounded, localcontext
from pathlib import Path

from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _balance, _build, _position, _settings, _stop
from tests.jarvise_trader_s3.builders import short_market
from tests.jarvise_trader_s3.test_branches import _account
from tests.jarvise_trader_s4w.test_pr1_library import _fixture, _folder, _save

from jarvise_trader.account_snapshot import load_and_assess
from jarvise_trader.analytics import analyze_market
from jarvise_trader.read_settings import catalog_float
from jarvise_trader.risk_guard import apply_risk_guard
from jarvise_trader.settings import TraderSettings

_LONG_MARK = "49999.999999999999"
_SHORT_MIRROR = "50000.000000000001"


def _balance_warn(total: str, upnl: str, available: str, settings: TraderSettings) -> bool:
    """The plan row 9 rule, at full precision, independent of the builder context."""
    tol_usdt = Decimal(str(catalog_float(settings, "ACCOUNT_SNAPSHOT_BALANCE_TOL_USDT")))
    tol_frac = Decimal(str(catalog_float(settings, "ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC")))
    wallet = Decimal(total)
    profit = Decimal(upnl)
    available_amount = Decimal(available)
    with localcontext(Context()):
        tolerance = max(tol_usdt, tol_frac * abs(wallet))
        room = wallet + (profit if profit > 0 else Decimal(0)) + tolerance
        return available_amount > room


def _wallet_build(
    total: str,
    upnl: str,
    available: str,
    settings: TraderSettings | None = None,
) -> object:
    summary = {
        "totalWalletBalance": total,
        "totalUnrealizedProfit": upnl,
        "availableBalance": available,
    }
    kwargs: dict[str, object] = {
        "balance_rows": [_balance(available=available)],
        "account_summary": summary,
    }
    if settings is not None:
        kwargs["settings"] = settings
    return _build(**kwargs)


def _assert_wallet(
    total: str,
    upnl: str,
    available: str,
    settings: TraderSettings | None = None,
) -> None:
    loaded = settings if settings is not None else _settings()
    built = _wallet_build(total, upnl, available, settings)
    assert built.reason != "bad_number"
    assert built.document is not None
    assert built.reason == "ok"
    assert Decimal(str(built.document["wallet_usdt"])) == Decimal(total)
    warned = "balance_check_warn" in built.document["warnings"]
    assert warned is _balance_warn(total, upnl, available, loaded)


def test_realistic_wallets_stay_usable_under_the_tolerance_rule() -> None:
    """Eight-decimal wallets must not become bad_number. The warning follows row 9."""
    settings = _settings()
    rows = (
        ("15000.00000000", "0", "9000"),
        ("12345.67891234", "0", "9000"),
        ("20000.12", "0", "9000"),
        ("1234567.12345678", "0", "9000"),
        ("10001.00000000", "-5.12345678", "9000"),
        ("9999.12345678", "0", "9000"),
        ("15000.00000000", "0", "16000"),
    )
    for total, upnl, available in rows:
        _assert_wallet(total, upnl, available, settings)


def test_wide_fractional_tolerance_does_not_reject_a_small_wallet() -> None:
    """TOL_FRAC inside the catalog range still only warns."""
    settings = _settings(ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC=0.01)
    _assert_wallet("123.45678901", "0", "124.70", settings)


def test_wallet_tolerance_survives_a_trapped_caller_context() -> None:
    """Caller precision and rounding traps do not turn a valid summary into bad_number."""
    settings = _settings()
    rows = (
        ("15000.00000000", "0", "9000"),
        ("12345.67891234", "0", "9000"),
        ("20000.12", "0", "9000"),
        ("1234567.12345678", "0", "9000"),
        ("10001.00000000", "-5.12345678", "9000"),
        ("9999.12345678", "0", "9000"),
        ("15000.00000000", "0", "16000"),
    )
    with localcontext(Context(prec=2, traps=[Inexact, Rounded])):
        for total, upnl, available in rows:
            _assert_wallet(total, upnl, available, settings)
        wide = _settings(ACCOUNT_SNAPSHOT_BALANCE_TOL_FRAC=0.01)
        _assert_wallet("123.45678901", "0", "124.70", wide)


def _orphan(symbol: str, **overrides: object) -> dict[str, object]:
    row = _stop(symbol=symbol, **overrides)
    return row


def _books(row: dict[str, object]) -> tuple[object, object]:
    """Flat book, and the same row as an extra symbol beside a covered position.

    ``_build`` repeats the rows on the required second read.
    """
    flat = _build(position_rows=[], open_order_rows=[row])
    covered = _build(open_order_rows=[_stop(), row])
    return flat, covered


def _assert_malformed(built: object) -> None:
    assert built.document is not None
    reasons = built.document["incomplete_reasons"]
    assert built.document["complete"] is False
    assert "unknown_order_shape" in reasons
    assert "orphan_stop" not in built.document["warnings"]
    assert "missing_second_read" not in reasons
    assert "orders_changed" not in reasons


def test_malformed_orphan_stops_stay_incomplete() -> None:
    """A leftover stop still needs a real side, quantity, and position mode."""
    missing_side = _orphan("ETHUSDT")
    del missing_side["side"]
    null_side = _orphan("ETHUSDT", side=None)
    zero_qty = _orphan("ETHUSDT", origQty="0")
    invalid_qty = _orphan("ETHUSDT", origQty="nope")
    negative_qty = _orphan("ETHUSDT", origQty="-1")
    long_side = _orphan("ETHUSDT", positionSide="LONG")
    short_side = _orphan("ETHUSDT", positionSide="SHORT")
    for row in (missing_side, null_side, zero_qty, invalid_qty, negative_qty, long_side, short_side):
        flat, covered = _books(dict(row))
        _assert_malformed(flat)
        _assert_malformed(covered)
        assert covered.document["positions"][0]["stop"] == "49000"

    hedge_both = _orphan("ETHUSDT", positionSide="BOTH")
    hedge = _build(
        position_rows=_fixture("fapi_v3_positionRisk.hedge.json"),
        open_order_rows=[hedge_both],
    )
    assert hedge.document is not None
    assert "unknown_order_shape" in hedge.document["incomplete_reasons"]
    assert "hedge_mode" in hedge.document["incomplete_reasons"]
    assert "orphan_stop" not in hedge.document["warnings"]


def test_valid_orphan_stops_stay_complete_with_the_warning() -> None:
    """Round-2 leftovers that are real stops still complete and record orphan_stop."""
    flat = _build(position_rows=[], open_order_rows=[_stop()])
    assert flat.document is not None
    assert flat.document["complete"] is True
    assert flat.document["incomplete_reasons"] == []
    assert "orphan_stop" in flat.document["warnings"]

    extra = _build(open_order_rows=[_stop(), _stop(symbol="ETHUSDT")])
    assert extra.document is not None
    assert extra.document["complete"] is True
    assert extra.document["positions"][0]["stop"] == "49000"
    assert "orphan_stop" in extra.document["warnings"]

    absent = _stop(symbol="ETHUSDT")
    del absent["positionSide"]
    missing_mode = _build(open_order_rows=[_stop(), absent])
    assert missing_mode.document is not None
    assert missing_mode.document["complete"] is True
    assert "orphan_stop" in missing_mode.document["warnings"]
    assert "unknown_order_shape" not in missing_mode.document["incomplete_reasons"]

    close_all = _stop(symbol="ETHUSDT", origQty="0", closePosition="true", reduceOnly="false")
    closed = _build(open_order_rows=[_stop(), close_all])
    assert closed.document is not None
    assert closed.document["complete"] is True
    assert "orphan_stop" in closed.document["warnings"]

    hedge_long = _stop(symbol="ETHUSDT", positionSide="LONG")
    hedge = _build(
        position_rows=_fixture("fapi_v3_positionRisk.hedge.json"),
        open_order_rows=[hedge_long],
    )
    assert hedge.document is not None
    assert "hedge_mode" in hedge.document["incomplete_reasons"]
    assert "unknown_order_shape" not in hedge.document["incomplete_reasons"]
    assert "orphan_stop" in hedge.document["warnings"]


def _exact_folder(
    tmp_path: Path,
    name: str,
    *,
    amount: str,
    entry: str,
    liquidation: str,
    order_side: str,
    price: str,
) -> Path:
    folder = _folder(tmp_path, name)
    _save(
        folder,
        position_rows=[
            _position(
                positionAmt=amount,
                entryPrice=entry,
                markPrice=price,
                liquidationPrice=liquidation,
            )
        ],
        open_order_rows=[_stop(side=order_side, stopPrice=price)],
    )
    return folder


def test_exact_mark_equal_to_stop_is_not_covered(tmp_path: Path) -> None:
    """Stop == mark stays uncovered on the reader and the risk-guard wrapper."""
    market = short_market("BTCUSDT", atr_last=100.0)
    preview = analyze_market(market, account=_account(), now_ms=NOW)
    settings = _settings()
    cases = (
        ("long-same", "0.01", "48000", "40000", "SELL", _LONG_MARK),
        ("short-same", "-0.01", "51000", "60000", "BUY", _LONG_MARK),
        ("short-mirror", "-0.01", "51000", "60000", "BUY", _SHORT_MIRROR),
    )
    for name, amount, entry, liquidation, order_side, price in cases:
        folder = _exact_folder(
            tmp_path,
            name,
            amount=amount,
            entry=entry,
            liquidation=liquidation,
            order_side=order_side,
            price=price,
        )
        use = load_and_assess(folder, settings, NOW, atr_1h_by_symbol={"BTCUSDT": 100.0})
        guard = apply_risk_guard(market, preview.symbols, settings, use.load.context, now_ms=NOW)
        wrapped = next(note.label for note in guard.coverage if note.symbol == "BTCUSDT")
        assert use.coverage["BTCUSDT"] == wrapped == "uncovered"


def _golden_take_profit() -> dict[str, object]:
    rows = _fixture("fapi_v1_openAlgoOrders.otoco.json")
    found = next(row for row in rows if row.get("orderType") == "TAKE_PROFIT_MARKET")
    return dict(found)


def test_algo_take_profit_algo_type_is_allowlisted() -> None:
    """Algo take-profit accepts CONDITIONAL only. Null, missing, and TWAP stay unknown."""
    golden = _build(open_order_rows=[], algo_order_rows=_fixture("fapi_v1_openAlgoOrders.otoco.json"))
    assert golden.document is not None
    assert golden.document["incomplete_reasons"] == []
    assert golden.document["complete"] is True
    assert golden.document["positions"][0]["stop"] == "49000"

    stop = _stop()
    null_type = _golden_take_profit()
    null_type["algoType"] = None
    twap = _golden_take_profit()
    twap["algoType"] = "TWAP"
    missing = _golden_take_profit()
    del missing["algoType"]
    for row in (null_type, twap, missing):
        built = _build(open_order_rows=[stop], algo_order_rows=[row])
        assert built.document is not None
        assert built.document["complete"] is False
        assert "unknown_order_shape" in built.document["incomplete_reasons"]
