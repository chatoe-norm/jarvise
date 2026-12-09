"""Compose healthcheck for the account-snapshot writer.

Stdlib only. Reads ``writer_status.json`` beside the snapshot. No network,
no Binance call, no write, and no key. Exit 0 only when that file is a
regular non-symlink file of sane size, its fields are the status allowlist,
``last_attempt_ms`` is within ``ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S``, and
``last_reason`` is not terminal.

``config_invalid`` and ``key_unsafe`` are terminal: the writer publishes
them and then stops refreshing the file. A missing file is unhealthy. The
writer does not create one while ``ACCOUNT_SNAPSHOT_WRITER_ON`` is false, so
a started-but-dormant container stays unhealthy. An enabled process whose
effective uid is 0 is ``config_invalid`` before any status file is read,
including when a leftover fresh file is present. A disabled process is
assessed from the file, so uid 0 with the flag off is ``missing`` only when
there is no file. The healthcheck writes nothing either way. The service is
in the ``acctsnap`` profile and is not started while dormant.

Every directory component is opened through a dir fd with ``O_NOFOLLOW``.
A symlink in any component, including an ancestor, is ``symlink``.

Prints a reason code on failure. Never prints the file or a secret.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path

DIR_ENV = "HERMES_ACCOUNT_SNAPSHOT_DIR"
AGE_ENV = "HERMES_ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S"
WRITER_ON_ENV = "HERMES_ACCOUNT_SNAPSHOT_WRITER_ON"
# Catalog bool tokens (jarvise_trader.settings). Duplicated so this module
# stays stdlib-only and does not import the catalog.
_TRUE = frozenset({"1", "true", "yes", "t"})
_FALSE = frozenset({"0", "false", "no", "f"})
DEFAULT_DIR = "/var/lib/jarvise/account-snapshot"
# Slow interval 60s + jitter 2s + backoff cap 600s. Kept equal to the catalog.
DEFAULT_MAX_AGE_S = 662
MIN_MAX_AGE_S = 62
MAX_MAX_AGE_S = 86400
STATUS_NAME = "writer_status.json"
MAX_STATUS_BYTES = 4096
_FIELDS = (
    "consecutive_failures",
    "last_attempt_ms",
    "last_ok_ms",
    "last_reason",
    "used_weight_1m",
)
_TERMINAL = frozenset({"config_invalid", "key_unsafe"})
_REASON = re.compile(r"[a-z0-9_]{1,64}\Z")
_DIGITS = re.compile(r"[0-9]+\Z")
_BAD = object()


class _DuplicateKey(Exception):
    """The status object repeated a key."""


def snapshot_dir(env: Mapping[str, str]) -> Path | None:
    """Absolute snapshot directory from ``env``, or the catalog default."""
    raw = env.get(DIR_ENV, "").strip()
    if raw == "":
        raw = DEFAULT_DIR
    folder = Path(raw)
    if not folder.is_absolute() or ".." in folder.parts:
        return None
    return folder


def max_age_s(env: Mapping[str, str]) -> int:
    """Age limit in seconds. Blank, invalid, or out of range keeps the default."""
    raw = env.get(AGE_ENV, "").strip()
    if _DIGITS.fullmatch(raw) is None:
        return DEFAULT_MAX_AGE_S
    value = int(raw, 10)
    if value < MIN_MAX_AGE_S or value > MAX_MAX_AGE_S:
        return DEFAULT_MAX_AGE_S
    return value


def assess(directory: Path, now_ms: int, age_s: int) -> str | None:
    """Return a reason code, or ``None`` when the status file is healthy."""
    blob, problem = _read_status(directory)
    if problem is not None:
        return problem
    if blob is None:
        return "bad_file"
    parsed, problem = _parse(blob)
    if problem is not None or parsed is None:
        return problem or "bad_document"
    reason = parsed["last_reason"]
    if not isinstance(reason, str) or _REASON.fullmatch(reason) is None:
        return "bad_document"
    attempt = _nonneg(parsed["last_attempt_ms"], allow_null=False)
    failures = _nonneg(parsed["consecutive_failures"], allow_null=False)
    last_ok = _nonneg(parsed["last_ok_ms"], allow_null=True)
    weight = _nonneg(parsed["used_weight_1m"], allow_null=True)
    if attempt is _BAD or failures is _BAD or last_ok is _BAD or weight is _BAD:
        return "bad_document"
    if not isinstance(attempt, int):
        return "bad_document"
    if reason in _TERMINAL:
        return reason
    if attempt > now_ms or now_ms - attempt > age_s * 1000:
        return "stale"
    return None


def _writer_enabled(env: Mapping[str, str]) -> bool:
    """Whether an enabled-root healthcheck must refuse before reading status.

    Missing and blank match the catalog default (off). True and false tokens
    match catalog bool parsing, after strip and case fold. Any other value is
    on, so a root process fails closed instead of trusting a leftover file.
    A non-root process does not use this result.
    """
    if WRITER_ON_ENV not in env:
        return False
    raw = env[WRITER_ON_ENV]
    if not isinstance(raw, str):
        return True
    text = raw.strip().lower()
    if text in _TRUE:
        return True
    if text == "" or text in _FALSE:
        return False
    return True


def main(
    env: Mapping[str, str] | None = None,
    now_ms: int | None = None,
    euid: int | None = None,
) -> int:
    """Exit 0 when the status file is healthy. Prints one reason code otherwise.

    ``euid`` defaults to ``os.geteuid``. Effective uid 0 with the writer flag
    on (or an unparseable flag) is ``config_invalid`` and does not read the
    status file. A disabled flag keeps today's file assessment, including
    when the uid is 0.
    """
    names: Mapping[str, str] = os.environ if env is None else env
    effective = os.geteuid() if euid is None else euid
    if effective == 0 and _writer_enabled(names):
        print("config_invalid", file=sys.stderr)
        return 1
    folder = snapshot_dir(names)
    if folder is None:
        print("bad_path", file=sys.stderr)
        return 1
    when = int(time.time() * 1000) if now_ms is None else now_ms
    reason = assess(folder, when, max_age_s(names))
    if reason is None:
        return 0
    print(reason, file=sys.stderr)
    return 1


def _nonneg(value: object, *, allow_null: bool) -> object:
    if allow_null and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return _BAD
    return value


def _read_status(directory: Path) -> tuple[bytes | None, str | None]:
    dirfd, problem = _open_snapshot_dir(directory)
    if problem is not None:
        return None, problem
    if dirfd is None:
        return None, "bad_file"
    try:
        return _read_at(dirfd)
    finally:
        os.close(dirfd)


def _open_snapshot_dir(directory: Path) -> tuple[int | None, str | None]:
    """Open ``directory`` without following a symlink in any component.

    The caller closes the fd. On failure every fd opened here is closed.
    """
    parts = directory.parts
    if not parts or not directory.is_absolute() or ".." in parts:
        return None, "bad_path"
    try:
        current = os.open(parts[0], os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, "missing"
        return None, "bad_file"
    for part in parts[1:]:
        opened, problem = _open_child(current, part)
        if problem is not None or opened is None:
            os.close(current)
            return None, problem or "bad_file"
        os.close(current)
        current = opened
    return current, None


def _open_child(parent: int, part: str) -> tuple[int | None, str | None]:
    """Open one child directory. ``parent`` stays open."""
    try:
        info = os.lstat(part, dir_fd=parent)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, "missing"
        return None, "bad_file"
    if stat.S_ISLNK(info.st_mode):
        return None, "symlink"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        opened = os.open(part, flags, dir_fd=parent)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink"
        if exc.errno == errno.ENOENT:
            return None, "missing"
        return None, "bad_file"
    return opened, None


def _read_at(dirfd: int) -> tuple[bytes | None, str | None]:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        opened = os.open(STATUS_NAME, flags, dir_fd=dirfd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, "missing"
        if exc.errno == errno.ELOOP:
            return None, "symlink"
        return None, "bad_file"
    try:
        try:
            info = os.fstat(opened)
        except OSError:
            return None, "bad_file"
        if not stat.S_ISREG(info.st_mode):
            return None, "bad_file"
        if info.st_size > MAX_STATUS_BYTES:
            return None, "too_large"
        try:
            blob = os.read(opened, MAX_STATUS_BYTES + 1)
        except OSError:
            return None, "bad_file"
    finally:
        os.close(opened)
    if len(blob) > MAX_STATUS_BYTES:
        return None, "too_large"
    return blob, None


def _parse(blob: bytes) -> tuple[dict[str, object] | None, str | None]:
    if blob.startswith(b"\xef\xbb\xbf"):
        return None, "bad_json"
    try:
        payload = json.loads(
            blob.decode("utf-8"),
            object_pairs_hook=_pairs,
            parse_constant=_reject_constant,
        )
    except _DuplicateKey:
        return None, "bad_document"
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, "bad_json"
    if not isinstance(payload, dict) or tuple(sorted(payload)) != _FIELDS:
        return None, "bad_document"
    return payload, None


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise _DuplicateKey
        found[key] = value
    return found


def _reject_constant(_value: str) -> None:
    raise ValueError("constant")


if __name__ == "__main__":
    sys.exit(main())
