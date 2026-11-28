"""Quick same-side open cap (SQLite count + call-time default)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from jarvise_assist.cap_env import parse_positive_int_setting

# Registry fallback when ``JARVISE_QUICK_SAME_SIDE_CAP`` is blank or unset.
# The owner DB row still wins when it exists.
# Bounds match ``quick_same_side_cap`` in the Quick config registry.
QUICK_SAME_SIDE_CAP_MIN = 1
QUICK_SAME_SIDE_CAP_MAX = 5
QUICK_SAME_SIDE_CAP_DEFAULT = 2


def clamp_quick_same_side_cap(
    value: int,
    *,
    minimum: int = QUICK_SAME_SIDE_CAP_MIN,
    maximum: int = QUICK_SAME_SIDE_CAP_MAX,
) -> int:
    """Clamp to the registry bounds. Defaults are min 1 and max 5."""
    return max(minimum, min(maximum, value))


def quick_same_side_cap(env: Mapping[str, str] | None = None) -> int:
    """Code default for Quick same-side opens. Read at call time.

    Blank or unset keeps ``QUICK_SAME_SIDE_CAP_DEFAULT``. Invalid values warn
    once and fall back to that constant. A valid int is then clamped to
    ``QUICK_SAME_SIDE_CAP_MIN``–``QUICK_SAME_SIDE_CAP_MAX`` (registry bounds,
    default 1–5), so env ``6`` is ``5``. This is not the paper book cap, and
    it does not override a stored ``quick_same_side_cap`` row.
    """
    if env is None:
        raw = os.environ.get("JARVISE_QUICK_SAME_SIDE_CAP")
    else:
        raw = env.get("JARVISE_QUICK_SAME_SIDE_CAP")
    parsed = parse_positive_int_setting(
        "JARVISE_QUICK_SAME_SIDE_CAP",
        raw,
        default=QUICK_SAME_SIDE_CAP_DEFAULT,
    )
    return clamp_quick_same_side_cap(parsed)


def _norm_side(side: str) -> str:
    s = str(side).lower()
    if s not in {"long", "short"}:
        raise ValueError(f"invalid side: {side!r}")
    return s


def count_open_same_side(conn: Any, side: str) -> int:
    side_l = _norm_side(side)
    trades = conn.execute(
        """
        SELECT COUNT(*) FROM assist_quick_trade
        WHERE status='open' AND lower(side)=?
        """,
        (side_l,),
    ).fetchone()[0]
    regs = conn.execute(
        """
        SELECT COUNT(*) FROM assist_quick_registration
        WHERE status='open' AND side=?
        """,
        (side_l,),
    ).fetchone()[0]
    return int(trades) + int(regs)


def same_side_cap_reached(count: int, cap: int | None = None) -> bool:
    """True when ``count`` fills the cap. Omitted cap uses ``quick_same_side_cap()``."""
    resolved = quick_same_side_cap() if cap is None else cap
    return count >= resolved


def same_side_cap_text(side: str, count: int, cap: int | None = None) -> str:
    """Registration refusal. Omitted cap uses ``quick_same_side_cap()``."""
    side_l = _norm_side(side)
    label = "LONG" if side_l == "long" else "SHORT"
    resolved = quick_same_side_cap() if cap is None else cap
    return f"ไม่ลงทะเบียน — ฝั่ง {label} เปิดอยู่แล้ว {count} ไม้ (เพดานฝั่งละ {resolved}) · ปิดหรือให้ทะเบียนหมดอายุก่อน"
