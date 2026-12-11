"""Read-only export: R12, R13, R20, schema, sha256, and byte-stable files."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest
from tests.jarvise_trader_s4.ledger import LEAK_TOKENS, write_ledger

from jarvise_assist.hermes_eval_export import (
    EvalExportError,
    export_eval,
    main,
    open_ledger_copy,
    sql_statements,
)
from jarvise_trader.eval.cards import (
    CARDS_FILE,
    FUNDING_FILE,
    MANIFEST_FILE,
    OUTCOMES_FILE,
    SPOT_BARS_FILE,
    EvalSchemaError,
    manifest_digest,
    parse_cards_document,
    verify_manifest,
)
from jarvise_trader.eval.outcomes import OutcomeSchemaError, parse_outcomes_document
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import INTERVAL_MS

FOUR_H = INTERVAL_MS["4h"]
ONE_H = INTERVAL_MS["1h"]
START = 1_700_000_000_000 - (1_700_000_000_000 % FOUR_H)
END = START + 10 * FOUR_H
_WRITE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|REPLACE|ATTACH|DETACH|CREATE|DROP|ALTER|VACUUM)\b",
    re.IGNORECASE,
)
_MONEY = ("qty", "notional", "loss_at_stop", "balance_usdt", "pnl_usdt", "funding_usdt")
_SECRET = "do-not-print-this-value"
_OUTPUT_FILES = (CARDS_FILE, OUTCOMES_FILE, FUNDING_FILE, SPOT_BARS_FILE, MANIFEST_FILE)


def _settings() -> TraderSettings:
    return load_trader_settings(
        {
            "HERMES_EVAL_WINDOW_START_MS": str(START),
            "HERMES_EVAL_WINDOW_END_MS": str(END),
        }
    )


def _card(card_id: str, created: int, **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": card_id,
        "analysis_id": None,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": 10.0,
        "stop": 9.0,
        "target": 12.0,
        "leverage": 5,
        "leverage_capped": 0,
        "uncapped_leverage": None,
        "created_at_ms": created,
        "expires_at_ms": created + FOUR_H,
        "status": "sent",
        "sent_at_ms": created,
        "kind": "sent",
        "cohort": "core7_4h_v2",
        "block_reason": None,
        "exit_at_ms": None,
        "exit_px": None,
        "exit_reason": None,
        "gross_r": None,
        "confidence": None,
    }
    row.update(overrides)
    return row


def _sample() -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]]]:
    first = START + FOUR_H
    history = _settings().EMA200_HISTORY_BARS
    assert isinstance(history, int)
    seed_4h = first - history * FOUR_H
    seed_1h = first - history * ONE_H
    cards = [
        _card(
            "as_joined",
            first,
            analysis_id="aaaaaaaaaaaa",
            confidence=0.75,
            exit_at_ms=first + FOUR_H,
            exit_px=12.0,
            exit_reason="target",
            gross_r=1.5,
        ),
        _card("as_null", first + 1, analysis_id=None, confidence=None),
        _card("as_dangling", first + 2, analysis_id="cccccccccccc", confidence="dangling"),
        _card(
            "as_zero",
            first + 3,
            analysis_id="bbbbbbbbbbbb",
            confidence=0.0,
            exit_px=9.0,
            exit_at_ms=first + 4,
            exit_reason="stop",
            gross_r=-0.5,
        ),
        _card(
            "as_short",
            first + ONE_H,
            symbol="ETHUSDT",
            side="short",
            entry=20.0,
            stop=21.0,
            target=18.0,
        ),
        _card(
            "as_blocked",
            first + 2 * FOUR_H,
            kind="blocked",
            status="blocked",
            sent_at_ms=None,
            block_reason="risk_cap",
            leverage_capped=1,
            uncapped_leverage=8,
        ),
        _card("as_held", first + 3 * FOUR_H, kind="held"),
        _card("as_other", first + 4 * FOUR_H, cohort="core7_4h_v1"),
        _card("as_before", START - FOUR_H),
        _card("as_end", END),
    ]
    bars = [
        _bar("BTCUSDT", seed_4h, "4h"),
        _bar("BTCUSDT", seed_4h - FOUR_H, "4h"),
        _bar("BTCUSDT", END - FOUR_H, "4h"),
        _bar("BTCUSDT", END, "4h"),
        _bar("BTCUSDT", seed_1h, "1h"),
        _bar("BTCUSDT", seed_1h - ONE_H, "1h"),
        _bar("BTCUSDT", first, "15m"),
    ]
    funding = [
        {"symbol": "BTCUSDT", "timestamp": START, "funding_rate": -0.0625, "ingested_at": 1},
        {"symbol": "BTCUSDT", "timestamp": START, "funding_rate": 0.125, "ingested_at": 2},
        {"symbol": "ETHUSDT", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1},
        {"symbol": "BTCUSDT", "timestamp": END, "funding_rate": 0.25, "ingested_at": 1},
        {"symbol": "BTCUSDT", "timestamp": START - 1, "funding_rate": 0.5, "ingested_at": 1},
    ]
    return cards, bars, funding


def _bar(symbol: str, timestamp: int, timeframe: str) -> dict[str, object]:
    return {
        "symbol": symbol,
        "timestamp": timestamp,
        "timeframe": timeframe,
        "open": 10.0,
        "high": 12.0,
        "low": 9.0,
        "close": 11.0,
        "volume": 5.0,
    }


def _export(tmp_path: Path, cards: Sequence[Mapping[str, object]] | None = None) -> Path:
    built_cards, bars, funding = _sample()
    chosen = list(built_cards if cards is None else cards)
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=chosen, bars=bars, funding=funding)
    out = tmp_path / "out"
    export_eval(db, out=out, settings=_settings(), generated_at_ms=1_700_000_000_000)
    return out


def _read(directory: Path, name: str) -> dict[str, object]:
    return json.loads((directory / name).read_text(encoding="ascii"))


def test_sql_allowlist_has_no_writes_partner_or_money() -> None:
    statements = sql_statements(kind_count=2, symbol_count=3)
    assert statements[0] == "PRAGMA query_only=ON"
    assert any(item.startswith("PRAGMA table_info") for item in statements)
    joined = "\n".join(statements).lower()
    assert _WRITE.search(joined) is None
    assert "partner" not in joined
    assert "kyc" not in joined
    for column in _MONEY:
        assert re.search(rf"\b{column}\b", joined) is None
    assert "pnl_usdt" not in joined
    short = sql_statements(kind_count=1, symbol_count=0)
    assert all("derivatives_analytics" not in item or item.startswith("PRAGMA") for item in short)
    assert all("FROM market_technicals" not in item for item in short)


def test_r13_copy_is_read_only_and_output_drops_decoys(tmp_path: Path) -> None:
    cards, bars, funding = _sample()
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=cards, bars=bars, funding=funding)
    missing = tmp_path / "absent.sqlite"
    with pytest.raises(EvalExportError, match="missing_db"):
        open_ledger_copy(missing)
    assert not missing.exists()
    sidecar = Path(str(db) + "-wal")
    sidecar.write_bytes(b"wal")
    with pytest.raises(EvalExportError, match="unclean_copy"):
        open_ledger_copy(db)
    assert sidecar.read_bytes() == b"wal"
    assert not Path(str(db) + "-shm").exists()
    sidecar.unlink()
    conn = open_ledger_copy(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO assist_signal (id) VALUES ('x')")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE nope (id TEXT)")
    finally:
        conn.close()
    sql_log: list[str] = []
    out = tmp_path / "out"
    export_eval(db, out=out, settings=_settings(), generated_at_ms=5, sql_log=sql_log)
    assert tuple(sql_log) == sql_statements(kind_count=2, symbol_count=2, funding_symbol_count=4)
    blob = b"".join(
        (out / name).read_bytes()
        for name in (CARDS_FILE, OUTCOMES_FILE, FUNDING_FILE, SPOT_BARS_FILE, MANIFEST_FILE)
    )
    text = blob.decode("ascii")
    for token in LEAK_TOKENS:
        assert token not in text
    for column in (
        "qty",
        "notional",
        "loss_at_stop",
        "balance_usdt",
        "pnl_usdt",
        "funding_usdt",
        "partner",
        "kyc",
    ):
        assert f'"{column}"' not in text
    cards_body = _read(out, CARDS_FILE)
    outcomes = _read(out, OUTCOMES_FILE)
    assert "gross_r" not in json.dumps(cards_body)
    assert "confidence" not in json.dumps(outcomes)
    assert "pnl_usdt" not in text


def test_r20_confidence_is_joined_or_unknown(tmp_path: Path) -> None:
    out = _export(tmp_path)
    cards = parse_cards_document(_read(out, CARDS_FILE))
    by_id = {card.id: card for card in cards}
    assert set(by_id) == {"as_joined", "as_null", "as_dangling", "as_zero", "as_short", "as_blocked"}
    assert by_id["as_joined"].confidence == "0.75"
    assert by_id["as_null"].confidence == "confidence_unknown"
    assert by_id["as_dangling"].confidence == "confidence_unknown"
    assert by_id["as_zero"].confidence == "0"
    assert by_id["as_null"].confidence != "0"
    assert by_id["as_dangling"].confidence != "0"
    outcomes = parse_outcomes_document(_read(out, OUTCOMES_FILE))
    gross = {row.id: row.gross_r for row in outcomes}
    assert gross["as_joined"] == "1.5"
    assert gross["as_zero"] == "-0.5"
    funding = _read(out, FUNDING_FILE)["rows"]
    assert isinstance(funding, list)
    rates = {(row["symbol"], row["at_ms"]): row["rate"] for row in funding}
    assert rates[("BTCUSDT", START)] == "-0.0625"
    assert rates[("ETHUSDT", START)] == "0.125"
    assert all(row["at_ms"] != END for row in funding)
    assert all(row["at_ms"] != START - 1 for row in funding)
    spots = _read(out, SPOT_BARS_FILE)["rows"]
    assert isinstance(spots, list)
    assert {row["interval"] for row in spots} == {"1h", "4h"}
    history = _settings().EMA200_HISTORY_BARS
    assert isinstance(history, int)
    seed_4h = (START + FOUR_H) - history * FOUR_H
    opens = {(row["interval"], row["open_time"]) for row in spots}
    assert ("4h", seed_4h) in opens
    assert ("4h", seed_4h - FOUR_H) not in opens
    assert ("4h", END) not in opens
    assert ("4h", END - FOUR_H) in opens
    manifest = _read(out, MANIFEST_FILE)
    files = manifest["files"]
    assert isinstance(files, dict)
    assert files["cards"]["rows"] == 6
    assert manifest["excluded"] == {"promoted_later": 0}
    assert files["spot_bars"]["rows"] == len(spots)
    coin = manifest["coin_trend"]
    assert isinstance(coin, dict)
    assert isinstance(coin["COIN_TREND_MAJORS"], list)
    assert type(coin["COIN_TREND_REQUIRE_DI_ALIGN"]) is bool
    verify_manifest(out)


def test_export_is_byte_stable_except_generated_at(tmp_path: Path) -> None:
    cards, bars, funding = _sample()
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=cards, bars=bars, funding=funding)
    first = tmp_path / "first"
    second = tmp_path / "second"
    third = tmp_path / "third"
    export_eval(db, out=first, settings=_settings(), generated_at_ms=10)
    export_eval(db, out=second, settings=_settings(), generated_at_ms=10)
    export_eval(db, out=third, settings=_settings(), generated_at_ms=11)
    names = (CARDS_FILE, OUTCOMES_FILE, FUNDING_FILE, SPOT_BARS_FILE, MANIFEST_FILE)
    for name in names:
        assert (first / name).read_bytes() == (second / name).read_bytes()
    for name in names[:-1]:
        assert (first / name).read_bytes() == (third / name).read_bytes()
    assert (first / MANIFEST_FILE).read_bytes() != (third / MANIFEST_FILE).read_bytes()
    left = _read(first, MANIFEST_FILE)
    right = _read(third, MANIFEST_FILE)
    assert left["generated_at"] == 10
    assert right["generated_at"] == 11
    assert manifest_digest(left) == manifest_digest(right)
    shuffled = tmp_path / "shuffled.sqlite"
    write_ledger(
        shuffled,
        cards=list(reversed(cards)),
        bars=list(reversed(bars)),
        funding=list(reversed(funding)),
    )
    shuffled_out = tmp_path / "shuffled-out"
    export_eval(shuffled, out=shuffled_out, settings=_settings(), generated_at_ms=10)
    for name in names:
        assert (first / name).read_bytes() == (shuffled_out / name).read_bytes()


def test_schema_rejects_forbidden_keys_bad_stops_and_sha(tmp_path: Path) -> None:
    from jarvise_trader.eval.cards import parse_cards_document as parse_cards
    from jarvise_trader.eval.cards import parse_spot_document

    base = {
        "id": "as_a",
        "analysis_id": None,
        "symbol": "BTCUSDT",
        "side": "long",
        "entry": "10",
        "stop": "9",
        "target": "12",
        "leverage": 5,
        "leverage_capped": False,
        "uncapped_leverage": None,
        "created_at_ms": 1_000,
        "expires_at_ms": 2_000,
        "kind": "sent",
        "cohort": "core7_4h_v2",
        "block_reason": None,
        "confidence": "confidence_unknown",
    }

    def document(row: dict[str, object]) -> dict[str, object]:
        return {"schema_version": 1, "rows": [row]}

    with pytest.raises(EvalSchemaError, match="forbidden_key qty"):
        parse_cards(document({**base, "qty": "1"}))
    bad_stop = dict(base)
    bad_stop["stop"] = "11"
    with pytest.raises(EvalSchemaError, match="stop_side"):
        parse_cards(document(bad_stop))
    long_target = dict(base)
    long_target["target"] = "10"
    with pytest.raises(EvalSchemaError, match="target_side"):
        parse_cards(document(long_target))
    short_target = dict(base)
    short_target["side"] = "short"
    short_target["stop"] = "11"
    short_target["target"] = "10"
    with pytest.raises(EvalSchemaError, match="target_side"):
        parse_cards(document(short_target))
    held = dict(base)
    held["kind"] = "held"
    with pytest.raises(EvalSchemaError, match="kind"):
        parse_cards(document(held))
    numbered = dict(base)
    numbered["confidence"] = 0.75
    with pytest.raises(EvalSchemaError, match="decimal_type"):
        parse_cards(document(numbered))
    with pytest.raises(EvalSchemaError, match="schema_version"):
        parse_cards({"schema_version": True, "rows": [base]})
    spot = {
        "symbol": "BTCUSDT",
        "interval": "1h",
        "open_time": 0,
        "open": "10",
        "high": "9",
        "low": "12",
        "close": "11",
        "volume": "5",
    }
    with pytest.raises(EvalSchemaError, match="bad_ohlc symbol=BTCUSDT interval=1h open_time=0"):
        parse_spot_document({"schema_version": 1, "rows": [spot]})
    out = _export(tmp_path)
    cards_path = out / CARDS_FILE
    raw = bytearray(cards_path.read_bytes())
    raw[-2] = raw[-2] ^ 1
    cards_path.write_bytes(bytes(raw))
    with pytest.raises(EvalSchemaError, match="sha256_mismatch file=cards.json"):
        verify_manifest(out)


def test_r12_cli_prints_names_and_does_not_open_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "absent.sqlite"
    monkeypatch.setenv("BINANCE_API_KEY", _SECRET)
    assert main(["--db", str(missing)]) == 1
    printed = capsys.readouterr().out
    assert "fail" in printed
    assert "BINANCE_API_KEY" in printed
    assert _SECRET not in printed
    assert not missing.exists()
    capsys.readouterr()
    monkeypatch.delenv("BINANCE_API_KEY", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", _SECRET)
    assert main([]) == 1
    printed = capsys.readouterr().out
    assert "TELEGRAM_BOT_TOKEN" in printed
    assert _SECRET not in printed


def test_missing_column_is_named(tmp_path: Path) -> None:
    db = tmp_path / "thin.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE assist_signal (
            id TEXT, analysis_id TEXT, symbol TEXT, side TEXT, entry REAL, stop REAL,
            target REAL, leverage INTEGER, leverage_capped INTEGER, uncapped_leverage INTEGER,
            created_at_ms INTEGER, expires_at_ms INTEGER, status TEXT, sent_at_ms INTEGER
        );
        CREATE TABLE assist_track (
            signal_id TEXT, kind TEXT, cohort TEXT, block_reason TEXT,
            exit_at_ms INTEGER, exit_px REAL, exit_reason TEXT
        );
        CREATE TABLE analysis_output (analysis_id TEXT, confidence_score REAL);
        CREATE TABLE derivatives_analytics (
            symbol TEXT, timestamp INTEGER, funding_rate REAL, ingested_at INTEGER
        );
        CREATE TABLE market_technicals (
            symbol TEXT, timestamp INTEGER, timeframe TEXT,
            open REAL, high REAL, low REAL, close REAL, volume REAL
        );
        """
    )
    conn.commit()
    conn.close()
    with pytest.raises(EvalExportError, match="missing_column table=assist_track column=gross_r"):
        export_eval(db, out=tmp_path / "out", settings=_settings(), generated_at_ms=1)


def test_outcome_file_rejects_pnl(tmp_path: Path) -> None:
    out = _export(tmp_path)
    payload = _read(out, OUTCOMES_FILE)
    rows = payload["rows"]
    assert isinstance(rows, list)
    rows[0]["pnl_usdt"] = "1"
    (out / OUTCOMES_FILE).write_text(json.dumps(payload), encoding="ascii")
    with pytest.raises(OutcomeSchemaError, match="forbidden_key pnl_usdt"):
        from jarvise_trader.eval.outcomes import validate_outcomes_file

        validate_outcomes_file(out)


def test_promoted_later_cards_are_excluded_and_counted(tmp_path: Path) -> None:
    first = START + FOUR_H
    cards = [
        _card("as_immediate", first),
        _card(
            "as_promoted",
            first + 1,
            symbol="ETHUSDT",
            entry=77.5,
            stop=70.0,
            target=80.0,
            sent_at_ms=first + 1 + FOUR_H,
            status="held",
        ),
        _card(
            "as_blocked",
            first + FOUR_H,
            kind="blocked",
            status="blocked",
            sent_at_ms=None,
            block_reason="risk_cap",
        ),
        _card("as_unsent", first + 2 * FOUR_H, sent_at_ms=None),
        _card("as_held", first + 3 * FOUR_H, kind="held", status="held", sent_at_ms=None),
    ]
    bars = [
        _bar("BTCUSDT", first, "4h"),
        _bar("ETHUSDT", first, "4h"),
        _bar("BTCUSDT", first, "1h"),
    ]
    funding = [
        {"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1},
        {"symbol": "ETH", "timestamp": START, "funding_rate": 0.25, "ingested_at": 1},
    ]
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=cards, bars=bars, funding=funding)
    first_out = tmp_path / "first"
    second_out = tmp_path / "second"
    export_eval(db, out=first_out, settings=_settings(), generated_at_ms=5)
    export_eval(db, out=second_out, settings=_settings(), generated_at_ms=5)
    names = (CARDS_FILE, OUTCOMES_FILE, FUNDING_FILE, SPOT_BARS_FILE, MANIFEST_FILE)
    for name in names:
        assert (first_out / name).read_bytes() == (second_out / name).read_bytes()
    cards_text = (first_out / CARDS_FILE).read_text(encoding="ascii")
    outcomes_text = (first_out / OUTCOMES_FILE).read_text(encoding="ascii")
    assert "sent_at_ms" not in cards_text
    assert "as_promoted" not in cards_text
    assert "as_promoted" not in outcomes_text
    assert "as_held" not in cards_text
    assert "77.5" not in cards_text
    assert "ETHUSDT" not in cards_text
    parsed = parse_cards_document(_read(first_out, CARDS_FILE))
    assert {card.id for card in parsed} == {"as_immediate", "as_blocked", "as_unsent"}
    outcome_ids = {row.id for row in parse_outcomes_document(_read(first_out, OUTCOMES_FILE))}
    assert outcome_ids == {"as_immediate", "as_blocked", "as_unsent"}
    funding_rows = _read(first_out, FUNDING_FILE)["rows"]
    assert isinstance(funding_rows, list)
    assert {(row["symbol"], row["rate"]) for row in funding_rows} == {("BTCUSDT", "0.125")}
    spot_rows = _read(first_out, SPOT_BARS_FILE)["rows"]
    assert isinstance(spot_rows, list)
    assert {row["symbol"] for row in spot_rows} == {"BTCUSDT"}
    manifest = _read(first_out, MANIFEST_FILE)
    assert manifest["excluded"] == {"promoted_later": 1}
    verify_manifest(first_out)
    other = dict(manifest)
    other["excluded"] = {"promoted_later": 0}
    assert manifest_digest(manifest) != manifest_digest(other)
    same_time = dict(manifest)
    same_time["generated_at"] = 6
    assert manifest_digest(manifest) == manifest_digest(same_time)


def test_manifest_rejects_a_bad_excluded_count(tmp_path: Path) -> None:
    out = _export(tmp_path)
    path = out / MANIFEST_FILE
    manifest = _read(out, MANIFEST_FILE)
    for bad in (-1, True, 1.5):
        broken = dict(manifest)
        broken["excluded"] = {"promoted_later": bad}
        path.write_bytes(json.dumps(broken).encode("ascii"))
        with pytest.raises(EvalSchemaError, match="excluded"):
            verify_manifest(out)
    missing = dict(manifest)
    del missing["excluded"]
    path.write_bytes(json.dumps(missing).encode("ascii"))
    with pytest.raises(EvalSchemaError, match="manifest_keys"):
        verify_manifest(out)


def test_unaligned_decision_keeps_a_full_seed_and_a_late_card_keeps_the_window(tmp_path: Path) -> None:
    history = _settings().EMA200_HISTORY_BARS
    assert history == 400
    unaligned = START + 25 * 60_000
    assert unaligned % FOUR_H == 25 * 60_000
    assert unaligned % ONE_H == 25 * 60_000
    seed_4h = START - history * FOUR_H
    seed_1h = START - history * ONE_H
    _export_exact(
        tmp_path / "unaligned",
        cards=[_card("as_unaligned", unaligned)],
        bars=[
            _bar("BTCUSDT", seed_4h, "4h"),
            _bar("BTCUSDT", seed_4h - FOUR_H, "4h"),
            _bar("BTCUSDT", seed_1h, "1h"),
            _bar("BTCUSDT", seed_1h - ONE_H, "1h"),
        ],
        funding=[],
        settings=_settings(),
        expected_opens={("4h", seed_4h), ("1h", seed_1h)},
    )
    aligned = START + FOUR_H
    assert aligned % FOUR_H == 0
    aligned_4h = aligned - history * FOUR_H
    aligned_1h = aligned - history * ONE_H
    _export_exact(
        tmp_path / "aligned",
        cards=[_card("as_aligned", aligned)],
        bars=[
            _bar("BTCUSDT", aligned_4h, "4h"),
            _bar("BTCUSDT", aligned_4h - FOUR_H, "4h"),
            _bar("BTCUSDT", aligned_1h, "1h"),
            _bar("BTCUSDT", aligned_1h - ONE_H, "1h"),
        ],
        funding=[],
        settings=_settings(),
        expected_opens={("4h", aligned_4h), ("1h", aligned_1h)},
    )
    late_settings = load_trader_settings(
        {
            "HERMES_EVAL_WINDOW_START_MS": str(START),
            "HERMES_EVAL_WINDOW_END_MS": str(END),
            "HERMES_EMA200_HISTORY_BARS": "1",
        }
    )
    assert late_settings.EMA200_HISTORY_BARS == 1
    late = END - FOUR_H
    assert late % FOUR_H == 0
    late_seed = late - FOUR_H
    assert late_seed > START
    late_1h = late - ONE_H
    assert late_1h > START
    _export_exact(
        tmp_path / "late",
        cards=[_card("as_late", late)],
        bars=[
            _bar("BTCUSDT", START - FOUR_H, "4h"),
            _bar("BTCUSDT", START, "4h"),
            _bar("BTCUSDT", late_seed, "4h"),
            _bar("BTCUSDT", START - ONE_H, "1h"),
            _bar("BTCUSDT", START, "1h"),
            _bar("BTCUSDT", late_1h, "1h"),
        ],
        funding=[],
        settings=late_settings,
        expected_opens={("4h", START), ("4h", late_seed), ("1h", START), ("1h", late_1h)},
    )


def test_funding_base_coin_pair_agreement_and_collisions(tmp_path: Path) -> None:
    card = [_card("as_btc", START + FOUR_H)]
    base_only = tmp_path / "base"
    _export_funding(
        base_only,
        card,
        [{"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1}],
    )
    assert _funding_rates(base_only) == {("BTCUSDT", START): "0.125"}
    pair_only = tmp_path / "pair"
    _export_funding(
        pair_only,
        card,
        [{"symbol": "BTCUSDT", "timestamp": START, "funding_rate": -0.0625, "ingested_at": 1}],
    )
    assert _funding_rates(pair_only) == {("BTCUSDT", START): "-0.0625"}
    agreed = tmp_path / "agree"
    _export_funding(
        agreed,
        card,
        [
            {"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1},
            {"symbol": "BTC", "timestamp": START, "funding_rate": 0.5, "ingested_at": 9},
            {"symbol": "BTCUSDT", "timestamp": START, "funding_rate": 0.125, "ingested_at": 3},
        ],
    )
    assert _funding_rates(agreed) == {("BTCUSDT", START): "0.125"}
    disagreed = tmp_path / "disagree"
    with pytest.raises(EvalExportError, match=f"funding_collision symbol=BTC timestamp={START}") as caught:
        _export_funding(
            disagreed,
            card,
            [
                {"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1},
                {"symbol": "BTCUSDT", "timestamp": START, "funding_rate": 0.25, "ingested_at": 1},
            ],
        )
    assert "0.125" not in str(caught.value)
    assert "0.25" not in str(caught.value)
    alias = tmp_path / "alias"
    with pytest.raises(EvalExportError, match="funding_alias_collision symbol=BTC") as alias_caught:
        _export_funding(
            alias,
            [_card("as_usdt", START + FOUR_H), _card("as_usdc", START + FOUR_H + 1, symbol="BTCUSDC")],
            [],
        )
    assert "0.125" not in str(alias_caught.value)


def test_busd_pair_uses_longest_quote_and_keeps_other_bases(tmp_path: Path) -> None:
    busd = tmp_path / "busd"
    _export_funding(
        busd,
        [_card("as_busd", START + FOUR_H, symbol="BTCBUSD")],
        [{"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1}],
    )
    assert _funding_rates(busd) == {("BTCBUSD", START): "0.125"}

    disagreed = tmp_path / "busd-disagree"
    with pytest.raises(EvalExportError, match=f"funding_collision symbol=BTC timestamp={START}") as caught:
        _export_funding(
            disagreed,
            [_card("as_busd", START + FOUR_H, symbol="BTCBUSD")],
            [
                {"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1},
                {"symbol": "BTCBUSD", "timestamp": START, "funding_rate": 0.25, "ingested_at": 1},
            ],
        )
    assert "0.125" not in str(caught.value)
    assert "0.25" not in str(caught.value)

    alias = tmp_path / "busd-alias"
    with pytest.raises(EvalExportError, match="funding_alias_collision symbol=BTC") as alias_caught:
        _export_funding(
            alias,
            [
                _card("as_busd", START + FOUR_H, symbol="BTCBUSD"),
                _card("as_usdt", START + FOUR_H + 1, symbol="BTCUSDT"),
            ],
            [],
        )
    assert "BTCB" not in str(alias_caught.value)

    usdt = tmp_path / "usdt"
    _export_funding(
        usdt,
        [_card("as_usdt", START + FOUR_H, symbol="BTCUSDT")],
        [{"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1}],
    )
    assert _funding_rates(usdt) == {("BTCUSDT", START): "0.125"}
    eth = tmp_path / "eth"
    _export_funding(
        eth,
        [_card("as_eth", START + FOUR_H, symbol="ETHUSDT")],
        [{"symbol": "ETH", "timestamp": START, "funding_rate": -0.0625, "ingested_at": 1}],
    )
    assert _funding_rates(eth) == {("ETHUSDT", START): "-0.0625"}
    usdc = tmp_path / "usdc"
    _export_funding(
        usdc,
        [_card("as_usdc", START + FOUR_H, symbol="BTCUSDC")],
        [{"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1}],
    )
    assert _funding_rates(usdc) == {("BTCUSDC", START): "0.125"}
    bare = tmp_path / "bare"
    _export_funding(
        bare,
        [_card("as_bare", START + FOUR_H, symbol="BTC")],
        [{"symbol": "BTC", "timestamp": START, "funding_rate": 0.125, "ingested_at": 1}],
    )
    assert _funding_rates(bare) == {("BTC", START): "0.125"}


def test_symlink_to_a_wal_copy_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = target_dir / "ledger.sqlite"
    write_ledger(target, cards=[_card("as_plain", START + FOUR_H)], bars=[], funding=[])
    wal = Path(str(target) + "-wal")
    wal.write_bytes(b"wal-bytes")
    relative = tmp_path / "relative.sqlite"
    relative.symlink_to(Path("target") / "ledger.sqlite")
    absolute = tmp_path / "absolute.sqlite"
    absolute.symlink_to(target)
    with pytest.raises(EvalExportError, match="linked_db"):
        open_ledger_copy(absolute)
    with pytest.raises(EvalExportError, match="linked_db"):
        open_ledger_copy(relative)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EvalExportError, match="linked_db"):
        open_ledger_copy(Path("relative.sqlite"))
    linked_dir = tmp_path / "linked"
    linked_dir.symlink_to(target_dir, target_is_directory=True)
    with pytest.raises(EvalExportError, match="linked_db"):
        open_ledger_copy(linked_dir / "ledger.sqlite")
    assert wal.read_bytes() == b"wal-bytes"
    plain = tmp_path / "plain.sqlite"
    write_ledger(plain, cards=[], bars=[], funding=[])
    journal = Path(str(plain) + "-journal")
    journal.write_bytes(b"journal")
    with pytest.raises(EvalExportError, match="unclean_copy"):
        open_ledger_copy(plain)
    journal.unlink()
    conn = open_ledger_copy(plain)
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_signal").fetchone()[0] == 0
    finally:
        conn.close()
    assert not os.path.islink(plain)


def test_output_aliases_of_the_input_ledger_are_refused(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=[], bars=[], funding=[])
    original = db.read_bytes()
    for name in _OUTPUT_FILES:
        linked = tmp_path / f"link-{name}"
        linked.mkdir()
        (linked / name).symlink_to(db)
        with pytest.raises(EvalExportError, match="linked_output"):
            export_eval(db, out=linked, settings=_settings(), generated_at_ms=1)
        assert db.read_bytes() == original
        assert (linked / name).is_symlink()
        assert {item.name for item in linked.iterdir()} == {name}

        hard = tmp_path / f"hard-{name}"
        hard.mkdir()
        os.link(db, hard / name)
        with pytest.raises(EvalExportError, match="output_is_input"):
            export_eval(db, out=hard, settings=_settings(), generated_at_ms=1)
        assert db.read_bytes() == original
        assert (hard / name).stat().st_ino == db.stat().st_ino
        assert (hard / name).read_bytes() == original
        assert {item.name for item in hard.iterdir()} == {name}

        named = tmp_path / f"named-{name}"
        named.mkdir()
        named_db = named / name
        write_ledger(named_db, cards=[], bars=[], funding=[])
        named_bytes = named_db.read_bytes()
        with pytest.raises(EvalExportError, match="output_is_input"):
            export_eval(named_db, out=named, settings=_settings(), generated_at_ms=1)
        assert named_db.read_bytes() == named_bytes
        assert {item.name for item in named.iterdir()} == {name}

    real = tmp_path / "real-out"
    real.mkdir()
    linked_dir = tmp_path / "linked-out"
    linked_dir.symlink_to(real, target_is_directory=True)
    with pytest.raises(EvalExportError, match="linked_output_dir"):
        export_eval(db, out=linked_dir, settings=_settings(), generated_at_ms=1)
    assert list(real.iterdir()) == []
    assert linked_dir.is_symlink()
    assert db.read_bytes() == original


def test_output_rerun_replaces_regular_files_and_leaves_no_temps(tmp_path: Path) -> None:
    db = tmp_path / "ledger.sqlite"
    write_ledger(db, cards=[], bars=[], funding=[])
    out = tmp_path / "out"
    export_eval(db, out=out, settings=_settings(), generated_at_ms=10)
    first = {path.name: path.read_bytes() for path in out.iterdir()}
    export_eval(db, out=out, settings=_settings(), generated_at_ms=10)
    second = {path.name: path.read_bytes() for path in out.iterdir()}
    assert first == second
    assert set(first) == set(_OUTPUT_FILES)
    assert all(not name.startswith(".") for name in second)

    sentinel = tmp_path / "sentinel.bin"
    payload = b"do-not-truncate-this-sentinel"
    sentinel.write_bytes(payload)
    sentinel_id = (sentinel.stat().st_dev, sentinel.stat().st_ino)
    other = tmp_path / "other-out"
    other.mkdir()
    os.link(sentinel, other / OUTCOMES_FILE)
    export_eval(db, out=other, settings=_settings(), generated_at_ms=10)
    assert sentinel.read_bytes() == payload
    assert (sentinel.stat().st_dev, sentinel.stat().st_ino) == sentinel_id
    written = other / OUTCOMES_FILE
    assert (written.stat().st_dev, written.stat().st_ino) != sentinel_id
    assert written.read_bytes() == first[OUTCOMES_FILE]
    assert {path.name for path in other.iterdir()} == set(_OUTPUT_FILES)

    blocked = tmp_path / "blocked-manifest"
    blocked.mkdir()
    (blocked / MANIFEST_FILE).mkdir()
    with pytest.raises(OSError):
        export_eval(db, out=blocked, settings=_settings(), generated_at_ms=10)
    assert [path.name for path in blocked.iterdir() if path.name.startswith(".")] == []


def _export_exact(
    directory: Path,
    *,
    cards: list[dict[str, object]],
    bars: list[dict[str, object]],
    funding: list[dict[str, object]],
    settings: TraderSettings,
    expected_opens: set[tuple[str, int]],
) -> None:
    directory.mkdir()
    db = directory / "ledger.sqlite"
    write_ledger(db, cards=cards, bars=bars, funding=funding)
    out = directory / "out"
    export_eval(db, out=out, settings=settings, generated_at_ms=1)
    rows = _read(out, SPOT_BARS_FILE)["rows"]
    assert isinstance(rows, list)
    assert {(row["interval"], row["open_time"]) for row in rows} == expected_opens


def _export_funding(
    directory: Path, cards: list[dict[str, object]], funding: list[dict[str, object]]
) -> None:
    directory.mkdir()
    db = directory / "ledger.sqlite"
    write_ledger(db, cards=cards, bars=[], funding=funding)
    export_eval(db, out=directory / "out", settings=_settings(), generated_at_ms=1)


def _funding_rates(directory: Path) -> dict[tuple[object, object], object]:
    rows = _read(directory / "out", FUNDING_FILE)["rows"]
    assert isinstance(rows, list)
    assert all("ingested_at" not in row for row in rows)
    return {(row["symbol"], row["at_ms"]): row["rate"] for row in rows}
