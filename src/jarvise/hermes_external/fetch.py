"""Scheduled GET fetches for Hermes external context (optional API keys).

FRED and Alpha Vantage keep the key in the query string. Those requests go
through one client path: a logging filter redacts ``api_key`` and ``apikey``
before httpx or httpcore can emit the URL, exception text is reduced to a
reason code, and stored rows never contain the URL.
"""

from __future__ import annotations

import atexit
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpcore
import httpx

from jarvise.hermes_external.constants import (
    ROW_KIND_ALPHA,
    ROW_KIND_COINGECKO,
    ROW_KIND_FRED,
    ROW_KIND_SESSION,
    SETTINGS_VERSION,
)
from jarvise.hermes_external.db import ExternalRow, db_path
from jarvise.hermes_external.publish import publish_external_snapshot
from jarvise.hermes_external.redact import install_query_redaction
from jarvise.hermes_external.settings import (
    accepted_observation_ms,
    load_external_settings,
    observation_stale,
)
from jarvise_intel.policy import is_blocked_ip

logger = logging.getLogger(__name__)

_DNS_THREAD_PREFIX = "hermes-external-dns"
_dns_guard = threading.Lock()
_dns_patch_lock = threading.Lock()
_dns_pool: ThreadPoolExecutor | None = None
_dns_slots: threading.Semaphore | None = None
_dns_workers = 0

_HOST_COINGECKO = "coingecko"
_HOST_FRED = "fred"
_HOST_ALPHA = "alphavantage"
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Above this absolute millisecond value, int(float) and datetime can raise.
_MAX_ABS_MS = 10_000_000_000_000

install_query_redaction()


class _BodyTooLarge(Exception):
    """The response exceeded the decompressed byte cap."""


class _DeadlineExceeded(Exception):
    """The response was still arriving after the wall-clock deadline."""


class _EncodedBody(Exception):
    """The response declared a content encoding other than identity."""


@dataclass(frozen=True)
class ProviderResult:
    status: str
    reason: str
    payload: dict[str, Any] | None = None
    as_of_ms: int | None = None


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _log_failure(host: str, reason: str, exc: BaseException | None = None) -> None:
    if exc is None:
        logger.warning("external fetch host=%s reason=%s", host, reason)
        return
    logger.warning(
        "external fetch host=%s reason=%s type=%s",
        host,
        reason,
        type(exc).__name__,
    )


def _clock(clock: Callable[[], float] | None) -> Callable[[], float]:
    return clock if clock is not None else time.monotonic


def _response_encoded(response: httpx.Response) -> bool:
    for value in response.headers.get_list("content-encoding"):
        for token in value.split(","):
            normalized = token.strip().lower()
            if normalized and normalized != "identity":
                return True
    return False


class _Budget:
    """Wall-clock budget shared by the request thread and the watchdog."""

    def __init__(
        self,
        deadline_at: float,
        clock: Callable[[], float],
        per_phase_s: float,
        epsilon_s: float,
        poll_s: float,
    ) -> None:
        self.deadline_at = deadline_at
        self.clock = clock
        self.per_phase_s = per_phase_s
        self.epsilon_s = epsilon_s
        self.poll_s = poll_s
        self.expired = False
        self._streams: list[_DeadlineStream] = []
        self._lock = threading.Lock()

    def remaining(self) -> float:
        return self.deadline_at - self.clock()

    def near_deadline(self) -> bool:
        return self.expired or self.remaining() <= self.epsilon_s

    def phase(self, requested: float | None = None) -> float:
        """``min(setting, requested, remaining)``. Zero time left is the deadline."""
        remaining = self.remaining()
        if self.expired or remaining <= 0:
            self.expired = True
            raise _DeadlineExceeded
        cap = self.per_phase_s if requested is None else min(self.per_phase_s, requested)
        phase = min(cap, remaining)
        if phase <= 0:
            self.expired = True
            raise _DeadlineExceeded
        return phase

    def httpx_timeout(self) -> httpx.Timeout:
        phase = self.phase(self.per_phase_s)
        return httpx.Timeout(connect=phase, read=phase, write=phase, pool=phase)

    def note(self, stream: _DeadlineStream) -> None:
        with self._lock:
            self._streams.append(stream)
        if self.expired or self.remaining() <= 0:
            self.expired = True
            stream.close()
            raise _DeadlineExceeded

    def close_streams(self) -> None:
        with self._lock:
            streams = list(self._streams)
        for stream in streams:
            stream.close()


class _DeadlineStream(httpcore.NetworkStream):
    """Recompute the phase timeout on every read, write, and TLS start."""

    def __init__(self, inner: httpcore.NetworkStream, budget: _Budget) -> None:
        self._inner = inner
        self._budget = budget
        self._closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        phase = self._budget.phase(timeout)
        try:
            return self._inner.read(max_bytes, phase)
        except _DeadlineExceeded:
            raise
        except Exception:
            self._raise_if_late()
            raise

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        phase = self._budget.phase(timeout)
        try:
            self._inner.write(buffer, phase)
        except _DeadlineExceeded:
            raise
        except Exception:
            self._raise_if_late()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._inner.close()
        except Exception:
            return

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        phase = self._budget.phase(timeout)
        try:
            inner = self._inner.start_tls(ssl_context, server_hostname, phase)
        except _DeadlineExceeded:
            raise
        except Exception:
            self._raise_if_late()
            raise
        wrapped = _DeadlineStream(inner, self._budget)
        self._budget.note(wrapped)
        return wrapped

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)

    def _raise_if_late(self) -> None:
        if self._budget.near_deadline():
            self._budget.expired = True
            raise _DeadlineExceeded from None


class _DeadlineBackend(httpcore.NetworkBackend):
    """Bound DNS, connect, and TLS by the time still left."""

    def __init__(self, inner: httpcore.NetworkBackend, budget: _Budget) -> None:
        self._inner = inner
        self._budget = budget

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        self._budget.phase(timeout)
        addresses = [host] if _ip_literal(host) else _resolve(host, port, self._budget)
        last_error: Exception | None = None
        for address in addresses:
            if self._budget.near_deadline():
                self._budget.expired = True
                raise _DeadlineExceeded
            try:
                phase = self._budget.phase(timeout)
            except _DeadlineExceeded:
                raise
            try:
                inner = self._inner.connect_tcp(
                    address,
                    port,
                    timeout=phase,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except _DeadlineExceeded:
                raise
            except Exception as exc:
                if self._budget.near_deadline():
                    self._budget.expired = True
                    raise _DeadlineExceeded from None
                last_error = exc
                continue
            wrapped = _DeadlineStream(inner, self._budget)
            self._budget.note(wrapped)
            return wrapped
        if last_error is not None:
            raise last_error
        raise OSError(0, "dns empty")

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        phase = self._budget.phase(timeout)
        inner = self._inner.connect_unix_socket(path, timeout=phase, socket_options=socket_options)
        wrapped = _DeadlineStream(inner, self._budget)
        self._budget.note(wrapped)
        return wrapped

    def sleep(self, seconds: float) -> None:
        remaining = self._budget.remaining()
        if self._budget.expired or remaining <= 0:
            self._budget.expired = True
            raise _DeadlineExceeded
        self._inner.sleep(min(seconds, remaining))


def _ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class _DnsThread(threading.Thread):
    """Daemon worker so a stuck resolver cannot hold process shutdown."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        name = kwargs.get("name")
        if isinstance(name, str) and name.startswith(_DNS_THREAD_PREFIX):
            kwargs["daemon"] = True
        super().__init__(*args, **kwargs)


def _submit_dns(pool: ThreadPoolExecutor, work: Callable[[], None]) -> Future[None]:
    """Start pool threads as daemons. The patch is held only around ``submit``."""
    with _dns_patch_lock:
        previous = threading.Thread
        threading.Thread = _DnsThread  # type: ignore[misc]
        try:
            return pool.submit(work)
        finally:
            threading.Thread = previous  # type: ignore[misc]


def _dns_resources(workers: int) -> tuple[ThreadPoolExecutor, threading.Semaphore]:
    """Lazy pool. A changed worker cap replaces the pool and does not wait."""
    global _dns_pool, _dns_slots, _dns_workers
    with _dns_guard:
        if _dns_pool is None or _dns_slots is None or _dns_workers != workers:
            previous = _dns_pool
            _dns_pool = ThreadPoolExecutor(
                max_workers=workers,
                thread_name_prefix=_DNS_THREAD_PREFIX,
            )
            _dns_slots = threading.Semaphore(workers)
            _dns_workers = workers
            if previous is not None:
                previous.shutdown(wait=False, cancel_futures=True)
        return _dns_pool, _dns_slots


def _shutdown_dns_pool() -> None:
    """Bounded shutdown: cancel queued lookups and do not wait for a stuck resolver."""
    global _dns_pool, _dns_slots, _dns_workers
    with _dns_guard:
        pool = _dns_pool
        _dns_pool = None
        _dns_slots = None
        _dns_workers = 0
    if pool is not None:
        pool.shutdown(wait=False, cancel_futures=True)


atexit.register(_shutdown_dns_pool)


def _resolve(host: str, port: int, budget: _Budget) -> list[str]:
    """Resolve ``host`` on the bounded pool and return every allowed address.

    Admission fails immediately when every worker is already busy. Each
    ``getaddrinfo`` result is checked with the Hermes blocked-address rule.
    Disallowed addresses are skipped. The caller connects to the rest in order.
    """
    remaining = budget.remaining()
    if budget.expired or remaining <= 0:
        budget.expired = True
        raise _DeadlineExceeded
    workers = load_external_settings().dns_max_workers
    _pool, slots = _dns_resources(workers)
    if not slots.acquire(blocking=False):
        budget.expired = True
        raise _DeadlineExceeded
    holder: dict[str, object] = {}

    def work() -> None:
        try:
            holder["result"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            holder["error"] = exc
        finally:
            slots.release()

    try:
        future = _submit_dns(_pool, work)
    except Exception:
        slots.release()
        raise
    wait = min(budget.per_phase_s, budget.remaining())
    if wait <= 0:
        budget.expired = True
        raise _DeadlineExceeded
    try:
        future.result(timeout=wait)
    except TimeoutError:
        budget.expired = True
        raise _DeadlineExceeded from None
    error = holder.get("error")
    if isinstance(error, OSError):
        raise error
    addresses = _allowed_addresses(holder.get("result"))
    if not addresses:
        raise OSError(0, "dns empty")
    return addresses


def _allowed_addresses(result: object) -> list[str]:
    if not isinstance(result, list):
        return []
    allowed: list[str] = []
    for item in result:
        address = _sockaddr_host(item)
        if address is None or not _address_allowed(address):
            continue
        allowed.append(address)
    return allowed


def _sockaddr_host(item: object) -> str | None:
    if not isinstance(item, tuple) or len(item) < 5:
        return None
    sockaddr = item[4]
    if not isinstance(sockaddr, tuple) or not sockaddr:
        return None
    address = sockaddr[0]
    if not isinstance(address, str) or address == "":
        return None
    return address


def _address_allowed(address: str) -> bool:
    """Same blocked-address rule as Hermes CONNECT. A parse failure is refused."""
    text = address.split("%", 1)[0]
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError:
        return False
    return not is_blocked_ip(parsed)


def _bind_deadline(client: httpx.Client, budget: _Budget) -> None:
    transport = getattr(client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    if pool is None:
        return
    current = getattr(pool, "_network_backend", None)
    if isinstance(current, _DeadlineBackend) or not isinstance(current, httpcore.NetworkBackend):
        return
    pool._network_backend = _DeadlineBackend(current, budget)


def _abort_open_sockets(client: httpx.Client) -> None:
    """Unblock an in-flight httpcore read.

    ``Client.close`` takes the pool lock and does not interrupt a thread
    already blocked in ``recv``. Shutting the live socket down does.
    """
    transport = getattr(client, "_transport", None)
    pool = getattr(transport, "_pool", None)
    connections = list(getattr(pool, "_connections", ()) or ())
    for connection in connections:
        inner = getattr(connection, "_connection", None) or connection
        stream = getattr(inner, "_network_stream", None)
        if stream is None or not hasattr(stream, "get_extra_info"):
            continue
        sock = stream.get_extra_info("socket")
        if sock is None:
            continue
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


@contextmanager
def _deadline_watch(client: httpx.Client, budget: _Budget) -> Iterator[None]:
    """Poll until the request ends.

    Before the deadline the loop only waits. Once the deadline passes it marks
    the budget expired and closes whatever socket is visible. If none is
    visible yet, it keeps polling so the socket is closed as soon as it appears.
    """
    stop = threading.Event()

    def run() -> None:
        while not stop.is_set():
            remaining = budget.remaining()
            if remaining <= 0:
                budget.expired = True
                budget.close_streams()
                _abort_open_sockets(client)
                stop.wait(budget.poll_s)
                continue
            stop.wait(min(budget.poll_s, remaining))

    thread = threading.Thread(target=run, name="hermes-external-deadline", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=max(budget.epsilon_s, budget.poll_s))


def _deadline_or_transport(
    host: str,
    exc: BaseException,
    budget: _Budget,
) -> ProviderResult:
    if budget.near_deadline():
        _log_failure(host, "deadline", exc)
        return ProviderResult("error", "deadline")
    _log_failure(host, "transport", exc)
    return ProviderResult("error", "transport")


def _read_bounded(
    response: httpx.Response,
    *,
    max_bytes: int,
    deadline_at: float,
    clock: Callable[[], float],
) -> bytes:
    """Read identity-encoded bytes until the cap or the wall-clock deadline."""
    if _response_encoded(response):
        raise _EncodedBody
    declared = response.headers.get("content-length")
    if declared is not None and declared.strip().isdigit() and int(declared) > max_bytes:
        raise _BodyTooLarge
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        if clock() >= deadline_at:
            raise _DeadlineExceeded
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise _BodyTooLarge
        chunks.append(chunk)
    if clock() >= deadline_at:
        raise _DeadlineExceeded
    return b"".join(chunks)


def _get_json(
    url: str,
    *,
    host: str,
    params: dict[str, str] | None = None,
    headers: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    """GET one JSON object. The return value and logs never include the URL."""
    settings = load_external_settings()
    now = _clock(clock)
    budget = _Budget(
        now() + settings.http_deadline_s,
        now,
        settings.http_timeout_s,
        settings.deadline_epsilon_s,
        settings.watchdog_poll_s,
    )
    try:
        timeout = budget.httpx_timeout()
    except _DeadlineExceeded:
        _log_failure(host, "deadline")
        return ProviderResult("error", "deadline")
    request_headers = dict(headers or {})
    request_headers["Accept-Encoding"] = "identity"
    try:
        with httpx.Client(
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept-Encoding": "identity"},
        ) as client:
            _bind_deadline(client, budget)
            with _deadline_watch(client, budget):
                try:
                    timeout = budget.httpx_timeout()
                except _DeadlineExceeded:
                    _log_failure(host, "deadline")
                    return ProviderResult("error", "deadline")
                client.timeout = timeout
                request = client.build_request("GET", url, params=params, headers=request_headers)
                try:
                    response = client.send(request, stream=True)
                except _DeadlineExceeded:
                    _log_failure(host, "deadline")
                    return ProviderResult("error", "deadline")
                except (httpx.HTTPError, OSError) as exc:
                    return _deadline_or_transport(host, exc, budget)
                try:
                    try:
                        response.raise_for_status()
                    except httpx.HTTPStatusError as exc:
                        logger.warning(
                            "external fetch host=%s reason=http_status status=%s type=%s",
                            host,
                            response.status_code,
                            type(exc).__name__,
                        )
                        return ProviderResult("error", "http_status")
                    raw = _read_bounded(
                        response,
                        max_bytes=settings.max_body_bytes,
                        deadline_at=budget.deadline_at,
                        clock=now,
                    )
                finally:
                    response.close()
    except _BodyTooLarge:
        _log_failure(host, "body_too_large")
        return ProviderResult("error", "body_too_large")
    except _EncodedBody:
        _log_failure(host, "encoded_body")
        return ProviderResult("error", "encoded_body")
    except _DeadlineExceeded:
        _log_failure(host, "deadline")
        return ProviderResult("error", "deadline")
    except (httpx.HTTPError, OSError) as exc:
        return _deadline_or_transport(host, exc, budget)
    try:
        body = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        _log_failure(host, "bad_body")
        return ProviderResult("error", "bad_body")
    if not isinstance(body, dict):
        _log_failure(host, "bad_body")
        return ProviderResult("error", "bad_body")
    return ProviderResult("ok", "ok", body)


def _observation_ms(value: object) -> int | None:
    parsed = _parse_observation_ms(value)
    if parsed is None:
        return None
    return accepted_observation_ms(parsed, now_ms=int(time.time() * 1000))


def _parse_observation_ms(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return _unix_ms(float(value))
        except (OverflowError, ValueError, OSError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text == "" or text in {".", "null", "None"}:
            return None
        if _DATE.fullmatch(text):
            return _date_ms(text)
        try:
            return _unix_ms(float(text))
        except (OverflowError, ValueError, OSError):
            return _parsed_ms(text)
    return None


def _unix_ms(number: float) -> int | None:
    if number <= 0 or number != number or number in {float("inf"), float("-inf")}:
        return None
    if number < 10_000_000_000:
        number *= 1000.0
    if number > _MAX_ABS_MS:
        return None
    try:
        ms = int(number)
    except (OverflowError, ValueError, OSError):
        return None
    if ms <= 0 or ms > _MAX_ABS_MS:
        return None
    return ms


def _instant_ms(instant: datetime) -> int | None:
    try:
        ms = int(instant.timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None
    if ms < 0 or ms > _MAX_ABS_MS:
        return None
    return ms


def _date_ms(text: str) -> int | None:
    year_text, month_text, day_text = text.split("-")
    try:
        instant = datetime(int(year_text), int(month_text), int(day_text), tzinfo=UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return _instant_ms(instant)


def _parsed_ms(text: str) -> int | None:
    normalized = text.replace("Z", "+00:00")
    if " " in normalized and "T" not in normalized:
        normalized = normalized.replace(" ", "T", 1)
    try:
        instant = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    return _instant_ms(instant)


def fetch_coingecko_demo(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_COINGECKO_API_KEY")
    if not key:
        logger.info("hermes external: coingecko key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://api.coingecko.com/api/v3/global",
        host=_HOST_COINGECKO,
        headers={"Accept": "application/json", "x-cg-demo-api-key": key},
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    raw_data = fetched.payload.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_market = data.get("total_market_cap")
    market: dict[str, Any] = raw_market if isinstance(raw_market, dict) else {}
    raw_dom = data.get("market_cap_percentage")
    dominance: dict[str, Any] = raw_dom if isinstance(raw_dom, dict) else {}
    as_of = _observation_ms(data.get("updated_at"))
    if as_of is None:
        as_of = _observation_ms(data.get("last_updated"))
    return ProviderResult(
        "ok",
        "ok",
        {"btc_dominance_pct": dominance.get("btc"), "total_market_cap_usd": market.get("usd")},
        as_of,
    )


def fetch_fred_snapshot(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_FRED_API_KEY")
    if not key:
        logger.info("hermes external: FRED key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://api.stlouisfed.org/fred/series/observations",
        host=_HOST_FRED,
        params={
            "series_id": "DGS10",
            "api_key": key,
            "file_type": "json",
            "sort_order": "desc",
            "limit": "1",
        },
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    obs = fetched.payload.get("observations")
    if not isinstance(obs, list) or not obs or not isinstance(obs[0], dict):
        _log_failure(_HOST_FRED, "bad_body")
        return ProviderResult("error", "bad_body")
    latest = obs[0]
    return ProviderResult(
        "ok",
        "ok",
        {
            "series_id": "DGS10",
            "value": latest.get("value"),
            "observation_date": latest.get("date"),
        },
        _observation_ms(latest.get("date")),
    )


def fetch_alpha_vantage_snapshot(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> ProviderResult:
    key = _env("JARVISE_ALPHAVANTAGE_API_KEY")
    if not key:
        logger.info("hermes external: Alpha Vantage key missing, skipped")
        return ProviderResult("skipped", "missing_key")
    fetched = _get_json(
        "https://www.alphavantage.co/query",
        host=_HOST_ALPHA,
        params={
            "function": "CURRENCY_EXCHANGE_RATE",
            "from_currency": "USD",
            "to_currency": "THB",
            "apikey": key,
        },
        transport=transport,
        clock=clock,
    )
    if fetched.status != "ok" or fetched.payload is None:
        return ProviderResult(fetched.status, fetched.reason)
    block = fetched.payload.get("Realtime Currency Exchange Rate")
    if not isinstance(block, dict):
        _log_failure(_HOST_ALPHA, "bad_body")
        return ProviderResult("error", "bad_body")
    refreshed = block.get("6. Last Refreshed")
    return ProviderResult(
        "ok",
        "ok",
        {
            "from_currency": block.get("1. From_Currency Code"),
            "to_currency": block.get("3. To_Currency Code"),
            "rate": block.get("5. Exchange Rate"),
            "as_of": refreshed,
        },
        _observation_ms(refreshed),
    )


def _row_from_result(kind: str, source: str, result: ProviderResult, *, now_ms: int) -> ExternalRow | None:
    if result.status != "ok" or result.payload is None:
        return None
    settings = load_external_settings()
    return ExternalRow(
        kind=kind,
        source=source,
        payload=result.payload,
        as_of_ms=result.as_of_ms,
        fetched_at_ms=now_ms,
        stale=observation_stale(result.as_of_ms, settings.macro_stale_after_ms, now_ms=now_ms),
    )


def run_hermes_external_fetch_body(
    *,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    path = db_path()
    now_ms = int(time.time() * 1000)
    results: dict[str, Any] = {
        "ok": True,
        "path": str(path),
        "rows": {},
        "reasons": {},
        "failed": [],
    }
    updates: list[ExternalRow] = [
        ExternalRow(
            kind=ROW_KIND_SESSION,
            source="session_clock",
            payload={"settings_version": SETTINGS_VERSION},
            as_of_ms=None,
            fetched_at_ms=now_ms,
            stale=False,
        )
    ]
    results["rows"][ROW_KIND_SESSION] = "ok"
    results["reasons"][ROW_KIND_SESSION] = "ok"

    providers = (
        (ROW_KIND_COINGECKO, "coingecko_demo", fetch_coingecko_demo),
        (ROW_KIND_FRED, "fred", fetch_fred_snapshot),
        (ROW_KIND_ALPHA, "alpha_vantage", fetch_alpha_vantage_snapshot),
    )
    for kind, source, fetcher in providers:
        result = fetcher(transport=transport, clock=clock)
        results["rows"][kind] = result.status
        results["reasons"][kind] = result.reason
        if result.status == "error":
            results["failed"].append(kind)
        row = _row_from_result(kind, source, result, now_ms=now_ms)
        if row is not None:
            updates.append(row)

    published = publish_external_snapshot(path, updates, now_ms=now_ms)
    if not published.get("ok"):
        error = published.get("error")
        allowed = {
            "snapshot_busy",
            "lock_refused",
            "sqlite_error",
            "kind_mismatch",
            "identity_mismatch",
            "ledger_refused",
            "io_error_before_replace",
            "io_error_after_replace",
        }
        results["ok"] = False
        results["error"] = error if error in allowed else "sqlite_error"
        return results
    results["fetched_at_ms"] = now_ms
    results["published_at_ms"] = published.get("published_at_ms", now_ms)
    return results
