"""PR-T2b: Telegram qt: tap for one demo Quick entry. MockTransport only."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
from tests.quick_live.support import arm, connect, write_guard_heartbeat
from tests.quick_live.test_demo_entry import _MockDemo
from tests.quick_live.test_ledger import _relax_policy

from jarvise_assist.listen import process_update
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.protect_pool import default_writer_factory
from jarvise_assist.quick_live.repo import set_inert_override
from jarvise_assist.quick_m1a1 import _quoted_markup_for_card
from jarvise_assist.venue_window import set_window_state

NOW_SKEW_MS = 0


def _now() -> int:
    return int(time.time() * 1000) + NOW_SKEW_MS


class _Hosts:
    def __init__(self, demo: _MockDemo) -> None:
        self.demo = demo
        self.seen: list[tuple[str, str, bool]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host or ""
        signed = "signature" in request.url.params or "X-MBX-APIKEY" in request.headers
        self.seen.append((host, request.url.path, signed))
        if host == "fapi.binance.com":
            if signed:
                return httpx.Response(401, json={"code": -2015, "msg": "mainnet signed refused"})
            if request.url.path == "/fapi/v1/exchangeInfo":
                return self.demo.handler(request)
            if request.url.path == "/fapi/v1/premiumIndex":
                return httpx.Response(200, json={"symbol": "BTCUSDT", "markPrice": self.demo.mark})
            return httpx.Response(200, json={})
        if host == "demo-fapi.binance.com":
            return self.demo.handler(request)
        return httpx.Response(500, json={"msg": "unexpected host"})


def _env(monkeypatch: pytest.MonkeyPatch, db: Path) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setenv("JARVISE_DB", str(db))
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "testnet")
    monkeypatch.setenv("JARVISE_QUICK_GUARD", "on")
    monkeypatch.setenv("BINANCE_API_KEY", "read-key-demo")
    monkeypatch.setenv("BINANCE_API_SECRET", "read-secret-demo")
    monkeypatch.setenv("BINANCE_TRADE_API_KEY", "trade-key-demo")
    monkeypatch.setenv("BINANCE_TRADE_API_SECRET", "trade-secret-demo")
    monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.delenv("BINANCE_TRADE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setattr(
        "jarvise_assist.quick_live.demo_entry.kill_switch_state",
        lambda strict=True: {"known": True, "engaged": False, "reason": None, "error": None},
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_live.demo_entry.effective_window_state",
        lambda: "blocked",
    )
    monkeypatch.setattr(
        "jarvise_assist.quick_live.demo_telegram.effective_window_state",
        lambda: "blocked",
    )


def _ready(tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, str, _Hosts]:
    db = tmp_path / name
    _env(monkeypatch, db)
    conn = connect(tmp_path, name)
    arm(
        conn,
        venue="demo",
        trade_key_fp=key_fingerprint("demo", "trade-key-demo"),
        read_key_fp=key_fingerprint("demo", "read-key-demo"),
    )
    fp = str(
        conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()[
            "account_fp"
        ]
    )
    _relax_policy(conn)
    set_inert_override(conn, "quick_bot_enabled", "on", _now(), source="test")
    write_guard_heartbeat(conn, _now())
    set_window_state(
        conn,
        state="blocked",
        confirm="venue-window:blocked",
        reason="demo telegram test",
        now_ms=_now(),
        set_by="test",
    )
    demo = _MockDemo(mark="100")
    demo.now = _now()
    hosts = _Hosts(demo)

    def _open(_settings: object) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(hosts.handler), trust_env=False)

    monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _open)
    monkeypatch.setattr("jarvise_assist.quick_live.cli.open_quick_client", _open, raising=False)
    return conn, fp, hosts


def _card(conn: Any, card_id: str = "abcd1234") -> None:
    now = _now()
    conn.execute(
        """
        INSERT INTO assist_quick_card (
            id, side, symbol, stop_kind, stop_value, status, quoted_at_ms,
            quote_entry, quote_stop, quote_qty, created_at_ms, updated_at_ms
        ) VALUES (?, 'long', 'BTCUSDT', 'price', '95', 'quoted', ?, 100, 95, 0.01, ?, ?)
        """,
        (card_id, now, now, now),
    )
    conn.commit()


def _tap(
    conn: Any, data: str, *, chat: int = 42, now_ms: int | None = None
) -> tuple[list[str], dict[str, Any]]:
    sent: list[str] = []

    def send(text: str, **_kw: Any) -> int:
        sent.append(text)
        return len(sent)

    def answer(_cq: str, *, text: str | None = None) -> bool:
        del text
        return True

    out = process_update(
        conn,
        {
            "callback_query": {
                "id": f"cq-{data}",
                "data": data,
                "message": {"chat": {"id": chat}, "message_id": 1},
            }
        },
        send=send,
        answer=answer,
        now_ms_value=_now() if now_ms is None else now_ms,
    )
    return sent, out


def test_writer_factory_loads_trade_pem_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, fp, _hosts = _ready(tmp_path, "pem.db", monkeypatch)
    pem = tmp_path / "trade.pem"
    key = ed25519.Ed25519PrivateKey.generate()
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    monkeypatch.setenv("BINANCE_TRADE_PRIVATE_KEY_PATH", str(pem))
    monkeypatch.delenv("BINANCE_TRADE_API_SECRET", raising=False)
    try:
        writer, reason = default_writer_factory("demo", conn, fp)
        assert reason is None and writer is not None
        writer.dispose()
        enc = tmp_path / "trade-enc.pem"
        enc.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.BestAvailableEncryption(b"trade-pass"),
            )
        )
        monkeypatch.setenv("BINANCE_TRADE_PRIVATE_KEY_PATH", str(enc))
        monkeypatch.setenv("BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE", "trade-pass")
        writer, reason = default_writer_factory("demo", conn, fp)
        assert reason is None and writer is not None
        writer.dispose()
    finally:
        conn.close()


def test_card_preview_confirm_hits_demo_host_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp, hosts = _ready(tmp_path, "flow.db", monkeypatch)
    try:
        _card(conn)
        markup = _quoted_markup_for_card(
            conn,
            "abcd1234",
            {"symbol": "BTCUSDT", "side": "long", "size_mode": "risk", "quote_entry": 100, "quote_stop": 95},
        )
        labels = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
        assert "🧪 TESTNET ให้บอทเข้า" in labels
        assert "🧪 DRY-RUN ให้บอทเข้า" not in labels
        sent, preview = _tap(conn, "qt:p:abcd1234")
        assert preview.get("ok") is True, preview
        assert sent and sent[0].startswith("🧪 TESTNET")
        preview_id = str(preview["preview_id"])
        sent, confirmed = _tap(conn, f"qt:y:{preview_id}")
        assert confirmed.get("ok") is True, (confirmed, sent)
        assert any("เข้าแล้ว" in text and "SL ✅ ยืนยันแล้ว" in text for text in sent)
        assert hosts.demo.triggers
        signed_mainnet = [row for row in hosts.seen if row[0] == "fapi.binance.com" and row[2]]
        assert signed_mainnet == []
        assert any(row[0] == "demo-fapi.binance.com" and row[1] == "/fapi/v1/order" for row in hosts.seen)
        before = len(
            [row for row in hosts.seen if row[1] == "/fapi/v1/order" and row[0] == "demo-fapi.binance.com"]
        )
        sent, replay = _tap(conn, f"qt:y:{preview_id}")
        assert replay.get("replay") is True
        assert any("กดไปแล้ว" in text for text in sent)
        after = len(
            [row for row in hosts.seen if row[1] == "/fapi/v1/order" and row[0] == "demo-fapi.binance.com"]
        )
        assert after == before
    finally:
        conn.close()


def test_cancel_and_foreign_chat_send_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp, hosts = _ready(tmp_path, "cancel.db", monkeypatch)
    try:
        _card(conn)
        _sent, preview = _tap(conn, "qt:p:abcd1234")
        preview_id = str(preview["preview_id"])
        _tap(conn, f"qt:n:{preview_id}")
        signed_before = [row for row in hosts.seen if row[2]]
        sent, refused = _tap(conn, f"qt:y:{preview_id}")
        assert refused.get("ok") is False
        assert [row for row in hosts.seen if row[2]] == signed_before
        foreign, out = _tap(conn, "qt:p:abcd1234", chat=99)
        assert out.get("ignored") == "foreign_chat"
        assert foreign == []
    finally:
        conn.close()


def test_dryrun_and_live_refuse_qt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp, hosts = _ready(tmp_path, "modes.db", monkeypatch)
    try:
        _card(conn)
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "testnet")
        monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "dryrun")
        markup = _quoted_markup_for_card(
            conn,
            "abcd1234",
            {"symbol": "BTCUSDT", "side": "long", "size_mode": "risk", "quote_entry": 100, "quote_stop": 95},
        )
        labels = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
        assert "🧪 TESTNET ให้บอทเข้า" not in labels
        signed_before = [row for row in hosts.seen if row[2]]
        sent, refused = _tap(conn, "qt:p:abcd1234")
        assert refused.get("ok") is False
        assert sent and sent[0].startswith("🧪 TESTNET")
        assert [row for row in hosts.seen if row[2]] == signed_before
        monkeypatch.setenv("JARVISE_QUICK_EXECUTE", "live")
        monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
        markup = _quoted_markup_for_card(
            conn,
            "abcd1234",
            {"symbol": "BTCUSDT", "side": "long", "size_mode": "risk", "quote_entry": 100, "quote_stop": 95},
        )
        labels = [btn["text"] for row in markup["inline_keyboard"] for btn in row]
        assert "🧪 TESTNET ให้บอทเข้า" not in labels
        sent, refused = _tap(conn, "qt:p:abcd1234")
        assert refused.get("ok") is False
    finally:
        conn.close()


def test_expired_confirm_and_testnet_qe_send_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, _fp, hosts = _ready(tmp_path, "expire.db", monkeypatch)
    try:
        _card(conn)
        _sent, preview = _tap(conn, "qt:p:abcd1234")
        preview_id = str(preview["preview_id"])
        signed_before = [row for row in hosts.seen if row[2]]
        sent, refused = _tap(conn, f"qt:y:{preview_id}", now_ms=_now() + 120_000)
        assert refused.get("ok") is False
        assert any("หมดอายุ" in text for text in sent)
        assert [row for row in hosts.seen if row[2]] == signed_before
        sent, qe = _tap(conn, "qe:p:abcd1234")
        assert qe.get("ok") is False
        assert [row for row in hosts.seen if row[2]] == signed_before
    finally:
        conn.close()


def test_key_fp_cli_prints_fingerprints_without_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from jarvise.cli import app

    conn, _fp, _hosts = _ready(tmp_path, "keyfp.db", monkeypatch)
    conn.close()
    result = CliRunner().invoke(
        app,
        ["assist", "quick-account", "key-fp", "--venue", "demo", "--db", str(tmp_path / "keyfp.db")],
    )
    assert result.exit_code == 0, result.output
    assert "trade-key-demo" not in result.output
    assert "read-key-demo" not in result.output
    assert key_fingerprint("demo", "trade-key-demo") in result.output
    assert '"match": true' in result.output or '"match":true' in result.output


def test_entry_timeout_is_unknown_and_margin_timeout_sends_no_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, _fp, hosts = _ready(tmp_path, "timeout.db", monkeypatch)
    original = hosts.demo.handler

    def entry_timeout(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/fapi/v1/order" and request.method == "POST":
            raise httpx.TimeoutException("entry")
        return original(request)

    hosts.handler = entry_timeout  # type: ignore[method-assign]
    try:
        _card(conn)
        _sent, preview = _tap(conn, "qt:p:abcd1234")
        sent, result = _tap(conn, f"qt:y:{preview['preview_id']}")
        assert result.get("ok") is False
        assert any("ยังไม่ทราบผล — บอทกำลังเช็ค (ไม่ต้องกดซ้ำ)" in text for text in sent)
        assert "ปฏิเสธ" not in "".join(sent)
    finally:
        conn.close()

    conn, _fp, hosts = _ready(tmp_path, "margin.db", monkeypatch)
    hosts.demo.margin_mode = "timeout"
    try:
        _card(conn, "abcd5678")
        _sent, preview = _tap(conn, "qt:p:abcd5678")
        sent, result = _tap(conn, f"qt:y:{preview['preview_id']}")
        assert result.get("ok") is False
        assert any("ยังไม่ส่งคำสั่งเข้า" in text for text in sent)
        row = conn.execute(
            "SELECT 1 FROM assist_quick_attempt WHERE intent_id=? AND leg='entry'",
            (preview["preview_id"],),
        ).fetchone()
        assert row is None
    finally:
        conn.close()
