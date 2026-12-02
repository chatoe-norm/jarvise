"""Writer-only Ed25519 read key. Shared BINANCE_* names are not auth."""

from __future__ import annotations

import base64
import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from tests.jarvise_trader_s4w.test_pr2_writer import Clock, Router, _Fixed, _status, _writer_settings

from jarvise_exchange.binance_spot import BinanceAuth, sign_payload
from jarvise_trader.catalog import settings_catalog
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader_writer import account_snapshot as writer_auth
from jarvise_trader_writer.account_snapshot import build_service, quiet_auth, resolve_writer_read_auth
from jarvise_trader_writer.healthcheck import AGE_ENV, DIR_ENV, main
from jarvise_trader_writer.read_client import HttpReply
from jarvise_trader_writer.service import WriterService

_KEY = "TEST_READ_KEY_ID"
_SHARED_KEY = "TEST_SHARED_KEY_ID"
_SHARED_SECRET = "TEST_SHARED_SECRET"
_READ_PATH = "/opt/jarvise/secrets/binance-ed25519-prv.pem"


@pytest.fixture
def snap(tmp_path: Path) -> Path:
    """Physical directory. macOS ``/var`` is a symlink, which the healthcheck refuses."""
    resolved = tmp_path.resolve()
    cursor = Path(resolved.anchor)
    for part in resolved.parts[1:]:
        cursor /= part
        assert not cursor.is_symlink()
    return resolved


def _write_pem(path: Path, key: ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey) -> Path:
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return path


def _ed25519_pem(path: Path) -> tuple[Path, ed25519.Ed25519PrivateKey]:
    key = ed25519.Ed25519PrivateKey.generate()
    return _write_pem(path, key), key


def _raw_ed25519(key: ed25519.Ed25519PrivateKey) -> bytes:
    return key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _shared_names(folder: Path, pem: Path) -> dict[str, str]:
    return {
        "BINANCE_API_KEY": _SHARED_KEY,
        "BINANCE_API_SECRET": _SHARED_SECRET,
        "BINANCE_API_PRIVATE_KEY_PATH": str(pem),
    }


def _poison_shared(monkeypatch: pytest.MonkeyPatch, pem: Path) -> list[bool]:
    """Point process env at fake shared credentials. A fallback would use them."""
    called: list[bool] = []

    def _shared() -> BinanceAuth:
        called.append(True)
        return BinanceAuth(api_key=_SHARED_KEY, hmac_secret=_SHARED_SECRET)

    monkeypatch.setenv("BINANCE_API_KEY", _SHARED_KEY)
    monkeypatch.setenv("BINANCE_API_SECRET", _SHARED_SECRET)
    monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PATH", str(pem))
    monkeypatch.setattr("jarvise_exchange.binance_spot.resolve_binance_auth", _shared)
    if hasattr(writer_auth, "resolve_binance_auth"):
        monkeypatch.setattr(writer_auth, "resolve_binance_auth", _shared)
    return called


def _loaded_settings(folder: Path, environ: Mapping[str, str]) -> TraderSettings:
    """Catalog snapshot for ``environ``, with the test directory overrides."""
    loaded = load_trader_settings(environ, quiet=True)
    return _writer_settings(
        folder,
        ACCOUNT_SNAPSHOT_API_KEY=loaded.ACCOUNT_SNAPSHOT_API_KEY,
        ACCOUNT_SNAPSHOT_READ_KEY_PATH=loaded.ACCOUNT_SNAPSHOT_READ_KEY_PATH,
    )


def _service(
    folder: Path,
    environ: Mapping[str, str],
    *,
    euid: int = 1000,
) -> tuple[WriterService, list[str], Router]:
    logs: list[str] = []
    router = Router()
    clock = Clock()
    service = build_service(
        settings=_loaded_settings(folder, environ),
        transport=router,
        clock=clock,
        monotonic=clock,
        sleep=lambda _seconds: None,
        rng=_Fixed(0),
        log=logs.append,
        environ=environ,
        euid=euid,
    )
    return service, logs, router


def _blob(folder: Path) -> str:
    parts: list[str] = []
    for path in sorted(folder.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(parts)


def _assert_clean(folder: Path, logs: list[str], caplog: pytest.LogCaptureFixture) -> None:
    blob = _blob(folder)
    logged = " ".join(logs) + "\n" + caplog.text
    for secret in (_KEY, _SHARED_KEY, _SHARED_SECRET):
        assert secret not in blob
        assert secret not in logged


def test_blank_loaded_path_is_no_auth(snap: Path) -> None:
    """An injected empty path does not open a file, even when environ names one."""
    pem, _key = _ed25519_pem(snap / "ignored.pem")
    loaded = _writer_settings(
        snap,
        ACCOUNT_SNAPSHOT_API_KEY=_KEY,
        ACCOUNT_SNAPSHOT_READ_KEY_PATH="",
    )
    environ = {
        "HERMES_ACCOUNT_SNAPSHOT_API_KEY": _KEY,
        "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH": str(pem),
    }
    assert resolve_writer_read_auth(loaded, environ) is None


def test_catalog_read_key_defaults() -> None:
    by_key = {spec.key: spec for spec in settings_catalog()}
    api = by_key["ACCOUNT_SNAPSHOT_API_KEY"]
    assert api.default == ""
    assert api.kind == "token"
    assert api.type_name == "str"
    assert api.env == "HERMES_ACCOUNT_SNAPSHOT_API_KEY"
    assert api.secret is True
    assert api.minimum == 1
    assert api.maximum == 256
    path = by_key["ACCOUNT_SNAPSHOT_READ_KEY_PATH"]
    assert path.default == _READ_PATH
    assert path.kind == "path"
    assert path.type_name == "str"
    assert path.env == "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH"
    assert path.secret is False


def test_writer_signs_with_the_read_key_and_ignores_shared_names(
    snap: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    writer_pem, writer_key = _ed25519_pem(snap / "read.pem")
    shared_pem, shared_key = _ed25519_pem(snap / "shared.pem")
    assert _raw_ed25519(writer_key) != _raw_ed25519(shared_key)
    called = _poison_shared(monkeypatch, shared_pem)
    headers: list[str] = []
    environ = _shared_names(snap, shared_pem)
    environ["HERMES_ACCOUNT_SNAPSHOT_API_KEY"] = _KEY
    environ["HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH"] = str(writer_pem)
    service, logs, router = _service(snap, environ)
    auth = service.reader.auth
    assert isinstance(auth, BinanceAuth)
    assert auth.api_key == _KEY
    assert auth.hmac_secret is None
    private_key = auth.private_key
    assert isinstance(private_key, ed25519.Ed25519PrivateKey)
    assert _raw_ed25519(private_key) == _raw_ed25519(writer_key)
    assert _raw_ed25519(private_key) != _raw_ed25519(shared_key)
    payload = "timestamp=1&recvWindow=5000"
    signature = sign_payload(auth, payload)
    material = payload.encode("ASCII")
    decoded = base64.b64decode(signature)
    writer_key.public_key().verify(decoded, material)
    with pytest.raises(InvalidSignature):
        shared_key.public_key().verify(decoded, material)

    def _request(
        method: str,
        url: str,
        header: Mapping[str, str],
        timeout_s: float,
    ) -> HttpReply:
        headers.append(header.get("X-MBX-APIKEY", ""))
        return router_request(method, url, header, timeout_s)

    router_request = router.request
    router.request = _request  # type: ignore[method-assign]
    service.cycle()
    assert logs == ["ok"]
    assert headers
    assert headers[0] == _KEY
    assert _status(snap)["last_reason"] == "ok"
    assert called == []
    _assert_clean(snap, logs, caplog)


def test_missing_writer_key_ignores_shared_hmac_and_pem(
    snap: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)
    pem, _key = _ed25519_pem(snap / "shared.pem")
    called = _poison_shared(monkeypatch, pem)
    environ = _shared_names(snap, pem)
    loaded = load_trader_settings(environ, quiet=True)
    assert quiet_auth(lambda: resolve_writer_read_auth(loaded, environ)) is None
    service, logs, router = _service(snap, environ)
    assert service.reader.auth is None
    service.run(max_cycles=3)
    assert router.calls == []
    assert logs == ["key_unsafe"]
    assert called == []
    _reject(snap, capsys)
    _assert_clean(snap, logs, caplog)


@pytest.mark.parametrize("kind", ["missing", "directory", "garbage", "rsa", "encrypted", "unreadable"])
def test_bad_pem_is_unhealthy_without_escaping(
    snap: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    target = snap / "read.pem"
    if kind == "missing":
        path = snap / "no-such-read-key.pem"
    elif kind == "directory":
        path = snap / "read-dir"
        path.mkdir()
    elif kind == "garbage":
        target.write_bytes(b"not a pem\n")
        path = target
    elif kind == "rsa":
        rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        path = _write_pem(target, rsa_key)
    elif kind == "encrypted":
        encrypted = ed25519.Ed25519PrivateKey.generate()
        target.write_bytes(
            encrypted.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.BestAvailableEncryption(b"pw"),
            )
        )
        path = target
    elif kind == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("root can read a mode-0 file")
        path = _ed25519_pem(target)[0]
        path.chmod(0)
    else:
        raise AssertionError(kind)
    shared = _ed25519_pem(snap / "shared.pem")[0]
    called = _poison_shared(monkeypatch, shared)
    environ = _shared_names(snap, shared)
    environ["HERMES_ACCOUNT_SNAPSHOT_API_KEY"] = _KEY
    environ["HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH"] = str(path)
    assert environ.get("BINANCE_API_PRIVATE_KEY_PASSPHRASE", "") == ""
    try:
        loaded = load_trader_settings(environ, quiet=True)
        assert quiet_auth(lambda: resolve_writer_read_auth(loaded, environ)) is None
        service, logs, router = _service(snap, environ)
        assert service.reader.auth is None
        service.run(max_cycles=2)
    finally:
        if kind == "unreadable" and path.exists():
            path.chmod(0o600)
    assert router.calls == []
    assert logs == ["key_unsafe"]
    assert called == []
    _reject(snap, capsys)
    _assert_clean(snap, logs, caplog)
    if kind == "encrypted":
        logged = " ".join(logs) + "\n" + caplog.text
        status_text = (snap / "writer_status.json").read_text(encoding="ascii")
        assert "pw" not in logged
        assert "pw" not in status_text


@pytest.mark.parametrize("raw_key", ["", " \t"])
def test_blank_key_id_is_unhealthy_without_escaping(
    snap: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    raw_key: str,
) -> None:
    caplog.set_level(logging.DEBUG)
    pem, _key = _ed25519_pem(snap / "read.pem")
    shared = _ed25519_pem(snap / "shared.pem")[0]
    called = _poison_shared(monkeypatch, shared)
    environ = _shared_names(snap, shared)
    environ["HERMES_ACCOUNT_SNAPSHOT_API_KEY"] = raw_key
    environ["HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH"] = str(pem)
    loaded = load_trader_settings(environ, quiet=True)
    assert loaded.ACCOUNT_SNAPSHOT_API_KEY == ""
    assert quiet_auth(lambda: resolve_writer_read_auth(loaded, environ)) is None
    service, logs, router = _service(snap, environ)
    assert service.reader.auth is None
    service.run(max_cycles=2)
    assert router.calls == []
    assert logs == ["key_unsafe"]
    assert called == []
    _reject(snap, capsys)
    _assert_clean(snap, logs, caplog)
    if raw_key != "":
        logged = " ".join(logs) + "\n" + caplog.text
        status_text = (snap / "writer_status.json").read_text(encoding="ascii")
        assert raw_key not in logged
        assert raw_key not in status_text


def test_root_euid_does_not_open_the_read_key(
    snap: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pem, _key = _ed25519_pem(snap / "read.pem")
    opened: list[bool] = []

    def _resolve(_settings: object, _environ: Mapping[str, str]) -> BinanceAuth:
        opened.append(True)
        raise AssertionError("resolve")

    monkeypatch.setattr(writer_auth, "resolve_writer_read_auth", _resolve)
    before = sorted(path.name for path in snap.iterdir())
    service, logs, router = _service(
        snap,
        {
            "HERMES_ACCOUNT_SNAPSHOT_API_KEY": _KEY,
            "HERMES_ACCOUNT_SNAPSHOT_READ_KEY_PATH": str(pem),
        },
        euid=0,
    )
    service.run(max_cycles=2)
    assert opened == []
    assert service.reader.auth is None
    assert logs == ["config_invalid"]
    assert router.calls == []
    assert _KEY not in " ".join(logs)
    assert sorted(path.name for path in snap.iterdir()) == before


def _reject(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status = _status(folder)
    assert status["last_reason"] == "key_unsafe"
    before = sorted(path.name for path in folder.iterdir())
    code = main(
        {DIR_ENV: str(folder), AGE_ENV: "662"},
        now_ms=int(status["last_attempt_ms"]),
    )
    captured = capsys.readouterr()
    assert code == 1
    assert captured.err.strip() == "key_unsafe"
    assert captured.out == ""
    assert _KEY not in captured.err
    assert _SHARED_SECRET not in captured.err
    assert sorted(path.name for path in folder.iterdir()) == before
    raw = (folder / "writer_status.json").read_text(encoding="ascii")
    assert _KEY not in raw
    assert json.loads(raw)["last_reason"] == "key_unsafe"
