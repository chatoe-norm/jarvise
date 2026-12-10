"""Fixed limits for the Hermes external context store."""

from __future__ import annotations

SCHEMA_VERSION = "v1"
SCHEMA_KIND = "hermes_external_context"
DEFAULT_DB = "/app/data/hermes-external/external_context.db"
DB_ENV = "JARVISE_HERMES_EXTERNAL_DB"

ROW_KIND_SESSION = "session_clock"
ROW_KIND_COINGECKO = "coingecko_demo"
ROW_KIND_FRED = "fred"
ROW_KIND_ALPHA = "alpha_vantage"

# Review-before-entry consumer thresholds (info rows).
SESSION_STALE_AFTER_MS = 24 * 60 * 60 * 1000
MACRO_DEMO_STALE_AFTER_MS = 48 * 60 * 60 * 1000

HTTP_TIMEOUT_S = 12.0
