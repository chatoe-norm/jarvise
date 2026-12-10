"""Bangkok session clock info (no API key)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

_BANGKOK = ZoneInfo("Asia/Bangkok")


def build_session_clock_payload(*, now: datetime | None = None) -> dict[str, Any]:
    """Mon–Fri session labels and the no-overnight window (info JSON only)."""
    instant = now or datetime.now(tz=UTC)
    local = instant.astimezone(_BANGKOK)
    weekday = local.strftime("%a")
    return {
        "timezone": "Asia/Bangkok",
        "local_date": local.date().isoformat(),
        "local_time": local.strftime("%H:%M"),
        "weekday": weekday,
        "weekdays_active": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "sessions": [
            {"name": "asia", "label": "Asia / Bangkok", "hours_local": "08:00–17:00"},
            {"name": "london", "label": "London overlap", "hours_local": "14:00–23:00"},
            {"name": "new_york", "label": "New York overlap", "hours_local": "20:00–04:00"},
        ],
        "no_overnight_window": {
            "start": "23:30",
            "end": "07:30",
            "timezone": "Asia/Bangkok",
            "note": "Owner night-hold info only; not a trade rule.",
        },
        "is_weekday": weekday in {"Mon", "Tue", "Wed", "Thu", "Fri"},
    }
