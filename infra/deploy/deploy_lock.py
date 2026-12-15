#!/usr/bin/env python3
"""One host-wide deploy lock (stdlib only).

  deploy_lock.py exec --file F --wait S -- CMD [ARG...]
      Hold an exclusive flock on F, then exec CMD with the locked descriptor
      inherited and its number in JARVISE_DEPLOY_LOCK_FD.
  deploy_lock.py check --file F
      Exit 0 only when JARVISE_DEPLOY_LOCK_FD is a descriptor on F itself (same
      device and inode, a regular file) that holds the exclusive flock.

Re-entry works only through the inherited descriptor: flock belongs to the open
file description, so the process that inherited it can take the lock again at
once, while a fresh open of F (another deploy) blocks. An inherited number that
points at another file, a descriptor that is not open, or one that cannot take
the lock is ignored and F is locked from a fresh open like any other caller.
Exit 2 when the lock is not acquired within S seconds or F is not a regular file.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import stat
import sys
import time

ENV = "JARVISE_DEPLOY_LOCK_FD"


class LockError(Exception):
    pass


def _same_file(fd: int, path: str) -> bool:
    try:
        held = os.fstat(fd)
        disk = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(held.st_mode) and (held.st_dev, held.st_ino) == (disk.st_dev, disk.st_ino)


def _try_lock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    except OSError:
        return False
    return True


def inherited(path: str, environ: dict[str, str] | None = None) -> int | None:
    """The inherited descriptor when it is on PATH and holds (or takes) the lock."""
    raw = (os.environ if environ is None else environ).get(ENV, "")
    if not raw.isdigit():
        return None
    fd = int(raw)
    if not _same_file(fd, path):
        return None
    return fd if _try_lock(fd) else None


def acquire(path: str, wait_s: float, *, sleep=time.sleep, clock=time.monotonic) -> int:
    fd = inherited(path)
    if fd is not None:
        return fd
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise LockError(f"cannot open {path} ({exc.strerror})") from exc
    if not _same_file(fd, path):
        os.close(fd)
        raise LockError(f"{path} is not a regular file")
    deadline = clock() + max(0.0, wait_s)
    while not _try_lock(fd):
        if clock() >= deadline:
            os.close(fd)
            raise LockError(f"another deploy holds {path}")
        sleep(0.2)
    return fd


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, cmd = argv[:cut], argv[cut + 1 :]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("exec", "check"))
    parser.add_argument("--file", required=True)
    parser.add_argument("--wait", type=float, default=600.0)
    args = parser.parse_args(argv)
    if args.command == "check":
        return 0 if inherited(args.file) is not None else 1
    if not cmd:
        print("deploy_lock: exec needs a command after --", file=sys.stderr)
        return 2
    try:
        fd = acquire(args.file, args.wait)
    except LockError as exc:
        print(f"deploy refused: {exc}", file=sys.stderr)
        return 2
    os.set_inheritable(fd, True)
    env = dict(os.environ)
    env[ENV] = str(fd)
    try:
        os.execvpe(cmd[0], cmd, env)
    except OSError as exc:
        print(f"deploy_lock: cannot run {cmd[0]} ({exc.strerror})", file=sys.stderr)
        return 2
    return 2  # not reached


if __name__ == "__main__":
    raise SystemExit(main())
