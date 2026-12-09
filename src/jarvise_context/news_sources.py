"""Watchlist headlines and existing digests. Research files only.

Failures stay in the report. This module does not write market candles,
the paper ledger, or doctrine.
"""

from __future__ import annotations

import json
import os
import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from jarvise_context.news_reaction import THEME_LABELS, context_lines, summarize_reactions
from jarvise_ingest.db import load_candle_series

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
MAX_RECORDS = 75
WINDOW_YEARS = 3
# GDELT allows one request every 5 seconds per IP. Back-to-back theme queries got 429s and
# dropped connections, and a rate-limit reply is plain text, not JSON.
GDELT_REQUEST_GAP_S = 8.0
GDELT_RATE_LIMIT_BACKOFF_S = 20.0
GDELT_RATE_LIMIT_RETRIES = 2
GDELT_USER_AGENT = "jarvise-news/1.0 (paper research; GET only)"

# Fallback when GDELT refuses (it throttles some hosts, the VPS included): free, keyless,
# GET-only RSS. Headlines are context only, same as GDELT.
GOOGLE_NEWS_RSS_URL = "https://news.google.com/rss/search"
GOOGLE_NEWS_WINDOW = "when:7d"
GOOGLE_NEWS_MAX_BYTES = 2_000_000
GOOGLE_NEWS_MAX_ITEMS = MAX_RECORDS

# GDELT rejects OR'd terms unless they are wrapped in parentheses (HTTP 200, plain-text error).
THEME_QUERIES: tuple[tuple[str, str], ...] = (
    ("chips_ai", "(NVIDIA OR AMD OR TSMC OR ASML OR OpenAI OR Anthropic)"),
    ("geopolitics", "(Iran OR China OR India OR Japan OR Europe)"),
    ("fed", '("Federal Reserve" OR FOMC)'),
    (
        "people",
        '("Elon Musk" OR "Sam Altman" OR "Michael Saylor" OR "Vitalik Buterin")',
    ),
)

_THEME_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "chips_ai",
        (
            "nvidia",
            "amd",
            "tsmc",
            "asml",
            "samsung",
            "openai",
            "anthropic",
            "microsoft",
            "google",
            "ai model",
        ),
    ),
    ("geopolitics", ("iran", "china", "india", "japan", "europe", "usa", "russia", "hormuz", "washington")),
    ("fed", ("federal reserve", "fomc", "policy rate", "fed", "cpi", "inflation", "bowman", "interest rate")),
    ("people", ("elon musk", "sam altman", "michael saylor", "saylor", "vitalik", "donald trump", "trump")),
)

_DIGEST_NAME = re.compile(r"(\d{4}-\d{2}-\d{2})")
_SEEN_DAY = re.compile(r"(\d{4})(\d{2})(\d{2})")


def default_digest_dir() -> Path:
    """Hermes digest directory. ``JARVISE_NEWS_DIGEST_DIR`` overrides the host path.

    Jobs sets that variable to the read-only ``/digests`` mount, the same path as
    ``JARVISE_SHADOW_DIGEST_DIR``. A missing directory is not an error: callers
    treat a non-directory as no news.
    """
    raw = (os.environ.get("JARVISE_NEWS_DIGEST_DIR") or "").strip()
    if raw:
        return Path(raw)
    return Path("data/hermes/digests")


def default_report_path() -> Path:
    """Report the web process can read.

    On the VPS the web container mounts only the analytics directory, so when
    ``JARVISE_DB`` is set the file sits beside that database. A local run
    without that variable keeps the research path.
    """
    raw = (os.environ.get("JARVISE_NEWS_REACTION") or "").strip()
    if raw:
        return Path(raw)
    db = (os.environ.get("JARVISE_DB") or "").strip()
    if db:
        return Path(db).expanduser().parent / "news-reaction" / "latest.json"
    return Path("data/research/news-reaction/latest.json")


def news_home_view(report: dict[str, Any] | None) -> dict[str, Any]:
    """Slim context for Home. Never a signal and never an approval."""
    if not report:
        return {
            "ok": True,
            "not_a_trade_signal": True,
            "available": False,
            "lines": ["ยังไม่มีรายงานข่าว"],
            "digest_note": None,
            "errors": [],
            "generated_at_ms": None,
            "window_years": None,
        }
    return {
        "ok": True,
        "not_a_trade_signal": True,
        "available": True,
        "lines": [str(line) for line in (report.get("lines") or []) if str(line).strip()],
        "digest_note": report.get("digest_note"),
        "digest_items": report.get("digest_items") or [],
        "errors": [str(err) for err in (report.get("errors") or [])],
        "headline_sources": report.get("headline_sources") or {},
        "generated_at_ms": report.get("generated_at_ms"),
        "window_years": report.get("window_years"),
    }


def read_digests(directory: Path) -> tuple[list[dict[str, Any]], str | None]:
    """Return event days from digest files. An empty or missing folder adds no events."""
    if not directory.is_dir():
        return [], "ยังไม่มีไดเจสต์"
    events: list[dict[str, Any]] = []
    try:
        paths = sorted(directory.glob("*.md"))
    except OSError:
        return [], "ยังไม่มีไดเจสต์"
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        match = _DIGEST_NAME.search(path.name)
        if match is None:
            continue
        themes = _themes_in_text(text)
        if not themes:
            themes = ["digest"]
        for theme in themes:
            events.append(
                {
                    "day": match.group(1),
                    "theme": theme,
                    "source": "digest",
                    "title": path.name,
                }
            )
    if not events:
        return [], "ยังไม่มีไดเจสต์"
    return events, None


class GdeltError(Exception):
    """GDELT answered, but not with JSON articles (rate limit or query error text)."""


def _is_rate_limited(response: httpx.Response) -> bool:
    return response.status_code == 429 or response.text.lstrip().startswith("Please limit requests")


def _gdelt_get(
    http: httpx.Client,
    params: dict[str, str],
    sleep: Callable[[float], None],
) -> dict[str, Any]:
    """One theme query: back off and retry on rate-limit replies; plain-text bodies become GdeltError."""
    response = http.get(GDELT_DOC_URL, params=params, headers={"User-Agent": GDELT_USER_AGENT})
    for _ in range(GDELT_RATE_LIMIT_RETRIES):
        if not _is_rate_limited(response):
            break
        sleep(GDELT_RATE_LIMIT_BACKOFF_S)
        response = http.get(GDELT_DOC_URL, params=params, headers={"User-Agent": GDELT_USER_AGENT})
    if _is_rate_limited(response):
        raise GdeltError("rate limited (one request per 5 s)")
    response.raise_for_status()
    try:
        payload = response.json()
    except ValueError as exc:
        text = " ".join(response.text.split())[:120]
        raise GdeltError(f"non-JSON reply: {text or 'empty body'}") from exc
    if not isinstance(payload, dict):
        raise GdeltError("unexpected JSON shape")
    return payload


def _gdelt_window(moment: datetime, years: int) -> tuple[str, str]:
    start = (moment - timedelta(days=365 * years)).strftime("%Y%m%d%H%M%S")
    return start, moment.strftime("%Y%m%d%H%M%S")


def _fetch_gdelt_theme(
    http: httpx.Client,
    theme: str,
    query: str,
    window: tuple[str, str],
    sleep: Callable[[float], None],
) -> list[dict[str, Any]]:
    payload = _gdelt_get(
        http,
        {
            "query": query,
            "mode": "artlist",
            "maxrecords": str(MAX_RECORDS),
            "format": "json",
            "startdatetime": window[0],
            "enddatetime": window[1],
            "sort": "datedesc",
        },
        sleep,
    )
    events: list[dict[str, Any]] = []
    for article in payload.get("articles") or []:
        day = _article_day(str(article.get("seendate") or ""))
        if day is None:
            continue
        events.append(
            {
                "day": day,
                "theme": theme,
                "source": "gdelt",
                "title": str(article.get("title") or "")[:180],
            }
        )
    return events


def fetch_gdelt(
    *,
    now: datetime | None = None,
    client: httpx.Client | None = None,
    years: int = WINDOW_YEARS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], list[str]]:
    """GET a capped headline sample per watchlist theme. One failure does not stop the rest."""
    window = _gdelt_window(now or datetime.now(tz=UTC), years)
    owns_client = client is None
    http = client or httpx.Client(timeout=20.0)
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for index, (theme, query) in enumerate(THEME_QUERIES):
            if index:
                sleep(GDELT_REQUEST_GAP_S)
            try:
                events.extend(_fetch_gdelt_theme(http, theme, query, window, sleep))
            except Exception as exc:  # noqa: BLE001 — one theme must not blank the study
                errors.append(f"{theme}: {type(exc).__name__}: {exc}")
    finally:
        if owns_client:
            http.close()
    return events, errors


def _rss_day(pub_date: str) -> str | None:
    try:
        when = parsedate_to_datetime(pub_date)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(UTC).strftime("%Y-%m-%d")


def fetch_google_news_theme(http: httpx.Client, theme: str, query: str) -> list[dict[str, Any]]:
    """Google News RSS search for one theme. Raises on HTTP errors or unreadable XML."""
    response = http.get(
        GOOGLE_NEWS_RSS_URL,
        params={"q": f"{query} {GOOGLE_NEWS_WINDOW}", "hl": "en-US", "gl": "US", "ceid": "US:en"},
        headers={"User-Agent": GDELT_USER_AGENT},
        follow_redirects=True,
    )
    response.raise_for_status()
    body = response.content
    if len(body) > GOOGLE_NEWS_MAX_BYTES:
        raise ValueError(f"RSS body too large ({len(body)} bytes)")
    root = ET.fromstring(body)
    events: list[dict[str, Any]] = []
    for item in root.iter("item"):
        day = _rss_day(item.findtext("pubDate") or "")
        title = (item.findtext("title") or "").strip()
        if day is None or not title:
            continue
        events.append({"day": day, "theme": theme, "source": "google_news", "title": title[:180]})
        if len(events) >= GOOGLE_NEWS_MAX_ITEMS:
            break
    return events


def fetch_headlines(
    *,
    now: datetime | None = None,
    client: httpx.Client | None = None,
    years: int = WINDOW_YEARS,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
    """Watchlist headlines per theme: GDELT first, Google News RSS when GDELT refuses.

    Once GDELT rate-limits, the rest of the run skips it (a throttled host stays throttled
    for minutes) and goes straight to the fallback. A theme is an error only when every
    source failed. Returns (events, errors, source used per theme).
    """
    window = _gdelt_window(now or datetime.now(tz=UTC), years)
    owns_client = client is None
    http = client or httpx.Client(timeout=20.0)
    events: list[dict[str, Any]] = []
    errors: list[str] = []
    sources: dict[str, str] = {}
    gdelt_blocked = False
    try:
        for index, (theme, query) in enumerate(THEME_QUERIES):
            gdelt_error = "skipped (rate limited earlier in this run)"
            if not gdelt_blocked:
                if index:
                    sleep(GDELT_REQUEST_GAP_S)
                try:
                    events.extend(_fetch_gdelt_theme(http, theme, query, window, sleep))
                    sources[theme] = "gdelt"
                    continue
                except Exception as exc:  # noqa: BLE001
                    gdelt_error = f"{type(exc).__name__}: {exc}"
                    if isinstance(exc, GdeltError) and "rate limited" in str(exc):
                        gdelt_blocked = True
            try:
                events.extend(fetch_google_news_theme(http, theme, query))
                sources[theme] = "google_news"
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{theme}: gdelt {gdelt_error}; google_news {type(exc).__name__}: {exc}")
    finally:
        if owns_client:
            http.close()
    return events, errors, sources


def load_daily_candles(conn: Any, symbol: str) -> list[dict[str, Any]]:
    rows = []
    for row in load_candle_series(conn, symbol, "1d"):
        rows.append({"timestamp": int(row["timestamp"]), "close": float(row["close"])})
    return rows


def parse_digest_text(content: str) -> list[dict[str, Any]]:
    """Parse structured news items from a Hermes digest markdown file.

    Item split is shared with the Hermes adapter (jarvise_intel.digest_parse);
    theme scoring stays here so the adapter image stays dependency-light.
    """
    from jarvise_intel.digest_parse import parse_digest_items

    base = parse_digest_items(content)
    items: list[dict[str, Any]] = []
    for raw in base:
        title = str(raw.get("title") or "")
        comment = str(raw.get("comment") or "")
        url = str(raw.get("url") or "")
        scores: dict[str, int] = {}
        for theme, words in _THEME_WORDS:
            score = 0
            for w in words:
                if w in title.lower():
                    score += 3
                if w in comment.lower():
                    score += 1
            scores[theme] = score
        best_theme = max(scores, key=lambda k: scores[k]) if scores else "digest"
        if scores[best_theme] == 0:
            best_theme = "digest"
        items.append(
            {
                "theme": best_theme,
                "title": title,
                "url": url,
                "comment": comment,
            }
        )
    return items


def parse_digest_items_from_dir(directory: Path) -> list[dict[str, Any]]:
    """Parse items from the latest digest markdown file in directory."""
    if not directory.is_dir():
        return []
    try:
        md_files = sorted(directory.glob("*.md"))
    except OSError:
        return []
    if not md_files:
        return []
    latest_file = md_files[-1]
    text = latest_file.read_text(encoding="utf-8", errors="replace")
    return parse_digest_text(text)


def build_report(
    *,
    events: list[dict[str, Any]],
    candles_by_symbol: dict[str, list[dict[str, Any]]],
    errors: list[str],
    digest_note: str | None,
    digest_dir: str,
    now_ms: int,
    digest_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = summarize_reactions(events, candles_by_symbol)
    return {
        "ok": True,
        "paper_only": True,
        "not_a_trade_signal": True,
        "window_years": WINDOW_YEARS,
        "sample_cap_per_theme": MAX_RECORDS,
        "generated_at_ms": now_ms,
        "digest_dir": digest_dir,
        "digest_note": digest_note,
        "digest_items": digest_items or [],
        "errors": errors,
        "theme_labels": THEME_LABELS,
        **summary,
        "lines": context_lines(summary, digest_items=digest_items),
    }


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def load_report(path: Path | None = None) -> dict[str, Any] | None:
    target = path or default_report_path()
    if not target.is_file():
        return None
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("not_a_trade_signal") is not True:
        return None
    return payload


def run_news_reaction(
    conn: Any | None,
    *,
    digest_dir: Path | None = None,
    report_path: Path | None = None,
    client: httpx.Client | None = None,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    moment = now or datetime.now(tz=UTC)
    folder = digest_dir if digest_dir is not None else default_digest_dir()
    digest_events, digest_note = read_digests(folder)
    digest_items = parse_digest_items_from_dir(folder)
    gdelt_events, errors, headline_sources = fetch_headlines(now=moment, client=client, sleep=sleep)
    candles: dict[str, list[dict[str, Any]]] = {}
    if conn is None:
        errors.append("missing_db")
    else:
        for symbol in ("BTCUSDT", "ETHUSDT"):
            try:
                candles[symbol] = load_daily_candles(conn, symbol)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{symbol}: {type(exc).__name__}: {exc}")
                candles[symbol] = []
    report = build_report(
        events=[*digest_events, *gdelt_events],
        candles_by_symbol=candles,
        errors=errors,
        digest_note=digest_note,
        digest_dir=str(folder),
        now_ms=int(moment.timestamp() * 1000),
        digest_items=digest_items,
    )
    report["headline_sources"] = headline_sources
    write_report(report_path or default_report_path(), report)
    return report


def _themes_in_text(text: str) -> list[str]:
    lowered = text.lower()
    found = [theme for theme, words in _THEME_WORDS if any(word in lowered for word in words)]
    return found


def _article_day(seendate: str) -> str | None:
    match = _SEEN_DAY.search(seendate)
    if match is None:
        return None
    year, month, day = match.group(1), match.group(2), match.group(3)
    try:
        datetime(int(year), int(month), int(day), tzinfo=UTC)
    except ValueError:
        return None
    return f"{year}-{month}-{day}"
