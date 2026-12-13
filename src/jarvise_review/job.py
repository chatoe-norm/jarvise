"""Prepare and finish one reviewer claim. The Main card is never written."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from jarvise_ingest.db import transaction
from jarvise_review.bundle import build_review_bundle
from jarvise_review.message import send_owner_message
from jarvise_review.settings_view import review_int, review_text
from jarvise_review.spend import (
    budget_limits,
    claim_budget_alert,
    clamp_cost,
    deliver_alert,
    exposure_usd,
    reservation_allowed,
)
from jarvise_review.verdict import decide_output
from jarvise_trader.settings import TraderSettings

Send = Callable[[str], object]


def _release(conn: sqlite3.Connection, signal_id: str, now_ms: int) -> None:
    conn.execute(
        """
        UPDATE hermes_review
        SET status = 'released',
            verdict = 'cannot_assess',
            reserved_usd = 0,
            cost_usd = 0,
            finished_at_ms = ?
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (now_ms, signal_id),
    )


def release_expired(conn: sqlite3.Connection, now_ms: int, ttl_ms: int) -> None:
    rows = conn.execute(
        "SELECT signal_id, claimed_at_ms FROM hermes_review WHERE status = 'claimed'"
    ).fetchall()
    for row in rows:
        if now_ms - int(row["claimed_at_ms"]) >= ttl_ms:
            _release(conn, str(row["signal_id"]), now_ms)


def _next_signal(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        """
        SELECT id, symbol, side, entry, stop, target, sent_at_ms
        FROM assist_signal
        WHERE status = 'sent' AND sent_at_ms IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM hermes_review WHERE hermes_review.signal_id = assist_signal.id
          )
        ORDER BY sent_at_ms ASC, id ASC
        LIMIT 1
        """
    ).fetchone()


def _klines(conn: sqlite3.Connection, symbol: str, timeframe: str, limit: int) -> list[list[float]]:
    rows = conn.execute(
        """
        SELECT timestamp, open, high, low, close, volume
        FROM market_technicals
        WHERE symbol = ? AND timeframe = ?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol, timeframe, limit),
    ).fetchall()
    ordered = list(reversed(rows))
    return [
        [
            float(row[0]),
            float(row[1]),
            float(row[2]),
            float(row[3]),
            float(row[4]),
            0.0 if row[5] is None else float(row[5]),
        ]
        for row in ordered
    ]


def card_from_signal(conn: sqlite3.Connection, row: sqlite3.Row, settings: TraderSettings) -> dict[str, Any]:
    """Read closed candles. A missing account snapshot stays missing (fail closed)."""
    symbol = str(row["symbol"])
    limit_4h = review_int(settings, "REVIEWER_HISTORY_BARS_4H")
    limit_1h = review_int(settings, "REVIEWER_HISTORY_BARS_1H")
    klines: dict[str, list[list[float]]] = {
        "symbol_4h": _klines(conn, symbol, "4h", limit_4h),
        "symbol_1h": _klines(conn, symbol, "1h", limit_1h),
    }
    if symbol != "BTCUSDT":
        klines["btc_4h"] = _klines(conn, "BTCUSDT", "4h", limit_4h)
        klines["btc_1h"] = _klines(conn, "BTCUSDT", "1h", limit_1h)
    return {
        "symbol": symbol,
        "side": str(row["side"]),
        "entry": float(row["entry"]),
        "stop": float(row["stop"]),
        "tp": float(row["target"]),
        "as_of_ms": int(row["sent_at_ms"]),
        "klines": klines,
        "account_snapshot": None,
    }


def _store_bundle(
    conn: sqlite3.Connection, signal_id: str, card: Mapping[str, Any], settings: TraderSettings
) -> dict[str, Any]:
    bundle = build_review_bundle(card, settings)
    conn.execute(
        """
        UPDATE hermes_review
        SET bundle_json = ?
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (json.dumps(bundle, sort_keys=True, separators=(",", ":")), signal_id),
    )
    conn.commit()
    return bundle


def prepare_review(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    settings: TraderSettings,
    cards: Mapping[str, Mapping[str, Any]] | None = None,
    send: Send = send_owner_message,
) -> dict[str, Any] | None:
    """Claim the next sent signal, reserve budget, and freeze the bundle.

    ``REVIEWER_ENABLED`` 0 returns None and writes nothing. A second call for
    the same signal returns None and does not reserve again.
    """
    if review_int(settings, "REVIEWER_ENABLED") == 0:
        return None
    ttl_ms = review_int(settings, "REVIEWER_CLAIM_TTL_S") * 1000
    reserve, cap, alert_at = budget_limits(settings)
    model = review_text(settings, "REVIEWER_MODEL")
    alert: str | None = None
    claimed: tuple[str, str, sqlite3.Row] | None = None
    with transaction(conn):
        release_expired(conn, now_ms, ttl_ms)
        row = _next_signal(conn)
        if row is not None:
            exposure = exposure_usd(conn, now_ms)
            if not reservation_allowed(exposure, reserve, cap):
                alert = claim_budget_alert(conn, now_ms, exposure, alert_at)
            else:
                signal_id = str(row["id"])
                claim_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO hermes_review (
                        signal_id, claim_id, status, reserved_usd, cost_usd,
                        created_at_ms, claimed_at_ms, retry_count, fallback_used, cross_check
                    ) VALUES (?, ?, 'claimed', ?, 0, ?, ?, 0, 0, 0)
                    """,
                    (signal_id, claim_id, reserve, now_ms, now_ms),
                )
                alert = claim_budget_alert(conn, now_ms, exposure + reserve, alert_at)
                claimed = (signal_id, claim_id, row)
    try:
        if claimed is None:
            return None
        signal_id, claim_id, row = claimed
        try:
            if cards is not None and signal_id in cards:
                card: Mapping[str, Any] = cards[signal_id]
            else:
                card = card_from_signal(conn, row, settings)
            bundle = _store_bundle(conn, signal_id, card, settings)
        except Exception:
            with transaction(conn):
                _release(conn, signal_id, now_ms)
            raise
        return {"signal_id": signal_id, "claim_id": claim_id, "bundle": bundle, "model": model}
    finally:
        deliver_alert(alert, send)


def _cost(body: Mapping[str, Any], reserved: float) -> float:
    raw = body.get("cost_usd")
    usage = body.get("usage")
    if raw is None and isinstance(usage, Mapping):
        raw = usage.get("cost_usd", usage.get("cost"))
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return 0.0
    return clamp_cost(float(raw), reserved)


def _rejected(reason: str) -> dict[str, Any]:
    return {"ok": False, "rejected": True, "reason": reason, "sent": False, "retry_with": None}


def finish_review(
    conn: sqlite3.Connection,
    body: Mapping[str, Any] | None,
    *,
    now_ms: int,
    settings: TraderSettings,
    send: Send = send_owner_message,
) -> dict[str, Any]:
    """Re-read the stored bundle, settle the claim, and send at most one message."""
    if not isinstance(body, Mapping):
        return _rejected("bad_body")
    signal_id = body.get("signal_id")
    claim_id = body.get("claim_id")
    if not isinstance(signal_id, str) or signal_id == "" or not isinstance(claim_id, str) or claim_id == "":
        return _rejected("unknown_claim")
    ttl_ms = review_int(settings, "REVIEWER_CLAIM_TTL_S") * 1000
    primary = review_text(settings, "REVIEWER_MODEL")
    fallback_model = review_text(settings, "REVIEWER_FALLBACK_MODEL")
    timeout_s = review_int(settings, "REVIEWER_TIMEOUT_S")
    send_text: str | None = None
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM hermes_review WHERE signal_id = ?",
            (signal_id,),
        ).fetchone()
        if row is None or str(row["claim_id"]) != claim_id:
            result = _rejected("unknown_claim")
        elif now_ms - int(row["claimed_at_ms"]) >= ttl_ms and str(row["status"]) == "claimed":
            _release(conn, signal_id, now_ms)
            result = {
                "ok": True,
                "verdict": "cannot_assess",
                "expired": True,
                "sent": False,
                "retry_with": None,
                "cross_check": False,
            }
        elif str(row["status"]) != "claimed":
            result = {
                "ok": True,
                "duplicate": True,
                "verdict": row["verdict"],
                "sent": False,
                "retry_with": None,
                "cross_check": bool(row["cross_check"]),
            }
        else:
            stored = row["bundle_json"]
            bundle = json.loads(stored) if isinstance(stored, str) and stored else None
            if not isinstance(bundle, dict):
                _release(conn, signal_id, now_ms)
                result = {
                    "ok": True,
                    "verdict": "cannot_assess",
                    "sent": False,
                    "retry_with": None,
                    "cross_check": False,
                }
            else:
                fallback = body.get("fallback") is True
                decision = decide_output(
                    bundle,
                    raw=body.get("raw"),
                    model=body.get("model"),
                    fallback=fallback,
                    error=body.get("error"),
                    primary_model=primary,
                    fallback_model=fallback_model,
                    retry_count=int(row["retry_count"]),
                )
                if decision["action"] == "retry":
                    conn.execute(
                        """
                        UPDATE hermes_review
                        SET retry_count = 1
                        WHERE signal_id = ? AND status = 'claimed'
                        """,
                        (signal_id,),
                    )
                    result = {
                        "ok": True,
                        "retry_with": decision["retry_with"],
                        "sent": False,
                        "verdict": None,
                        "cross_check": False,
                    }
                elif decision["action"] == "refuse":
                    result = {
                        "ok": False,
                        "refused": True,
                        "reason": decision["reason"],
                        "sent": False,
                        "retry_with": None,
                    }
                else:
                    reserved = float(row["reserved_usd"])
                    cost = _cost(body, reserved) if decision["settle"] else 0.0
                    status = "finished" if decision["settle"] else "released"
                    run_id = body.get("run_id") if isinstance(body.get("run_id"), str) else None
                    conn.execute(
                        """
                        UPDATE hermes_review
                        SET status = ?,
                            verdict = ?,
                            cost_usd = ?,
                            reserved_usd = 0,
                            finished_at_ms = ?,
                            run_id = ?,
                            model = ?,
                            fallback_used = ?,
                            cross_check = ?
                        WHERE signal_id = ? AND status = 'claimed'
                        """,
                        (
                            status,
                            decision["verdict"],
                            cost,
                            now_ms,
                            run_id,
                            decision.get("model"),
                            1 if decision["fallback_used"] else 0,
                            1 if decision["cross_check"] else 0,
                            signal_id,
                        ),
                    )
                    result = {
                        "ok": True,
                        "verdict": decision["verdict"],
                        "cross_check": bool(decision["cross_check"]),
                        "flag": bool(decision["cross_check"]),
                        "fallback_used": bool(decision["fallback_used"]),
                        "sent": False,
                        "retry_with": None,
                        "cost_usd": cost,
                    }
                    if decision.get("send") and isinstance(decision.get("text"), str):
                        send_text = decision["text"]
    if send_text is not None:
        message_id = send(send_text)
        conn.execute(
            "UPDATE hermes_review SET sent_message_id = ? WHERE signal_id = ?",
            (message_id, signal_id),
        )
        conn.commit()
        result["sent"] = True
        result["sent_message_id"] = message_id
    result["timeout_s"] = timeout_s
    return result
