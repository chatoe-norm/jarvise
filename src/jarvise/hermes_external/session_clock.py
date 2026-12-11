"""Bangkok session clock info (no API key).

The clock is computed when the tool is read. A stored row may carry a settings
version only; it is not the clock face. Night hours come from ``HERMES_NIGHT_*``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from jarvise.hermes_external.settings import ExternalSettings, load_external_settings

_BANGKOK = ZoneInfo("Asia/Bangkok")
_WEEKDAY = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def build_session_clock_payload(
    *,
    now: datetime | None = None,
    settings: ExternalSettings | None = None,
) -> dict[str, Any]:
    """Weekday session labels and the configured no-overnight window (info only)."""
    resolved = settings if settings is not None else load_external_settings()
    instant = now or datetime.now(tz=UTC)
    local = instant.astimezone(_BANGKOK)
    weekday = _WEEKDAY[local.weekday()]
    return {
        "timezone": "Asia/Bangkok",
        "local_date": local.date().isoformat(),
        "local_time": local.strftime("%H:%M"),
        "weekday": weekday,
        "weekdays_active": ["Mon", "Tue", "Wed", "Thu", "Fri"],
        "sessions": [
            {"name": "asia", "label": "Asia / Bangkok", "hours_local": resolved.asia_hours},
            {"name": "london", "label": "London overlap", "hours_local": resolved.london_hours},
            {"name": "new_york", "label": "New York overlap", "hours_local": resolved.new_york_hours},
        ],
        "no_overnight_window": {
            "enabled": resolved.night_hold_enabled,
            "start": resolved.night_start,
            "end": resolved.night_end,
            "timezone": "Asia/Bangkok",
            "note": "Owner night-hold info only; not a trade rule.",
        },
        "is_weekday": local.weekday() < 5,
    }
