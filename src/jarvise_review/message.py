"""The only Telegram send path used by the reviewer."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from jarvise_notify.telegram import send_message

PASS_LINE_TH = "ผ่าน gate ไม่ได้แปลว่าจะได้กำไร"
PASS_LINE_EN = "gate pass is not a profit forecast"


def send_owner_message(text: str, *, client: Any = None) -> int | None:
    """Send one owner message. Every reviewer send goes through here."""
    return send_message(text, client=client)


def _fmt(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "n/a"
    if isinstance(value, float):
        return f"{value:.6g}"
    if isinstance(value, int):
        return str(value)
    return str(value)


def format_owner_message(
    bundle: Mapping[str, Any],
    verdict: str,
    *,
    fallback_used: bool,
    cross_check: bool,
) -> str:
    """Owner text. Numbers come from the stored bundle, in percent for range."""
    numbers = bundle.get("numbers") if isinstance(bundle.get("numbers"), Mapping) else {}
    assert isinstance(numbers, Mapping)
    head = "Reviewer fallback" if fallback_used else "Reviewer"
    lines = [
        head,
        f"verdict: {verdict}",
        f"{bundle.get('symbol', '')} {bundle.get('side', '')}".strip(),
        (
            f"adx={_fmt(numbers.get('adx'))} di_gap={_fmt(numbers.get('di_gap'))} "
            f"r={_fmt(numbers.get('r'))} btc={_fmt(numbers.get('btc'))}"
        ),
    ]
    if cross_check:
        lines.append("cross-check")
    failing = bundle.get("failing")
    if isinstance(failing, list) and failing and verdict == "reject":
        lines.append("rules: " + ", ".join(str(item) for item in failing))
    if verdict == "pass":
        lines.append(PASS_LINE_TH)
        lines.append(PASS_LINE_EN)
    return "\n".join(lines)
