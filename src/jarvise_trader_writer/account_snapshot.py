"""Run the account-snapshot writer: ``python -m jarvise_trader_writer.account_snapshot``."""

from __future__ import annotations

import os
import random
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import cast

from cryptography.hazmat.primitives.asymmetric import ed25519

from jarvise_exchange.binance_spot import BinanceAuth, load_private_key_pem
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader_writer.read_client import MS_PER_S, HttpxGetTransport
from jarvise_trader_writer.service import WriterService

_MISSING = object()


def quiet_auth(resolve: Callable[[], BinanceAuth | None]) -> BinanceAuth | None:
    """Resolve the read key. A failure becomes no key and is not logged."""
    try:
        return resolve()
    except Exception:
        return None


def resolve_writer_read_auth(environ: Mapping[str, str]) -> BinanceAuth | None:
    """Ed25519 read key from the writer settings in ``environ``.

    The key id and PEM path come from that mapping. A blank key id keeps the
    catalog default (empty, not configured). A blank path keeps the catalog
    default, the account-snapshot mount target. Shared ``BINANCE_API_KEY``,
    ``BINANCE_API_SECRET``, and ``BINANCE_API_PRIVATE_KEY_PATH`` are not read.
    ``BINANCE_API_PRIVATE_KEY_PASSPHRASE`` is the optional PEM passphrase.
    """
    loaded = load_trader_settings(environ, quiet=True)
    api_key = loaded.ACCOUNT_SNAPSHOT_API_KEY
    raw_path = loaded.ACCOUNT_SNAPSHOT_READ_KEY_PATH
    if not isinstance(api_key, str) or api_key == "":
        return None
    if not isinstance(raw_path, str) or raw_path == "":
        return None
    path = Path(raw_path)
    if not path.is_file():
        return None
    passphrase = environ.get("BINANCE_API_PRIVATE_KEY_PASSPHRASE") or None
    private_key = load_private_key_pem(path, passphrase=passphrase)
    if not isinstance(private_key, ed25519.Ed25519PrivateKey):
        return None
    return BinanceAuth(api_key=api_key, private_key=private_key)


def build_service(
    *,
    settings: TraderSettings | None = None,
    auth: object = _MISSING,
    transport: object = _MISSING,
    clock: Callable[[], int] | None = None,
    monotonic: Callable[[], int] | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: object = _MISSING,
    log: Callable[[str], None] | None = None,
    environ: Mapping[str, str] | None = None,
    euid: int | None = None,
) -> WriterService:
    effective = os.geteuid() if euid is None else euid
    names = os.environ if environ is None else environ
    loaded = load_trader_settings(names, quiet=True) if settings is None else settings
    if auth is _MISSING:
        # Root must not open the PEM. cycle() then refuses before any fetch.
        resolved = None if effective == 0 else quiet_auth(lambda: resolve_writer_read_auth(names))
    else:
        resolved = cast(BinanceAuth | None, auth)
    used_transport = HttpxGetTransport() if transport is _MISSING else transport
    return WriterService(
        settings=loaded,
        auth=resolved,
        transport=cast(HttpxGetTransport, used_transport),
        clock=_wall_ms if clock is None else clock,
        monotonic=_mono_ms if monotonic is None else monotonic,
        sleep=time.sleep if sleep is None else sleep,
        rng=random.Random() if rng is _MISSING else rng,
        log=_stderr if log is None else log,
        environ=names,
        euid=effective,
    )


def main() -> None:
    build_service().run()


def _wall_ms() -> int:
    return int(time.time() * MS_PER_S)


def _mono_ms() -> int:
    return time.monotonic_ns() // 1_000_000


def _stderr(code: str) -> None:
    print(code, file=sys.stderr)


if __name__ == "__main__":
    main()
