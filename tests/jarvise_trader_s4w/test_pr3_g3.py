"""G3: the snapshot reader accepts a read-only mount and never writes."""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest
from tests.jarvise_trader_s2b.test_account_snapshot import NOW, _issued, _settings

from jarvise_trader.account_snapshot import (
    ACCOUNT_SNAPSHOT_NAME,
    load_account_context,
    write_account_snapshot,
)

_MUTATORS = (
    "write",
    "mkdir",
    "makedirs",
    "chmod",
    "fchmod",
    "unlink",
    "remove",
    "replace",
    "rename",
    "renames",
    "link",
    "symlink",
    "truncate",
    "ftruncate",
    "chown",
    "fchown",
    "lchown",
    "mkfifo",
    "mknod",
    "fsync",
)
_WRITE_OPEN = os.O_CREAT | os.O_EXCL | os.O_TRUNC | os.O_APPEND | getattr(os, "O_RDWR", 0)


def _folder(tmp_path: Path) -> Path:
    folder = tmp_path / "book"
    folder.mkdir()
    write_account_snapshot(_issued(), folder, settings=_settings())
    return folder


def _vfs(flag: int) -> Callable[[int], object]:
    class _Info:
        def __init__(self, bits: int) -> None:
            self.f_flag = bits

    def _read(_dirfd: int) -> _Info:
        return _Info(flag)

    return _read


@pytest.mark.raw_reader
def test_readonly_mount_loads_when_mode_bits_look_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o755)
    assert stat.S_IMODE(folder.stat().st_mode) & stat.S_IWUSR
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


@pytest.mark.raw_reader
def test_writable_mode_without_readonly_flag_stays_bad_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o755)
    monkeypatch.setattr(os, "fstatvfs", _vfs(0))
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_fstatvfs_error_keeps_the_mode_bit_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_dirfd: int) -> object:
        raise OSError(errno.EIO, "vfs")

    monkeypatch.setattr(os, "fstatvfs", _boom)
    writable = _folder(tmp_path)
    writable.chmod(0o755)
    assert load_account_context(writable, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_fstatvfs_error_on_a_nonwritable_dir_still_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _boom(_dirfd: int) -> object:
        raise OSError(errno.EIO, "vfs")

    folder = _folder(tmp_path)
    folder.chmod(0o555)
    monkeypatch.setattr(os, "fstatvfs", _boom)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


@pytest.mark.raw_reader
def test_non_int_mount_flag_keeps_the_mode_bit_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Info:
        f_flag = "nope"

    monkeypatch.setattr(os, "fstatvfs", lambda _dirfd: _Info())
    folder = _folder(tmp_path)
    folder.chmod(0o755)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_readonly_mount_does_not_waive_group_writable_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    (folder / ACCOUNT_SNAPSHOT_NAME).chmod(0o666)
    folder.chmod(0o755)
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_unreadable_readonly_flag_does_not_pass_a_writable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o755)

    def _no_flag(name: str) -> int | None:
        if name == "ST_RDONLY":
            return None
        value = getattr(os, name, None)
        if type(value) is int:
            return value
        return None

    monkeypatch.setattr("jarvise_trader.account_snapshot._os_flag", _no_flag)
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_jobs_group_reads_0750_and_refuses_a_group_writable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """jobs is in the file group. 0750 is not writable; 0770 is refused."""
    folder = _folder(tmp_path)
    folder.chmod(0o750)
    gid = folder.stat().st_gid
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    monkeypatch.setattr(os, "getegid", lambda: gid)
    monkeypatch.setattr(os, "getgroups", lambda: [gid])
    monkeypatch.setattr(os, "access", lambda *_args, **_kwargs: False)
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    folder.chmod(0o770)
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_readonly_mount_refuses_group_write_for_a_gid_the_reader_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o770)
    gid = folder.stat().st_gid
    monkeypatch.setattr(os, "geteuid", lambda: folder.stat().st_uid + 1)
    monkeypatch.setattr(os, "getegid", lambda: gid)
    monkeypatch.setattr(os, "getgroups", lambda: [])
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_readonly_mount_refuses_other_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o777)
    monkeypatch.setattr(os, "geteuid", lambda: folder.stat().st_uid + 1)
    monkeypatch.setattr(os, "getegid", lambda: folder.stat().st_gid + 1)
    monkeypatch.setattr(os, "getgroups", lambda: [])
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    assert load_account_context(folder, _settings(), NOW).reason == "bad_mode"


@pytest.mark.raw_reader
def test_readonly_mount_loads_0750_owned_by_the_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Jobs shares the writer uid, so 0750 on ST_RDONLY must still load."""
    folder = _folder(tmp_path)
    folder.chmod(0o750)
    assert os.geteuid() == folder.stat().st_uid
    assert stat.S_IMODE(folder.stat().st_mode) & stat.S_IWUSR
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


@pytest.mark.raw_reader
def test_readonly_mount_loads_0750_owned_by_someone_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _folder(tmp_path)
    folder.chmod(0o750)
    monkeypatch.setattr(os, "geteuid", lambda: folder.stat().st_uid + 1)
    monkeypatch.setattr(os, "getegid", lambda: folder.stat().st_gid + 1)
    monkeypatch.setattr(os, "getgroups", lambda: [])
    monkeypatch.setattr(os, "fstatvfs", _vfs(os.ST_RDONLY))
    loaded = load_account_context(folder, _settings(), NOW)
    assert loaded.context is not None
    assert loaded.reason == "ok"


@pytest.mark.raw_reader
def test_reader_path_does_not_write_create_lock_or_chmod(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    quiet = _folder(tmp_path)
    quiet.chmod(0o555)
    noisy = tmp_path / "noisy"
    noisy.mkdir()
    write_account_snapshot(_issued(), noisy, settings=_settings())
    noisy.chmod(0o755)
    calls: list[str] = []

    def _forbid(name: str) -> Callable[..., None]:
        def _called(*_args: object, **_kwargs: object) -> None:
            calls.append(name)
            raise AssertionError(name)

        return _called

    for name in _MUTATORS:
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _forbid(name))
    monkeypatch.setattr(fcntl, "flock", _forbid("flock"))
    monkeypatch.setattr(fcntl, "lockf", _forbid("lockf"))
    real_open = os.open

    def _open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if flags & (os.O_ACCMODE | _WRITE_OPEN):
            calls.append(f"open:{flags}")
            raise AssertionError(f"open:{flags}")
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", _open)
    loaded = load_account_context(quiet, _settings(), NOW)
    assert loaded.context is not None
    assert calls == []
    refused = load_account_context(noisy, _settings(), NOW)
    assert refused.reason == "bad_mode"
    assert calls == []
