"""Owner actions for a protected Quick trade: release, and the legacy re-arm request.

Narrow on purpose. The only Telegram prefix is ``qg:`` and the only owner op is
release ("ปล่อยไม้นี้"). There is no close-owner-quantity button here, and
nothing in this module reads or writes a venue. A tap or a CLI command writes
one **request** event. The guard task, which holds the lease and takes the fresh
checkpoint, does the work (``protect_settle.run_owner_request``). That keeps the
write path single, fenced and bounded, and it means a callback that arrives in
another process never races the guard for the symbol lease.

Callback data: ``qg:rl:<short>:<generation>:<version>[:y]``. ``short`` is the
first 12 characters of the intent id without ``aei_``. ``version`` is the ledger
trade watermark the card was drawn with, or ``n`` when there was none. The first
tap shows a confirm card; the tap with ``:y`` records the request, after both
taps pass the generation and watermark check again.

Auth: ``listen._process_update`` has already refused every chat but the owner's
by the time ``handle_owner_callback`` is called.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from jarvise_assist.quick_live.repo import append_event_in_tx
from jarvise_ingest.db import transaction

logger = logging.getLogger(__name__)

QG_PREFIX = "qg:"
OP_RELEASE = "rl"
_SHORT_LEN = 12
_REQUEST_STEPS = {"release_requested": "release", "release_pending": "release", "rearm_requested": "rearm"}
_CLOSING_STEPS = frozenset({"released", "refused", "rearmed", "detached", "quarantine", "request_stale"})
_RELEASABLE = frozenset({"OPEN", "PROTECTED"})
_HOLD_STATES = frozenset({"RELEASED_OPEN", "DETACHED", "QUARANTINED"})

RELEASE_CONFIRM_TH = "ปล่อยไม้นี้ — SL เดิมยังอยู่บนกระดาน บอทจะไม่จัดการต่อ"
STALE_TH = "ปุ่มนี้เก่าแล้ว สถานะเปลี่ยนไป ใช้การ์ดล่าสุด"


def short_id(intent_id: str) -> str:
    return intent_id.replace("aei_", "")[:_SHORT_LEN]


def _version_text(version: int | None) -> str:
    return "n" if version is None else str(version)


def release_keyboard(intent_id: str, generation: int, version: int | None) -> dict[str, Any]:
    """One button. The data carries the generation and watermark it was drawn with."""
    data = f"{QG_PREFIX}{OP_RELEASE}:{short_id(intent_id)}:{generation}:{_version_text(version)}"
    return {"inline_keyboard": [[{"text": "🔓 ปล่อยไม้นี้", "callback_data": data}]]}


def _parse(data: str) -> tuple[str, str, int, int | None, bool] | None:
    parts = data.split(":")
    if len(parts) not in {5, 6} or parts[0] != "qg" or parts[1] != OP_RELEASE:
        return None
    short = parts[2]
    if short == "" or not short.replace("-", "").replace("_", "").isalnum():
        return None
    if not parts[3].isascii() or not parts[3].isdigit():
        return None
    if parts[4] == "n":
        version: int | None = None
    elif parts[4].isascii() and parts[4].isdigit():
        version = int(parts[4])
    else:
        return None
    confirmed = False
    if len(parts) == 6:
        if parts[5] != "y":
            return None
        confirmed = True
    return parts[1], short, int(parts[3]), version, confirmed


def _find_intent(conn: sqlite3.Connection, short: str) -> sqlite3.Row | None:
    """The one Quick intent whose id starts with ``short`` (with or without ``aei_``)."""
    n = len(short)
    rows = conn.execute(
        """
        SELECT intent_id, venue, account_fp, symbol, state FROM assist_quick_intent
        WHERE origin='quick' AND (substr(intent_id, 1, ?) = ? OR substr(intent_id, 5, ?) = ?)
        """,
        (n, short, n, short),
    ).fetchall()
    if len(rows) != 1:
        return None
    return rows[0]


def handle_owner_callback(
    conn: sqlite3.Connection,
    data: str,
    *,
    send: Callable[..., Any],
    now_ms: int,
) -> dict[str, Any]:
    """Handle one ``qg:`` tap. Writes at most one request event. Sends nothing to a venue."""
    parsed = _parse(data)
    if parsed is None:
        return {"ignored": "bad_qg"}
    _op, short, generation, version, confirmed = parsed
    intent = _find_intent(conn, short)
    if intent is None:
        send("ไม่พบไม้นี้ หรือมีมากกว่าหนึ่งรายการ")
        return {"ok": False, "reason": "intent"}
    from jarvise_assist.quick_live.protect_settle import callback_is_fresh

    fresh = callback_is_fresh(
        conn,
        venue=str(intent["venue"]),
        account_fp=str(intent["account_fp"]),
        symbol=str(intent["symbol"]),
        generation=generation,
        trade_version=version,
    )
    if not fresh:
        send(STALE_TH)
        return {"ok": False, "reason": "stale"}
    if str(intent["state"]) not in _RELEASABLE:
        send("ไม้นี้ปล่อยหรือปิดไปแล้ว ไม่มีอะไรให้ทำ")
        return {"ok": False, "reason": "state"}
    if not confirmed:
        confirm = release_keyboard(str(intent["intent_id"]), generation, version)
        button = confirm["inline_keyboard"][0][0]
        button["callback_data"] = f"{button['callback_data']}:y"
        button["text"] = "ยืนยัน ปล่อยไม้นี้"
        send(f"{intent['symbol']}: {RELEASE_CONFIRM_TH}", reply_markup=confirm)
        return {"ok": True, "confirm": True}
    record_request(
        conn,
        step="release_requested",
        venue=str(intent["venue"]),
        symbol=str(intent["symbol"]),
        intent_id=str(intent["intent_id"]),
        generation=generation,
        version=version,
        now_ms=now_ms,
        proof="telegram",
    )
    send(f"{intent['symbol']}: รับคำสั่งปล่อยไม้แล้ว บอทจะยืนยันรอบถัดไป stop เดิมอยู่")
    return {"ok": True, "requested": "release"}


def record_request(
    conn: sqlite3.Connection,
    *,
    step: str,
    venue: str,
    symbol: str,
    intent_id: str,
    generation: int,
    version: int | None,
    now_ms: int,
    proof: str,
) -> None:
    """Append one owner request. The guard task reads it back with ``pending_owner_request``."""
    with transaction(conn):
        append_event_in_tx(
            conn,
            kind="protect_hold",
            now_ms=now_ms,
            venue=venue,
            symbol=symbol,
            epoch=None,
            intent_id=intent_id,
            attempt_id=None,
            detail={"step": step, "generation": generation, "version": version, "proof": proof},
        )


def pending_owner_request(
    conn: sqlite3.Connection, intent_id: str
) -> tuple[str, dict[str, Any], bool] | None:
    """``(op, detail, first)`` of the open owner request, or None.

    Newest ``protect_hold`` event wins. A closing step (released, refused,
    rearmed, detached, quarantine, request_stale) ends the request. ``first``
    is true while nothing but the request itself has been recorded, which is
    when the freshness check applies.
    """
    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE intent_id=? AND kind='protect_hold' ORDER BY id DESC",
        (intent_id,),
    ).fetchall()
    for row in rows:
        try:
            detail = json.loads(str(row["detail_json"] or "{}"))
        except json.JSONDecodeError:
            continue
        if not isinstance(detail, dict):
            continue
        step = detail.get("step")
        if step in _REQUEST_STEPS:
            return _REQUEST_STEPS[str(step)], detail, step in {"release_requested", "rearm_requested"}
        if step in _CLOSING_STEPS:
            return None
    return None


def intent_link_problem(
    conn: sqlite3.Connection, venue: str, account_fp: str, symbol: str, intent_id: str
) -> str | None:
    """None when the intent is a Quick row tied to this venue, account and symbol.

    Linkage means: the lifecycle row, the identity row and at least one attempt
    row of the same intent all agree. A legacy row that cannot show all three is
    never adopted.
    """
    intent = conn.execute(
        "SELECT venue, account_fp, symbol, origin FROM assist_quick_intent WHERE intent_id=?", (intent_id,)
    ).fetchone()
    if intent is None or str(intent["origin"]) != "quick":
        return "no_intent"
    if (str(intent["venue"]), str(intent["account_fp"]), str(intent["symbol"])) != (
        venue,
        account_fp,
        symbol,
    ):
        return "mismatch"
    ident = conn.execute(
        "SELECT venue, account_fp, symbol FROM assist_quick_identity WHERE intent_id=?", (intent_id,)
    ).fetchone()
    if ident is None:
        return "no_identity"
    if (str(ident["venue"]), str(ident["account_fp"]), str(ident["symbol"])) != (venue, account_fp, symbol):
        return "mismatch"
    attempt = conn.execute(
        "SELECT 1 FROM assist_quick_attempt WHERE intent_id=? LIMIT 1", (intent_id,)
    ).fetchone()
    if attempt is None:
        return "no_attempt"
    return None


def rearm_confirm_text(symbol: str, intent_id: str) -> str:
    """The exact string the owner types to approve a legacy re-arm."""
    return f"rearm:{symbol.strip().upper()}:{intent_id}"


def request_rearm(
    conn: sqlite3.Connection,
    *,
    venue: str,
    account_fp: str,
    symbol: str,
    intent_id: str,
    confirm: str,
    now_ms: int,
) -> str:
    """Record a legacy re-arm request after the manual proof. Returns ``ok`` or a reason token.

    Needs the exact confirm text, a held state (released, detached or
    quarantined) and full intent linkage. Nothing is adopted implicitly and no
    venue is touched; the guard task completes the re-arm from a fresh checkpoint.
    """
    name = symbol.strip().upper()
    if confirm != rearm_confirm_text(name, intent_id):
        return "confirm"
    problem = intent_link_problem(conn, venue, account_fp, name, intent_id)
    if problem is not None:
        return problem
    row = conn.execute("SELECT state FROM assist_quick_intent WHERE intent_id=?", (intent_id,)).fetchone()
    if row is None or str(row["state"]) not in _HOLD_STATES:
        return "state"
    record_request(
        conn,
        step="rearm_requested",
        venue=venue,
        symbol=name,
        intent_id=intent_id,
        generation=0,
        version=None,
        now_ms=now_ms,
        proof="cli",
    )
    return "ok"
