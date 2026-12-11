"""Identity of the Hermes external context store."""

from __future__ import annotations

SCHEMA_VERSION = "v1"
SCHEMA_KIND = "hermes_external_context"
DEFAULT_DB = "/app/data/hermes-external-context/external_context.db"
DB_ENV = "JARVISE_HERMES_EXTERNAL_DB"

ROW_KIND_SESSION = "session_clock"
ROW_KIND_COINGECKO = "coingecko_demo"
ROW_KIND_FRED = "fred"
ROW_KIND_ALPHA = "alpha_vantage"

SETTINGS_VERSION = 1
