"""In-process admission for ``/review``. Separate from digest inflight.

``digest._INFLIGHT_HANDLE`` is never read or written here.
"""

from __future__ import annotations

import threading

_LOCK = threading.Lock()
_HOLDERS: list[object] = []


def try_acquire_review(limit: int) -> object | None:
    """Return a private handle, or None when ``limit`` reviews are already held."""
    if limit < 1:
        return None
    with _LOCK:
        if len(_HOLDERS) >= limit:
            return None
        handle = object()
        _HOLDERS.append(handle)
        return handle


def release_review(handle: object) -> None:
    with _LOCK:
        try:
            _HOLDERS.remove(handle)
        except ValueError:
            return


def review_handles() -> tuple[object, ...]:
    with _LOCK:
        return tuple(_HOLDERS)


def reset_review_admission() -> None:
    with _LOCK:
        _HOLDERS.clear()
