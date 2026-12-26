"""Tests for soft-fail Telegram notify."""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import httpx
import pytest

from jarvise_notify.telegram import (
    _header_symbol_text_link,
    edit_message,
    format_auto_decide_message,
    format_digest_message,
    format_enqueue_message,
    format_ingest_health_message,
    notify_auto_decide,
    notify_ingest_health,
    notify_pending_digest,
    notify_pending_enqueue,
    send_message,
    send_telegram_message,
)

_SOL_SHORT_CARD = "🔻 SOLUSDT · SHORT (4h)\nเข้า: 100"
_SOL_LINK = {
    "type": "text_link",
    "offset": 3,
    "length": 7,
    "url": "https://www.binance.com/en/futures/SOLUSDT",
}


def _ok_client() -> MagicMock:
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"ok": True, "result": {"message_id": 7}}
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    return client


def test_send_noop_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    client = MagicMock(spec=httpx.Client)
    assert send_telegram_message("hi", client=client) is False
    assert client.post.call_count == 0


def test_send_telegram_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    assert send_telegram_message("hello", client=client) is True
    assert client.post.call_count == 1
    url = client.post.call_args.args[0]
    assert "/bottok/sendMessage" in url
    assert "api.telegram.org" in url


def test_send_message_403_logs_description_without_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_token = "123456:FAKE-TOKEN-VALUE"
    fake_chat_id = "999001"
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", fake_token)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", fake_chat_id)
    mock_resp = MagicMock()
    mock_resp.status_code = 403
    mock_resp.json.return_value = {
        "ok": False,
        "error_code": 403,
        "description": "Forbidden: bot was blocked by the user",
    }
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    with caplog.at_level(logging.WARNING, logger="jarvise_notify.telegram"):
        assert send_message("hello", client=client) is None
    assert "Forbidden: bot was blocked by the user" in caplog.text
    assert fake_token not in caplog.text
    assert fake_chat_id not in caplog.text
    assert "api.telegram.org" not in caplog.text


def test_notify_enqueue_formats(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    row = {
        "id": "abc",
        "symbol": "BTCUSDT",
        "timeframe": "4h",
        "action": "long",
        "size_pct_equity": 5.0,
        "expires_at_ms": 99,
    }
    assert notify_pending_enqueue(row, client=client) is True
    text = client.post.call_args.kwargs["json"]["text"]
    assert "BTCUSDT" in text
    assert "abc" in text


def test_digest_empty_no_send(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    client = MagicMock(spec=httpx.Client)
    out = notify_pending_digest([], client=client)
    assert out["sent"] is False
    assert out["reason"] == "empty"
    assert client.post.call_count == 0


def test_digest_with_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    rows = [
        {
            "id": "1",
            "symbol": "ETHUSDT",
            "timeframe": "4h",
            "action": "long",
            "invalidation_price": 97.0,
            "size_pct_equity": 2,
        }
    ]
    out = notify_pending_digest(rows, client=client)
    assert out["sent"] is True
    assert out["count"] == 1
    assert "ETHUSDT" in format_digest_message(rows, total=1)
    assert "pending approval" in format_enqueue_message(rows[0]).lower()


def test_ingest_health_message_and_notify(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "ok": False,
        "timeframe": "4h",
        "symbols": {"BTCUSDT": {"rows": 217, "ema200_ready": 0, "newest_age_min": 12.0, "gaps": 0}},
        "alerts": ["BTCUSDT: ema_200 not ready (217 rows) — analyze stays flat"],
        "backfill_hint": "jarvise ingest --symbol BTCUSDT --timeframe 4h --since 2021-01-01 --skip-derivatives --json",
    }
    text = format_ingest_health_message(payload)
    assert "Jarvise ingest health (4h)" in text
    assert "ema_200 not ready" in text
    assert "--since 2021-01-01" in text

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert notify_ingest_health(payload) is False

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    assert notify_ingest_health(payload, client=client) is True
    assert notify_ingest_health({**payload, "ok": True, "alerts": []}, client=client) is False
    assert client.post.call_count == 1


def test_auto_decide_message_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = {"ok": False, "skipped": True, "reason": "live_trading_enabled", "model": "m"}
    assert "REFUSED" in format_auto_decide_message(refused)
    assert "JARVISE_LIVE_TRADING" in format_auto_decide_message(refused)

    payload = {
        "ok": True,
        "model": "anthropic/claude-sonnet-4.5",
        "approved": [{"id": "a", "symbol": "BTCUSDT", "reason": "ok", "fills": 1}],
        "rejected": [],
        "deferred": [{"id": "b", "symbol": "ETHUSDT", "reason": "auto:claude:error:status 503"}],
        "apply_failed": [{"id": "c", "symbol": "SOLUSDT", "error": "approval expired"}],
    }
    text = format_auto_decide_message(payload)
    assert "approved=1 rejected=0 deferred=1 failed=1" in text
    assert "DEFER ETHUSDT id=b" in text
    assert "FAILED SOLUSDT id=c" in text

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    assert notify_auto_decide(payload, client=client) is True
    quiet = {**payload, "deferred": [], "apply_failed": []}
    assert notify_auto_decide(quiet, client=client) is False
    assert notify_auto_decide(refused, client=client) is True
    assert client.post.call_count == 2


def test_auto_decide_crash_payload_notifies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "1")
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    client = MagicMock(spec=httpx.Client)
    client.post.return_value = mock_resp
    payload = {"ok": False, "error": "RuntimeError: boom", "paper_only": True}
    assert "CRASHED" in format_auto_decide_message(payload)
    assert notify_auto_decide(payload, client=client) is True


def _utf16_offset(text: str, index: int) -> int:
    return len(text[:index].encode("utf-16-le")) // 2


def test_header_link_card_short() -> None:
    assert _header_symbol_text_link("🔻 SOLUSDT · SHORT (4h)") == [_SOL_LINK]


def test_header_link_card_long() -> None:
    assert _header_symbol_text_link("🔺 SOLUSDT · LONG (4h)") == [_SOL_LINK]


def test_header_link_review() -> None:
    text = "🔍 รีวิว SOLUSDT SHORT  · ตรวจตอน 12:06 ICT"
    assert _header_symbol_text_link(text) == [
        {
            "type": "text_link",
            "offset": 9,
            "length": 7,
            "url": "https://www.binance.com/en/futures/SOLUSDT",
        }
    ]


def test_header_link_symbol_with_digits() -> None:
    assert _header_symbol_text_link("🔻 1000PEPEUSDT · SHORT (4h)") == [
        {
            "type": "text_link",
            "offset": 3,
            "length": 12,
            "url": "https://www.binance.com/en/futures/1000PEPEUSDT",
        }
    ]


def test_header_link_after_preceding_line() -> None:
    text = "note\n🔻 SOLUSDT · SHORT (4h)\nเข้า: 100"
    assert _header_symbol_text_link(text) == [
        {
            "type": "text_link",
            "offset": 8,
            "length": 7,
            "url": "https://www.binance.com/en/futures/SOLUSDT",
        }
    ]


def test_header_link_review_one_space_before_dot_is_ignored() -> None:
    text = "🔍 รีวิว SOLUSDT SHORT · ตรวจตอน 12:06 ICT"
    assert _header_symbol_text_link(text) == []


def test_header_link_plain_text_is_none() -> None:
    assert _header_symbol_text_link("hello") == []


def test_header_link_two_cards_joined_skips_reason_line() -> None:
    text = "\n\n".join(
        [
            "🔺 BTCUSDT · LONG (4h)\nเข้า: 100",
            "ETHUSDT · chased",
            "🔻 SOLUSDT · SHORT (4h)\nเข้า: 50",
        ]
    )
    btc_at = text.index("BTCUSDT")
    sol_at = text.index("SOLUSDT")
    eth_at = text.index("ETHUSDT")
    entities = _header_symbol_text_link(text)
    assert entities == [
        {
            "type": "text_link",
            "offset": _utf16_offset(text, btc_at),
            "length": _utf16_offset("BTCUSDT", len("BTCUSDT")),
            "url": "https://www.binance.com/en/futures/BTCUSDT",
        },
        {
            "type": "text_link",
            "offset": _utf16_offset(text, sol_at),
            "length": _utf16_offset("SOLUSDT", len("SOLUSDT")),
            "url": "https://www.binance.com/en/futures/SOLUSDT",
        },
    ]
    eth_offset = _utf16_offset(text, eth_at)
    eth_end = eth_offset + _utf16_offset("ETHUSDT", len("ETHUSDT"))
    for entity in entities:
        start = int(entity["offset"])
        end = start + int(entity["length"])
        assert end <= eth_offset or start >= eth_end


def test_send_message_card_header_includes_text_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    client = _ok_client()
    assert send_message(_SOL_SHORT_CARD, client=client) == 7
    body = client.post.call_args.kwargs["json"]
    assert body["entities"] == [_SOL_LINK]
    assert body["disable_web_page_preview"] is True
    assert "parse_mode" not in body
    assert body["text"] == _SOL_SHORT_CARD


def test_edit_message_card_header_includes_text_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    client = _ok_client()
    assert edit_message(9, _SOL_SHORT_CARD, client=client) is True
    body = client.post.call_args.kwargs["json"]
    assert body["entities"] == [_SOL_LINK]
    assert body["disable_web_page_preview"] is True
    assert "parse_mode" not in body
    assert body["text"] == _SOL_SHORT_CARD
    assert body["message_id"] == 9


def test_send_message_plain_text_body_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    client = _ok_client()
    assert send_message("hello", client=client) == 7
    assert client.post.call_args.kwargs["json"] == {
        "chat_id": "42",
        "text": "hello",
        "disable_web_page_preview": True,
    }


def test_edit_message_plain_text_body_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    client = _ok_client()
    assert edit_message(9, "hello", client=client) is True
    assert client.post.call_args.kwargs["json"] == {
        "chat_id": "42",
        "message_id": 9,
        "text": "hello",
        "disable_web_page_preview": True,
    }
