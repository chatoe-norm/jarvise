"""Env settings for hermes-ingest ``/review``. Blank values keep the defaults.

A profile or API key that is present and empty stays empty: the caller must
fail closed and must not call ``/v1/runs``. Other blanks fall back to the
default. This module does not read a ``.env`` file.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_REVIEW_PROFILE = "reviewer"
DEFAULT_REVIEW_GATEWAY_URL = "http://hermes:8642"
DEFAULT_REVIEW_PROVIDER = "openrouter"
DEFAULT_REVIEW_MODEL = "gpt-6.2-sol"
DEFAULT_REVIEW_FALLBACK_MODEL = "gpt-6.1-sol"
DEFAULT_REVIEW_TIMEOUT_S = 60
DEFAULT_REVIEW_MAX_BODY_BYTES = 65536
DEFAULT_REVIEW_MAX_CONCURRENCY = 1
# Hermes v0.23.4 refuses API_SERVER_KEY shorter than this (api_server.py startup guard).
DEFAULT_REVIEW_API_KEY_MIN_CHARS = 16

_PROFILE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class ReviewSettings:
    """One snapshot. ``repr`` omits the key and the inbound token."""

    profile: str
    api_key: str
    token: str
    gateway_url: str
    provider: str
    model: str
    fallback_model: str
    timeout_s: int
    max_body_bytes: int
    max_concurrency: int
    api_key_min_chars: int

    def __repr__(self) -> str:
        return (
            "ReviewSettings("
            f"profile={self.profile!r}, gateway_url={self.gateway_url!r}, "
            f"provider={self.provider!r}, model={self.model!r}, "
            f"fallback_model={self.fallback_model!r}, timeout_s={self.timeout_s}, "
            f"max_body_bytes={self.max_body_bytes}, max_concurrency={self.max_concurrency})"
        )

    def runs_base(self) -> str | None:
        """``{gateway}/p/{profile}`` or None when the profile or gateway is unusable.

        A gateway URL that already has a path is refused, so this never returns
        a base whose next hop is plain ``/v1/runs``.
        """
        if not _PROFILE.fullmatch(self.profile):
            return None
        base = self.gateway_url.strip().rstrip("/")
        if not base or "://" not in base:
            return None
        path = urlparse(base).path
        if path not in ("", "/"):
            return None
        return f"{base}/p/{self.profile}"

    def key_usable(self) -> bool:
        return len(self.api_key) >= self.api_key_min_chars

    def requested_model(self, fallback: bool) -> str:
        return self.fallback_model if fallback else self.model


def load_review_settings(env: Mapping[str, str] | None = None) -> ReviewSettings:
    """Read review settings. ``None`` uses the process environment."""
    source: Mapping[str, str] = os.environ if env is None else env
    profile_raw = _optional(source, "JARVISE_HERMES_REVIEW_PROFILE")
    profile = DEFAULT_REVIEW_PROFILE if profile_raw is None else profile_raw.strip()
    gateway_raw = _optional(source, "JARVISE_HERMES_GATEWAY_URL")
    gateway = (
        DEFAULT_REVIEW_GATEWAY_URL
        if gateway_raw is None or gateway_raw.strip() == ""
        else gateway_raw.strip()
    )
    provider_raw = _optional(source, "HERMES_PROVIDER")
    provider = (
        DEFAULT_REVIEW_PROVIDER
        if provider_raw is None or provider_raw.strip() == ""
        else provider_raw.strip()
    )
    return ReviewSettings(
        profile=profile,
        api_key=_text(source, "JARVISE_HERMES_REVIEW_API_KEY"),
        token=_text(source, "JARVISE_HERMES_REVIEW_TOKEN"),
        gateway_url=gateway,
        provider=provider,
        model=_text_or(source, "REVIEWER_MODEL", DEFAULT_REVIEW_MODEL),
        fallback_model=_text_or(source, "REVIEWER_FALLBACK_MODEL", DEFAULT_REVIEW_FALLBACK_MODEL),
        timeout_s=_int(source, "REVIEWER_TIMEOUT_S", DEFAULT_REVIEW_TIMEOUT_S, 1, 86400),
        max_body_bytes=_int(
            source, "REVIEWER_MAX_BODY_BYTES", DEFAULT_REVIEW_MAX_BODY_BYTES, 1024, 5_000_000
        ),
        max_concurrency=_int(source, "REVIEWER_MAX_CONCURRENCY", DEFAULT_REVIEW_MAX_CONCURRENCY, 1, 32),
        api_key_min_chars=_int(
            source, "REVIEWER_API_KEY_MIN_CHARS", DEFAULT_REVIEW_API_KEY_MIN_CHARS, 8, 256
        ),
    )


def _optional(source: Mapping[str, str], name: str) -> str | None:
    if name not in source:
        return None
    return source[name]


def _text(source: Mapping[str, str], name: str) -> str:
    raw = _optional(source, name)
    if raw is None:
        return ""
    return raw.strip()


def _text_or(source: Mapping[str, str], name: str, default: str) -> str:
    text = _text(source, name)
    return default if text == "" else text


def _int(source: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    raw = _optional(source, name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip(), 10)
    except ValueError:
        return default
    if value < low or value > high:
        return default
    return value
