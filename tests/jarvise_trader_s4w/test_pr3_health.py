"""Healthcheck for the account-snapshot writer. Files under a physical temp dir."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from tests.jarvise_trader_s4w.test_pr2_writer import Router, _service, _status

from jarvise_trader.catalog import settings_catalog
from jarvise_trader_writer.healthcheck import (
    AGE_ENV,
    DEFAULT_MAX_AGE_S,
    DIR_ENV,
    MAX_MAX_AGE_S,
    MAX_STATUS_BYTES,
    MIN_MAX_AGE_S,
    STATUS_NAME,
    WRITER_ON_ENV,
    assess,
    main,
    max_age_s,
    snapshot_dir,
)

_NOW = 1_700_000_000_000
_SECRET = "super-secret-token"


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    """Physical directory. macOS ``/var`` is a symlink, which this check refuses."""
    resolved = tmp_path.resolve()
    cursor = Path(resolved.anchor)
    for part in resolved.parts[1:]:
        cursor /= part
        assert not cursor.is_symlink()
    return resolved


def _write(folder: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "consecutive_failures": 0,
        "last_attempt_ms": _NOW,
        "last_ok_ms": _NOW,
        "last_reason": "ok",
        "used_weight_1m": 10,
    }
    payload.update(overrides)
    (folder / STATUS_NAME).write_text(json.dumps(payload), encoding="ascii")
    return payload


def _catalog() -> dict[str, object]:
    return {spec.key: spec for spec in settings_catalog()}


def test_health_max_age_matches_the_slow_cycle_and_backoff() -> None:
    catalog = _catalog()
    write_s = catalog["ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S"].default
    jitter_ms = catalog["ACCOUNT_SNAPSHOT_JITTER_MS"].default
    backoff_s = catalog["ACCOUNT_SNAPSHOT_BACKOFF_MAX_S"].default
    assert isinstance(write_s, int)
    assert isinstance(jitter_ms, int)
    assert isinstance(backoff_s, int)
    expected = write_s + (jitter_ms + 999) // 1000 + backoff_s
    spec = catalog["ACCOUNT_SNAPSHOT_HEALTH_MAX_AGE_S"]
    assert spec.default == expected == DEFAULT_MAX_AGE_S == 662
    assert spec.minimum == MIN_MAX_AGE_S
    assert spec.maximum == MAX_MAX_AGE_S
    assert spec.env == AGE_ENV


def test_fresh_ok_null_weight_and_nonterminal_reasons_are_healthy(snap: Path) -> None:
    _write(snap, last_ok_ms=None, used_weight_1m=None)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) is None
    assert assess(snap, _NOW + DEFAULT_MAX_AGE_S * 1000, DEFAULT_MAX_AGE_S) is None
    for reason in ("writer_failed", "rate_limited", "clock_skew", "incomplete"):
        _write(snap, last_reason=reason, consecutive_failures=2)
        assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) is None


def test_stale_future_and_terminal_reasons(snap: Path) -> None:
    _write(snap)
    assert assess(snap, _NOW + DEFAULT_MAX_AGE_S * 1000 + 1, DEFAULT_MAX_AGE_S) == "stale"
    assert assess(snap, _NOW - 1, DEFAULT_MAX_AGE_S) == "stale"
    _write(snap, last_reason="key_unsafe")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "key_unsafe"
    _write(snap, last_reason="config_invalid")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "config_invalid"


def test_missing_symlink_and_non_regular_files(snap: Path) -> None:
    assert assess(snap / "absent", _NOW, DEFAULT_MAX_AGE_S) == "missing"
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "missing"
    folder = snap / "book"
    folder.mkdir()
    outside = snap / "outside.json"
    outside.write_text("{}", encoding="ascii")
    (folder / STATUS_NAME).symlink_to(outside)
    assert assess(folder, _NOW, DEFAULT_MAX_AGE_S) == "symlink"
    (folder / STATUS_NAME).unlink()
    (folder / STATUS_NAME).mkdir()
    assert assess(folder, _NOW, DEFAULT_MAX_AGE_S) == "bad_file"
    linked = snap / "linked"
    linked.symlink_to(folder, target_is_directory=True)
    assert assess(linked, _NOW, DEFAULT_MAX_AGE_S) == "symlink"
    fifo = snap / "fifo"
    fifo.mkdir()
    os.mkfifo(fifo / STATUS_NAME)
    assert assess(fifo, _NOW, DEFAULT_MAX_AGE_S) == "bad_file"


def test_ancestor_symlink_hides_a_healthy_status(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    vault = snap / "vault"
    book = vault / "book"
    book.mkdir(parents=True)
    _write(book)
    before = _fd_count()
    assert assess(book, _NOW, DEFAULT_MAX_AGE_S) is None
    assert _fd_count() == before
    alias = snap / "alias"
    alias.symlink_to(vault, target_is_directory=True)
    hidden = alias / "book"
    before = _fd_count()
    assert assess(hidden, _NOW, DEFAULT_MAX_AGE_S) == "symlink"
    assert _fd_count() == before
    assert main({DIR_ENV: str(hidden)}, now_ms=_NOW) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "symlink"
    assert captured.out == ""
    assert _fd_count() == before


def _fd_count() -> int:
    return len(list(Path("/dev/fd").iterdir()))


def test_bad_documents_do_not_echo_the_body(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (snap / STATUS_NAME).write_text("{", encoding="ascii")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_json"
    (snap / STATUS_NAME).write_bytes(b"\xef\xbb\xbf{}")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_json"
    (snap / STATUS_NAME).write_text('{"last_reason": NaN}', encoding="ascii")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_json"
    duplicated = (
        '{"consecutive_failures":0,"consecutive_failures":1,'
        '"last_attempt_ms":1,"last_ok_ms":1,"last_reason":"ok","used_weight_1m":1}'
    )
    (snap / STATUS_NAME).write_text(duplicated, encoding="ascii")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, extra=_SECRET)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, last_reason=_SECRET)
    assert main({DIR_ENV: str(snap)}, now_ms=_NOW) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "bad_document"
    assert _SECRET not in captured.err
    assert _SECRET not in captured.out
    _write(snap, last_attempt_ms=True)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, consecutive_failures=-1)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, used_weight_1m=1.5)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, last_ok_ms=-1)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    _write(snap, last_reason="")
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_document"
    (snap / STATUS_NAME).write_bytes(b"x" * (MAX_STATUS_BYTES + 1))
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "too_large"


def test_age_and_dir_env_fall_back_without_printing(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert snapshot_dir({}) == Path("/var/lib/jarvise/account-snapshot")
    assert snapshot_dir({DIR_ENV: "relative/book"}) is None
    assert snapshot_dir({DIR_ENV: "/tmp/book/../escape"}) is None
    assert max_age_s({}) == DEFAULT_MAX_AGE_S
    assert max_age_s({AGE_ENV: ""}) == DEFAULT_MAX_AGE_S
    assert max_age_s({AGE_ENV: "nope"}) == DEFAULT_MAX_AGE_S
    assert max_age_s({AGE_ENV: "1"}) == DEFAULT_MAX_AGE_S
    assert max_age_s({AGE_ENV: "62"}) == 62
    _write(snap)
    assert main({DIR_ENV: "data/hermes", AGE_ENV: _SECRET}, now_ms=_NOW) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "bad_path"
    assert _SECRET not in captured.err
    assert main({DIR_ENV: str(snap), AGE_ENV: "662"}, now_ms=_NOW) == 0
    assert capsys.readouterr().err == ""


def test_stat_failure_is_unhealthy(snap: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(snap)
    real_fstat = os.fstat
    wanted = (snap / STATUS_NAME).stat()
    identity = (wanted.st_dev, wanted.st_ino)

    def _boom(fd: int) -> os.stat_result:
        info = real_fstat(fd)
        if (info.st_dev, info.st_ino) == identity:
            raise OSError("stat")
        return info

    monkeypatch.setattr(os, "fstat", _boom)
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "bad_file"


def test_config_invalid_writer_stays_unhealthy(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    service, logs, _sleeps, _clock = _service(
        snap,
        Router(),
        ACCOUNT_SNAPSHOT_MAX_AGE_S=1,
    )
    service.run(max_cycles=3)
    assert logs == ["config_invalid"]
    status = _status(snap)
    assert status["last_reason"] == "config_invalid"
    before = sorted(path.name for path in snap.iterdir())
    code = main({DIR_ENV: str(snap), AGE_ENV: "662"}, now_ms=int(status["last_attempt_ms"]))
    assert sorted(path.name for path in snap.iterdir()) == before
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() == "config_invalid"
    assert captured.out == ""
    assert "balance" not in captured.err


def _freeze(folder: Path) -> tuple[bytes, int, list[str]]:
    path = folder / STATUS_NAME
    return path.read_bytes(), path.stat().st_mtime_ns, sorted(item.name for item in folder.iterdir())


def test_enabled_root_rejects_a_fresh_status_without_writing(
    snap: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leftover ok file must not keep an enabled root process healthy."""
    _write(snap)
    before = _freeze(snap)
    env = {DIR_ENV: str(snap), WRITER_ON_ENV: "true"}
    code = main(env, now_ms=_NOW, euid=0)
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() == "config_invalid"
    assert captured.out == ""
    assert _freeze(snap) == before
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert main(env, now_ms=_NOW) == 1
    assert capsys.readouterr().err.strip() == "config_invalid"
    assert _freeze(snap) == before
    for flag in ("TRUE", "1", "yes", "t", " yes ", "on", "enabled"):
        assert main({DIR_ENV: str(snap), WRITER_ON_ENV: flag}, now_ms=_NOW, euid=0) == 1
        assert capsys.readouterr().err.strip() == "config_invalid"
        assert _freeze(snap) == before


def test_disabled_root_keeps_todays_file_assessment(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Flag off does not become the new root refusal, with or without a file."""
    env = {DIR_ENV: str(snap), WRITER_ON_ENV: "false"}
    assert main(env, now_ms=_NOW, euid=0) == 1
    assert capsys.readouterr().err.strip() == "missing"
    _write(snap)
    before = _freeze(snap)
    assert main(env, now_ms=_NOW, euid=0) == 0
    assert capsys.readouterr().err == ""
    assert _freeze(snap) == before
    for flag in ("FALSE", "0", "no", "f", " false ", ""):
        assert main({DIR_ENV: str(snap), WRITER_ON_ENV: flag}, now_ms=_NOW, euid=0) == 0
        assert capsys.readouterr().err == ""
    assert main({DIR_ENV: str(snap)}, now_ms=_NOW, euid=0) == 0
    assert _freeze(snap) == before


def test_nonzero_euid_with_a_fresh_ok_stays_healthy(snap: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write(snap)
    before = _freeze(snap)
    env = {DIR_ENV: str(snap), WRITER_ON_ENV: "true"}
    assert main(env, now_ms=_NOW, euid=1000) == 0
    assert capsys.readouterr().err == ""
    assert main({DIR_ENV: str(snap), WRITER_ON_ENV: "on"}, now_ms=_NOW, euid=1000) == 0
    assert _freeze(snap) == before


def test_disabled_writer_has_no_status_file(snap: Path) -> None:
    service, logs, _sleeps, _clock = _service(
        snap,
        Router(),
        ACCOUNT_SNAPSHOT_WRITER_ON=False,
    )
    service.cycle()
    assert logs == ["disabled"]
    assert not (snap / STATUS_NAME).exists()
    assert assess(snap, _NOW, DEFAULT_MAX_AGE_S) == "missing"
