"""Trade-key auth — distinct from read-only BINANCE_API_* credentials."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from jarvise_assist.venue_window import VENUE_WINDOW_MSG, effective_window_state
from jarvise_exchange.binance_spot import BinanceAuth, load_private_key_pem

logger = logging.getLogger(__name__)


class SpotWindowRefused(FileNotFoundError):
    """Spot trade auth refused because the venue window is not closed.

    Subclasses FileNotFoundError so the existing spot submit, flatten, and
    reconcile handlers report this fixed message. The message has no path and
    no environment value. A missing key still returns None.
    """

    def __init__(self) -> None:
        super().__init__(VENUE_WINDOW_MSG)


def resolve_trade_auth() -> BinanceAuth | None:
    """Resolve trade API key + HMAC secret or PEM from BINANCE_TRADE_* env.

    Preference: BINANCE_TRADE_PRIVATE_KEY_PATH over BINANCE_TRADE_API_SECRET.
    Raises SpotWindowRefused, without reading key material, unless the venue
    window is closed. A missing key still returns None.
    """
    if effective_window_state() != "closed":
        logger.error("spot trade auth refused: %s", VENUE_WINDOW_MSG)
        raise SpotWindowRefused()
    api_key = os.environ.get("BINANCE_TRADE_API_KEY") or ""
    if not api_key:
        return None

    key_path = (os.environ.get("BINANCE_TRADE_PRIVATE_KEY_PATH") or "").strip()
    if key_path:
        path = Path(key_path)
        if not path.is_file():
            raise FileNotFoundError(f"BINANCE_TRADE_PRIVATE_KEY_PATH not found or not a file: {key_path}")
        passphrase = os.environ.get("BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE") or None
        private_key = load_private_key_pem(path, passphrase=passphrase)
        return BinanceAuth(api_key=api_key, private_key=private_key)

    secret = os.environ.get("BINANCE_TRADE_API_SECRET") or ""
    if secret:
        return BinanceAuth(api_key=api_key, hmac_secret=secret)
    return None
