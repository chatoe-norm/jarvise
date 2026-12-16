"""Env settings for hermes-ingest ``/review``. Blank values keep the defaults.

A profile or API key that is present and empty stays empty: the caller must
fail closed and must not call ``/v1/runs``. Other blanks fall back to the
default. This module does not read a ``.env`` file.
"""

from __future__ import annotations

import os
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlparse

DEFAULT_REVIEW_PROFILE = "reviewer"
DEFAULT_REVIEW_GATEWAY_URL = "http://hermes:8642"
DEFAULT_REVIEW_PROVIDER = "openrouter"
DEFAULT_REVIEW_MODEL = "gpt-6.2-sol"
DEFAULT_REVIEW_FALLBACK_MODEL = "gpt-6.1-sol"
DEFAULT_REVIEW_TIMEOUT_S = 60
DEFAULT_REVIEW_MAX_BODY_BYTES = 32768
# F2: the ceiling for REVIEWER_MAX_BODY_BYTES. hermes_profile.worst_case_run_usd
# at this size (round 8: 3 calls, 12,627 output tokens) and the highest reviewer
# price is 0.99999 USD, inside the 1 USD reserve
# (docs/ops/hermes-reviewer.md "Worst case per run"). A larger value falls back
# to the default.
MAX_REVIEW_BODY_BYTES = 32768
# Item 5: jobs, hermes-ingest and the n8n workflow speak contract 2 (signed
# receipts, attempt-bound callbacks, iat_ms tickets). Its paths carry the version.
REVIEW_CONTRACT = 2
# Round 7 MED 5: the self-checks print this so the cutover can tell builds apart.
# Round 9 (r8 MED 1): bumped every round that changes jobs or hermes-ingest.
REVIEWER_ROUND = 9
REVIEW_PATH = "/v2/review"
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
    enabled: bool
    ticket_key: str
    ticket_key_min_chars: int
    ingest_token: str
    # N2 single-use store. Empty fails closed before Hermes.
    ticket_store_dir: str = ""
    # F2 runtime gate: the reviewer profile hermes serves (compose mounts
    # ./config/hermes read-only). Empty or unsafe fails closed before Hermes.
    profile_config: str = ""

    def __repr__(self) -> str:
        return (
            "ReviewSettings("
            f"profile={self.profile!r}, gateway_url={self.gateway_url!r}, "
            f"provider={self.provider!r}, model={self.model!r}, "
            f"fallback_model={self.fallback_model!r}, timeout_s={self.timeout_s}, "
            f"max_body_bytes={self.max_body_bytes}, max_concurrency={self.max_concurrency})"
        )

    def runs_base(self) -> str | None:
        """``{gateway}/p/reviewer`` or None when the profile or gateway is unusable.

        Only the installed name ``reviewer`` is accepted. ``default`` and every
        other name, including a set-but-empty profile, return None. A gateway
        URL that already has a path is refused, so this never returns a base
        whose next hop is plain ``/v1/runs``.
        """
        if self.profile != DEFAULT_REVIEW_PROFILE or not _PROFILE.fullmatch(self.profile):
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

    def ticket_key_usable(self) -> bool:
        return len(self.ticket_key) >= self.ticket_key_min_chars

    def allowed_model(self, model: str) -> str | None:
        """The ticket model when it is exactly one of the two configured ids."""
        if model == self.model or model == self.fallback_model:
            return model
        return None

    def tokens_reused(self) -> bool:
        """True when the review token and the ingest token are the same non-empty value."""
        if self.token == "" or self.ingest_token == "":
            return False
        return secrets.compare_digest(self.token, self.ingest_token)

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
        model=_model(source, "HERMES_REVIEWER_MODEL", "REVIEWER_MODEL", DEFAULT_REVIEW_MODEL),
        fallback_model=_model(
            source, "HERMES_REVIEWER_FALLBACK_MODEL", "REVIEWER_FALLBACK_MODEL", DEFAULT_REVIEW_FALLBACK_MODEL
        ),
        timeout_s=_int(source, "REVIEWER_TIMEOUT_S", DEFAULT_REVIEW_TIMEOUT_S, 1, 86400),
        max_body_bytes=_int(
            source, "REVIEWER_MAX_BODY_BYTES", DEFAULT_REVIEW_MAX_BODY_BYTES, 1024, MAX_REVIEW_BODY_BYTES
        ),
        # Item 3: pinned to 1. The OpenRouter key delta is one run's cost only
        # when runs do not overlap; any other value falls back to the default 1.
        max_concurrency=_int(source, "REVIEWER_MAX_CONCURRENCY", DEFAULT_REVIEW_MAX_CONCURRENCY, 1, 1),
        api_key_min_chars=_int(
            source, "REVIEWER_API_KEY_MIN_CHARS", DEFAULT_REVIEW_API_KEY_MIN_CHARS, 8, 256
        ),
        enabled=_text(source, "HERMES_REVIEWER_ENABLED") == "1",
        ticket_key=_text(source, "JARVISE_HERMES_REVIEW_TICKET_KEY"),
        ticket_key_min_chars=_int(
            source, "REVIEWER_TICKET_KEY_MIN_CHARS", DEFAULT_REVIEW_API_KEY_MIN_CHARS, 8, 256
        ),
        ingest_token=_text(source, "JARVISE_HERMES_INGEST_TOKEN"),
        ticket_store_dir=_ticket_store_dir(source),
        # Round 7 HIGH: the served file (compose mounts it read-only). Unset refuses every run.
        profile_config=_text(source, "JARVISE_HERMES_REVIEW_PROFILE_CONFIG"),
    )


def _ticket_store_dir(source: Mapping[str, str]) -> str:
    """``JARVISE_HERMES_REVIEW_TICKET_DIR``, else ``review-tickets`` under the state volume."""
    explicit = _text(source, "JARVISE_HERMES_REVIEW_TICKET_DIR")
    if explicit:
        return explicit
    state = _text(source, "JARVISE_HERMES_STATE_DIR")
    if not state:
        return ""
    return os.path.join(state, "review-tickets")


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


def _model(source: Mapping[str, str], prefixed: str, legacy: str, default: str) -> str:
    """Prefixed name wins. The unprefixed name remains so an older env still loads."""
    text = _text(source, prefixed)
    if text != "":
        return text
    return _text_or(source, legacy, default)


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
