"""PR-E1: fixture-only paper admission, synthetic journal, confirmed preview."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.support import connect, write_guard_heartbeat
from tests.quick_live.test_ledger import WALL, ExchangeBook, _relax_policy
from tests.test_assist import _ms_bangkok
from tests.test_assist_execute import (
    RecordingTransport,
    _algo_not_found,
    _attach_verified_sl0,
    _client,
    _exchange_info,
    _open_pos,
    _seed_doge_short,
)

from jarvise_assist.execute import (
    claim_exec_intent,
    create_entry_preview,
    reset_trade_key_cache,
    run_entry_sequence,
)
from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.client import PaperAdapter, SignedWriteRefused
from jarvise_assist.quick_live.ledger import Proposal, admit_quick_entry, project
from jarvise_assist.quick_live.main_sweep import quick_sweep_exempt_ids
from jarvise_assist.quick_live.paper_sim import (
    PaperAdmission,
    PaperAdmissionReader,
    PaperBracket,
    PaperClaim,
    PaperJournalReader,
    PaperMark,
    PaperQuote,
    arm_paper_account,
    cancel_quick_preview,
    confirmed_preview,
    new_preview_id,
    paper_all_in_risk,
    paper_key_fingerprints,
    paper_margin,
    store_quick_preview,
)
from jarvise_assist.quick_live.repo import set_account_label
from jarvise_assist.quick_review_ledger import load_bot_ledger
from jarvise_assist.shared_admission import quick_inflight
from jarvise_assist.store import insert_exec_intent
from jarvise_ingest.db import open_db

ENTRY = Decimal("100")
STOP = Decimal("95")
QTY = Decimal("1")
FEE_BPS = Decimal("6")
LEV = 5
WALLET = Decimal("10000")
FILTERS = SymbolFilters(
    step_size=Decimal("0.001"),
    min_qty=Decimal("0.001"),
    min_notional=Decimal("5"),
    tick_size=Decimal("0.1"),
)


def _unit(wallet: Decimal = WALLET) -> Decimal:
    return wallet * Decimal("1.0") / Decimal("100")


def _all_in(
    *, qty: Decimal = QTY, entry: Decimal = ENTRY, stop: Decimal = STOP, fee: Decimal = FEE_BPS
) -> Decimal:
    return paper_all_in_risk(qty=qty, entry=entry, stop=stop, fee_bps=fee)


def _admission(fp: str, *, equity: Decimal = WALLET) -> PaperAdmission:
    return PaperAdmission(
        mode="dryrun",
        guard_mode="on",
        assist_mode="testnet",
        quick_mode="dryrun",
        guard_healthy=True,
        venue_window="closed",
        kill_switch_known=True,
        kill_switch_engaged=False,
        card_id="card-1",
        card_revision=1,
        card_authorized=True,
        owner="paper-owner",
        equity=equity,
        available=equity,
        filters=FILTERS,
    )


def _preview_body(
    fp: str,
    *,
    symbol: str = "BTCUSDT",
    side: str = "long",
    qty: Decimal = QTY,
    entry: Decimal = ENTRY,
    stop: Decimal = STOP,
    fee: Decimal = FEE_BPS,
    leverage: int = LEV,
) -> dict[str, Any]:
    risk = paper_all_in_risk(qty=qty, entry=entry, stop=stop, fee_bps=fee)
    margin = paper_margin(qty=qty, entry=entry, leverage=leverage)
    return {
        "owner": "paper-owner",
        "card_id": "card-1",
        "card_revision": 1,
        "origin": "quick",
        "mode": "dryrun",
        "venue": "paper",
        "account_fp": fp,
        "credential_era": 0,
        "cfg_version": 1,
        "symbol": symbol,
        "side": side,
        "entry_type": "market",
        "qty": format(qty, "f"),
        "entry": format(entry, "f"),
        "stop": format(stop, "f"),
        "leverage": leverage,
        "fee_bps": format(fee, "f"),
        "risk": format(risk, "f"),
        "margin": format(margin, "f"),
        "tp": {"tp1_r": "1", "tp2_r": "2"},
        "cfg": {
            "quick_tp1_r": "1",
            "quick_tp1_close_pct": "50",
            "quick_fee_bps_per_side": format(fee, "f"),
        },
    }


def _quote(*, symbol: str = "BTCUSDT", last: Decimal = ENTRY, ts: int = WALL) -> PaperQuote:
    tick = last * Decimal("0.0001")
    return PaperQuote(
        bid=last - tick,
        ask=last + tick,
        last=last,
        age_ms=100,
        symbol=symbol,
        observed_ts_ms=ts,
    )


def _mark(
    *,
    symbol: str = "BTCUSDT",
    mark: Decimal | None = ENTRY,
    last: Decimal = ENTRY,
    source_ts: int = WALL,
    observed_ts: int = WALL,
) -> PaperMark | None:
    if mark is None:
        return None
    return PaperMark(symbol, mark, last, source_ts, observed_ts)


def _claim(
    fp: str,
    *,
    preview_id: str,
    confirmation_id: str = "c1",
    mark: Decimal | None = ENTRY,
    mark_ts: int = WALL,
    symbol: str = "BTCUSDT",
    last: Decimal = ENTRY,
    fee_unused: Decimal = FEE_BPS,
    admission: PaperAdmission | None = None,
    clock_ms: Any = None,
    confirmed_at_ms: int = WALL,
    observed_ts: int | None = None,
) -> PaperClaim:
    del fee_unused
    return PaperClaim(
        preview_id=preview_id,
        confirmation_id=confirmation_id,
        mark=_mark(
            symbol=symbol,
            mark=mark,
            last=last,
            source_ts=mark_ts,
            observed_ts=WALL if observed_ts is None else observed_ts,
        ),
        quote=_quote(symbol=symbol, last=last),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        admission=admission or _admission(fp),
        mode="dryrun",
        cfg_version=1,
        confirmed_at_ms=confirmed_at_ms,
        clock_ms=(lambda: WALL) if clock_ms is None else clock_ms,
    )


def _enable_quick_bot(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_inert_setting (key, value, source, updated_at_ms)
        VALUES ('quick_bot_enabled', 'on', 'test', 0)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """
    )
    conn.commit()


def _armed(tmp_path: Path, name: str = "paper.db") -> tuple[sqlite3.Connection, str]:
    conn = connect(tmp_path, name)
    fp = arm_paper_account(conn, label="paper-owner", now_ms=WALL)
    _relax_policy(conn)
    _enable_quick_bot(conn)
    return conn, fp


def _book() -> ExchangeBook:
    book = ExchangeBook()
    book.wallet = WALLET
    return book


def _admission_reader(
    conn: sqlite3.Connection,
    fp: str,
    *,
    clock_ms: Any = None,
    equity: ExchangeBook | None = None,
) -> PaperAdmissionReader:
    return PaperAdmissionReader(
        conn,
        account_fp=fp,
        equity_reader=equity or _book(),
        clock_ms=clock_ms or (lambda: WALL),
    )


def _store(
    conn: sqlite3.Connection,
    preview_id: str,
    fp: str,
    *,
    confirmation_id: str = "c1",
    preview: dict[str, Any] | None = None,
    expires_at_ms: int = WALL + 600_000,
    symbol: str = "BTCUSDT",
) -> None:
    body = preview or _preview_body(fp, symbol=symbol)
    refused = store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=body,
        confirmation_id=confirmation_id,
        expires_at_ms=expires_at_ms,
        now_ms=WALL,
        symbol=symbol,
        admission=_admission(fp),
        quote=_quote(symbol=symbol, last=Decimal(str(body["entry"]))),
        bracket=PaperBracket(leverage=int(body["leverage"]), maint_margin_ratio=Decimal("0.004")),
    )
    assert refused is None, refused


def _proposal_for(preview_id: str, preview: dict[str, Any], *, wallet: Decimal = WALLET) -> Proposal:
    unit = _unit(wallet)
    risk_u = Decimal(str(preview["risk"])) / unit
    return Proposal(
        preview_id,
        format(unit, "f"),
        "10",
        format(risk_u, "f"),
        str(preview["margin"]),
        "1",
        "3",
        str(preview["qty"]),
        str(preview["side"]),
    )


def _admit_paper(
    conn: sqlite3.Connection,
    fp: str,
    claim: PaperClaim,
    *,
    intent_id: str | None = None,
    preview: dict[str, Any] | None = None,
    symbol: str = "BTCUSDT",
    now_wall_ms: int = WALL,
    on_before_lock: Any = None,
    proposal: Proposal | None = None,
) -> Any:
    preview_id = intent_id or claim.preview_id
    body = preview or _preview_body(fp, symbol=symbol)
    fill_now = claim.clock_ms() if claim.clock_ms is not None else int(time.time() * 1000)
    write_guard_heartbeat(conn, fill_now)
    return admit_quick_entry(
        conn,
        venue="paper",
        account_fp=fp,
        symbol=symbol,
        holder="paper-entry",
        now_wall_ms=now_wall_ms,
        now_mono_ms=5_000_000,
        proposal=proposal or _proposal_for(preview_id, body),
        reader=_admission_reader(conn, fp, clock_ms=claim.clock_ms),
        paper_claim=claim,
        on_before_lock=on_before_lock,
    )


def _dispatch_null(row: sqlite3.Row) -> bool:
    return all(
        row[name] is None
        for name in (
            "dispatch_signed_ts_ms",
            "dispatch_recv_window_ms",
            "dispatch_payload_hash",
            "dispatch_lease_expires_mono_ms",
            "dispatch_lease_expires_wall_ms",
        )
    )


def test_atomic_paper_admission_fills_at_first_fresh_mark(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path)
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        fill_mark = Decimal("100.04")
        result = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=preview_id, mark=fill_mark, last=fill_mark),
            preview=preview,
        )
        assert result.ok, result.reason
        entry = conn.execute(
            "SELECT * FROM assist_quick_attempt WHERE intent_id=? AND leg='entry'",
            (preview_id,),
        ).fetchone()
        assert entry is not None
        assert entry["state"] == "TERMINAL"
        assert entry["terminal_outcome"] == "FILLED"
        assert entry["venue"] == "paper"
        assert _dispatch_null(entry)
        slots = {
            str(row["planned_slot"]): str(row["state"])
            for row in conn.execute(
                "SELECT planned_slot, state FROM assist_quick_attempt WHERE intent_id=? AND planned_slot IS NOT NULL",
                (preview_id,),
            )
        }
        assert slots == {"sl0": "PLANNED", "sl1": "PLANNED", "c0": "PLANNED"}
        fill = conn.execute(
            "SELECT * FROM assist_quick_fill WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert fill is not None
        assert fill["attempt_id"] == entry["attempt_id"]
        assert fill["leg"] == "entry"
        assert Decimal(str(fill["price"])) == fill_mark
        assert Decimal(str(fill["price"])) != ENTRY
        assert Decimal(str(fill["qty_signed"])) == QTY
        expected_fee = (QTY * fill_mark * FEE_BPS) / Decimal("10000")
        assert Decimal(str(fill["commission"])) == expected_fee
        water = conn.execute(
            """
            SELECT last_trade_id FROM assist_quick_ledger_watermark
            WHERE venue='paper' AND account_fp=? AND symbol='BTCUSDT' AND stream='trades'
            """,
            (fp,),
        ).fetchone()
        assert water is not None and int(water["last_trade_id"]) == int(fill["trade_id"])
        life = conn.execute(
            "SELECT state, position_flat FROM assist_quick_intent WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert life is not None
        assert life["state"] == "OPEN"
        assert int(life["position_flat"]) == 0
        view = project(conn, "paper", fp, now_ms=WALL)
        opened = [item for item in view.intents if item.intent_id == preview_id]
        assert opened and opened[0].phase == "OPEN"
        stamp = conn.execute(
            "SELECT venue, origin FROM assist_quick_identity WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert stamp is not None
        assert stamp["venue"] == "paper"
        assert stamp["origin"] == "quick"
        trade_fp, read_fp = paper_key_fingerprints(fp)
        keys = conn.execute(
            "SELECT trade_key_fp, read_key_fp FROM assist_quick_identity WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert keys is not None
        assert keys["trade_key_fp"] == trade_fp
        assert keys["read_key_fp"] == read_fp
        reader = PaperJournalReader(conn, account_fp=fp, symbol="BTCUSDT")
        assert reader.position_residual() == QTY
        assert reader.position_side() == "long"
        assert reader.signed_qty() == QTY
        assert reader.open_orders() == []
        queried = reader.query_order(client_order_id=str(entry["client_order_id"]))
        assert queried is not None
        assert queried["status"] == "FILLED"
        plan = conn.execute(
            "SELECT planned_qty, planned_risk_u, planned_margin FROM assist_quick_intent_plan WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert plan is not None
        assert Decimal(str(plan["planned_qty"])) == QTY
        assert Decimal(str(plan["planned_margin"])) == paper_margin(qty=QTY, entry=ENTRY, leverage=LEV)
    finally:
        conn.close()


def test_non_default_frozen_fee_is_charged(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "fee.db")
    try:
        preview_id = new_preview_id()
        fee = Decimal("8")
        preview = _preview_body(fp, fee=fee)
        _store(conn, preview_id, fp, preview=preview)
        result = _admit_paper(conn, fp, _claim(fp, preview_id=preview_id), preview=preview)
        assert result.ok, result.reason
        fill = conn.execute(
            "SELECT commission, price FROM assist_quick_fill WHERE intent_id=?", (preview_id,)
        ).fetchone()
        assert fill is not None
        expected = (QTY * Decimal(str(fill["price"])) * fee) / Decimal("10000")
        assert Decimal(str(fill["commission"])) == expected
        default_fee = (QTY * Decimal(str(fill["price"])) * FEE_BPS) / Decimal("10000")
        assert Decimal(str(fill["commission"])) != default_fee
    finally:
        conn.close()


def test_double_confirm_tap_admits_one_fill(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "double.db")
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        claim = _claim(fp, preview_id=preview_id)
        first = _admit_paper(conn, fp, claim, preview=preview)
        second = _admit_paper(conn, fp, claim, preview=preview)
        assert first.ok
        assert second.ok is False
        fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        plans = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent_plan WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        lives = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent WHERE intent_id=? AND state='OPEN'",
            (preview_id,),
        ).fetchone()
        assert fills is not None and int(fills["n"]) == 1
        assert plans is not None and int(plans["n"]) == 1
        assert lives is not None and int(lives["n"]) == 1
    finally:
        conn.close()


def test_restart_after_commit_does_not_fill_again(tmp_path: Path) -> None:
    path = tmp_path / "restart.db"
    conn, fp = _armed(tmp_path, "restart.db")
    preview_id = new_preview_id()
    preview = _preview_body(fp)
    try:
        _store(conn, preview_id, fp, preview=preview)
        assert _admit_paper(conn, fp, _claim(fp, preview_id=preview_id), preview=preview).ok
    finally:
        conn.close()
    again = open_db(path)
    try:
        refused = _admit_paper(again, fp, _claim(fp, preview_id=preview_id), preview=preview)
        assert refused.ok is False
        fills = again.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE venue='paper'",
        ).fetchone()
        assert fills is not None and int(fills["n"]) == 1
        life = again.execute(
            "SELECT state FROM assist_quick_intent WHERE intent_id=?",
            (preview_id,),
        ).fetchone()
        assert life is not None and life["state"] == "OPEN"
        kept = confirmed_preview(again, preview_id)
        assert kept is not None and kept["stop"] == format(STOP, "f")
    finally:
        again.close()


@pytest.mark.parametrize(
    ("mark", "mark_ts"),
    (
        (None, WALL),
        (Decimal("0"), WALL),
        (Decimal("-1"), WALL),
        (ENTRY, WALL - 10_000),
    ),
)
def test_stale_or_invalid_mark_refuses_and_leaves_no_position(
    tmp_path: Path, mark: Decimal | None, mark_ts: int
) -> None:
    conn, fp = _armed(tmp_path, f"mark-{mark}-{mark_ts}.db")
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        result = _admit_paper(
            conn, fp, _claim(fp, preview_id=preview_id, mark=mark, mark_ts=mark_ts), preview=preview
        )
        assert result.ok is False
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_identity").fetchone()["n"] == 0
    finally:
        conn.close()


def test_freshness_expiring_during_admission_rolls_back(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "expire-mark.db")
    clock = {"now": WALL}

    def tick() -> int:
        return int(clock["now"])

    def advance(_index: int) -> None:
        clock["now"] = WALL + 10_000

    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        result = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=preview_id, clock_ms=tick),
            preview=preview,
            on_before_lock=advance,
        )
        assert result.ok is False
        assert result.reason == "paper_mark_stale"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent").fetchone()["n"] == 0
    finally:
        conn.close()


def test_expired_confirmation_and_inconsistent_sizing_refuse(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "refuse.db")
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview, expires_at_ms=WALL + 10)
        expired = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=preview_id, clock_ms=lambda: WALL + 20),
            preview=preview,
            now_wall_ms=WALL + 20,
        )
        assert expired.ok is False
        assert expired.reason == "preview_expired"
        preview_id = new_preview_id()
        _store(conn, preview_id, fp, preview=preview)
        bad = Proposal(preview_id, format(_unit(), "f"), "10", "1", "0", "1", "3", "1", "long")
        mismatched = _admit_paper(conn, fp, _claim(fp, preview_id=preview_id), preview=preview, proposal=bad)
        assert mismatched.ok is False
        assert mismatched.reason == "amount_mismatch"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
    finally:
        conn.close()


def test_zero_signed_writes_and_paper_adapter_still_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, fp = _armed(tmp_path, "writes.db")
    signed: list[str] = []

    def refuse(label: str) -> Any:
        def _inner(*_a: Any, **_k: Any) -> Any:
            signed.append(label)
            raise AssertionError(label)

        return _inner

    monkeypatch.setattr("jarvise_assist.quick_live.repo.run_fenced_dispatch", refuse("run_fenced_dispatch"))
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        assert _admit_paper(conn, fp, _claim(fp, preview_id=preview_id), preview=preview).ok
        assert signed == []
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == 0
        tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for banned in (
            "assist_quick_registration",
            "assist_watch_position",
            "assist_watch_advice",
            "assist_shared_reservation",
        ):
            if banned in tables:
                assert conn.execute(f"SELECT COUNT(*) AS n FROM {banned}").fetchone()["n"] == 0

        class _Reads:
            def position_risk(self, *, symbol: str | None = None) -> list[Any]:
                del symbol
                return []

            def open_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[Any]:
                del symbol, strict
                return []

            def open_algo_orders(self, *, symbol: str | None = None, strict: bool = False) -> list[Any]:
                del symbol, strict
                return []

            def query_order_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
                del symbol, client_id
                return {}

            def query_algo_by_client_id(self, *, symbol: str, client_id: str) -> dict[str, Any]:
                del symbol, client_id
                return {}

            def mark_price(self, symbol: str) -> Decimal:
                del symbol
                return ENTRY

            def symbol_filters(self, symbol: str) -> Any:
                del symbol
                return FILTERS

            def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
                return (WALLET, WALLET)

        adapter = PaperAdapter(_Reads())
        with pytest.raises(SignedWriteRefused):
            adapter.market_order(
                symbol="BTCUSDT",
                side="BUY",
                qty=QTY,
                client_id="jv-paper-en",
            )
    finally:
        conn.close()


def test_confirmed_preview_accessor_quick_legacy_and_fail_closed(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "preview.db")
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        found = confirmed_preview(conn, preview_id)
        assert found is not None
        assert found["stop"] == format(STOP, "f")
        assert found["entry"] == format(ENTRY, "f")
        legacy = insert_exec_intent(
            conn,
            kind="entry",
            symbol="BTCUSDT",
            side="long",
            preview={"stop": "90", "entry": "101"},
            created_at_ms=WALL,
            expires_at_ms=WALL + 60_000,
        )
        legacy_preview = confirmed_preview(conn, legacy)
        assert legacy_preview == {"stop": "90", "entry": "101"}
        row = conn.execute(
            "SELECT preview_json FROM assist_exec_intent WHERE id=?",
            (legacy,),
        ).fetchone()
        assert row is not None
        assert confirmed_preview(conn, "qp_missingmissing") is None
        assert confirmed_preview(conn, "aei_missingmissing") is None
        conn.execute(
            """
            INSERT INTO assist_quick_event (
                intent_id, attempt_id, venue, symbol, kind, epoch, detail_json, created_at_ms
            ) VALUES (?, NULL, 'paper', 'BTCUSDT', 'paper_preview', NULL, ?, ?)
            """,
            (
                preview_id,
                '{"step":"created","preview":{"stop":"1","entry":"2"},"expires_at_ms":999999999}',
                WALL + 1,
            ),
        )
        conn.commit()
        assert confirmed_preview(conn, preview_id) is None
    finally:
        conn.close()


def test_claimed_preview_survives_ttl_and_cancel_cannot_undo_fill(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "ttl.db")
    try:
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview, expires_at_ms=WALL + 50)
        assert _admit_paper(conn, fp, _claim(fp, preview_id=preview_id), preview=preview).ok
        kept = confirmed_preview(conn, preview_id)
        assert kept is not None
        assert kept["stop"] == format(STOP, "f")
        refused = cancel_quick_preview(conn, preview_id=preview_id, now_ms=WALL + 10_000, symbol="BTCUSDT")
        assert refused == "preview_claimed"
        still = confirmed_preview(conn, preview_id)
        assert still is not None and still["stop"] == format(STOP, "f")
        steps = [
            str(row["detail_json"])
            for row in conn.execute(
                "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='paper_preview' ORDER BY id",
                (preview_id,),
            )
        ]
        assert any('"step":"terminal"' in item or '"step": "terminal"' in item for item in steps)
    finally:
        conn.close()


def _admit_doge_paper(conn: sqlite3.Connection) -> str:
    fp = arm_paper_account(conn, label="paper-owner", now_ms=WALL)
    _relax_policy(conn)
    _enable_quick_bot(conn)
    preview_id = new_preview_id()
    qty = Decimal("100")
    entry = Decimal("0.08")
    stop = Decimal("0.07")
    preview = _preview_body(fp, symbol="DOGEUSDT", qty=qty, entry=entry, stop=stop)
    doge_filters = SymbolFilters(
        step_size=Decimal("1"),
        min_qty=Decimal("1"),
        min_notional=Decimal("5"),
        tick_size=Decimal("0.00001"),
    )
    admission = replace(_admission(fp), filters=doge_filters)
    refused = store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=preview,
        confirmation_id="c1",
        expires_at_ms=WALL + 600_000,
        now_ms=WALL,
        symbol="DOGEUSDT",
        admission=admission,
        quote=_quote(symbol="DOGEUSDT", last=entry),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
    )
    assert refused is None, refused
    claim = PaperClaim(
        preview_id=preview_id,
        confirmation_id="c1",
        mark=_mark(symbol="DOGEUSDT", mark=entry, last=entry),
        quote=_quote(symbol="DOGEUSDT", last=entry),
        bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        admission=admission,
        mode="dryrun",
        cfg_version=1,
        confirmed_at_ms=WALL,
        clock_ms=lambda: WALL,
    )
    write_guard_heartbeat(conn, WALL)
    result = admit_quick_entry(
        conn,
        venue="paper",
        account_fp=fp,
        symbol="DOGEUSDT",
        holder="paper-entry",
        now_wall_ms=WALL,
        now_mono_ms=5_000_000,
        proposal=_proposal_for(preview_id, preview),
        reader=_admission_reader(conn, fp),
        paper_claim=claim,
    )
    assert result.ok, result.reason
    plan = conn.execute("SELECT 1 FROM assist_quick_intent_plan WHERE intent_id=?", (preview_id,)).fetchone()
    ident = conn.execute("SELECT 1 FROM assist_quick_identity WHERE intent_id=?", (preview_id,)).fetchone()
    life = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (preview_id,)).fetchone()
    fill = conn.execute("SELECT 1 FROM assist_quick_fill WHERE intent_id=?", (preview_id,)).fetchone()
    slots = {
        str(row["planned_slot"])
        for row in conn.execute(
            "SELECT planned_slot FROM assist_quick_attempt WHERE intent_id=? AND planned_slot IS NOT NULL",
            (preview_id,),
        )
    }
    refs = conn.execute(
        "SELECT COUNT(*) AS n FROM assist_quick_order_ref WHERE intent_id=?", (preview_id,)
    ).fetchone()
    assert plan and ident and fill and life is not None and life["state"] == "OPEN"
    assert slots == {"sl0", "sl1", "c0"}
    assert refs is not None and int(refs["n"]) >= 1
    return preview_id


def _main_happy_posts(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    reset_trade_key_cache()
    monkeypatch.setattr(
        "jarvise_assist.execute.kill_switch_state",
        lambda **_: {"engaged": False, "known": True},
    )
    handlers: dict[tuple[str, str], Any] = {
        ("GET", "/fapi/v1/positionSide/dual"): (200, {"dualSidePosition": False}),
        ("GET", "/fapi/v1/multiAssetsMargin"): (200, {"multiAssetsMargin": False}),
        ("GET", "/fapi/v3/balance"): (
            200,
            [{"asset": "USDT", "balance": "1000", "availableBalance": "1000"}],
        ),
        ("GET", "/fapi/v3/positionRisk"): (200, []),
        ("GET", "/fapi/v1/premiumIndex"): (200, {"markPrice": "0.08"}),
        ("GET", "/fapi/v1/exchangeInfo"): (200, _exchange_info()),
        ("POST", "/fapi/v1/marginType"): (200, {"code": 200, "msg": "success"}),
        ("POST", "/fapi/v1/leverage"): (200, {"leverage": 5}),
        ("POST", "/fapi/v1/order"): [
            (200, {"orderId": 1, "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"}),
        ],
        ("POST", "/fapi/v1/algoOrder"): [
            (200, {"algoId": 11, "clientAlgoId": "jv-x-sl0"}),
            (200, {"algoId": 12, "clientAlgoId": "jv-x-tp"}),
        ],
        ("GET", "/fapi/v1/openAlgoOrders"): (200, []),
        ("GET", "/fapi/v1/algoOrder"): _algo_not_found(),
    }
    transport = RecordingTransport(handlers)
    trade = _client(transport)
    preview = create_entry_preview(
        conn,
        symbol="DOGEUSDT",
        side="short",
        trade=trade,
        now_ms_value=_ms_bangkok(2026, 11, 2, 8, 20),
    )
    assert preview["ok"] is True
    intent_id = preview["intent_id"]
    assert claim_exec_intent(conn, intent_id)
    filled = {"on": False}

    def position_after_fill(_clean: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
        if filled["on"]:
            return (200, [_open_pos()])
        return (200, [])

    def market_fill(_clean: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        filled["on"] = True
        return (200, {"orderId": 1, "executedQty": "100", "avgPrice": "0.08", "status": "FILLED"})

    handlers[("GET", "/fapi/v3/positionRisk")] = position_after_fill
    handlers[("POST", "/fapi/v1/order")] = market_fill
    handlers[("POST", "/fapi/v1/algoOrder")] = [(200, {"algoId": 11}), (200, {"algoId": 12})]
    handlers[("GET", "/fapi/v1/premiumIndex")] = (200, {"markPrice": "0.08"})
    _attach_verified_sl0(handlers, intent_id)
    result = run_entry_sequence(conn, intent_id, trade=trade)
    assert result.startswith("✅")
    return [path for method, path, _ in transport.calls if method == "POST"]


def test_populated_paper_book_leaves_main_paths_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    conn = open_db(tmp_path / "main-iso.db")
    try:
        live = set_account_label(
            conn,
            venue="live",
            label="123456",
            trade_key_fp="6f9a0b10275f4e7e1d9ba6385a734978",
            read_key_fp="43cf4aea3bcb70b68e827467886886f2",
            now_ms=WALL,
        )
        assert live.account_fp
        before_ids = quick_sweep_exempt_ids(conn, symbol="DOGEUSDT")
        before_live = quick_inflight(conn, "live", live.account_fp, WALL)
        before_ledger = load_bot_ledger(conn, now_ms=WALL, venue="live")
        _admit_doge_paper(conn)
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == before_ids
        assert quick_inflight(conn, "live", live.account_fp, WALL) == before_live
        after_ledger = load_bot_ledger(conn, now_ms=WALL, venue="live")
        assert after_ledger == before_ledger
        tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for banned in ("assist_quick_registration", "assist_watch_position", "assist_shared_reservation"):
            if banned in tables:
                assert conn.execute(f"SELECT COUNT(*) AS n FROM {banned}").fetchone()["n"] == 0
    finally:
        conn.close()

    clean = open_db(tmp_path / "happy-clean.db")
    papered = open_db(tmp_path / "happy-paper.db")
    try:
        bar = _ms_bangkok(2026, 11, 2, 3, 0)
        _seed_doge_short(clean, ts=bar)
        _seed_doge_short(papered, ts=bar)
        _admit_doge_paper(papered)
        clean_posts = _main_happy_posts(clean, monkeypatch)
        paper_posts = _main_happy_posts(papered, monkeypatch)
        assert paper_posts == clean_posts
        assert clean_posts[:5] == [
            "/fapi/v1/marginType",
            "/fapi/v1/leverage",
            "/fapi/v1/order",
            "/fapi/v1/algoOrder",
            "/fapi/v1/algoOrder",
        ]
    finally:
        clean.close()
        papered.close()


def test_production_modules_do_not_import_paper_sim() -> None:
    root = Path(__file__).resolve().parents[2] / "src"
    banned = (
        root / "jarvise_assist" / "execute.py",
        root / "jarvise_assist" / "watch.py",
        root / "jarvise_assist" / "store.py",
        root / "jarvise_assist" / "quick_execute.py",
        root / "jarvise_assist" / "listen.py",
        root / "jarvise" / "jobs.py",
    )
    for path in banned:
        text = path.read_text(encoding="utf-8")
        assert "paper_sim" not in text, path
        assert "qe:" not in text or path.name == "listen.py"
    listen = (root / "jarvise_assist" / "listen.py").read_text(encoding="utf-8")
    assert 'startswith("qe:")' in listen
    assert "paper_claim" not in listen
    assert "paper_sim" not in listen


def test_second_paper_admission_reconciles_open_journal_position(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "second.db")
    try:
        btc_id = new_preview_id()
        btc = _preview_body(fp, symbol="BTCUSDT")
        _store(conn, btc_id, fp, preview=btc, symbol="BTCUSDT")
        first = _admit_paper(conn, fp, _claim(fp, preview_id=btc_id, symbol="BTCUSDT"), preview=btc)
        assert first.ok, first.reason
        eth_id = new_preview_id()
        eth = _preview_body(fp, symbol="ETHUSDT")
        _store(conn, eth_id, fp, preview=eth, symbol="ETHUSDT")
        second = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=eth_id, symbol="ETHUSDT"),
            preview=eth,
            symbol="ETHUSDT",
        )
        assert second.ok, second.reason
        reader = _admission_reader(conn, fp)
        positions = {row.symbol: row.position_amt for row in reader.position_risk()}
        assert positions["BTCUSDT"] == QTY
        assert positions["ETHUSDT"] == QTY
        lives = conn.execute(
            "SELECT symbol, state FROM assist_quick_intent WHERE venue='paper' ORDER BY symbol"
        ).fetchall()
        assert [(str(row["symbol"]), str(row["state"])) for row in lives] == [
            ("BTCUSDT", "OPEN"),
            ("ETHUSDT", "OPEN"),
        ]
        btc_fill = conn.execute(
            "SELECT qty_signed FROM assist_quick_fill WHERE intent_id=?", (btc_id,)
        ).fetchone()
        eth_fill = conn.execute(
            "SELECT qty_signed FROM assist_quick_fill WHERE intent_id=?", (eth_id,)
        ).fetchone()
        assert btc_fill is not None and Decimal(str(btc_fill["qty_signed"])) == QTY
        assert eth_fill is not None and Decimal(str(eth_fill["qty_signed"])) == QTY
    finally:
        conn.close()


def test_main_portfolio_allowance_refuses_paper_preview_and_confirm(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "main-cap.db")
    try:
        main_positions = (
            FuturesPosition(
                "BTCUSDT", "BOTH", Decimal("50"), Decimal("100"), Decimal("100"), update_time_ms=WALL
            ),
        )
        main_orders = (
            {
                "symbol": "BTCUSDT",
                "side": "SELL",
                "type": "STOP_MARKET",
                "stopPrice": "96",
                "reduceOnly": True,
                "positionSide": "BOTH",
            },
        )
        admission = replace(_admission(fp), main_positions=main_positions, main_orders=main_orders)
        preview_id = new_preview_id()
        preview = _preview_body(fp, symbol="ETHUSDT")
        refused = store_quick_preview(
            conn,
            preview_id=preview_id,
            preview=preview,
            confirmation_id="c1",
            expires_at_ms=WALL + 600_000,
            now_ms=WALL,
            symbol="ETHUSDT",
            admission=admission,
            quote=_quote(symbol="ETHUSDT"),
            bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        )
        assert refused == "portfolio_cap"
        stored_id = new_preview_id()
        _store(conn, stored_id, fp, preview=preview, symbol="ETHUSDT")
        confirm = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=stored_id, symbol="ETHUSDT", admission=admission),
            preview=preview,
            symbol="ETHUSDT",
        )
        assert confirm.ok is False
        assert confirm.reason == "portfolio_cap"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
    finally:
        conn.close()


def test_default_clock_refuses_fill_when_admission_clock_is_older_than_quote_ttl(
    tmp_path: Path,
) -> None:
    conn, fp = _armed(tmp_path, "default-clock.db")
    try:
        now = int(time.time() * 1000)
        admit_wall = now - 4_000
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        refused = store_quick_preview(
            conn,
            preview_id=preview_id,
            preview=preview,
            confirmation_id="c1",
            expires_at_ms=now + 600_000,
            now_ms=admit_wall,
            symbol="BTCUSDT",
            admission=_admission(fp),
            quote=_quote(ts=admit_wall),
            bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        )
        assert refused is None, refused
        claim = PaperClaim(
            preview_id=preview_id,
            confirmation_id="c1",
            mark=_mark(source_ts=admit_wall, observed_ts=admit_wall),
            quote=_quote(ts=admit_wall),
            bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
            admission=_admission(fp),
            mode="dryrun",
            cfg_version=1,
            confirmed_at_ms=admit_wall,
            clock_ms=None,
        )
        write_guard_heartbeat(conn, now)
        result = admit_quick_entry(
            conn,
            venue="paper",
            account_fp=fp,
            symbol="BTCUSDT",
            holder="paper-entry",
            now_wall_ms=admit_wall,
            now_mono_ms=5_000_000,
            proposal=_proposal_for(preview_id, preview),
            reader=_admission_reader(conn, fp, clock_ms=lambda: admit_wall),
            paper_claim=claim,
        )
        assert result.ok is False
        assert result.reason == "paper_mark_stale"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent").fetchone()["n"] == 0
    finally:
        conn.close()


def test_entry_drift_counts_fill_risk_against_quick_cap(tmp_path: Path) -> None:
    """Permitted fill drift can push combined price risk over the cap.

    Preview-price arithmetic stays inside the 100 USDT cap: 48 + 48 = 96.
    The first long fills at 100.10 against stop 99, so actual open risk is
    52.80. A second 48 USDT preview then exceeds the cap at 100.80.
    Fee 2 bps keeps each frozen all-in risk inside the 50 USDT trade budget.
    """
    conn, fp = _armed(tmp_path, "drift-cap.db")
    try:
        fee = Decimal("2")
        stop = Decimal("99")
        qty = Decimal("48")
        fill_mark = Decimal("100.10")
        first_preview_risk = qty * abs(ENTRY - stop)
        second_preview_risk = qty * abs(ENTRY - stop)
        first_fill_risk = qty * abs(fill_mark - stop)
        cap_usdt = WALLET * Decimal("1.0") / Decimal("100")
        assert first_preview_risk + second_preview_risk <= cap_usdt
        assert first_fill_risk + second_preview_risk > cap_usdt

        btc_id = new_preview_id()
        btc = _preview_body(fp, symbol="BTCUSDT", qty=qty, entry=ENTRY, stop=stop, fee=fee)
        _store(conn, btc_id, fp, preview=btc, symbol="BTCUSDT")
        first = _admit_paper(
            conn,
            fp,
            _claim(fp, preview_id=btc_id, mark=fill_mark, last=fill_mark, symbol="BTCUSDT"),
            preview=btc,
        )
        assert first.ok, first.reason
        fill = conn.execute(
            "SELECT price, qty_signed FROM assist_quick_fill WHERE intent_id=?",
            (btc_id,),
        ).fetchone()
        assert fill is not None
        assert Decimal(str(fill["price"])) == fill_mark
        frozen = confirmed_preview(conn, btc_id)
        assert frozen is not None
        assert Decimal(str(frozen["entry"])) == ENTRY
        assert Decimal(str(frozen["stop"])) == stop

        eth_id = new_preview_id()
        eth = _preview_body(fp, symbol="ETHUSDT", qty=qty, entry=ENTRY, stop=stop, fee=fee)
        stored = store_quick_preview(
            conn,
            preview_id=eth_id,
            preview=eth,
            confirmation_id="c1",
            expires_at_ms=WALL + 600_000,
            now_ms=WALL,
            symbol="ETHUSDT",
            admission=_admission(fp),
            quote=_quote(symbol="ETHUSDT"),
            bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
        )
        if stored is None:
            second = _admit_paper(
                conn,
                fp,
                _claim(fp, preview_id=eth_id, symbol="ETHUSDT"),
                preview=eth,
                symbol="ETHUSDT",
            )
            assert second.ok is False
            assert second.reason == "quick_cap"
        else:
            assert stored == "quick_cap"
        eth_fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=?",
            (eth_id,),
        ).fetchone()
        assert eth_fills is not None and int(eth_fills["n"]) == 0
        lives = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_intent WHERE venue='paper' AND state='OPEN'"
        ).fetchone()
        assert lives is not None and int(lives["n"]) == 1
    finally:
        conn.close()


def test_fresh_mark_refuses_quote_whose_fetch_age_plus_delay_exceeds_ttl(
    tmp_path: Path,
) -> None:
    conn, fp = _armed(tmp_path, "quote-age.db")
    try:
        claim_now = WALL + 1_500
        preview_id = new_preview_id()
        preview = _preview_body(fp)
        _store(conn, preview_id, fp, preview=preview)
        stale_quote = PaperQuote(
            bid=ENTRY - Decimal("0.01"),
            ask=ENTRY + Decimal("0.01"),
            last=ENTRY,
            age_ms=2_000,
            symbol="BTCUSDT",
            observed_ts_ms=WALL,
        )
        claim = PaperClaim(
            preview_id=preview_id,
            confirmation_id="c1",
            mark=_mark(source_ts=WALL, observed_ts=WALL),
            quote=stale_quote,
            bracket=PaperBracket(leverage=LEV, maint_margin_ratio=Decimal("0.004")),
            admission=_admission(fp),
            mode="dryrun",
            cfg_version=1,
            confirmed_at_ms=WALL,
            clock_ms=lambda: claim_now,
        )
        result = _admit_paper(conn, fp, claim, preview=preview, now_wall_ms=WALL)
        assert result.ok is False
        assert result.reason == "paper_quote_stale"
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent").fetchone()["n"] == 0
    finally:
        conn.close()


_MARGIN_LEV = 1
_FIRST_QTY = Decimal("80")
_SECOND_QTY = Decimal("40")
_FIT_QTY = Decimal("15")
_LONG_STOP = Decimal("99.5")
_SHORT_STOP = Decimal("100.5")


def _claim_1x(
    fp: str,
    *,
    preview_id: str,
    symbol: str,
) -> PaperClaim:
    return PaperClaim(
        preview_id=preview_id,
        confirmation_id="c1",
        mark=_mark(symbol=symbol),
        quote=_quote(symbol=symbol),
        bracket=PaperBracket(leverage=_MARGIN_LEV, maint_margin_ratio=Decimal("0.004")),
        admission=_admission(fp),
        mode="dryrun",
        cfg_version=1,
        confirmed_at_ms=WALL,
        clock_ms=lambda: WALL,
    )


def _store_1x(
    conn: sqlite3.Connection,
    preview_id: str,
    preview: dict[str, Any],
    *,
    symbol: str,
) -> str | None:
    return store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=preview,
        confirmation_id="c1",
        expires_at_ms=WALL + 600_000,
        now_ms=WALL,
        symbol=symbol,
        admission=_admission(str(preview["account_fp"])),
        quote=_quote(symbol=symbol),
        bracket=PaperBracket(leverage=_MARGIN_LEV, maint_margin_ratio=Decimal("0.004")),
    )


def _admit_first_margin_long(conn: sqlite3.Connection, fp: str) -> str:
    preview_id = new_preview_id()
    preview = _preview_body(
        fp,
        symbol="BTCUSDT",
        qty=_FIRST_QTY,
        stop=_LONG_STOP,
        leverage=_MARGIN_LEV,
    )
    stored = _store_1x(conn, preview_id, preview, symbol="BTCUSDT")
    assert stored is None, stored
    first = _admit_paper(
        conn,
        fp,
        _claim_1x(fp, preview_id=preview_id, symbol="BTCUSDT"),
        preview=preview,
    )
    assert first.ok, first.reason
    plan = conn.execute(
        "SELECT planned_margin FROM assist_quick_intent_plan WHERE intent_id=?",
        (preview_id,),
    ).fetchone()
    assert plan is not None
    assert Decimal(str(plan["planned_margin"])) == Decimal("8000")
    return preview_id


def test_held_paper_margin_refuses_second_preview_over_available(tmp_path: Path) -> None:
    """10,000 available and 8,000 already held cannot preview a 4,000 margin short."""
    conn, fp = _armed(tmp_path, "margin-preview.db")
    try:
        first_id = _admit_first_margin_long(conn, fp)
        eth_id = new_preview_id()
        eth = _preview_body(
            fp,
            symbol="ETHUSDT",
            side="short",
            qty=_SECOND_QTY,
            stop=_SHORT_STOP,
            leverage=_MARGIN_LEV,
        )
        assert paper_margin(qty=_SECOND_QTY, entry=ENTRY, leverage=_MARGIN_LEV) == Decimal("4000")
        stored = _store_1x(conn, eth_id, eth, symbol="ETHUSDT")
        assert stored == "margin_insufficient"
        lives = conn.execute(
            "SELECT intent_id, state FROM assist_quick_intent WHERE venue='paper'"
        ).fetchall()
        assert [(str(row["intent_id"]), str(row["state"])) for row in lives] == [(first_id, "OPEN")]
    finally:
        conn.close()


def test_held_paper_margin_refuses_confirm_of_preview_created_before_first_admit(
    tmp_path: Path,
) -> None:
    """A preview stored while the book was empty still refuses once 8,000 is held."""
    conn, fp = _armed(tmp_path, "margin-confirm.db")
    try:
        eth_id = new_preview_id()
        eth = _preview_body(
            fp,
            symbol="ETHUSDT",
            side="short",
            qty=_SECOND_QTY,
            stop=_SHORT_STOP,
            leverage=_MARGIN_LEV,
        )
        stored = _store_1x(conn, eth_id, eth, symbol="ETHUSDT")
        assert stored is None, stored
        first_id = _admit_first_margin_long(conn, fp)
        second = _admit_paper(
            conn,
            fp,
            _claim_1x(fp, preview_id=eth_id, symbol="ETHUSDT"),
            preview=eth,
            symbol="ETHUSDT",
        )
        assert second.ok is False
        assert second.reason == "margin_insufficient"
        eth_fills = conn.execute(
            "SELECT COUNT(*) AS n FROM assist_quick_fill WHERE intent_id=?",
            (eth_id,),
        ).fetchone()
        assert eth_fills is not None and int(eth_fills["n"]) == 0
        lives = conn.execute(
            "SELECT intent_id, state FROM assist_quick_intent WHERE venue='paper'"
        ).fetchall()
        assert [(str(row["intent_id"]), str(row["state"])) for row in lives] == [(first_id, "OPEN")]
    finally:
        conn.close()


def test_held_paper_margin_allows_second_position_that_fits(tmp_path: Path) -> None:
    """8,000 held plus 1,500 proposed still fits 10,000 available."""
    conn, fp = _armed(tmp_path, "margin-fit.db")
    try:
        first_id = _admit_first_margin_long(conn, fp)
        eth_id = new_preview_id()
        eth = _preview_body(
            fp,
            symbol="ETHUSDT",
            side="short",
            qty=_FIT_QTY,
            stop=_SHORT_STOP,
            leverage=_MARGIN_LEV,
        )
        assert paper_margin(qty=_FIT_QTY, entry=ENTRY, leverage=_MARGIN_LEV) == Decimal("1500")
        stored = _store_1x(conn, eth_id, eth, symbol="ETHUSDT")
        assert stored is None, stored
        second = _admit_paper(
            conn,
            fp,
            _claim_1x(fp, preview_id=eth_id, symbol="ETHUSDT"),
            preview=eth,
            symbol="ETHUSDT",
        )
        assert second.ok, second.reason
        lives = conn.execute(
            "SELECT symbol, state FROM assist_quick_intent WHERE venue='paper' ORDER BY symbol"
        ).fetchall()
        assert [(str(row["symbol"]), str(row["state"])) for row in lives] == [
            ("BTCUSDT", "OPEN"),
            ("ETHUSDT", "OPEN"),
        ]
        assert first_id
    finally:
        conn.close()
