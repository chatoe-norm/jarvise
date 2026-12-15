#!/usr/bin/env python3
"""The Hermes gateway config.yaml as one unit (stdlib only; never prints its bytes).

The gateway directory (data/hermes/gateway) is writable by the agent container,
so root never follows a link there. Every access goes through a directory fd
opened component by component with O_NOFOLLOW from the checkout, and the file
itself is opened with O_NOFOLLOW (a planted symlink is refused, never read or
written through) and must be a regular file (O_NONBLOCK, so a FIFO cannot hang
the deploy).

  read()       the live bytes, mode and owner, or None when absent
  publish(b)   capture the prior state first and, when the caller says what it
               expects there (sha256 of the bytes, or None for "absent"), refuse
               if an edit slipped in since (nothing is written then);
               restore() is armed from here on,
               so a failure after the rename can still be undone), write a
               backup into a root-only directory outside the gateway tree
               under an unguessable name (O_EXCL, newest BAK_KEEP kept; a prior
               equal to the newest backup is not saved again), then
               replace config.yaml atomically: an O_EXCL temp file with a
               random name in the same directory, fchmod/fchown on the fd,
               fsync, rename (which replaces a link, never follows it), fsync
               of the directory.
  restore()    put back the exact prior bytes, mode and owner, or remove the
               file when there was none. A no-op until publish() armed it.
"""

from __future__ import annotations

import errno
import hashlib
import os
import secrets
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_containers import DeployError  # noqa: E402

GATEWAY_DIR = ("data", "hermes", "gateway")
NAME = "config.yaml"
LABEL = "data/hermes/gateway/config.yaml"
BAK_ROOT = "/var/lib/jarvise/deploy/gateway-bak"
BAK_PREFIX = "config.yaml.bak-"
BAK_KEEP = 10
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


ANY = object()  # publish(): no expectation about the prior state


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    data: bytes
    mode: int
    uid: int
    gid: int


def open_dir(repo: Path, *, create: bool = True) -> int:
    """A directory fd on REPO/data/hermes/gateway; no component may be a symlink."""
    fd = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
    try:
        for part in GATEWAY_DIR:
            try:
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o755, dir_fd=fd)
                nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise DeployError(
                        "data/hermes/gateway: a path component is a symlink or not a directory"
                    ) from exc
                raise
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def read_at(dfd: int, name: str = NAME) -> Snapshot | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW | _CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DeployError(f"{LABEL} is a symlink") from exc
        raise DeployError(f"{LABEL} cannot be opened ({errno.errorcode.get(exc.errno, exc.errno)})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DeployError(f"{LABEL} is not a regular file")
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return Snapshot(b"".join(chunks), st.st_mode & 0o7777, st.st_uid, st.st_gid)


def _write_fd(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def write_at(dfd: int, data: bytes, mode: int, uid: int, gid: int, name: str = NAME) -> None:
    tmp = f".{name}.new.{secrets.token_hex(8)}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o600, dir_fd=dfd)
    try:
        try:
            _write_fd(fd, data)
            os.fchmod(fd, mode)
            if os.geteuid() == 0 and uid >= 0:
                os.fchown(fd, uid, gid)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        try:
            os.unlink(tmp, dir_fd=dfd)
        except OSError:
            pass
        raise
    os.fsync(dfd)


def _private_root(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise DeployError(f"{path} must be a 0700 directory owned by the deploy user")
    return path


def _same_file(path: Path, data: bytes) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | _NOFOLLOW | _CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        return stat.S_ISREG(st.st_mode) and st.st_size == len(data) and os.read(fd, len(data) + 1) == data
    finally:
        os.close(fd)


class GatewayConfig:
    def __init__(self, repo: Path, *, bak_root: str | Path = BAK_ROOT, keep: int = BAK_KEEP) -> None:
        self.repo = Path(repo)
        self.bak_root = Path(bak_root)
        self.keep = keep
        self.armed = False
        self.prior: Snapshot | None = None
        self.backup_path: Path | None = None

    def read(self) -> Snapshot | None:
        try:
            dfd = open_dir(self.repo, create=False)
        except FileNotFoundError:
            return None
        try:
            return read_at(dfd)
        finally:
            os.close(dfd)

    def backup(self, prior: Snapshot) -> Path:
        root = _private_root(self.bak_root)
        newest = sorted(p for p in os.listdir(root) if p.startswith(BAK_PREFIX))[-1:]
        if newest and _same_file(root / newest[0], prior.data):
            return root / newest[0]  # the same bytes are already saved: do not use up a slot
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        path = root / f"{BAK_PREFIX}{stamp}-{secrets.token_hex(8)}"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o600)
        try:
            _write_fd(fd, prior.data)
            os.fsync(fd)
        finally:
            os.close(fd)
        old = sorted(p for p in os.listdir(root) if p.startswith(BAK_PREFIX))
        for name in old[: max(0, len(old) - self.keep)]:
            try:
                os.unlink(root / name)
            except OSError:
                pass
        return path

    def publish(self, data: bytes, owner: tuple[int, int], expect: object = ANY) -> None:
        dfd = open_dir(self.repo)
        try:
            self.prior = read_at(dfd)
            if expect is not ANY and (None if self.prior is None else digest(self.prior.data)) != expect:
                self.prior = None
                raise DeployError(f"{LABEL} changed since it was checked; nothing was published")
            self.armed = True  # from here on restore() puts the prior state back
            if self.prior is not None:
                self.backup_path = self.backup(self.prior)
            write_at(dfd, data, 0o600, *owner)
        finally:
            os.close(dfd)

    def restore(self) -> bool:
        """Undo publish(); False when there was nothing to undo."""
        if not self.armed:
            return False
        dfd = open_dir(self.repo)
        try:
            if self.prior is None:
                try:
                    os.unlink(NAME, dir_fd=dfd)
                except FileNotFoundError:
                    pass
            else:
                p = self.prior
                write_at(dfd, p.data, p.mode, p.uid, p.gid)
        finally:
            os.close(dfd)
        return True
