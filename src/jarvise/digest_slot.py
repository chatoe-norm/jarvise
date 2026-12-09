"""Decide whether to retry one missed OpenClaw news digest.

n8n cannot see the digest directory (it mounts workflows and its own state
only). This check reads filenames and mtimes, then claims one Redis key. It
does not read digest text, write a file, or consult the kill switch: a missed
digest is an alerting-style signal, same as ingest health, and must still be
observable while the switch is engaged. It places no orders.

Hermes is a no-op. Hermes has its own idempotent slot path; a Hermes backfill
is out of scope.

A hook run still in flight is not directly visible, because the digest is
written at the end. Callers schedule this at :20, after the 600 s hook
timeout. ``recent_activity`` is a second guard: any ``*.md`` modified in the
last 10 minutes suppresses the retry. A run that has not touched the
directory yet is not detected.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from jarvise.ops_watch import digest_producer
from jarvise_paper.shadow_veto import digest_dir

logger = logging.getLogger(__name__)

BANGKOK = ZoneInfo("Asia/Bangkok")
CLAIM_PREFIX = "jarvise:digest-backfill:"
CLAIM_TTL_S = 21600
WINDOW_MIN_S = 15 * 60
WINDOW_MAX_S = 120 * 60
RECENT_ACTIVITY_S = 10 * 60


def _clock() -> datetime:
    return datetime.now(BANGKOK)


def latest_slot(now: datetime) -> datetime:
    """Latest 07:00 or 19:00 Asia/Bangkok at or before ``now``."""
    local = now.astimezone(BANGKOK)
    origin = local.date()
    candidates: list[datetime] = []
    for delta in range(2):
        day = origin - timedelta(days=delta)
        for hour in (7, 19):
            slot = datetime(day.year, day.month, day.day, hour, 0, tzinfo=BANGKOK)
            if slot <= local:
                candidates.append(slot)
    if not candidates:
        raise RuntimeError("no digest slot")
    return max(candidates)


def digest_filename(slot: datetime) -> str:
    """UTC ``YYYY-MM-DD-HH.md``. 07:00 Bangkok is ``-00``; 19:00 Bangkok is ``-12``."""
    return slot.astimezone(UTC).strftime("%Y-%m-%d-%H.md")


def _payload(
    *,
    slot: datetime,
    filename: str,
    producer: str,
    exists: bool,
    fire: bool,
    reason: str,
    now: datetime,
) -> dict[str, Any]:
    return {
        "ok": True,
        "slot": slot.isoformat(),
        "file": filename,
        "producer": producer,
        "exists": exists,
        "fire": fire,
        "reason": reason,
        "paper_only": True,
        "at_ms": int(now.timestamp() * 1000),
    }


def _file_exists(directory: Path, filename: str) -> bool | None:
    """True when the name is a file, including zero bytes. None if stat fails."""
    try:
        return (directory / filename).is_file()
    except OSError as exc:
        logger.warning("digest stat failed type=%s", type(exc).__name__)
        return None


def _recent_activity(directory: Path, now_ts: float) -> bool | None:
    """True when any ``*.md`` was modified in the last 10 minutes. Stat only."""
    if not directory.exists():
        return False
    if not directory.is_dir():
        logger.warning("digest dir unread type=%s", "NotADirectoryError")
        return None
    cutoff = now_ts - RECENT_ACTIVITY_S
    try:
        entries = list(directory.iterdir())
    except OSError as exc:
        logger.warning("digest dir unread type=%s", type(exc).__name__)
        return None
    for path in entries:
        try:
            if path.is_file() and path.suffix == ".md" and path.stat().st_mtime >= cutoff:
                return True
        except OSError as exc:
            logger.warning("digest stat failed type=%s", type(exc).__name__)
            return None
    return False


def _open_redis() -> Any:
    url = (os.environ.get("REDIS_URL") or "").strip()
    if not url:
        raise ConnectionError("missing")
    import redis

    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
    )


def _claim(client: Any, key: str) -> str:
    try:
        ok = client.set(key, "1", nx=True, ex=CLAIM_TTL_S)
    except Exception as exc:
        logger.warning("digest backfill redis unavailable type=%s", type(exc).__name__)
        return "redis_unavailable"
    if ok:
        return "claimed"
    return "already_claimed"


def evaluate_digest_slot(
    *,
    now: datetime | None = None,
    directory: Path | None = None,
    producer: str | None = None,
    redis_client: Any | None = None,
) -> dict[str, Any]:
    """Return the public check body. ``fire`` is true only after a new Redis claim."""
    current = _clock() if now is None else now
    if current.tzinfo is None or current.tzinfo.utcoffset(current) is None:
        raise ValueError("now must be timezone-aware")
    slot = latest_slot(current)
    filename = digest_filename(slot)
    who = digest_producer() if producer is None else producer
    folder = digest_dir() if directory is None else directory
    exists = _file_exists(folder, filename)
    exists_bool = exists is True
    base: dict[str, Any] = {
        "slot": slot,
        "filename": filename,
        "producer": who,
        "exists": exists_bool,
        "now": current,
    }
    elapsed = (current.astimezone(BANGKOK) - slot).total_seconds()
    if elapsed < WINDOW_MIN_S or elapsed > WINDOW_MAX_S:
        return _payload(**base, fire=False, reason="outside_window")
    if who != "openclaw":
        return _payload(**base, fire=False, reason="producer_not_openclaw")
    if exists is None:
        base["exists"] = False
        return _payload(**base, fire=False, reason="digest_unreadable")
    if exists:
        return _payload(**base, fire=False, reason="digest_present")
    recent = _recent_activity(folder, current.timestamp())
    if recent is None:
        return _payload(**base, fire=False, reason="digest_unreadable")
    if recent:
        return _payload(**base, fire=False, reason="recent_activity")
    try:
        client = redis_client if redis_client is not None else _open_redis()
    except Exception as exc:
        logger.warning("digest backfill redis unavailable type=%s", type(exc).__name__)
        return _payload(**base, fire=False, reason="redis_unavailable")
    reason = _claim(client, f"{CLAIM_PREFIX}{filename}")
    if reason == "claimed" and _file_exists(folder, filename) is not False:
        # The primary run may have landed while the claim round-trip was in flight.
        base["exists"] = _file_exists(folder, filename) is True
        return _payload(**base, fire=False, reason="digest_present")
    return _payload(**base, fire=reason == "claimed", reason=reason)
