"""N2: each reviewer ticket starts at most one Hermes run, across restarts.

One file per attempt_id, created with O_EXCL under the hermes-ingest state
volume. The file holds the ticket exp_ms so expired entries can be pruned;
an expired ticket already fails verify_ticket. No DB and no Telegram.
"""

from __future__ import annotations

import os
import re

_ATTEMPT_ID = re.compile(r"^[0-9a-f]{64}$")


class TicketStoreError(Exception):
    """The store cannot prove single use. The caller must not call Hermes."""


def consume_ticket(store_dir: str, attempt_id: str, exp_ms: int, now_ms: int) -> bool:
    """True the first time this attempt_id is seen. False on every replay."""
    if not store_dir or not _ATTEMPT_ID.fullmatch(attempt_id):
        raise TicketStoreError("store")
    try:
        os.makedirs(store_dir, mode=0o700, exist_ok=True)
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
        dir_fd = os.open(store_dir, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        raise TicketStoreError(type(exc).__name__) from exc
    return True


def _prune(store_dir: str, now_ms: int) -> None:
    """Drop entries whose ticket expired. Unreadable entries stay."""
    for name in os.listdir(store_dir):
        if not _ATTEMPT_ID.fullmatch(name):
            continue
        path = os.path.join(store_dir, name)
        try:
            with open(path, encoding="ascii") as handle:
                exp_ms = int(handle.read().strip() or "x")
        except (OSError, ValueError):
            continue
        if exp_ms < now_ms:
            try:
                os.unlink(path)
            except OSError:
                continue
