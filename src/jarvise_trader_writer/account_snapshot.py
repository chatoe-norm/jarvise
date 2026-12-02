"""Run the account-snapshot writer: ``python -m jarvise_trader_writer.account_snapshot``."""

from __future__ import annotations

import os
import random
import sys
import time
from collections.abc import Callable, Mapping
from typing import cast

from jarvise_exchange.binance_spot import BinanceAuth, resolve_binance_auth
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
        resolved = None if effective == 0 else quiet_auth(resolve_binance_auth)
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
