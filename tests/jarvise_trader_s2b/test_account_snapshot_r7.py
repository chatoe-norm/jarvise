"""Round-7 regressions: Codex r6 H1–M3 and Claude r1 M1, L1–L3."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    NOW,
    _build,
    _issued,
    _position,
    _settings,
    _stop,
    _times,
)
from tests.jarvise_trader_s2b.test_account_snapshot_r4 import _algo, _entry

from jarvise_trader.account import assess_account, committed_initial_margin
from jarvise_trader.account_snapshot import (
    AccountSnapshotError,
    load_account_context,
    write_account_snapshot,
)
from jarvise_trader.risk_guard import _remaining_margin

_INVALID_FLAGS = [
    pytest.param([], id="list"),
    pytest.param({}, id="dict"),
    pytest.param(None, id="none"),
    pytest.param(0, id="zero"),
    pytest.param(1, id="one"),
    pytest.param("", id="blank"),
    pytest.param(" ", id="space"),
    pytest.param("1", id="digit"),
    pytest.param(" TRUE ", id="padded"),
    pytest.param("yes", id="text"),
]


def _flow(
    tmp_path: Path,
    name: str,
    *,
    settings: object | None = None,
    **overrides: object,
) -> tuple[dict[str, object], object, object]:
    loaded_settings = _settings() if settings is None else settings
    built = _build(settings=loaded_settings, **overrides)
    document = built.document
    assert isinstance(document, dict)
    folder = tmp_path / name
    folder.mkdir()
    write_account_snapshot(built, folder, settings=loaded_settings)  # type: ignore[arg-type]
    loaded = load_account_context(folder, loaded_settings, NOW)
    assert loaded.context is not None
    verdict = assess_account(loaded.context, loaded_settings, NOW)  # type: ignore[arg-type]
    return document, loaded.context, verdict


def _position_row(document: dict[str, object]) -> dict[str, object]:
    rows = document["positions"]
    assert isinstance(rows, list)
    position = rows[0]
    assert isinstance(position, dict)
    return position


def _loss_position(**overrides: object) -> dict[str, object]:
    row = _position(
        positionAmt="1",
        entryPrice="10000",
        markPrice="9000",
        liquidationPrice="5000",
        isolatedWallet="3000",
        isolatedMargin="2900",
        leverage="5",
        marginType="isolated",
    )
    row.update(overrides)
    return row


def _covered_loss(**overrides: object) -> dict[str, object]:
    args: dict[str, object] = {
        "position_rows": [_loss_position()],
        "open_order_rows": [_stop(orderId=97001, origQty="1", executedQty="0", stopPrice="8000")],
        "algo_order_rows": [],
        "balance_rows": [
            {
                "asset": "USDT",
                "balance": "10000",
                "availableBalance": "9000",
            }
        ],
    }
    args.update(overrides)
    return args


@pytest.mark.parametrize("source", ["regular", "algo"])
def test_r7_h1_exhausted_close_all_is_not_cover(tmp_path: Path, source: str) -> None:
    if source == "regular":
        orders = [
            _stop(
                orderId=97011,
                status="PARTIALLY_FILLED",
                closePosition=True,
                reduceOnly=False,
                origQty="0.01",
                executedQty="0.01",
            )
        ]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [
            _algo(
                algoId=97012,
                algoStatus="PARTIALLY_FILLED",
                closePosition=True,
                reduceOnly=False,
                quantity="0.01",
                executedQty="0.01",
            )
        ]
    document, context, verdict = _flow(
        tmp_path,
        source,
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_order_qty" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r7_h1_working_partial_close_all_still_covers(tmp_path: Path) -> None:
    document, context, verdict = _flow(
        tmp_path,
        "working",
        open_order_rows=[
            _stop(
                orderId=97021,
                status="PARTIALLY_FILLED",
                closePosition=True,
                reduceOnly=False,
                origQty="0.01",
                executedQty="0.004",
            )
        ],
        algo_order_rows=[],
    )
    position = _position_row(document)
    assert position["close_position"] is True
    assert position["stop_qty"] == "0.01"
    assert context.positions[0].stop_covered is True
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize("raw", _INVALID_FLAGS)
def test_r7_h2_invalid_flag_is_unknown(tmp_path: Path, source: str, raw: object) -> None:
    if source == "regular":
        orders = [_stop(orderId=97031, closePosition=raw)]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [_algo(algoId=97032, closePosition=True, reduceOnly=raw)]
    document, context, verdict = _flow(
        tmp_path,
        "invalid",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert position["close_position"] is False
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize("case", ["absent-false", "false-invalid"])
def test_r7_h2_flag_states_stay_distinct(tmp_path: Path, source: str, case: str) -> None:
    if source == "regular":
        first = _stop(orderId=97041)
        second = _stop(orderId=97041)
        if case == "absent-false":
            second["closePosition"] = False
        else:
            first["closePosition"] = False
            second["closePosition"] = None
        orders: list[dict[str, object]] = [first, second]
        algo: list[dict[str, object]] = []
    else:
        first = _algo(algoId=97042, closePosition=True)
        second = _algo(algoId=97042, closePosition=True)
        if case == "absent-false":
            first.pop("reduceOnly")
            second["reduceOnly"] = False
        else:
            first["reduceOnly"] = False
            second["reduceOnly"] = None
        orders = []
        algo = [first, second]
    document, context, verdict = _flow(
        tmp_path,
        "distinct",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop"] is None
    assert "conflicting_order" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False


@pytest.mark.parametrize("source", ["regular", "algo"])
def test_r7_h2_same_true_flag_is_not_a_conflict(tmp_path: Path, source: str) -> None:
    if source == "regular":
        orders = [
            _stop(orderId=97051, reduceOnly=True),
            _stop(orderId=97051, reduceOnly="TRUE"),
        ]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [
            _algo(algoId=97052, closePosition=True, reduceOnly=False),
            _algo(algoId=97052, closePosition="true", reduceOnly="FALSE"),
        ]
    document, _context, verdict = _flow(
        tmp_path,
        "same-true",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop_qty"] == "0.01"
    assert "conflicting_order" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r7_m3_isolated_wallet_reaches_s3_as_committed_collateral(tmp_path: Path) -> None:
    document, context, verdict = _flow(tmp_path, "wallet", **_covered_loss())
    position = context.positions[0]
    assert _position_row(document)["isolated_margin"] == "3000"
    assert position.isolated_margin == 3000.0
    assert committed_initial_margin(position) == 3000.0
    assert verdict.sizeable is True
    assert verdict.reason == "ok"
    # Wallet cap is 50% of 10000. Reserving 3000 leaves 2000, which is 100
    # less room than the 2900 margin balance and 1000 less than the 2000 formula.
    assert _remaining_margin(context, _settings()) == 2000.0
    only_wallet = _loss_position()
    only_wallet.pop("isolatedMargin")
    wallet_only = _build(**_covered_loss(position_rows=[only_wallet]))
    assert wallet_only.document is not None
    assert wallet_only.document["positions"][0]["isolated_margin"] == "3000"
    richer = _loss_position(isolatedMargin="3100")
    larger = _build(**_covered_loss(position_rows=[richer]))
    assert larger.document is not None
    assert larger.document["positions"][0]["isolated_margin"] == "3100"


@pytest.mark.parametrize("raw", [pytest.param(None, id="missing"), "nope", "-1", ""])
def test_r7_m3_missing_or_invalid_wallet_is_not_sizeable(tmp_path: Path, raw: object) -> None:
    row = _loss_position()
    if raw is None:
        row.pop("isolatedWallet")
    else:
        row["isolatedWallet"] = raw
    document, context, verdict = _flow(tmp_path, "unknown", **_covered_loss(position_rows=[row]))
    assert document["complete"] is True
    assert _position_row(document)["isolated_margin"] is None
    assert context.positions[0].isolated_margin is None
    assert context.positions[0].stop_covered is True
    assert committed_initial_margin(context.positions[0]) is None
    assert verdict.sizeable is False
    assert verdict.reason == "unknown_risk"


def test_r7_m1_fetch_spread_over_the_default_is_not_sizeable(tmp_path: Path) -> None:
    document, context, verdict = _flow(
        tmp_path,
        "wide",
        fetched_at_ms=_times(balance=NOW - 5001),
    )
    assert "fetch_spread" in document["incomplete_reasons"]
    assert context.complete is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    payload = json.loads(json.dumps(document))
    reasons = [item for item in payload["incomplete_reasons"] if item != "fetch_spread"]
    payload["incomplete_reasons"] = reasons
    payload["complete"] = True
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "recompute"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    again = assess_account(loaded.context, _settings(), NOW)
    assert again.sizeable is False
    assert again.reason == "incomplete"


def test_r7_m1_fetch_spread_within_the_default_is_sizeable(tmp_path: Path) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "within",
        fetched_at_ms=_times(balance=NOW - 5000),
    )
    assert "fetch_spread" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r7_m1_fetch_spread_setting_changes_the_result(tmp_path: Path) -> None:
    settings = _settings(ACCOUNT_SNAPSHOT_MAX_FETCH_SPREAD_MS=6000)
    document, _context, verdict = _flow(
        tmp_path,
        "wider-cap",
        settings=settings,
        fetched_at_ms=_times(balance=NOW - 5001),
    )
    assert "fetch_spread" not in document["incomplete_reasons"]
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def _sandwich_times(*, position: int) -> dict[str, int]:
    base = NOW - 300
    return _times(
        balance=base,
        open_orders=base + 100,
        algo_orders=base + 100,
        positions=position,
        symbol_config=base,
    )


def test_r7_m1_matching_sandwich_is_sizeable(tmp_path: Path) -> None:
    stop = _stop(orderId=97101)
    document, _context, verdict = _flow(
        tmp_path,
        "match",
        open_order_rows=[stop],
        algo_order_rows=[],
        open_order_rows_after=[stop],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 100,
        algo_orders_after_ms=NOW - 100,
        fetched_at_ms=_sandwich_times(position=NOW - 150),
    )
    assert document["order_reread_ms"] == {"algo_orders": NOW - 100, "open_orders": NOW - 100}
    assert "orders_changed" not in document["incomplete_reasons"]
    assert "order_window" not in document["incomplete_reasons"]
    assert "orderId" not in json.dumps(document)
    assert verdict.sizeable is True
    assert verdict.reason == "ok"


def test_r7_m1_vanished_entry_is_not_sizeable(tmp_path: Path) -> None:
    entry = _entry(orderId=97111)
    document, _context, verdict = _flow(
        tmp_path,
        "vanished",
        position_rows=[],
        open_order_rows=[entry],
        algo_order_rows=[],
        open_order_rows_after=[],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 100,
        algo_orders_after_ms=NOW - 100,
        fetched_at_ms=_sandwich_times(position=NOW - 150),
    )
    assert "orders_changed" in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r7_m1_cancelled_stop_is_not_sizeable(tmp_path: Path) -> None:
    stop = _stop(orderId=97121)
    cancelled = _stop(orderId=97121, status="CANCELED")
    document, context, verdict = _flow(
        tmp_path,
        "cancelled",
        open_order_rows=[stop],
        algo_order_rows=[],
        open_order_rows_after=[cancelled],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 100,
        algo_orders_after_ms=NOW - 100,
        fetched_at_ms=_sandwich_times(position=NOW - 150),
    )
    assert "orders_changed" in document["incomplete_reasons"]
    assert context.complete is False
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"


def test_r7_m1_positions_outside_the_sandwich_are_incomplete(tmp_path: Path) -> None:
    stop = _stop(orderId=97131)
    document, _context, verdict = _flow(
        tmp_path,
        "outside",
        open_order_rows=[stop],
        algo_order_rows=[],
        open_order_rows_after=[stop],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW - 100,
        algo_orders_after_ms=NOW - 100,
        fetched_at_ms=_sandwich_times(position=NOW - 300),
    )
    assert "order_window" in document["incomplete_reasons"]
    assert verdict.sizeable is False
    assert verdict.reason == "incomplete"
    payload = json.loads(json.dumps(document))
    payload["incomplete_reasons"] = [item for item in payload["incomplete_reasons"] if item != "order_window"]
    payload["complete"] = True
    from jarvise_trader.account_snapshot import refresh_body_sha256

    refresh_body_sha256(payload)
    folder = tmp_path / "window"
    folder.mkdir()
    (folder / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.context.complete is False
    assert assess_account(loaded.context, _settings(), NOW).reason == "incomplete"


def test_r7_l1_protective_rows_in_both_books_are_not_covered(tmp_path: Path) -> None:
    document, context, verdict = _flow(
        tmp_path,
        "both-books",
        position_rows=[
            _position(
                positionAmt="1",
                isolatedWallet="10000",
                isolatedMargin="10000",
            )
        ],
        open_order_rows=[_stop(orderId=97201, origQty="0.5", executedQty="0")],
        algo_order_rows=[_algo(algoId=97202, quantity="0.5")],
        balance_rows=[
            {"asset": "USDT", "balance": "20000", "availableBalance": "10000"},
        ],
    )
    position = _position_row(document)
    assert position["stop"] is None
    assert position["stop_qty"] is None
    assert "conflicting_order" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False


@pytest.mark.parametrize("source", ["regular", "algo"])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("timeInForce", "GTD"),
        ("goodTillDate", "1700000000000"),
        ("activatePrice", "48000"),
        ("callbackRate", "0.1"),
        ("priceRate", "1"),
    ],
)
def test_r7_l2_gtd_and_trailing_fields_are_unknown(
    tmp_path: Path,
    source: str,
    field: str,
    value: str,
) -> None:
    if source == "regular":
        orders = [_stop(orderId=97301, **{field: value})]
        algo: list[dict[str, object]] = []
    else:
        orders = []
        algo = [_algo(algoId=97302, **{field: value})]
    document, context, verdict = _flow(
        tmp_path,
        "shape",
        open_order_rows=orders,
        algo_order_rows=algo,
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False


@pytest.mark.parametrize(
    "raw",
    ["TWAP", "VP", "", "  ", " conditional ", "conditional", "CONDITIONAL ", 1, None, []],
)
def test_r7_l2_algo_type_must_be_exact_conditional(tmp_path: Path, raw: object) -> None:
    document, context, verdict = _flow(
        tmp_path,
        "algo-type",
        open_order_rows=[],
        algo_order_rows=[_algo(algoId=97311, algoType=raw)],
    )
    assert _position_row(document)["stop"] is None
    assert "unknown_order_shape" in document["incomplete_reasons"]
    assert context.positions[0].stop_covered is False
    assert verdict.sizeable is False


@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"algoType": "CONDITIONAL"},
        {"timeInForce": "GTC"},
        {"goodTillDate": "0"},
        {"activatePrice": "0"},
        {"callbackRate": "0.0"},
        {"priceRate": "0.00000000"},
    ],
)
def test_r7_l2_conditional_and_zero_fields_still_cover(tmp_path: Path, extra: dict[str, object]) -> None:
    document, _context, verdict = _flow(
        tmp_path,
        "still",
        open_order_rows=[],
        algo_order_rows=[_algo(algoId=97321, **extra)],
    )
    assert _position_row(document)["stop_qty"] == "0.01"
    assert "unknown_order_shape" not in document["incomplete_reasons"]
    assert verdict.sizeable is True


def test_r7_l3_default_mode_is_0640(tmp_path: Path) -> None:
    folder = tmp_path / "default-mode"
    folder.mkdir()
    previous = os.umask(0o777)
    try:
        path = write_account_snapshot(_issued(), folder)
        assert path.stat().st_mode & 0o777 == 0o640
    finally:
        os.umask(previous)


def test_r7_l3_passed_mode_is_exact(tmp_path: Path) -> None:
    folder = tmp_path / "passed-mode"
    folder.mkdir()
    previous = os.umask(0o777)
    try:
        path = write_account_snapshot(_issued(), folder, mode=0o600)
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(previous)


@pytest.mark.parametrize("mode", [0o666, 0o644, True, "640", -1, 0o1000, 0o400])
def test_r7_l3_rejects_world_and_unsafe_modes(tmp_path: Path, mode: object) -> None:
    folder = tmp_path / "bad-mode"
    folder.mkdir()
    with pytest.raises(AccountSnapshotError, match="bad_mode"):
        write_account_snapshot(_issued(), folder, mode=mode)  # type: ignore[arg-type]
    assert not (folder / ACCOUNT_SNAPSHOT_NAME).exists()


def test_r7_n1_dir_fsync_after_replace_is_not_write_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "dir-sync"
    folder.mkdir()
    real = os.fsync
    calls = {"n": 0}

    def _fsync(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError(errno_marker)
        real(fd)

    errno_marker = "dir-sync"
    monkeypatch.setattr(os, "fsync", _fsync)
    with pytest.raises(AccountSnapshotError, match="dir_sync_failed") as caught:
        write_account_snapshot(_issued(), folder)
    assert caught.value.reason == "dir_sync_failed"
    assert "write_failed" not in caught.value.reason
    target = folder / ACCOUNT_SNAPSHOT_NAME
    assert target.is_file()
    monkeypatch.undo()
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


def test_r7_m1_partial_reread_publishes_nothing() -> None:
    built = _build(open_order_rows_after=[])
    assert built.document is None
    assert built.reason == "bad_time"


@pytest.mark.parametrize(
    ("open_ms", "algo_ms", "reason"),
    [
        (True, NOW, "bad_time"),
        ("1", NOW, "bad_time"),
        (-1, NOW, "bad_time"),
        (NOW + 1, NOW, "future_time"),
        (NOW, NOW + 1, "future_time"),
    ],
)
def test_r7_m1_bad_reread_clock_publishes_nothing(open_ms: object, algo_ms: object, reason: str) -> None:
    built = _build(
        open_order_rows_after=[],
        algo_order_rows_after=[],
        open_orders_after_ms=open_ms,
        algo_orders_after_ms=algo_ms,
    )
    assert built.document is None
    assert built.reason == reason


@pytest.mark.parametrize(
    ("open_rows", "algo_rows"),
    [("no", []), ([], "no"), ([_stop(), _stop()], []), ([], [_algo(), _algo()])],
    ids=["open-type", "algo-type", "open-cap", "algo-cap"],
)
def test_r7_m1_bad_reread_rows_publish_nothing(open_rows: object, algo_rows: object) -> None:
    built = _build(
        settings=_settings(ACCOUNT_SNAPSHOT_MAX_ROWS=1),
        open_order_rows=[_stop()],
        algo_order_rows=[],
        open_order_rows_after=open_rows,
        algo_order_rows_after=algo_rows,
        open_orders_after_ms=NOW,
        algo_orders_after_ms=NOW,
    )
    assert built.document is None
    assert built.reason in {"bad_type", "too_many_rows"}


def test_r7_m1_one_fetch_time_cannot_exceed_the_spread() -> None:
    built = _build(
        position_rows=None,
        open_order_rows=None,
        algo_order_rows=None,
        symbol_config_rows=None,
        fetched_at_ms={"balance": NOW},
    )
    assert built.document is not None
    assert "fetch_spread" not in built.document["incomplete_reasons"]


def test_r7_m1_positions_missing_from_the_reread_window() -> None:
    built = _build(
        position_rows=None,
        open_order_rows=[],
        algo_order_rows=[],
        open_order_rows_after=[],
        algo_order_rows_after=[],
        open_orders_after_ms=NOW,
        algo_orders_after_ms=NOW,
    )
    assert built.document is not None
    assert "order_window" in built.document["incomplete_reasons"]
    assert "missing_positions" in built.document["incomplete_reasons"]


def _rewritten(tmp_path: Path, name: str, **changes: object) -> str:
    folder = tmp_path / "canonical"
    folder.mkdir(exist_ok=True)
    write_account_snapshot(_issued(), folder)
    payload = json.loads((folder / ACCOUNT_SNAPSHOT_NAME).read_text(encoding="utf-8"))
    payload.update(changes)
    from jarvise_trader.account_snapshot import refresh_body_sha256

    if isinstance(payload, dict) and "body_sha256" in payload:
        refresh_body_sha256(payload)
    target = tmp_path / name
    target.mkdir()
    (target / ACCOUNT_SNAPSHOT_NAME).write_text(json.dumps(payload), encoding="utf-8")
    return load_account_context(target, _settings(), NOW).reason


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ([], "bad_type"),
        ({"open_orders": NOW, "algo_orders": NOW, "extra": 1}, "unknown_field"),
        ({"open_orders": NOW}, "bad_document"),
        ({"open_orders": True, "algo_orders": NOW}, "bad_type"),
        ({"open_orders": NOW, "algo_orders": True}, "bad_type"),
        ({"open_orders": NOW + 1, "algo_orders": NOW}, "future_time"),
        ({"open_orders": NOW, "algo_orders": NOW + 1}, "future_time"),
    ],
)
def test_r7_m1_reader_rejects_a_bad_reread_block(tmp_path: Path, raw: object, reason: str) -> None:
    assert _rewritten(tmp_path, "reread", order_reread_ms=raw) == reason
