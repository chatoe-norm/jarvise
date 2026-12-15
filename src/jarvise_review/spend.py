"""Month LLM budget. Reserve, settle, and release inside one SQLite transaction."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from jarvise_intel.hermes_profile import worst_case_run_tokens, worst_case_run_usd
from jarvise_intel.review_settings import MAX_REVIEW_BODY_BYTES
from jarvise_intel.review_usage import token_counts
from jarvise_review.key_usage import DELTA_FIELD, STATUS_FIELD, STATUS_NO_TOKENS, STATUS_OK
from jarvise_review.message import send_owner_message
from jarvise_review.settings_view import review_float
from jarvise_trader.settings import TraderSettings

_PRICE_KEYS = {
    "gpt-6.2-sol": (
        "REVIEWER_PRICE_GPT62_INPUT_PER_MTOK_USD",
        "REVIEWER_PRICE_GPT62_OUTPUT_PER_MTOK_USD",
    ),
    "gpt-6.1-sol": (
        "REVIEWER_PRICE_GPT61_INPUT_PER_MTOK_USD",
        "REVIEWER_PRICE_GPT61_OUTPUT_PER_MTOK_USD",
    ),
}


# 12:57 ICT live PONG run on Hermes v0.23.4: prompt 2,508 + completion 74 tokens.
# Every run carries this overhead, so a per-run cap that cannot hold it is refused.
BASELINE_TOKENS = 2582


def month_key(now_ms: int) -> str:
    moment = datetime.fromtimestamp(now_ms / 1000, UTC)
    return f"{moment.year:04d}-{moment.month:02d}"


def month_bounds(now_ms: int) -> tuple[int, int]:
    moment = datetime.fromtimestamp(now_ms / 1000, UTC)
    start = datetime(moment.year, moment.month, 1, tzinfo=UTC)
    if moment.month == 12:
        end = datetime(moment.year + 1, 1, 1, tzinfo=UTC)
    else:
        end = datetime(moment.year, moment.month + 1, 1, tzinfo=UTC)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def exposure_usd(conn: sqlite3.Connection, now_ms: int) -> float:
    """Booked cost this UTC month, plus cost still open on any row, plus open reservations.

    A finished or released row books its cost in the month it closed. A row
    that is still claimed or unclaimed books later, in the month it closes,
    so its settled cost counts now whatever month it was created in (N3). A
    primary settled on 30 Nov whose fallback finishes on 1 Dec lands in
    December, and December's admissions must already see it. Rows are not
    counted twice.
    """
    start, end = month_bounds(now_ms)
    settled = conn.execute(
        """
        SELECT COALESCE(SUM(cost_usd), 0)
        FROM hermes_review
        WHERE status IN ('finished', 'released') AND finished_at_ms >= ? AND finished_at_ms < ?
        """,
        (start, end),
    ).fetchone()
    carried = conn.execute(
        """
        SELECT COALESCE(SUM(cost_usd), 0)
        FROM hermes_review
        WHERE status IN ('claimed', 'unclaimed')
        """
    ).fetchone()
    reserved = conn.execute(
        """
        SELECT COALESCE(SUM(reserved_usd), 0)
        FROM hermes_review
        WHERE status = 'claimed'
        """
    ).fetchone()
    spent = float(settled[0] if settled is not None else 0.0)
    held_cost = float(carried[0] if carried is not None else 0.0)
    held = float(reserved[0] if reserved is not None else 0.0)
    return round(spent + held_cost + held, 6)


def _micro(value: float) -> int:
    return int(round(value * 1_000_000))


def reservation_allowed(exposure: float, reserve: float, cap: float) -> bool:
    """Allow a reservation that lands on the cap and refuse anything past it."""
    if reserve < 0:
        return False
    held = _micro(exposure)
    return held < _micro(cap) and held + _micro(reserve) <= _micro(cap)


def claim_budget_alert(
    conn: sqlite3.Connection,
    now_ms: int,
    total_usd: float,
    alert_at: float,
) -> str | None:
    """One alert row per UTC month. A failed delivery may be retried. Uncertain is not."""
    if total_usd < alert_at:
        return None
    key = month_key(now_ms)
    text = f"LLM budget alert: month {key} exposure {total_usd:.2f} USD is at or above {alert_at:.2f}."
    existing = conn.execute(
        "SELECT delivery FROM hermes_review_budget_alert WHERE month_key = ?",
        (key,),
    ).fetchone()
    if existing is None:
        conn.execute(
            """
            INSERT INTO hermes_review_budget_alert (
                month_key, sent_at_ms, total_usd, delivery
            ) VALUES (?, ?, ?, 'pending')
            """,
            (key, now_ms, total_usd),
        )
        return text
    if str(existing[0]) != "failed":
        return None
    updated = conn.execute(
        """
        UPDATE hermes_review_budget_alert
        SET delivery = 'pending', sent_at_ms = ?, total_usd = ?, delivery_error = NULL
        WHERE month_key = ? AND delivery = 'failed'
        """,
        (now_ms, total_usd, key),
    )
    if updated.rowcount != 1:
        return None
    return text


def budget_limits(settings: TraderSettings) -> tuple[float, float, float]:
    return (
        review_float(settings, "REVIEWER_MAX_COST_PER_RUN_USD"),
        review_float(settings, "LLM_BUDGET_CAP_USD_MO"),
        review_float(settings, "LLM_BUDGET_ALERT_USD_MO"),
    )


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def token_cost_usd(usage: object, model: str, settings: TraderSettings) -> float | None:
    """USD from token counts. None when the usage cannot be priced.

    Input and output tokens use their own prices. Tokens that ``total_tokens``
    reports beyond input plus output (reasoning, cache) use the higher of the
    two prices. A total with no split is priced the same way.
    """
    if not isinstance(usage, Mapping):
        return None
    keys = _PRICE_KEYS.get(model)
    if keys is None:
        return None
    incoming, outgoing, total = token_counts(usage)
    if incoming is None or outgoing is None:
        incoming, outgoing = 0, 0
    extra = 0 if total is None else max(0, total - incoming - outgoing)
    if incoming == 0 and outgoing == 0 and extra == 0:
        return None
    price_in = review_float(settings, keys[0])
    price_out = review_float(settings, keys[1])
    worst = max(price_in, price_out)
    cost = (incoming * price_in + outgoing * price_out + extra * worst) / 1_000_000
    if not math.isfinite(cost):
        return None
    return round(cost, 6)


# Dollar fields a finish body may carry. ``cost`` is OpenRouter ``usage.cost``.
# ``actual_cost_usd`` and ``estimated_cost_usd`` are Hermes session fields; in
# v0.23.4 ``actual_cost_usd`` is always null.
_REPORTED_USAGE_KEYS = ("cost_usd", "cost", "actual_cost_usd", "estimated_cost_usd")
# Round 8 MED: a run Hermes did not finish. Its key delta can trail the run
# (OpenRouter bills late), so it never books less than the reservation.
_UNFINISHED_ERRORS = frozenset({"unknown_run", "incomplete_run", "transport", "timeout"})


def reported_cost_usd(body: Mapping[str, Any]) -> float | None:
    """The largest positive finite dollar field. Zero is not a usable cost."""
    candidates: list[object] = [body.get("cost_usd")]
    usage = body.get("usage")
    if isinstance(usage, Mapping):
        candidates.extend(usage.get(key) for key in _REPORTED_USAGE_KEYS)
    numbers = [number for number in map(_finite, candidates) if number is not None and number > 0]
    if not numbers:
        return None
    return round(max(numbers), 6)


def key_delta_usd(usage: object) -> float | None:
    """The OpenRouter key-usage delta jobs measured.

    Trusted (ok), or measured for a run with no tokens (no_tokens), where it
    joins the full reservation in the maximum. Callers' own fields are dropped
    before finish adds these.
    """
    if not isinstance(usage, Mapping) or usage.get(STATUS_FIELD) not in (STATUS_OK, STATUS_NO_TOKENS):
        return None
    number = _finite(usage.get(DELTA_FIELD))
    return number if number is not None and number > 0 else None


def key_delta_untrusted(usage: object) -> bool:
    """True when finish tried the key delta and could not trust it."""
    return isinstance(usage, Mapping) and STATUS_FIELD in usage and usage[STATUS_FIELD] != STATUS_OK


def _completed(body: Mapping[str, Any]) -> bool:
    """A run Hermes finished with output: its usage is the final count."""
    if body.get("ok") is not True or body.get("terminal") is not True or body.get("error"):
        return False
    usage = body.get("usage")
    if not isinstance(usage, Mapping):
        return False
    _incoming, outgoing, _total = token_counts(usage)
    return outgoing is not None and outgoing > 0


def _unfinished_category(body: Mapping[str, Any]) -> object:
    """The run's failure category. r8 MED 2: hermes-ingest relabels an
    unfinished run past its token cap as cost_cap and keeps the category in
    ``unfinished``; only that field, never cost_cap itself, makes it unfinished."""
    error = body.get("error")
    return body.get("unfinished") if error == "cost_cap" else error


def settle_cost(
    body: Mapping[str, Any],
    reserved: float,
    model: str,
    settings: TraderSettings,
) -> tuple[float, str]:
    """Return (cost, basis). Basis: reported, tokens, openrouter, or reservation.

    N4: the cost is the largest of the Hermes-reported dollar cost, the token
    estimate, and the OpenRouter key-usage delta, so no source can book less
    than another proves. A tie goes to the earlier name in that order. The
    token estimate prices the run's own returned input and output tokens at
    the configured REVIEWER_PRICE_* (never the reservation); a zero estimate
    (a zero price) counts as no estimate.

    Round 7 MED 4: without a trusted delta the full reservation joins the
    maximum, except for a completed run (ok, terminal, no error, output
    tokens above 0) on a configured key. Its token counts are Hermes's final
    ones, and the meter books at the next before-read anything the key shows
    beyond them. An unfinished run, a refused or partial one, or any run with
    no key configured (no_key, so no meter either) books at least the
    reservation. The rest of the reservation is released by booking this cost
    in place of it.

    Round 8 MED: an unknown, incomplete, transport or timeout run with a
    trusted key delta books at least the reservation too, so a positive delta
    taken before the run's billing landed cannot release the reservation.
    """
    usage = body.get("usage")
    reported = reported_cost_usd(body)
    estimate = token_cost_usd(usage, model, settings)
    if estimate is not None and estimate <= 0:
        estimate = None
    status = usage.get(STATUS_FIELD) if isinstance(usage, Mapping) else None
    metered_estimate = estimate is not None and _completed(body) and status not in (None, "no_key")
    unfinished = _unfinished_category(body) in _UNFINISHED_ERRORS and key_delta_usd(usage) is not None
    blind = unfinished or (key_delta_untrusted(usage) and not metered_estimate)
    known = [
        (value, basis)
        for value, basis in (
            (reported, "reported"),
            (estimate, "tokens"),
            (key_delta_usd(usage), "openrouter"),
            (max(float(reserved), 0.0) if blind else None, "reservation"),
        )
        if value is not None
    ]
    if not known:
        return round(max(float(reserved), 0.0), 6), "reservation"
    cost, basis = max(known, key=lambda pair: pair[0])
    return cost, basis


def run_token_cap(model: str, cap_usd: float, settings: TraderSettings) -> int | None:
    """N3: tokens one run may report, signed into its ticket.

    Hermes v0.23.4 ``/v1/runs`` has no cap field and reports usage only when the
    run ends, so Jarvise signs this number into the ticket and hermes-ingest
    refuses a result past it. Round 9 (r8 MED 3): the number is the run's
    token envelope (hermes_profile.worst_case_run_tokens: 3 calls at the body
    ceiling, every earlier answer resent, every answer at the cap), not
    cap_usd at the higher price (66,666 tokens at 1 USD), which dropped valid
    2- and 3-call answers. A run inside the envelope costs at most the worst
    case at the model's own split prices, so None (unpriced model, or a worst
    case above cap_usd) means no run may start. The dollar check on the booked
    cost still applies (job._over_cap).
    """
    keys = _PRICE_KEYS.get(model)
    if keys is None:
        return None
    price_in, price_out = review_float(settings, keys[0]), review_float(settings, keys[1])
    if not all(math.isfinite(value) for value in (price_in, price_out, cap_usd)):
        return None
    if max(price_in, price_out) <= 0 or cap_usd <= 0:
        return None
    if worst_case_run_usd(MAX_REVIEW_BODY_BYTES, price_in, price_out) > cap_usd:
        return None
    input_tokens, output_tokens = worst_case_run_tokens(MAX_REVIEW_BODY_BYTES)
    return max(input_tokens + output_tokens, BASELINE_TOKENS)


def worst_case_fits(models: tuple[str, ...], reserve: float, settings: TraderSettings) -> bool:
    """F2: the probed worst case of one run fits the reservation for every model.

    Uses the highest configured input and output price across the models and
    the REVIEWER_MAX_BODY_BYTES ceiling. An unpriced model fails.
    """
    prices: list[tuple[float, float]] = []
    for model in models:
        keys = _PRICE_KEYS.get(model)
        if keys is None:
            return False
        prices.append((review_float(settings, keys[0]), review_float(settings, keys[1])))
    price_in = max(pair[0] for pair in prices)
    price_out = max(pair[1] for pair in prices)
    worst = worst_case_run_usd(MAX_REVIEW_BODY_BYTES, price_in, price_out)
    return math.isfinite(worst) and math.isfinite(reserve) and worst <= reserve


def cost_overrun(cost: float, reserved: float) -> bool:
    return _micro(cost) > _micro(reserved)


def deliver_alert(
    conn: sqlite3.Connection,
    text: str | None,
    now_ms: int,
    send: Callable[[str], object] = send_owner_message,
) -> None:
    """Mark the month row delivered only when Telegram returns a positive message id."""
    if text is None:
        return
    key = month_key(now_ms)
    try:
        message_id = send(text)
    except Exception as exc:
        _mark_alert(conn, key, None, "uncertain", type(exc).__name__)
        return
    valid = valid_message_id(message_id)
    if valid is None:
        _mark_alert(conn, key, None, "failed", "delivery_failed")
        return
    _mark_alert(conn, key, valid, "delivered", None)


def valid_message_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _mark_alert(
    conn: sqlite3.Connection,
    key: str,
    message_id: int | None,
    delivery: str,
    error: str | None,
) -> None:
    conn.execute(
        """
        UPDATE hermes_review_budget_alert
        SET sent_message_id = ?, delivery = ?, delivery_error = ?
        WHERE month_key = ?
        """,
        (message_id, delivery, error, key),
    )
    conn.commit()
