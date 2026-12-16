"""N2: each reviewer ticket starts at most one Hermes run, across restarts.

One file per attempt_id, created with O_EXCL under the hermes-ingest state
volume. The file holds the ticket exp_ms so expired entries can be pruned;
an expired ticket already fails verify_ticket. No DB and no Telegram.

The store fails closed when it may have lost markers: ``.epoch`` records
when the store began. A ticket issued before that moment may have been spent in a store that
is gone, so it is refused. Markers are pruned only a grace period after their
ticket expired, so a request that verified just before expiry cannot have its
marker pruned under it.
"""

from __future__ import annotations

import os
import re

_ATTEMPT_ID = re.compile(r"^[0-9a-f]{64}$")
_EPOCH = ".epoch"
PRUNE_GRACE_MS = 60_000


class TicketStoreError(Exception):
    """The store cannot prove single use. The caller must not call Hermes."""


def consume_ticket(store_dir: str, attempt_id: str, exp_ms: int, now_ms: int, issued_ms: int) -> bool:
    """True the first time this attempt_id is seen. False on every replay."""
    if not store_dir or not _ATTEMPT_ID.fullmatch(attempt_id):
        raise TicketStoreError("store")
    try:
        if issued_ms < _epoch(store_dir, now_ms):
            raise TicketStoreError("epoch")
        _prune(store_dir, now_ms)
        path = os.path.join(store_dir, attempt_id)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, str(exp_ms).encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        _sync_dir(store_dir)
    except OSError as exc:
        raise TicketStoreError(type(exc).__name__) from exc
    return True


def open_ticket_store(store_dir: str, now_ms: int) -> None:
    """Start the store's epoch at process start, so tickets issued after a
    fresh deploy are not refused. Best effort: consume still fails closed."""
    if not store_dir:
        return
    try:
        _epoch(store_dir, now_ms)
    except (OSError, TicketStoreError):
        return


def _sync_dir(store_dir: str) -> None:
    dir_fd = os.open(store_dir, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _read_epoch(path: str) -> int:
    with open(path, encoding="ascii") as handle:
        text = handle.read().strip()
    if not text.isdigit():
        raise TicketStoreError("epoch")
    return int(text)


def _epoch(store_dir: str, now_ms: int) -> int:
    """When this store began. A new store, or one with no epoch, begins now.

    A lost or replaced store comes back empty with a new epoch, so every
    ticket issued before it is refused. That window is one ticket TTL.
    """
    os.makedirs(store_dir, mode=0o700, exist_ok=True)
    path = os.path.join(store_dir, _EPOCH)
    try:
        return _read_epoch(path)
    except FileNotFoundError:
        pass
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_epoch(path)
    try:
        os.write(fd, str(now_ms).encode("ascii"))
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir(store_dir)
    return now_ms


def _prune(store_dir: str, now_ms: int) -> None:
    """Drop entries whose ticket expired more than the grace ago. Unreadable entries stay."""
    for name in os.listdir(store_dir):
        if not _ATTEMPT_ID.fullmatch(name):
            continue
        path = os.path.join(store_dir, name)
        try:
            with open(path, encoding="ascii") as handle:
                exp_ms = int(handle.read().strip() or "x")
        except (OSError, ValueError):
            continue
        if exp_ms + PRUNE_GRACE_MS < now_ms:
            try:
                os.unlink(path)
            except OSError:
                continue
