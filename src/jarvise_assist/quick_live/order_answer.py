"""Identity and status checks shared by Quick protection queries and book reads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

TERMINAL_OUTCOME = {
    "FILLED": "FILLED",
    "FINISHED": "FILLED",
    "CANCELED": "CANCELED",
    "CANCELLED": "CANCELED",
    "EXPIRED": "EXPIRED",
    "REJECTED": "REJECTED",
}
LIVE = frozenset({"NEW", "PARTIALLY_FILLED", "TRIGGERING", "TRIGGERED", "WORKING"})


def positive_id(raw: object) -> str | None:
    if type(raw) is int:
        return str(raw) if raw > 0 else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and raw.strip("0"):
        return raw
    return None


@dataclass(frozen=True)
class OrderAnswer:
    exchange_id: str
    client_id: str | None
    status: str
    child_id: str | None

    @property
    def trigger_evidence(self) -> bool:
        return self.child_id is not None or self.status in {"TRIGGERED", "FINISHED"}


def validate_answer(
    row: object, symbol: str, *, algo: bool, exchange_id: str | None = None, client_id: str | None = None
) -> OrderAnswer | None:
    """An optional expected id selects the matching mode. Never coerce a client id."""
    if not isinstance(row, Mapping) or row.get("symbol") != symbol:
        return None
    actual = positive_id(row.get("algoId" if algo else "orderId"))
    if actual is None or (exchange_id is not None and actual != exchange_id):
        return None
    client = row.get("clientAlgoId" if algo else "clientOrderId")
    if not isinstance(client, str) or not client.strip():
        client = None
    if client_id is not None and client != client_id:
        return None
    statuses = [row[key] for key in ("status", "algoStatus") if key in row]
    if not statuses or not all(isinstance(s, str) and s == statuses[0] for s in statuses):
        return None
    status = statuses[0].upper()
    if status not in LIVE and status not in TERMINAL_OUTCOME:
        return None
    child = positive_id(row.get("actualOrderId", row.get("actual_order_id"))) if algo else None
    return OrderAnswer(actual, client, status, child)


def _normalized(row: dict[str, Any], answer: OrderAnswer, *, algo: bool) -> dict[str, Any]:
    """Keep both status keys consistent and expose only a usable child id to the ledger."""
    result = dict(row)
    for key in ("status", "algoStatus"):
        if key in row:
            result[key] = answer.status
    if algo:
        result["algoStatus"] = answer.status
        result["actualOrderId"] = answer.child_id
        result.pop("actual_order_id", None)
    return result


def validated_lookup(row: object, pairs: list[tuple[str, str]]) -> dict[str, Any] | None:
    """Check an order GET against the ids actually requested, including after a lost POST."""
    params = dict(pairs)
    algo = "algoId" in params or "clientAlgoId" in params
    answer = validate_answer(
        row,
        params["symbol"],
        algo=algo,
        exchange_id=params.get("algoId" if algo else "orderId"),
        client_id=params.get("clientAlgoId" if algo else "origClientOrderId"),
    )
    if answer is None or not isinstance(row, dict):
        return None
    return _normalized(row, answer, algo=algo)


def validated_rows(
    rows: tuple[dict[str, Any], ...], symbol: str, *, algo: bool
) -> tuple[dict[str, Any], ...]:
    """Give the ledger only validated identities, including the optional child id."""
    return tuple(
        _normalized(row, answer, algo=algo)
        for row in rows
        if (answer := validate_answer(row, symbol, algo=algo)) is not None
    )
