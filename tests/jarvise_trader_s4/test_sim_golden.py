"""Twelve hand-computed sim goldens. Expected R is not produced by sim.py."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from tests.jarvise_trader_s4.sim_support import card, funding, perp, settings, spot

from jarvise_trader.eval.sim import ledger, report_r, run_arm

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = ROOT / "tests" / "fixtures" / "s4_sim_golden"
_DECIMALS = (
    "r_net",
    "r_ex_funding",
    "funding_r",
    "fee_r",
    "slip_r",
    "chase_r",
    "mfe_r",
    "mae_r",
    "basis",
    "exit_raw",
    "effective_target",
)
_BOOLS = (
    "accepted",
    "opened",
    "in_primary",
    "occupied_skip",
    "missed_chase",
    "invalid_entry",
    "censored",
    "funding_unknown",
    "no_entry_bar",
)


def _load(path: Path) -> dict[str, object]:
    return json.loads(path.read_text(encoding="utf-8"))


def _cards(rows: object) -> list[object]:
    assert isinstance(rows, list)
    built = []
    for row in rows:
        assert isinstance(row, dict)
        built.append(
            card(
                id=str(row["id"]),
                symbol=str(row.get("symbol", "BTCUSDT")),
                side=str(row["side"]),
                entry=str(row["entry"]),
                stop=str(row["stop"]),
                target=str(row.get("target", "999")),
                leverage=int(row.get("leverage", 2)),
                created_at_ms=int(row["created_at_ms"]),
                expires_at_ms=int(row["created_at_ms"]) + 1,
                kind=str(row.get("kind", "sent")),
                cohort=str(row.get("cohort", "core7_4h_v2")),
                confidence=str(row.get("confidence", "0.8")),
            )
        )
    return built


def _bars(rows: object) -> list[object]:
    assert isinstance(rows, list)
    built = []
    for row in rows:
        assert isinstance(row, dict)
        built.append(
            perp(
                int(row["open_time"]),
                str(row["open"]),
                str(row["high"]),
                str(row["low"]),
                str(row["close"]),
                symbol=str(row.get("symbol", "BTCUSDT")),
                interval=str(row.get("interval", "5m")),
                source=str(row.get("source", "binance_usdm_perp_trade")),
            )
        )
    return built


def _pad(rows: object) -> list[object]:
    """Fill each symbol's span with contiguous 5m bars. Listed bars stay as written."""
    listed = _bars(rows)
    by_symbol: dict[str, dict[int, object]] = {}
    for bar in listed:
        by_symbol.setdefault(bar.symbol, {})[bar.open_time] = bar
    filled: list[object] = []
    step = 300_000
    for symbol, chosen in by_symbol.items():
        start = min(chosen)
        end = max(chosen)
        opened = start
        while opened <= end:
            existing = chosen.get(opened)
            if existing is None:
                filled.append(perp(opened, "100", "101", "99", "100", symbol=symbol))
            else:
                filled.append(existing)
            opened += step
    return filled


def _spot(rows: object) -> list[object]:
    assert isinstance(rows, list)
    built = []
    for row in rows:
        assert isinstance(row, dict)
        built.append(
            spot(
                int(row["open_time"]),
                str(row["open"]),
                str(row["high"]),
                str(row["low"]),
                str(row["close"]),
                symbol=str(row["symbol"]),
                interval=str(row["interval"]),
            )
        )
    return built


def _funding(rows: object) -> list[object]:
    assert isinstance(rows, list)
    return [funding(int(row["at_ms"]), str(row["rate"]), symbol=str(row["symbol"])) for row in rows]


def _check(row: object, expect: dict[str, object], loaded: object) -> None:
    assert row.card_id == expect["id"]
    for name in _BOOLS:
        if name in expect:
            assert getattr(row, name) is expect[name], name
    for name in _DECIMALS:
        if name not in expect:
            continue
        actual = getattr(row, name)
        wanted = expect[name]
        if wanted is None:
            assert actual is None, name
            continue
        assert actual == Decimal(str(wanted)), (name, actual, wanted)
    if "exit_reason" in expect:
        assert row.exit_reason == expect["exit_reason"]
    if "exit_ms" in expect:
        assert row.exit_ms == expect["exit_ms"]
    if "reasons" in expect:
        assert list(row.reasons) == expect["reasons"]
    for code in expect.get("reasons_has", []):
        assert code in row.reasons
    for code in expect.get("reasons_lacks", []):
        assert code not in row.reasons
    if row.r_net is not None:
        assert report_r(row.r_net, loaded) == report_r(Decimal(str(expect["r_net"])), loaded)


def test_twelve_hand_computed_goldens() -> None:
    paths = sorted(GOLDEN.glob("*.json"))
    assert len(paths) == 12
    for path in paths:
        doc = _load(path)
        assert isinstance(doc["why"], str) and len(doc["why"]) > 40
        runs = doc["runs"]
        assert isinstance(runs, list) and runs
        for spec in runs:
            assert isinstance(spec, dict)
            loaded = settings({str(key): str(value) for key, value in spec["settings"].items()})
            result = run_arm(
                str(spec["arm"]),
                _cards(spec["cards"]),
                perp=_pad(spec["perp"]) if spec.get("pad") is True else _bars(spec["perp"]),
                spot=_spot(spec["spot"]),
                funding=_funding(spec["funding"]),
                settings=loaded,
            )
            found = {row.card_id: row for row in ledger(result)}
            expect = spec["expect_book"]
            assert isinstance(expect, list)
            for item in expect:
                assert isinstance(item, dict)
                _check(found[str(item["id"])], item, loaded)
