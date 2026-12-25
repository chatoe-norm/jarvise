"""PR-E1: fixture-only paper admission, synthetic journal, confirmed preview."""

from __future__ import annotations

import ast
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.support import connect
from tests.quick_live.test_ledger import WALL, ExchangeBook, _proposal, _relax_policy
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
from jarvise_assist.quick_live.client import PaperAdapter, SignedWriteRefused
from jarvise_assist.quick_live.ledger import admit_quick_entry, project
from jarvise_assist.quick_live.main_sweep import quick_sweep_exempt_ids
from jarvise_assist.quick_live.paper_sim import (
    PaperBracket,
    PaperClaim,
    PaperJournalReader,
    PaperQuote,
    arm_paper_account,
    confirmed_preview,
    new_preview_id,
    paper_key_fingerprints,
    store_quick_preview,
)
from jarvise_assist.quick_live.repo import set_account_label
from jarvise_assist.quick_review_ledger import load_bot_ledger
from jarvise_assist.shared_admission import quick_inflight
from jarvise_assist.store import insert_exec_intent
from jarvise_ingest.db import open_db

MARK = Decimal("100")
STOP = Decimal("95")
ENTRY = Decimal("100")
QTY = Decimal("1")
FEE_BPS = Decimal("6")


def _preview_body() -> dict[str, Any]:
    return {
        "origin": "quick",
        "symbol": "BTCUSDT",
        "side": "long",
        "qty": str(QTY),
        "entry": str(ENTRY),
        "stop": str(STOP),
        "leverage": 5,
        "cfg": {"quick_fee_bps_per_side": str(FEE_BPS)},
    }


def _claim(
    *, preview_id: str, confirmation_id: str = "c1", mark: Decimal | None = MARK, mark_ts: int = WALL
) -> PaperClaim:
    return PaperClaim(
        preview_id=preview_id,
        confirmation_id=confirmation_id,
        mark=mark,
        mark_ts_ms=mark_ts,
        quote=PaperQuote(bid=Decimal("99.99"), ask=Decimal("100.01"), last=MARK, age_ms=100),
        bracket=PaperBracket(leverage=5, maint_margin_ratio=Decimal("0.004")),
        mode="dryrun",
        cfg_version=1,
    )


def _armed(tmp_path: Path, name: str = "paper.db") -> tuple[sqlite3.Connection, str]:
    conn = connect(tmp_path, name)
    fp = arm_paper_account(conn, label="paper-owner", now_ms=WALL)
    _relax_policy(conn)
    return conn, fp


def _store(conn: sqlite3.Connection, preview_id: str, *, confirmation_id: str = "c1") -> None:
    store_quick_preview(
        conn,
        preview_id=preview_id,
        preview=_preview_body(),
        confirmation_id=confirmation_id,
        expires_at_ms=WALL + 600_000,
        now_ms=WALL,
        symbol="BTCUSDT",
    )


def _admit_paper(
    conn: sqlite3.Connection,
    fp: str,
    claim: PaperClaim,
    *,
    intent_id: str | None = None,
) -> Any:
    preview_id = intent_id or claim.preview_id
    return admit_quick_entry(
        conn,
        venue="paper",
        account_fp=fp,
        symbol="BTCUSDT",
        holder="paper-entry",
        now_wall_ms=WALL,
        now_mono_ms=5_000_000,
        proposal=_proposal(preview_id, risk="1"),
        reader=ExchangeBook(),
        paper_claim=claim,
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
        _store(conn, preview_id)
        result = _admit_paper(conn, fp, _claim(preview_id=preview_id))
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
        assert Decimal(str(fill["price"])) == MARK
        assert Decimal(str(fill["qty_signed"])) == QTY
        expected_fee = (QTY * MARK * FEE_BPS) / Decimal("10000")
        assert Decimal(str(fill["commission"])) == expected_fee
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
        assert reader.open_orders() == []
        queried = reader.query_order(client_order_id=str(entry["client_order_id"]))
        assert queried is not None
        assert queried["status"] == "FILLED"
    finally:
        conn.close()


def test_double_confirm_tap_admits_one_fill(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "double.db")
    try:
        preview_id = new_preview_id()
        _store(conn, preview_id)
        claim = _claim(preview_id=preview_id)
        first = _admit_paper(conn, fp, claim)
        second = _admit_paper(conn, fp, claim)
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
    try:
        _store(conn, preview_id)
        assert _admit_paper(conn, fp, _claim(preview_id=preview_id)).ok
    finally:
        conn.close()
    again = open_db(path)
    try:
        refused = _admit_paper(again, fp, _claim(preview_id=preview_id))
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
    finally:
        again.close()


@pytest.mark.parametrize(
    ("mark", "mark_ts"),
    (
        (None, WALL),
        (Decimal("0"), WALL),
        (Decimal("-1"), WALL),
        (MARK, WALL - 10_000),
    ),
)
def test_stale_or_invalid_mark_refuses_and_leaves_no_position(
    tmp_path: Path, mark: Decimal | None, mark_ts: int
) -> None:
    conn, fp = _armed(tmp_path, f"mark-{mark}-{mark_ts}.db")
    try:
        preview_id = new_preview_id()
        _store(conn, preview_id)
        result = _admit_paper(conn, fp, _claim(preview_id=preview_id, mark=mark, mark_ts=mark_ts))
        assert result.ok is False
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent_plan").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_fill").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_intent").fetchone()["n"] == 0
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_quick_identity").fetchone()["n"] == 0
    finally:
        conn.close()


def test_zero_signed_writes_and_paper_adapter_still_refuses(tmp_path: Path) -> None:
    conn, fp = _armed(tmp_path, "writes.db")
    try:
        preview_id = new_preview_id()
        _store(conn, preview_id)
        assert _admit_paper(conn, fp, _claim(preview_id=preview_id)).ok
        root = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "quick_live"
        for name in ("paper_sim.py", "ledger.py"):
            text = (root / name).read_text(encoding="utf-8")
            tree = ast.parse(text)
            called = {
                node.func.id
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            attrs = {
                node.func.attr
                for node in ast.walk(tree)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            }
            assert "run_fenced_dispatch" not in called
            assert "run_fenced_dispatch" not in attrs
            assert "BinanceTradeClient" not in text
            for banned in ("POST", "PUT", "PATCH", "DELETE"):
                assert f'"{banned}"' not in text
        assert conn.execute("SELECT COUNT(*) AS n FROM assist_exec_intent").fetchone()["n"] == 0
        tables = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for banned in (
            "assist_quick_registration",
            "assist_watch_position",
            "assist_watch_advice",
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
                return MARK

            def symbol_filters(self, symbol: str) -> Any:
                del symbol
                return None

            def usdt_wallet_and_available(self) -> tuple[Decimal, Decimal]:
                return (Decimal("0"), Decimal("0"))

        adapter = PaperAdapter(_Reads())
        with pytest.raises(SignedWriteRefused, match="market_order"):
            adapter.market_order(
                symbol="BTCUSDT",
                side="BUY",
                qty=QTY,
                client_id="jv-paper-en",
            )
    finally:
        conn.close()


def test_confirmed_preview_accessor_quick_legacy_and_fail_closed(tmp_path: Path) -> None:
    conn, _fp = _armed(tmp_path, "preview.db")
    try:
        preview_id = new_preview_id()
        _store(conn, preview_id)
        found = confirmed_preview(conn, preview_id)
        assert found is not None
        assert found["stop"] == str(STOP)
        assert found["entry"] == str(ENTRY)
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


def _seed_paper_book(conn: sqlite3.Connection, *, symbol: str = "DOGEUSDT") -> None:
    conn.execute(
        """
        INSERT INTO assist_quick_attempt (
            attempt_id, intent_id, venue, account_fp, symbol, leg, client_order_id,
            state, planned_slot, created_at_ms, updated_at_ms
        ) VALUES ('paper-sl0', 'qp_paperbook0001', 'paper', 'paperfp', ?, 'sl',
                  'jv-paperbook00-sl0', 'PLANNED', 'sl0', 1, 1)
        """,
        (symbol,),
    )
    conn.execute(
        """
        INSERT INTO assist_quick_order_ref (
            venue, account_fp, symbol, kind, exchange_id, attempt_id, intent_id,
            role, parent_exchange_id, created_at_ms
        ) VALUES ('paper', 'paperfp', ?, 'regular', '99', 'paper-sl0', 'qp_paperbook0001',
                  'created', NULL, 1)
        """,
        (symbol,),
    )
    conn.commit()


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
        _seed_paper_book(conn)
        assert quick_sweep_exempt_ids(conn, symbol="DOGEUSDT") == before_ids
        assert quick_inflight(conn, "live", live.account_fp, WALL) == before_live
        after_ledger = load_bot_ledger(conn, now_ms=WALL, venue="live")
        assert after_ledger.ok == before_ledger.ok
        assert after_ledger.reason == before_ledger.reason
    finally:
        conn.close()

    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    reset_trade_key_cache()
    happy = open_db(tmp_path / "happy.db")
    try:
        bar = _ms_bangkok(2026, 11, 2, 3, 0)
        _seed_doge_short(happy, ts=bar)
        _seed_paper_book(happy)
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
            happy,
            symbol="DOGEUSDT",
            side="short",
            trade=trade,
            now_ms_value=_ms_bangkok(2026, 11, 2, 8, 20),
        )
        assert preview["ok"] is True
        intent_id = preview["intent_id"]
        assert claim_exec_intent(happy, intent_id)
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
        result = run_entry_sequence(happy, intent_id, trade=trade)
        assert result.startswith("✅")
        post_paths = [path for method, path, _ in transport.calls if method == "POST"]
        assert post_paths[:5] == [
            "/fapi/v1/marginType",
            "/fapi/v1/leverage",
            "/fapi/v1/order",
            "/fapi/v1/algoOrder",
            "/fapi/v1/algoOrder",
        ]
    finally:
        happy.close()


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
    assert 'startswith("qe:")' not in listen
    assert "paper_claim" not in listen
