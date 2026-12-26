"""Prepare and finish one reviewer claim. The Main card is never written."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from jarvise.quick_projection import project_journal, project_quick_book
from jarvise_ingest.db import transaction
from jarvise_intel.receipt import read_receipt
from jarvise_intel.review_usage import run_tokens
from jarvise_intel.ticket import bundle_digest, issue_ticket
from jarvise_review.bundle import H1_MS, H4_MS, build_review_bundle
from jarvise_review.key_usage import (
    AFTER_FIELD,
    DELTA_FIELD,
    STATUS_FIELD,
    UsageReader,
    default_reader,
    observe_run,
    safe_read,
)
from jarvise_review.message import format_owner_message, send_owner_message
from jarvise_review.settings_view import review_int, review_text
from jarvise_review.snapshot import read_majors_book
from jarvise_review.spend import (
    budget_limits,
    claim_budget_alert,
    cost_overrun,
    deliver_alert,
    exposure_usd,
    month_key,
    reported_cost_usd,
    reservation_allowed,
    run_token_cap,
    settle_cost,
    valid_message_id,
    worst_case_fits,
)
from jarvise_review.verdict import decide_output
from jarvise_trader.settings import TraderSettings

Send = Callable[[str], object]
_BAR_MS = {"4h": H4_MS, "1h": H1_MS}
_TICKET_ENV = "JARVISE_HERMES_REVIEW_TICKET_KEY"


def _ticket_key() -> str:
    return os.environ.get(_TICKET_ENV, "").strip()


def _key_ok(key: str, settings: TraderSettings) -> bool:
    return len(key) >= review_int(settings, "REVIEWER_TICKET_KEY_MIN_CHARS")


def _sign(
    *,
    key: str,
    signal_id: str,
    claim_id: str,
    attempt: str,
    model: str,
    now_ms: int,
    settings: TraderSettings,
    bundle: Mapping[str, Any],
    max_tokens: int,
) -> str:
    return issue_ticket(
        key=key,
        signal_id=signal_id,
        claim_id=claim_id,
        attempt=attempt,
        model=model,
        now_ms=now_ms,
        # N2: a ticket never outlives its claim, so a claim that expired at
        # jobs (reservation spent) cannot still start a run.
        ttl_s=min(
            review_int(settings, "REVIEWER_TICKET_TTL_S"), review_int(settings, "REVIEWER_CLAIM_TTL_S")
        ),
        bundle_sha256=bundle_digest(bundle),
        max_tokens=max_tokens,
    )


def _refund_unstarted(conn: sqlite3.Connection, signal_id: str, now_ms: int) -> None:
    """Drop the open reservation. The settled cost stays. No Hermes run started."""
    conn.execute(
        """
        UPDATE hermes_review
        SET status = 'released',
            reserved_usd = 0,
            finished_at_ms = ?
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (now_ms, signal_id),
    )


# Item 2: a claim closed without the run's signed result books a provisional
# cost. delivery records it as "provisional:<micro-USD>" (no message is ever
# sent for such a row), so a late signed receipt for that attempt can book the
# real cost upward once. "reconciled" marks that it did.
_PROVISIONAL = "provisional:"
_RECONCILED = "reconciled"


def _keep_reservation(
    conn: sqlite3.Connection, signal_id: str, now_ms: int, cost: float, *, provisional: bool = True
) -> None:
    """An expired claim may have run. The open reservation is spent, not refunded.

    provisional False means the cost came from the run's own signed receipt.
    """
    delivery = _PROVISIONAL + str(int(round(cost * 1_000_000))) if provisional else "none"
    conn.execute(
        """
        UPDATE hermes_review
        SET status = 'finished',
            verdict = 'cannot_assess',
            cost_usd = cost_usd + ?,
            reserved_usd = 0,
            finished_at_ms = ?,
            delivery = ?
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (cost, now_ms, delivery, signal_id),
    )


def _reconcile_late(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    body: Mapping[str, Any],
    primary: str,
    settings: TraderSettings,
    status_code: int,
) -> tuple[dict[str, Any], str | None] | None:
    """Item 2: book a late signed result for a provisionally closed attempt.

    Only the attempt that was open when the claim closed (a close does not
    change retry_count), and only once. The cost never goes down: the
    provisional amount is the floor. None when nothing applies.

    Round 6: only a signed 200 that carries usage (tokens or a dollar cost)
    may use the one-time reconcile, so a 5xx or empty receipt cannot burn it
    before the real 200 arrives. The alert covers the token-only breach too.
    """
    delivery = row["delivery"]
    if not isinstance(delivery, str) or not delivery.startswith(_PROVISIONAL):
        return None
    if body.get("attempt") != _row_attempt(row):
        return None
    if status_code != 200 or (run_tokens(body.get("usage")) <= 0 and reported_cost_usd(body) is None):
        return None
    try:
        booked = int(delivery[len(_PROVISIONAL) :]) / 1_000_000
    except ValueError:
        return None
    cost, _basis = settle_cost(body, booked, _attempt_model(row, primary), settings)
    extra = round(max(cost - booked, 0.0), 6)
    conn.execute(
        """
        UPDATE hermes_review
        SET cost_usd = cost_usd + ?,
            delivery = ?
        WHERE signal_id = ? AND delivery = ?
        """,
        (extra, _RECONCILED, str(row["signal_id"]), delivery),
    )
    result = {
        "ok": True,
        "duplicate": True,
        "reconciled": True,
        "sent": False,
        "retry_with": None,
        "cost_usd": round(float(row["cost_usd"]) + extra, 6),
    }
    return result, _breach_text(body, cost, booked)


def release_expired(conn: sqlite3.Connection, now_ms: int, ttl_ms: int, settings: TraderSettings) -> None:
    rows = conn.execute(
        "SELECT signal_id, claimed_at_ms, reserved_usd, model FROM hermes_review WHERE status = 'claimed'"
    ).fetchall()
    for row in rows:
        if now_ms - int(row["claimed_at_ms"]) < ttl_ms:
            continue
        model = (
            str(row["model"]) if isinstance(row["model"], str) else review_text(settings, "REVIEWER_MODEL")
        )
        cost, _basis = settle_cost({}, float(row["reserved_usd"]), model, settings)
        _keep_reservation(conn, str(row["signal_id"]), now_ms, cost)


def _watermark(settings: TraderSettings, now_ms: int) -> int:
    start = review_int(settings, "REVIEWER_START_AT_MS")
    if start == 0:
        return now_ms - review_int(settings, "REVIEWER_MAX_CARD_AGE_S") * 1000
    return start


_METER = "meter:openrouter_key"
_METER_BOOKED = "booked_micro:"


def _unmetered_gap(conn: sqlite3.Connection, before: float) -> float:
    """MED late billing: key usage that no run's delta or booking covered.

    The meter keeps the key total at the last before-read and the sum of every
    booked reviewer cost at that moment. Claims are serialized, so at the next
    before-read the key may only have moved by what was booked since, plus
    billing nobody saw: a run billed after its after-read, a run whose claim
    closed without a read, or a late reconcile that read no delta. That rest
    is the gap. A shortfall (a provisional reservation above the real cost) is
    not refunded, so the gap is never negative.
    """
    meter = conn.execute(
        "SELECT total_usd, delivery_error FROM hermes_review_budget_alert WHERE month_key = ?", (_METER,)
    ).fetchone()
    if meter is None or not isinstance(meter[1], str) or not meter[1].startswith(_METER_BOOKED):
        return 0.0
    booked = float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM hermes_review").fetchone()[0])
    try:
        base_booked = int(meter[1][len(_METER_BOOKED) :]) / 1_000_000
    except ValueError:
        base_booked = booked
    accounted = float(meter[0]) + (booked - base_booked)
    return max(round(before - accounted, 6), 0.0)


def _book_unmetered(conn: sqlite3.Connection, signal_id: str, before: float, now_ms: int, gap: float) -> None:
    """Book *gap* on the new claim and move the meter to this before-read.

    Round 7 MED: prepare computes the gap and counts it in the month-cap check
    before it claims, so late billing cannot push a new reservation past the
    cap. A refused claim leaves the meter where it was, so the same gap counts
    again at the next prepare until a claim books it.
    """
    if gap > 0:
        conn.execute(
            "UPDATE hermes_review SET cost_usd = cost_usd + ? WHERE signal_id = ? AND status = 'claimed'",
            (gap, signal_id),
        )
        print(f"reviewer unmetered key usage {gap:.6f} USD booked on the new claim", flush=True)
    booked = float(conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM hermes_review").fetchone()[0])
    conn.execute(
        """
        INSERT INTO hermes_review_budget_alert (month_key, sent_at_ms, total_usd, delivery, delivery_error)
        VALUES (?, ?, ?, 'meter', ?)
        ON CONFLICT(month_key) DO UPDATE SET
            sent_at_ms = excluded.sent_at_ms,
            total_usd = excluded.total_usd,
            delivery_error = excluded.delivery_error
        """,
        (_METER, now_ms, before, _METER_BOOKED + str(int(round(booked * 1_000_000)))),
    )


def _meter_marker(conn: sqlite3.Connection) -> tuple[Any, ...]:
    """r7 LOW 3: what a before-read is measured against.

    The meter row, the claims made and the cost booked. Prepare records this
    before it reads the key and claims only if it is unchanged after, so a
    claim or a booking that lands during the read cannot leave a stale
    before-read on the new claim.
    """
    meter = conn.execute(
        "SELECT total_usd, delivery_error FROM hermes_review_budget_alert WHERE month_key = ?", (_METER,)
    ).fetchone()
    totals = conn.execute(
        "SELECT COALESCE(SUM(claim_attempts), 0), COALESCE(SUM(cost_usd), 0) FROM hermes_review"
    ).fetchone()
    return (None if meter is None else tuple(meter), tuple(totals))


def _claim_open(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM hermes_review WHERE status = 'claimed' LIMIT 1").fetchone() is not None


def _next_signal(conn: sqlite3.Connection, now_ms: int, settings: TraderSettings) -> sqlite3.Row | None:
    """Next card with a sent time at or after the watermark. Status may have moved on."""
    floor = _watermark(settings, now_ms)
    attempts = review_int(settings, "REVIEWER_MAX_CLAIM_ATTEMPTS")
    return conn.execute(
        """
        SELECT assist_signal.id, assist_signal.symbol, assist_signal.side,
               assist_signal.entry, assist_signal.stop, assist_signal.target,
               assist_signal.sent_at_ms
        FROM assist_signal
        LEFT JOIN hermes_review ON hermes_review.signal_id = assist_signal.id
        WHERE assist_signal.sent_at_ms IS NOT NULL
          AND assist_signal.sent_at_ms >= ?
          AND (
              hermes_review.signal_id IS NULL
              OR (hermes_review.status = 'unclaimed' AND hermes_review.claim_attempts < ?)
          )
        ORDER BY assist_signal.sent_at_ms ASC, assist_signal.id ASC
        LIMIT 1
        """,
        (floor, attempts),
    ).fetchone()


def _klines(
    conn: sqlite3.Connection,
    symbol: str,
    timeframe: str,
    limit: int,
    as_of_ms: int,
) -> list[list[float]]:
    step = _BAR_MS[timeframe]
    rows = conn.execute(
        """
        SELECT timestamp, open, high, low, close, volume
        FROM market_technicals
        WHERE symbol = ? AND timeframe = ? AND timestamp + ? <= ?
        ORDER BY timestamp DESC
        LIMIT ?
        """,
        (symbol, timeframe, step, as_of_ms, limit),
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


def card_from_signal(
    conn: sqlite3.Connection,
    row: Mapping[str, Any],
    settings: TraderSettings,
    *,
    now_ms: int,
    as_of_ms: int | None = None,
    mode: str = "main",
) -> dict[str, Any]:
    """Closed bars through the requested time (default: send time) and a read-only snapshot."""
    symbol = str(row["symbol"])
    as_of = int(row["sent_at_ms"]) if as_of_ms is None else as_of_ms
    resolved = mode if mode in {"main", "quick"} else "main"
    limit_4h = review_int(settings, "REVIEWER_HISTORY_BARS_4H")
    limit_1h = review_int(settings, "REVIEWER_HISTORY_BARS_1H")
    klines: dict[str, list[list[float]]] = {
        "symbol_4h": _klines(conn, symbol, "4h", limit_4h, as_of),
        "symbol_1h": _klines(conn, symbol, "1h", limit_1h, as_of),
    }
    if symbol != "BTCUSDT":
        klines["btc_4h"] = _klines(conn, "BTCUSDT", "4h", limit_4h, as_of)
        klines["btc_1h"] = _klines(conn, "BTCUSDT", "1h", limit_1h, as_of)
    book = project_quick_book(conn, as_of_ms=as_of)
    journal = project_journal(conn, as_of_ms=as_of)
    snapshot, problem = read_majors_book(settings, now_ms)
    card: dict[str, Any] = {
        "symbol": symbol,
        "side": str(row["side"]),
        "entry": float(row["entry"]),
        "stop": float(row["stop"]),
        "tp": float(row["target"]),
        "as_of_ms": as_of,
        "klines": klines,
        "account_snapshot": snapshot,
        "mode": resolved,
        "quick_snapshot": {
            "status": book["status"],
            "as_of_ms": book["as_of_ms"],
            "reason": book.get("reason"),
            "positions": book["positions"],
            "orders": book["orders"],
            "truncated": bool(book.get("truncated")),
            "coverage_claim": "recorded_only",
        },
        "journal": journal["rows"],
        "journal_status": journal["status"],
    }
    if snapshot is None and isinstance(problem, str) and problem:
        card["account_snapshot_problem"] = problem
    return card


def _store_bundle(
    conn: sqlite3.Connection, signal_id: str, card: Mapping[str, Any], settings: TraderSettings
) -> dict[str, Any]:
    mode = str(card.get("mode") or "main")
    bundle = build_review_bundle(card, settings, mode=mode)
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


def _claim_row(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    now_ms: int,
    reserve: float,
) -> tuple[str, str]:
    signal_id = str(row["id"])
    claim_id = uuid.uuid4().hex
    existing = conn.execute(
        "SELECT status, claim_attempts FROM hermes_review WHERE signal_id = ?",
        (signal_id,),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO hermes_review (
                signal_id, claim_id, status, reserved_usd, cost_usd,
                created_at_ms, claimed_at_ms, retry_count, fallback_used, cross_check,
                claim_attempts
            ) VALUES (?, ?, 'claimed', ?, 0, ?, ?, 0, 0, 0, 1)
            """,
            (signal_id, claim_id, reserve, now_ms, now_ms),
        )
        return signal_id, claim_id
    conn.execute(
        """
        UPDATE hermes_review
        SET claim_id = ?,
            status = 'claimed',
            reserved_usd = ?,
            claimed_at_ms = ?,
            retry_count = 0,
            claim_attempts = claim_attempts + 1,
            finished_at_ms = NULL
        WHERE signal_id = ? AND status = 'unclaimed'
        """,
        (claim_id, reserve, now_ms, signal_id),
    )
    return signal_id, claim_id


def prepare_review(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    settings: TraderSettings,
    cards: Mapping[str, Mapping[str, Any]] | None = None,
    send: Send = send_owner_message,
    read_usage: UsageReader | None = None,
) -> dict[str, Any] | None:
    """Claim the next eligible signal, reserve budget, and freeze the bundle.

    ``REVIEWER_ENABLED`` 0 returns None and claims nothing. A short or empty
    ticket key does the same, so a misconfigured signer does not burn budget.
    Round 6 drain: both still expire claims past their TTL, so with the
    reviewer off the n8n tick empties the open claims and admits none.

    N4: the OpenRouter key's usage is read before the claim and stored on it,
    so finish can book the delta. No key or a failed read stores NULL, and
    finish then settles without a trusted delta (see settle_cost).

    Round 7 MED: the key is read before the month-cap check, and the meter
    gap (late billing since the last before-read) counts in that check. The
    read happens only when a card could be claimed, so idle ticks make no
    OpenRouter call.
    """
    ttl_ms = review_int(settings, "REVIEWER_CLAIM_TTL_S") * 1000
    key = _ticket_key()
    if review_int(settings, "REVIEWER_ENABLED") == 0 or not _key_ok(key, settings):
        with transaction(conn):
            release_expired(conn, now_ms, ttl_ms, settings)
        return None
    reserve, cap, alert_at = budget_limits(settings)
    model = review_text(settings, "REVIEWER_MODEL")
    max_tokens = run_token_cap(model, reserve, settings)
    fallback = review_text(settings, "REVIEWER_FALLBACK_MODEL")
    if max_tokens is None or not worst_case_fits((model, fallback), reserve, settings):
        # N3: no enforceable per-run cap. F2: a run could bill more than it
        # reserves at these prices. LOW 12: still drain, and tell the owner once a month.
        with transaction(conn):
            release_expired(conn, now_ms, ttl_ms, settings)
        print("reviewer worst case over reserve", flush=True)
        _setup_alert(
            conn,
            f"refusal:worst_case:{month_key(now_ms)}",
            "LLM reviewer setup alert: no claim, because one run's worst case at the configured "
            "REVIEWER_PRICE_* is above REVIEWER_MAX_COST_PER_RUN_USD (or the model has no price). "
            "Further ticks this month get no message.",
            now_ms,
            send,
        )
        return None
    with transaction(conn):
        release_expired(conn, now_ms, ttl_ms, settings)
        # Round 6: one measurement window at a time. While a claim is open its
        # run may still bill, so a new before-read would split its cost.
        candidate = None if _claim_open(conn) else _next_signal(conn, now_ms, settings)
        marker = _meter_marker(conn)
    if candidate is None:
        return None
    usage_before = safe_read(default_reader() if read_usage is None else read_usage)
    alert: str | None = None
    claimed: tuple[str, str, sqlite3.Row] | None = None
    with transaction(conn):
        if _meter_marker(conn) != marker:
            # r7 LOW 3: something claimed or booked during the key read. The
            # next tick reads again; nothing is claimed on a stale reading.
            print("reviewer key read overlapped another claim; claim skipped this tick", flush=True)
            return None
        release_expired(conn, now_ms, ttl_ms, settings)
        row = None if _claim_open(conn) else _next_signal(conn, now_ms, settings)
        if row is not None:
            gap = 0.0 if usage_before is None else _unmetered_gap(conn, usage_before)
            exposure = exposure_usd(conn, now_ms) + gap
            if not reservation_allowed(exposure, reserve, cap):
                alert = claim_budget_alert(conn, now_ms, exposure, alert_at)
            else:
                signal_id, claim_id = _claim_row(conn, row, now_ms=now_ms, reserve=reserve)
                conn.execute(
                    """
                    UPDATE hermes_review SET model = ?, key_usage_before_usd = ?
                    WHERE signal_id = ? AND status = 'claimed'
                    """,
                    (model, usage_before, signal_id),
                )
                if usage_before is not None:
                    _book_unmetered(conn, signal_id, usage_before, now_ms, gap)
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
                card = card_from_signal(conn, dict(row), settings, now_ms=now_ms)
            bundle = _store_bundle(conn, signal_id, card, settings)
        except Exception:
            with transaction(conn):
                _refund_unstarted(conn, signal_id, now_ms)
            raise
        ticket = _sign(
            key=key,
            signal_id=signal_id,
            claim_id=claim_id,
            attempt="primary",
            model=model,
            now_ms=now_ms,
            settings=settings,
            bundle=bundle,
            max_tokens=max_tokens,
        )
        conn.commit()
        return {
            "signal_id": signal_id,
            "claim_id": claim_id,
            "bundle": bundle,
            "model": model,
            "attempt": "primary",
            "ticket": ticket,
        }
    finally:
        deliver_alert(conn, alert, now_ms, send)


def _rejected(reason: str) -> dict[str, Any]:
    return {"ok": False, "rejected": True, "reason": reason, "sent": False, "retry_with": None}


def _token_cap_text(tokens: int, cost: float, reserved: float) -> str:
    return (
        f"LLM token cap hit: run used {tokens} tokens, past its signed cap. "
        f"Booked {cost:.6f} USD of a {reserved:.6f} USD reservation; the output was dropped."
    )


def _overrun_text(cost: float, reserved: float) -> str:
    return f"LLM cost overrun: run cost {cost:.6f} USD exceeds reservation {reserved:.6f} USD."


def _breach_text(body: Mapping[str, Any], cost: float, reserved: float) -> str | None:
    """F9: the owner alert for a per-run cap breach on every settle path.

    The dollar overrun wins. A run hermes-ingest marked cost_cap (tokens past
    the signed cap) alerts even when it stayed under the reservation.
    """
    if cost_overrun(cost, reserved):
        return _overrun_text(cost, reserved)
    if body.get("error") == "cost_cap":
        return _token_cap_text(run_tokens(body.get("usage")), cost, reserved)
    return None


def _mark_delivery(
    conn: sqlite3.Connection,
    signal_id: str,
    *,
    delivery: str,
    error: str | None,
    message_id: int | None,
) -> None:
    conn.execute(
        """
        UPDATE hermes_review
        SET delivery = ?, delivery_error = ?, sent_message_id = ?
        WHERE signal_id = ?
        """,
        (delivery, error, message_id, signal_id),
    )
    conn.commit()


def _mark_overrun(conn: sqlite3.Connection, signal_id: str, delivery: str) -> None:
    conn.execute(
        "UPDATE hermes_review SET overrun_delivery = ? WHERE signal_id = ?",
        (delivery, signal_id),
    )
    conn.commit()


def _send_once(
    conn: sqlite3.Connection,
    signal_id: str,
    text: str,
    send: Send,
) -> dict[str, Any]:
    try:
        message_id = send(text)
    except Exception as exc:
        error = type(exc).__name__
        _mark_delivery(conn, signal_id, delivery="uncertain", error=error, message_id=None)
        return {"sent": False, "error": error}
    valid = valid_message_id(message_id)
    if valid is None:
        _mark_delivery(conn, signal_id, delivery="failed", error="delivery_failed", message_id=None)
        return {"sent": False, "error": "delivery_failed"}
    _mark_delivery(conn, signal_id, delivery="delivered", error=None, message_id=valid)
    return {"sent": True, "sent_message_id": valid}


def _send_overrun(conn: sqlite3.Connection, signal_id: str, text: str, send: Send) -> str | None:
    try:
        message_id = send(text)
    except Exception:
        _mark_overrun(conn, signal_id, "uncertain")
        return "overrun_uncertain"
    if valid_message_id(message_id) is None:
        _mark_overrun(conn, signal_id, "failed")
        return "overrun_failed"
    _mark_overrun(conn, signal_id, "delivered")
    return None


# N1: the only /review reply that proves no Hermes run started and none can
# start later. hermes-ingest spends the ticket before it takes the slot, so a
# 429 busy leaves nothing that can run. Every other failure, including an n8n
# timeout or reset with no reply, may have started a run. Only a signed
# receipt for the open attempt can prove it; relayed fields cannot.
_NOT_STARTED = frozenset({(429, "busy")})
# Decision c: hermes-ingest refused these after spending the ticket and before
# calling Hermes, and its signed receipt says so. The reservation is refunded,
# the card ends released, and the owner hears once per error per UTC month.
_PRE_HERMES = frozenset({"profile_or_key", "token_reuse", "model", "bundle_size"})
# Round 6: a ticket-store failure is not on that list. The store may have failed
# after the attempt was recorded elsewhere, or a run may have started, so the
# reservation stays spent; the owner hears once per UTC month.
_SPENT_SETUP_ERRORS = frozenset({"ticket_store"})
_ATTEMPTS = ("primary", "fallback")


def _row_attempt(row: sqlite3.Row) -> str:
    """The attempt an open claim is waiting on."""
    return "fallback" if int(row["retry_count"]) >= 1 else "primary"


def _receipt(body: Mapping[str, Any], signal_id: str, claim_id: str) -> dict[str, Any] | None:
    """The hermes-ingest receipt for this claim, or None."""
    payload = read_receipt(body.get("receipt"), _ticket_key())
    if payload is None or payload["signal_id"] != signal_id or payload["claim_id"] != claim_id:
        return None
    return payload


def _not_started(receipt: Mapping[str, Any] | None) -> bool:
    if receipt is None:
        return False
    error = receipt["reply"].get("error")
    return isinstance(error, str) and (receipt["status_code"], error) in _NOT_STARTED


def _receipt_body(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """The finish body jobs settles from: the signed reply, never relayed fields."""
    reply = {
        key: value
        for key, value in receipt["reply"].items()
        if key not in ("signal_id", "claim_id", "fallback", "attempt", "receipt")
    }
    return {
        **reply,
        "signal_id": receipt["signal_id"],
        "claim_id": receipt["claim_id"],
        "attempt": receipt["attempt"],
        "fallback": receipt["attempt"] == "fallback",
    }


def release_unstarted(
    conn: sqlite3.Connection,
    body: Mapping[str, Any] | None,
    *,
    now_ms: int,
    settings: TraderSettings,
    send: Send = send_owner_message,
) -> dict[str, Any]:
    """Called when /review did not return 200. Refund only a definitive not-started.

    N1: a signed receipt for the open attempt with ``status_code`` 429 and
    ``error`` busy refunds the open reservation. The body names ``attempt``
    (the receipt wins when present); a release for an attempt that is not
    the open one changes nothing.
    ``claim_attempts`` still counts: at the cap the row is terminal
    ``released``, below it the row returns to ``unclaimed``. A busy fallback
    always ends the row ``released`` with the primary's settled cost kept,
    so there is no third try. Anything else
    (no reply, 5xx, 401, 409, a missing or odd field) is unsure: the
    reservation is spent, the row is finished ``cannot_assess``, and the card
    is not requeued. No owner message either way.
    """
    if not isinstance(body, Mapping):
        return _rejected("bad_body")
    signal_id = body.get("signal_id")
    claim_id = body.get("claim_id")
    if not isinstance(signal_id, str) or signal_id == "" or not isinstance(claim_id, str) or claim_id == "":
        return _rejected("unknown_claim")
    receipt = _receipt(body, signal_id, claim_id)
    attempt = receipt["attempt"] if receipt is not None else body.get("attempt")
    if attempt not in _ATTEMPTS:
        return _rejected("unknown_attempt")
    late: tuple[dict[str, Any], str | None] | None = None
    late_result: dict[str, Any] | None = None
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM hermes_review WHERE signal_id = ?",
            (signal_id,),
        ).fetchone()
        if row is None or str(row["claim_id"]) != claim_id:
            return _rejected("unknown_claim")
        if str(row["status"]) != "claimed":
            if receipt is not None:
                primary = review_text(settings, "REVIEWER_MODEL")
                late = _reconcile_late(
                    conn, row, _receipt_body(receipt), primary, settings, int(receipt["status_code"])
                )
            if late is None:
                return {
                    "ok": True,
                    "duplicate": True,
                    "sent": False,
                    "retry_with": None,
                    "released": False,
                }
            late_result = {**late[0], "released": False}
    if late_result is not None:
        # LOW 7: the release path sends the breach alert too.
        if late is not None and late[1] is not None:
            overrun_error = _send_overrun(conn, signal_id, late[1], send)
            if overrun_error is not None:
                late_result["overrun_error"] = overrun_error
        return late_result
    with transaction(conn):
        row = conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()
        if row is None or str(row["claim_id"]) != claim_id:
            return _rejected("unknown_claim")
        if str(row["status"]) != "claimed":
            return {
                "ok": True,
                "duplicate": True,
                "sent": False,
                "retry_with": None,
                "released": False,
            }
        if attempt != _row_attempt(row):
            return _rejected("stale_attempt")
        if receipt is None:
            # Item 2 / F8: no signed reply. hermes-ingest may never have seen
            # the ticket, so it could still be redeemed. The reservation stays
            # open until the claim TTL (ticket lifetime <= claim TTL), so a run
            # it starts settles against it; release_expired then spends it.
            # Relayed ids and attempt labels close nothing.
            return {
                "ok": True,
                "released": False,
                "refunded": False,
                "spent": False,
                "pending": True,
                "sent": False,
                "retry_with": None,
                "retry": False,
                "status": "claimed",
            }
        if not _not_started(receipt):
            reserved = round(max(float(row["reserved_usd"]), 0.0), 6)
            _keep_reservation(conn, signal_id, now_ms, reserved)
            return {
                "ok": True,
                "released": False,
                "refunded": False,
                "spent": True,
                "sent": False,
                "retry_with": None,
                "retry": False,
                "status": "finished",
                "cost_usd": round(float(row["cost_usd"]) + reserved, 6),
            }
        attempts = int(row["claim_attempts"])
        cap = review_int(settings, "REVIEWER_MAX_CLAIM_ATTEMPTS")
        # D3/M2: a busy fallback refunds only the fallback reservation. The
        # primary already ran and keeps its cost, and the card ends here: a
        # requeue would reset retry_count and run the primary again.
        terminal = attempts >= cap or int(row["retry_count"]) >= 1
        status = "released" if terminal else "unclaimed"
        conn.execute(
            """
            UPDATE hermes_review
            SET status = ?,
                reserved_usd = 0,
                finished_at_ms = ?
            WHERE signal_id = ? AND status = 'claimed'
            """,
            (status, now_ms if terminal else None, signal_id),
        )
    return {
        "ok": True,
        "released": True,
        "refunded": True,
        "sent": False,
        "retry_with": None,
        "retry": not terminal,
        "status": status,
    }


def finish_review(
    conn: sqlite3.Connection,
    body: Mapping[str, Any] | None,
    *,
    now_ms: int,
    settings: TraderSettings,
    send: Send = send_owner_message,
    read_usage: UsageReader | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Re-read the stored bundle, settle the claim, and send at most one message.

    Only a signed hermes-ingest receipt for this claim's open attempt is used
    (N1, N3). Relayed ``raw``, ``model``, ``usage`` and ``error`` are ignored. No
    receipt, or one for another attempt, is rejected and changes nothing;
    the claim then expires with its reservation spent.
    """
    if not isinstance(body, Mapping):
        return _rejected("bad_body")
    signal_id = body.get("signal_id")
    claim_id = body.get("claim_id")
    if not isinstance(signal_id, str) or signal_id == "" or not isinstance(claim_id, str) or claim_id == "":
        return _rejected("unknown_claim")
    receipt = _receipt(body, signal_id, claim_id)
    if receipt is None or receipt["status_code"] != 200:
        return _rejected("bad_receipt")
    body = _receipt_body(receipt)
    if body.get("error") in _PRE_HERMES:
        return _refused_before_run(conn, body, signal_id, claim_id, now_ms=now_ms, send=send)
    body = _with_key_delta(conn, body, signal_id, claim_id, read_usage, sleep, monotonic)
    ttl_ms = review_int(settings, "REVIEWER_CLAIM_TTL_S") * 1000
    primary = review_text(settings, "REVIEWER_MODEL")
    fallback_model = review_text(settings, "REVIEWER_FALLBACK_MODEL")
    timeout_s = review_int(settings, "REVIEWER_TIMEOUT_S")
    key = _ticket_key()
    send_text: str | None = None
    overrun_text: str | None = None
    result: dict[str, Any]
    with transaction(conn):
        row = conn.execute(
            "SELECT * FROM hermes_review WHERE signal_id = ?",
            (signal_id,),
        ).fetchone()
        if row is None or str(row["claim_id"]) != claim_id:
            result = _rejected("unknown_claim")
        elif str(row["status"]) == "claimed" and body["attempt"] != _row_attempt(row):
            # A late or replayed reply for another attempt. It must not settle
            # or close the attempt that is open now.
            result = _rejected("stale_attempt")
        elif now_ms - int(row["claimed_at_ms"]) >= ttl_ms and str(row["status"]) == "claimed":
            reserved = float(row["reserved_usd"])
            model = str(row["model"]) if isinstance(row["model"], str) and row["model"] else primary
            cost, _basis = settle_cost(body, reserved, model, settings)
            _keep_reservation(conn, signal_id, now_ms, cost, provisional=False)
            result = {
                "ok": True,
                "verdict": "cannot_assess",
                "expired": True,
                "sent": False,
                "retry_with": None,
                "cross_check": False,
                "cost_usd": round(float(row["cost_usd"]) + cost, 6),
            }
            overrun_text = _breach_text(body, cost, reserved)
        elif str(row["status"]) != "claimed" and (
            late := _reconcile_late(conn, row, body, primary, settings, 200)
        ):
            result, overrun_text = late
        elif str(row["status"]) != "claimed":
            result = {
                "ok": True,
                "duplicate": True,
                "verdict": row["verdict"],
                "sent": False,
                "retry_with": None,
                "cross_check": bool(row["cross_check"]),
                "error": row["delivery_error"],
            }
        else:
            stored = row["bundle_json"]
            bundle = json.loads(stored) if isinstance(stored, str) and stored else None
            if not isinstance(bundle, dict):
                # A run happened. Book the larger of the reservation and the receipt.
                reserved = max(float(row["reserved_usd"]), 0.0)
                cost, _basis = settle_cost(body, reserved, _attempt_model(row, primary), settings)
                _keep_reservation(conn, signal_id, now_ms, round(max(cost, reserved), 6), provisional=False)
                overrun_text = _breach_text(body, cost, reserved)
                result = {
                    "ok": True,
                    "verdict": "cannot_assess",
                    "sent": False,
                    "retry_with": None,
                    "cross_check": False,
                }
            elif _over_cap(body, row, primary, settings):
                result, overrun_text = _finish_over_cap(
                    conn, row, body, now_ms=now_ms, primary=primary, settings=settings
                )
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
                    terminal=body.get("terminal") is True,
                )
                if decision["action"] == "retry":
                    result = _arm_fallback(
                        conn,
                        row,
                        body,
                        now_ms=now_ms,
                        settings=settings,
                        key=key,
                        fallback_model=fallback_model,
                        bundle=bundle,
                        transport=isinstance(body.get("error"), str) and body.get("error") != "",
                    )
                    pending = result.pop("_send", None)
                    if isinstance(pending, str):
                        send_text = pending
                    pending_over = result.pop("_overrun", None)
                    if isinstance(pending_over, str):
                        overrun_text = pending_over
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
                    # Priced by the ticket's model: a provider-prefixed runtime
                    # name ("openrouter/gpt-6.2-sol") has no price row.
                    attempt_cost, _basis = settle_cost(body, reserved, _attempt_model(row, primary), settings)
                    cost = round(float(row["cost_usd"]) + attempt_cost, 6)
                    run_id = body.get("run_id") if isinstance(body.get("run_id"), str) else None
                    conn.execute(
                        """
                        UPDATE hermes_review
                        SET status = 'finished',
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
                    if cost_overrun(attempt_cost, reserved):
                        overrun_text = _overrun_text(attempt_cost, reserved)
    if send_text is not None:
        result.update(_send_once(conn, signal_id, send_text, send))
    if overrun_text is not None:
        overrun_error = _send_overrun(conn, signal_id, overrun_text, send)
        if overrun_error is not None:
            result["overrun_error"] = overrun_error
    error = body.get("error")
    if error in _SPENT_SETUP_ERRORS and not result.get("duplicate") and result.get("ok"):
        text = (
            f"LLM reviewer setup alert: hermes-ingest could not use its ticket store ({error}). "
            "The reservation was kept as spent, because a run may have started. Check the "
            "ticket store. Further cards with this error this month get no message."
        )
        delivery = _setup_alert(conn, f"refusal:{error}:{month_key(now_ms)}", text, now_ms, send)
        if delivery is not None:
            result["alert"] = delivery
    result["timeout_s"] = timeout_s
    return result


def _refused_before_run(
    conn: sqlite3.Connection,
    body: Mapping[str, Any],
    signal_id: str,
    claim_id: str,
    *,
    now_ms: int,
    send: Send,
) -> dict[str, Any]:
    """Decision c: refund a proven non-start, end the card, alert the owner once."""
    error = str(body["error"])
    alert_key = f"refusal:{error}:{month_key(now_ms)}"
    with transaction(conn):
        row = conn.execute("SELECT * FROM hermes_review WHERE signal_id = ?", (signal_id,)).fetchone()
        if row is None or str(row["claim_id"]) != claim_id:
            return _rejected("unknown_claim")
        if str(row["status"]) != "claimed":
            return {"ok": True, "duplicate": True, "sent": False, "retry_with": None}
        if body.get("attempt") != _row_attempt(row):
            return _rejected("stale_attempt")
        _refund_unstarted(conn, signal_id, now_ms)
        text = (
            f"LLM reviewer setup alert: a card was refused before Hermes ran ({error}). No cost was booked and "
            "the card was released. Check the reviewer setup. Further cards with this error "
            "this month are released without a message."
        )
    result: dict[str, Any] = {
        "ok": True,
        "verdict": "cannot_assess",
        "refused_before_run": error,
        "released": True,
        "refunded": True,
        "sent": False,
        "retry_with": None,
        "cost_usd": round(float(row["cost_usd"]), 6),
    }
    delivery = _setup_alert(conn, alert_key, text, now_ms, send)
    if delivery is not None:
        result["alert"] = delivery
    return result


def _setup_alert(conn: sqlite3.Connection, alert_key: str, text: str, now_ms: int, send: Send) -> str | None:
    """Once per key. A failed delivery is retried by the next card; uncertain is not.

    Returns the delivery state when this call sent, else None.
    """
    with transaction(conn):
        seen = conn.execute(
            "SELECT delivery FROM hermes_review_budget_alert WHERE month_key = ?", (alert_key,)
        ).fetchone()
        if seen is None:
            conn.execute(
                """
                INSERT INTO hermes_review_budget_alert (month_key, sent_at_ms, total_usd, delivery)
                VALUES (?, ?, 0, 'pending')
                """,
                (alert_key, now_ms),
            )
        else:
            # LOW 8: only a known failure is retried, so a maybe-delivered one is not doubled.
            flipped = conn.execute(
                """
                UPDATE hermes_review_budget_alert
                SET delivery = 'pending', sent_at_ms = ?, delivery_error = NULL
                WHERE month_key = ? AND delivery = 'failed'
                """,
                (now_ms, alert_key),
            )
            if flipped.rowcount != 1:
                return None
    try:
        message_id = valid_message_id(send(text))
        delivery, failure = ("delivered", None) if message_id is not None else ("failed", "delivery_failed")
    except Exception as exc:
        message_id, delivery, failure = None, "uncertain", type(exc).__name__
    with transaction(conn):
        conn.execute(
            """
            UPDATE hermes_review_budget_alert
            SET sent_message_id = ?, delivery = ?, delivery_error = ?
            WHERE month_key = ?
            """,
            (message_id, delivery, failure, alert_key),
        )
    return delivery


def _with_key_delta(
    conn: sqlite3.Connection,
    body: Mapping[str, Any],
    signal_id: str,
    claim_id: str,
    read_usage: UsageReader | None,
    sleep: Callable[[float], None],
    monotonic: Callable[[], float],
) -> Mapping[str, Any]:
    """N4: add the OpenRouter key-usage verdict to the body's usage.

    Runs before the settle transaction, so the wait for OpenRouter holds no
    database lock. The fields are jobs' own: any the caller sent are dropped.
    A claim that is not open is left alone.
    """
    row = conn.execute(
        """
        SELECT key_usage_before_usd FROM hermes_review
        WHERE signal_id = ? AND claim_id = ? AND status = 'claimed'
          AND (retry_count >= 1) = ?
        """,
        (signal_id, claim_id, 1 if body.get("attempt") == "fallback" else 0),
    ).fetchone()
    if row is None:
        return body
    held = body.get("usage")
    usage = {
        key: value
        for key, value in (held if isinstance(held, Mapping) else {}).items()
        if key not in (STATUS_FIELD, DELTA_FIELD, AFTER_FIELD)
    }
    before = row["key_usage_before_usd"]
    usage.update(
        observe_run(
            float(before) if isinstance(before, (int, float)) else None,
            default_reader() if read_usage is None else read_usage,
            run_tokens(usage),
            sleep=sleep,
            monotonic=monotonic,
        )
    )
    return {**body, "usage": usage}


def _attempt_model(row: sqlite3.Row, primary: str) -> str:
    return str(row["model"]) if isinstance(row["model"], str) and row["model"] else primary


def _over_cap(body: Mapping[str, Any], row: sqlite3.Row, primary: str, settings: TraderSettings) -> bool:
    """N3: hermes-ingest saw tokens past the ticket cap, or the run's own cost passes the reservation.

    Claude LOW (round 4): the OpenRouter key delta is booked but does not drop
    a review. It can include another attempt's late billing, so a valid review
    is delivered and the overrun alert still fires from the booked cost.
    """
    if body.get("error") == "cost_cap":
        return True
    reserved = float(row["reserved_usd"])
    held = body.get("usage")
    own = {
        **body,
        "usage": {
            key: value
            for key, value in (held if isinstance(held, Mapping) else {}).items()
            if key not in (STATUS_FIELD, DELTA_FIELD, AFTER_FIELD)
        },
    }
    cost, _basis = settle_cost(own, reserved, _attempt_model(row, primary), settings)
    return cost_overrun(cost, reserved)


def _finish_over_cap(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    body: Mapping[str, Any],
    *,
    now_ms: int,
    primary: str,
    settings: TraderSettings,
) -> tuple[dict[str, Any], str | None]:
    """N3: a run past its cap is terminal. Real cost is booked, the output is not
    used, no fallback is armed, and no review is sent. The overrun alert fires
    when the cost passes the reservation; a token-only breach sends the token
    cap alert instead (N3)."""
    signal_id = str(row["signal_id"])
    reserved = float(row["reserved_usd"])
    model = _attempt_model(row, primary)
    attempt_cost, _basis = settle_cost(body, reserved, model, settings)
    total = round(float(row["cost_usd"]) + attempt_cost, 6)
    run_id = body.get("run_id") if isinstance(body.get("run_id"), str) else None
    conn.execute(
        """
        UPDATE hermes_review
        SET status = 'finished',
            verdict = 'cannot_assess',
            cost_usd = ?,
            reserved_usd = 0,
            finished_at_ms = ?,
            run_id = ?,
            model = ?,
            delivery = 'none'
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (total, now_ms, run_id, model, signal_id),
    )
    result: dict[str, Any] = {
        "ok": True,
        "verdict": "cannot_assess",
        "error": "cost_cap",
        "sent": False,
        "retry_with": None,
        "cross_check": False,
        "cost_usd": total,
    }
    if cost_overrun(attempt_cost, reserved):
        return result, _overrun_text(attempt_cost, reserved)
    # N3: past the signed token cap but under the reservation in dollars. Still
    # a breach of the per-run cap, so the owner hears about it.
    return result, _token_cap_text(run_tokens(body.get("usage")), attempt_cost, reserved)


def _next_before(body: Mapping[str, Any]) -> float | None:
    """N4: the fallback attempt starts at this attempt's last key reading, or NULL."""
    usage = body.get("usage")
    value = usage.get(AFTER_FIELD) if isinstance(usage, Mapping) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _arm_fallback(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    body: Mapping[str, Any],
    *,
    now_ms: int,
    settings: TraderSettings,
    key: str,
    fallback_model: str,
    bundle: Mapping[str, Any],
    transport: bool,
) -> dict[str, Any]:
    """Settle the primary attempt and reserve a fresh cap for the fallback.

    Both writes are in the caller's transaction. A reservation that would pass
    the monthly cap refuses the fallback.
    """
    signal_id = str(row["signal_id"])
    claim_id = str(row["claim_id"])
    reserved = float(row["reserved_usd"])
    prior = float(row["cost_usd"])
    model = (
        str(row["model"])
        if isinstance(row["model"], str) and row["model"]
        else review_text(settings, "REVIEWER_MODEL")
    )
    primary_cost, _basis = settle_cost(body, reserved, model, settings)
    new_reserve, cap, _alert_at = budget_limits(settings)
    fallback_tokens = run_token_cap(fallback_model, new_reserve, settings)
    # This row's prior cost is already in exposure. Its reservation becomes
    # the settled primary cost.
    room = exposure_usd(conn, now_ms) - reserved + primary_cost
    if (
        fallback_tokens is None
        or not _key_ok(key, settings)
        # LOW 8: the fallback must fit the probed worst case under the
        # settings in force now, exactly as a new claim must.
        or not worst_case_fits((model, fallback_model), new_reserve, settings)
        or not reservation_allowed(room, new_reserve, cap)
    ):
        total = round(prior + primary_cost, 6)
        conn.execute(
            """
            UPDATE hermes_review
            SET status = 'finished',
                verdict = 'cannot_assess',
                cost_usd = ?,
                reserved_usd = 0,
                finished_at_ms = ?,
                model = ?
            WHERE signal_id = ? AND status = 'claimed'
            """,
            (total, now_ms, model, signal_id),
        )
        text = None
        if not transport:
            text = format_owner_message(bundle, "cannot_assess", fallback_used=False, cross_check=False)
        refused: dict[str, Any] = {
            "ok": True,
            "verdict": "cannot_assess",
            "sent": False,
            "retry_with": None,
            "cross_check": False,
            "cost_usd": total,
            "_send": text,
        }
        if cost_overrun(primary_cost, reserved):
            refused["_overrun"] = _overrun_text(primary_cost, reserved)
        return refused
    conn.execute(
        """
        UPDATE hermes_review
        SET cost_usd = ?,
            reserved_usd = ?,
            retry_count = 1,
            claimed_at_ms = ?,
            model = ?,
            key_usage_before_usd = ?
        WHERE signal_id = ? AND status = 'claimed'
        """,
        (round(prior + primary_cost, 6), new_reserve, now_ms, fallback_model, _next_before(body), signal_id),
    )
    ticket = _sign(
        key=key,
        signal_id=signal_id,
        claim_id=claim_id,
        attempt="fallback",
        model=fallback_model,
        now_ms=now_ms,
        settings=settings,
        bundle=bundle,
        max_tokens=fallback_tokens,
    )
    armed: dict[str, Any] = {
        "ok": True,
        "retry_with": fallback_model,
        "ticket": ticket,
        "model": fallback_model,
        "attempt": "fallback",
        "sent": False,
        "verdict": None,
        "cross_check": False,
        "cost_usd": round(prior + primary_cost, 6),
    }
    if cost_overrun(primary_cost, reserved):
        armed["_overrun"] = _overrun_text(primary_cost, reserved)
    return armed
