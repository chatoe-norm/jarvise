"""Fixed limits for the context MCP. Schema version is v1."""

from __future__ import annotations

SCHEMA_VERSION = "v1"
# doctrine_search is omitted until Qdrant JWT is on. See enabled_tool_names.
TOOL_NAMES: tuple[str, ...] = (
    "universe_active",
    "market_snapshot",
    "market_safety_state",
    "derivatives_context",
    "macro_context",
    "session_clock_info",
    "external_macro_snapshot",
    "recent_digests",
    "scan_snapshot",
    "quick_book",
    "journal_summary",
)
DOCTRINE_TOOL = "doctrine_search"
DOCTRINE_ENV = "JARVISE_CONTEXT_MCP_DOCTRINE"
ALLOWED_TIMEFRAMES: frozenset[str] = frozenset({"15m", "1h", "4h", "1d"})
INTERVAL_MS: dict[str, int] = {
    "15m": 900_000,
    "1h": 3_600_000,
    "4h": 14_400_000,
    "1d": 86_400_000,
}
STALE_AFTER_MS = 45 * 60 * 1000
# Envelope stale is also true when the row's own as_of is older than these.
# Market rows use MARKET_STALE_MULTIPLIER times that timeframe's interval.
# Derivatives: 2x the 8h funding interval. Macro: 2x a daily print.
# Digests: 36h from UTC midnight of the row date (one missed 12h slot plus slack).
MARKET_STALE_MULTIPLIER = 2
DERIVATIVES_STALE_AFTER_MS = 16 * 60 * 60 * 1000
MACRO_STALE_AFTER_MS = 48 * 60 * 60 * 1000
DIGEST_STALE_AFTER_MS = 36 * 60 * 60 * 1000
MAX_DIGEST_FILES = 8
MAX_DIGEST_BYTES = 256 * 1024
# Same defaults as jarvise_risk.market_safety. This package does not import it.
SAFETY_MAX_SPREAD_BPS = 50.0
SAFETY_MIN_DEPTH_USD = 25_000.0
SAFETY_MAX_AGE_MIN = 90.0
MAX_ROWS = 25
PAGE_ROWS = 20
MAX_CHARS = 6_000
MAX_K = 5
MAX_DIGESTS = 6
MAX_QUERY_CHARS = 200
MAX_TEXT_CHARS = 400
DOCTRINE_COLLECTION = "jarvise_doctrine"
RATE_LIMIT = 60
RATE_WINDOW_S = 60.0
DEFAULT_PORT = 8095
DEFAULT_DB = "/app/data/hermes-context/context.db"
DEFAULT_EXTERNAL_DB = "/app/data/hermes-external-context/external_context.db"
EXTERNAL_DB_ENV = "JARVISE_HERMES_EXTERNAL_DB"
# Host data/hermes/digests, mounted read-only. hermes-ingest publishes here.
DEFAULT_DIGEST_DIR = "/data/hermes/digests"
DEFAULT_QDRANT_URL = "http://qdrant:6333"
TOKEN_ENV = "JARVISE_CONTEXT_MCP_TOKEN"
QDRANT_KEY_ENV = "QDRANT_READ_ONLY_API_KEY"


def enabled_tool_names(*, doctrine: bool) -> tuple[str, ...]:
    """Default is the read-only context tools. Doctrine joins only when asked."""
    if not doctrine:
        return TOOL_NAMES
    names = list(TOOL_NAMES)
    names.insert(names.index("recent_digests"), DOCTRINE_TOOL)
    return tuple(names)


# Match jarvise_assist.quick_scan.CACHE_MS and market_scan.MARKET_SCAN_MAX_AGE_MS.
# Copied here so the context MCP does not import jarvise_assist.
QUICK_SCAN_STALE_AFTER_MS = 5 * 60 * 1000
MARKET_SCAN_STALE_AFTER_MS = (4 * 60 + 20) * 60_000
