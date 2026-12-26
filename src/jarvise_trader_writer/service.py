"""Account-snapshot writer. GET reads only, then the sealed PR-1 publisher.

The process uses no Redis, no database, and no Telegram. A failed section
is omitted. The book is published only when the PR-1 builder seals one.

Effective uid 0 is refused after ``ACCOUNT_SNAPSHOT_WRITER_ON`` is checked.
The process logs ``config_invalid`` once, writes no file, and does not
resolve the read key. A disabled flag still logs ``disabled``, including
when the uid is 0, so dormancy is unchanged. The healthcheck reports
``config_invalid`` for an enabled root process before it reads a status
file. A disabled root process is assessed from the file.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Protocol, cast

from jarvise_assist.futures import audit_key_for_assist
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_trader.account_snapshot import (
    SNAPSHOT_FILE_MODE,
    AccountSnapshotError,
    build_unusable_marker,
    component_is_symlink,
    default_snapshot_dir,
    open_anchor,
    open_component,
    open_directory,
    remove_account_snapshot,
    write_account_marker,
    write_account_snapshot,
    write_file_no_follow,
)
from jarvise_trader.account_source import build_account_snapshot, is_resting_entry
from jarvise_trader.read_settings import catalog_bool, catalog_int, catalog_str
from jarvise_trader.settings import TraderSettings
from jarvise_trader_writer.read_client import (
    MS_PER_S,
    GetTransport,
    ReadFailure,
    SnapshotReader,
    TimedBody,
    steady_cycle_weight,
)

_DIR_MODE = 0o750
_STATUS_NAME = "writer_status.json"
_STATUS_FIELDS = (
    "consecutive_failures",
    "last_attempt_ms",
    "last_ok_ms",
    "last_reason",
    "used_weight_1m",
)
_SAFETY = frozenset({"key_unsafe", "clock_skew", "rate_limited"})
_ALGO_PARAMS = {"algoType": "CONDITIONAL"}

_OPEN_ORDERS = "/fapi/v1/openOrders"
_OPEN_ALGO = "/fapi/v1/openAlgoOrders"
_ACCOUNT = "/fapi/v3/account"
_POSITIONS = "/fapi/v3/positionRisk"
_SYMBOL_CONFIG = "/fapi/v1/symbolConfig"
_BRACKETS = "/fapi/v1/leverageBracket"
_MULTI = "/fapi/v1/multiAssetsMargin"
_DUAL = "/fapi/v1/positionSide/dual"
_TIME = "/fapi/v1/time"
_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"
# Cold-cycle reads, in call order. A forced clock check does not add a second
# /time once that read succeeds, so this is the longest sequential plan.
_PREFIX_READS = (_RESTRICTIONS, _TIME, _MULTI, _DUAL)
_BODY_READS: tuple[tuple[str, Mapping[str, str] | None, str, bool], ...] = (
    (_OPEN_ORDERS, None, "list", True),
    (_OPEN_ALGO, _ALGO_PARAMS, "list", True),
    (_ACCOUNT, None, "dict", True),
    (_POSITIONS, None, "list", True),
    (_SYMBOL_CONFIG, None, "list", True),
    (_BRACKETS, None, "list", False),
    (_OPEN_ORDERS, None, "list", True),
    (_OPEN_ALGO, _ALGO_PARAMS, "list", True),
)
_PERMISSION_BOOLS = (
    "enableReading",
    "enableWithdrawals",
    "enableInternalTransfer",
    "permitsUniversalTransfer",
    "enableSpotAndMarginTrading",
    "enableFutures",
)
# Read and metadata fields keep their own rules. Every other enable* or
# permits* key must be exactly False when Binance sends it.
_READ_METADATA = frozenset(
    {
        "ipRestrict",
        "createTime",
        "enableReading",
        "enableFixReadOnly",
        "tradingAuthorityExpirationTime",
    }
)


class _Random(Protocol):
    def randrange(self, start: int, stop: int) -> object: ...


class _Abort(Exception):
    """Rate limit or used-weight ceiling. Stop this cycle and back off."""

    def __init__(self, retry_after_s: int | None = None) -> None:
        super().__init__("rate_limited")
        self.retry_after_s = retry_after_s


class _KeyStop(Exception):
    """The key is unsafe or was not audited. Stop fetching."""


class _KeyRetry(Exception):
    """The apiRestrictions read failed. Futures stay closed until a later try."""


class _SectionFailed(Exception):
    """A data section failed. The cycle must not publish a snapshot."""


@dataclass
class _FlagCache:
    value: bool
    at_ms: int


class WriterService:
    """One sequential publish cycle at a time."""

    def __init__(
        self,
        *,
        settings: TraderSettings,
        auth: BinanceAuth | None,
        transport: GetTransport,
        clock: Callable[[], int],
        monotonic: Callable[[], int],
        sleep: Callable[[float], None],
        rng: object,
        log: Callable[[str], None],
        environ: Mapping[str, str],
        euid: int | None = None,
    ) -> None:
        self._settings = settings
        self._clock = clock
        self._mono_fn = monotonic
        self._sleep = sleep
        self._rng = rng
        self._log = log
        self._environ = environ
        self._euid = os.geteuid() if euid is None else euid
        self._reader = SnapshotReader(
            auth=auth,
            settings=settings,
            clock=clock,
            transport=transport,
            on_send=self._note_send,
        )
        self._events: list[tuple[int, int]] = []
        self._last_weight: int | None = None
        self._failures = 0
        self._last_ok: int | None = None
        self._folder: Path | None = None
        self._stopped = False
        self._told_disabled = False
        self._config_checked = False
        self._config_bad = False
        self._prev_wall: int | None = None
        self._prev_mono: int | None = None
        self._force_audit = False
        self._audit_at: int | None = None
        self._clock_at: int | None = None
        self._multi: _FlagCache | None = None
        self._dual: _FlagCache | None = None
        self._multi_not_before: int | None = None
        self._hold_ms = 0
        self._backoff_until = 0
        self._backoff_step = 0
        self._cycle_now = 0
        self._cadence = "unknown"
        self._previous: dict[tuple[str, str], Decimal] | None = None
        self._fast_until = 0
        self._read_code: int | None = None
        self._force_clock = False
        self._key_retry_until = 0
        self._key_retry_step = 0
        self._oldest_stamp: int | None = None
        self._planned_sleep_ms: int | None = None

    @property
    def reader(self) -> SnapshotReader:
        return self._reader

    def run(self, *, max_cycles: int | None = None) -> None:
        done = 0
        while max_cycles is None or done < max_cycles:
            self.cycle()
            done += 1
            if max_cycles is not None and done >= max_cycles:
                return
            self._sleep(self.next_wait_ms() / MS_PER_S)

    def cycle(self) -> None:
        if not catalog_bool(self._settings, "ACCOUNT_SNAPSHOT_WRITER_ON"):
            if not self._told_disabled:
                self._log("disabled")
                self._told_disabled = True
            return
        if self._config_bad:
            return
        # After the flag gate so a disabled container still logs disabled.
        # Root writes no marker and no status. Health reports config_invalid
        # for this case before it reads a leftover status file.
        if self._euid == 0:
            self._config_bad = True
            self._log("config_invalid")
            return
        wall, mono = self._sample_clocks()
        self._note_step(wall, mono)
        self._cycle_now = mono
        self._hold_ms = 0
        self._planned_sleep_ms = None
        try:
            try:
                folder = default_snapshot_dir(self._settings)
            except AccountSnapshotError:
                self._log("writer_failed")
                return
            if not _prepare_dir(folder):
                self._log("writer_failed")
                return
            self._folder = folder
            if not self._config_checked:
                fits = _config_fits(self._settings)
                self._config_checked = True
                if not fits:
                    self._config_bad = True
                    self._log("config_invalid")
                    self._publish_failure(wall, "writer_failed", log=False, force_marker=True)
                    # The marker stays writer_failed. Status uses config_invalid so a
                    # fresh file is unhealthy: later cycles return before refreshing it.
                    self._write_status(wall, "config_invalid")
                    return
            if self._stopped:
                return
            if mono < self._backoff_until:
                self._write_status(wall, "rate_limited")
                self._log("rate_limited")
                return
            if mono < self._key_retry_until:
                return
            if self._over_budget(mono):
                wait = self._budget_wait_ms(mono)
                sleep_ms = max(self._interval_ms() + self._jitter_ms(), wait)
                self._planned_sleep_ms = sleep_ms
                if self._sleep_stales(wall, sleep_ms):
                    self._publish_failure(wall, "rate_limited")
                return
            try:
                self._publish(wall, mono)
            except _Abort as exc:
                self._arm_backoff(mono, exc.retry_after_s)
                self._publish_failure(wall, "rate_limited")
            except _KeyStop:
                self._stopped = True
                self._publish_failure(wall, "key_unsafe")
            except _KeyRetry:
                self._arm_key_retry(mono)
                self._publish_failure(wall, "key_unsafe")
            except AccountSnapshotError:
                self._publish_failure(wall, "writer_failed")
        except Exception as exc:
            self._log(type(exc).__name__)
            try:
                self._publish_failure(wall, "writer_failed")
            except Exception as inner:
                self._log(type(inner).__name__)

    def _sample_clocks(self) -> tuple[int, int]:
        wall = self._clock()
        if self._mono_fn is self._clock:
            return wall, wall
        return wall, self._mono_fn()

    def _note_step(self, wall: int, mono: int) -> None:
        previous_wall = self._prev_wall
        previous_mono = self._prev_mono
        self._prev_wall = wall
        self._prev_mono = mono
        if previous_wall is None or previous_mono is None:
            return
        gap = abs((wall - previous_wall) - (mono - previous_mono))
        if gap > catalog_int(self._settings, "ACCOUNT_SNAPSHOT_CLOCK_STEP_MS"):
            self._force_clock = True
            self._force_audit = True

    def next_wait_ms(self) -> int:
        if self._backoff_until > self._cycle_now:
            return self._backoff_until - self._cycle_now
        if self._key_retry_until > self._cycle_now:
            return self._key_retry_until - self._cycle_now
        if self._planned_sleep_ms is not None:
            return self._planned_sleep_ms
        return max(self._interval_ms() + self._jitter_ms(), self._hold_ms)

    def _publish(self, wall: int, mono: int) -> None:
        if self._force_clock:
            self._reader.allow_time_before_audit(True)
            self._clock_at = None
            try:
                clock_ok = self._clock_ok(mono)
            finally:
                self._reader.allow_time_before_audit(False)
            if not clock_ok:
                self._arm_key_retry(mono)
                self._publish_failure(wall, "clock_skew")
                return
            self._force_clock = False
        self._ensure_key(mono)
        if not self._clock_ok(mono):
            self._publish_failure(wall, "clock_skew")
            return
        self._refresh_modes(mono)
        dual = self._fresh_flag(self._dual, mono)
        if not isinstance(dual, bool):
            self._publish_failure(wall, "writer_failed")
            return

        def _need(path: str, params: Mapping[str, str] | None, expect: str) -> TimedBody:
            body = self._read(path, params, expect)
            if body is None:
                raise _SectionFailed
            return body

        try:
            read: list[TimedBody | None] = []
            for path, params, expect, required in _BODY_READS:
                if required:
                    read.append(_need(path, params, expect))
                else:
                    read.append(self._read(path, params, expect))
        except _SectionFailed:
            self._publish_failure(wall, "writer_failed")
            return
        orders, algos, account, positions, configs, brackets, orders_after, algos_after = read
        written = self._clock()
        position_rows = _rows(positions)
        order_rows = _rows(orders)
        algo_rows = _rows(algos)
        order_rows_after = _rows(orders_after)
        algo_rows_after = _rows(algos_after)
        played = _played_symbols(position_rows, order_rows, algo_rows, order_rows_after, algo_rows_after)
        fetched = _send_map(account, positions, orders, algos, configs)
        received = _recv_map(account, positions, orders, algos, configs)
        bracket_rows: list[dict[str, object]] | None
        if brackets is None:
            bracket_rows = None
        else:
            fetched["leverage_brackets"] = brackets.send_ms
            received["leverage_brackets"] = brackets.recv_ms
            bracket_rows = _filter_played(_rows(brackets), played)
        build = build_account_snapshot(
            balance_rows=_balance_rows(account),
            position_rows=position_rows,
            open_order_rows=order_rows,
            algo_order_rows=algo_rows,
            fetched_at_ms=fetched,
            written_at_ms=written,
            symbol_config_rows=_filter_played(_rows(configs), played),
            leverage_bracket_rows=bracket_rows,
            open_order_rows_after=order_rows_after,
            algo_order_rows_after=algo_rows_after,
            open_orders_after_ms=_send(orders_after),
            algo_orders_after_ms=_send(algos_after),
            open_orders_after_recv_ms=_recv(orders_after),
            algo_orders_after_recv_ms=_recv(algos_after),
            received_at_ms=received,
            account_summary=_summary(account),
            account_summary_ms=_send(account if _summary(account) is not None else None),
            account_summary_recv_ms=_recv(account if _summary(account) is not None else None),
            multi_assets_mode=self._fresh_flag(self._multi, mono),
            dual_side_position=dual,
            settings=self._settings,
        )
        folder = self._folder
        assert folder is not None
        if not build.usable or build.document is None:
            self._note_failure()
            self._publish_failure(wall, "writer_failed")
            return
        write_account_snapshot(build, folder, settings=self._settings)
        self._failures = 0
        self._last_ok = written
        self._oldest_stamp = _oldest_send(
            cast(TimedBody, orders),
            cast(TimedBody, algos),
            cast(TimedBody, account),
            cast(TimedBody, positions),
            cast(TimedBody, configs),
            brackets,
        )
        self._backoff_step = 0
        self._backoff_until = 0
        self._note_success(
            build.document,
            build.reason,
            mono,
            order_rows,
            algo_rows,
            order_rows_after,
            algo_rows_after,
        )
        self._write_status(wall, build.reason)
        self._log(_success_log_line(build.reason, build.document))

    def _ensure_key(self, now: int) -> None:
        if _trade_names(self._environ) or self._reader.auth is None:
            raise _KeyStop
        due = self._force_audit or _due(
            self._audit_at,
            now,
            self._seconds("ACCOUNT_SNAPSHOT_KEY_AUDIT_S"),
        )
        if not due:
            return
        body = self._read(_RESTRICTIONS, None, "dict")
        if body is None:
            if self._read_code == -1021:
                self._force_clock = True
            raise _KeyRetry
        if not isinstance(body.body, dict) or not _permissions_ok(body.body):
            raise _KeyStop
        audit = audit_key_for_assist(body.body)
        if not audit.get("ok_for_assist"):
            raise _KeyStop
        self._reader.mark_key_audited()
        self._audit_at = now
        self._force_audit = False
        self._key_retry_step = 0
        self._key_retry_until = 0

    def _clock_ok(self, now: int) -> bool:
        if not _due(self._clock_at, now, self._seconds("ACCOUNT_SNAPSHOT_CLOCK_CHECK_S")):
            return True
        body = self._read(_TIME, None, "dict")
        if body is None or not isinstance(body.body, dict):
            return False
        server = body.body.get("serverTime")
        if isinstance(server, bool) or not isinstance(server, int):
            return False
        skew = server - body.send_ms
        if skew < 0:
            skew = -skew
        if skew > catalog_int(self._settings, "ACCOUNT_SNAPSHOT_CLOCK_SKEW_MAX_MS"):
            return False
        self._clock_at = now
        return True

    def _refresh_modes(self, now: int) -> None:
        limit = self._seconds("ACCOUNT_SNAPSHOT_MODE_REFRESH_S")
        if self._multi_due(now):
            self._store_flag(_MULTI, "multiAssetsMargin", now, multi=True)
        if _due(None if self._dual is None else self._dual.at_ms, now, limit):
            self._store_flag(_DUAL, "dualSidePosition", now, multi=False)

    def _multi_due(self, now: int) -> bool:
        if self._multi_not_before is None:
            return True
        return now >= self._multi_not_before

    def _store_flag(self, path: str, key: str, now: int, *, multi: bool) -> None:
        body = self._read(path, None, "dict")
        if body is None or not isinstance(body.body, dict):
            return
        value = body.body.get(key)
        if not isinstance(value, bool):
            return
        cached = _FlagCache(value, now)
        if not multi:
            self._dual = cached
            return
        self._multi = cached
        period = self._seconds("ACCOUNT_SNAPSHOT_MODE_REFRESH_S") * MS_PER_S
        if self._multi_not_before is None:
            self._multi_not_before = now + period // 2
        else:
            self._multi_not_before = now + period

    def _read(self, path: str, params: Mapping[str, str] | None, expect: str) -> TimedBody | None:
        self._read_code = None
        try:
            body = self._reader.get(path, params, expect=expect)
        except ReadFailure as exc:
            self._note_header(exc.used_weight)
            self._read_code = exc.code
            if exc.kind == "unaudited":
                raise _KeyStop from None
            if exc.kind == "rate_limit" or self._header_hot(exc.used_weight):
                raise _Abort(exc.retry_after_s) from None
            return None
        self._note_header(body.used_weight)
        if self._header_hot(body.used_weight):
            raise _Abort from None
        return body

    def _publish_failure(
        self,
        now: int,
        reason: str,
        *,
        log: bool = True,
        force_marker: bool = False,
    ) -> None:
        self._note_failure()
        folder = self._folder
        policy = catalog_str(self._settings, "ACCOUNT_SNAPSHOT_ON_FAIL")
        if folder is not None:
            try:
                # config_invalid passes force_marker so keep still writes the marker.
                if force_marker or reason in _SAFETY or policy != "keep":
                    marker = build_unusable_marker(reason, written_at_ms=now)
                    write_account_marker(marker, folder, settings=self._settings)
                if policy == "delete":
                    remove_account_snapshot(folder)
            except AccountSnapshotError:
                self._log("writer_failed")
        self._failures += 1
        self._write_status(now, reason)
        if log:
            self._log(reason)

    def _note_success(
        self,
        document: Mapping[str, object],
        reason: str,
        now: int,
        orders: list[dict[str, object]] | None,
        algos: list[dict[str, object]] | None,
        orders_after: list[dict[str, object]] | None,
        algos_after: list[dict[str, object]] | None,
    ) -> None:
        resting = _section_resting(orders, "open_orders", self._settings)
        resting = resting or _section_resting(algos, "algo_orders", self._settings)
        resting = resting or _section_resting(orders_after, "open_orders", self._settings)
        resting = resting or _section_resting(algos_after, "algo_orders", self._settings)
        if reason != "ok":
            if resting or self._cadence != "slow":
                self._cadence = "fast"
            return
        quantities = _quantities(document)
        if quantities is None:
            self._cadence = "fast"
            return
        if self._previous is not None and _grew(self._previous, quantities):
            hold = self._seconds("ACCOUNT_SNAPSHOT_FAST_AFTER_FILL_S")
            self._fast_until = now + hold * MS_PER_S
        self._previous = quantities
        if resting or now <= self._fast_until:
            self._cadence = "fast"
        else:
            self._cadence = "slow"

    def _note_failure(self) -> None:
        if self._cadence != "slow":
            self._cadence = "fast"

    def _interval_ms(self) -> int:
        if self._cadence == "slow":
            return self._seconds("ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S") * MS_PER_S
        return self._seconds("ACCOUNT_SNAPSHOT_FAST_INTERVAL_S") * MS_PER_S

    def _jitter_ms(self) -> int:
        span = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_JITTER_MS")
        if span <= 0:
            return 0
        value = cast(_Random, self._rng).randrange(0, span + 1)
        if isinstance(value, bool) or not isinstance(value, int):
            return 0
        if value < 0 or value > span:
            return 0
        return value

    def _arm_backoff(self, now: int, retry_after_s: int | None = None) -> None:
        delay = self._seconds("ACCOUNT_SNAPSHOT_BACKOFF_BASE_S")
        factor = self._seconds("ACCOUNT_SNAPSHOT_BACKOFF_FACTOR")
        cap = self._seconds("ACCOUNT_SNAPSHOT_BACKOFF_MAX_S")
        for _step in range(self._backoff_step):
            delay *= factor
        if delay > cap:
            delay = cap
        if retry_after_s is not None and retry_after_s > delay:
            delay = retry_after_s
        ban = self._seconds("ACCOUNT_SNAPSHOT_BAN_MAX_S")
        if delay > ban:
            delay = ban
        self._backoff_until = now + delay * MS_PER_S
        self._backoff_step += 1

    def _arm_key_retry(self, now: int) -> None:
        delay = self._seconds("ACCOUNT_SNAPSHOT_KEY_RETRY_BASE_S")
        factor = self._seconds("ACCOUNT_SNAPSHOT_BACKOFF_FACTOR")
        cap = self._seconds("ACCOUNT_SNAPSHOT_KEY_RETRY_MAX_S")
        for _step in range(self._key_retry_step):
            delay *= factor
        if delay > cap:
            delay = cap
        self._key_retry_until = now + delay * MS_PER_S
        self._key_retry_step += 1

    def _over_budget(self, now: int) -> bool:
        return self._spent(now) + self._planned(now) > catalog_int(
            self._settings,
            "ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M",
        )

    def _planned(self, now: int) -> int:
        total = steady_cycle_weight(self._settings)
        audit_due = _due(self._audit_at, now, self._seconds("ACCOUNT_SNAPSHOT_KEY_AUDIT_S"))
        if self._force_audit or audit_due:
            total += catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_API_RESTRICTIONS")
        clock_due = _due(self._clock_at, now, self._seconds("ACCOUNT_SNAPSHOT_CLOCK_CHECK_S"))
        if self._force_clock or clock_due:
            total += catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_SERVER_TIME")
        mode = self._seconds("ACCOUNT_SNAPSHOT_MODE_REFRESH_S")
        dual_at = None if self._dual is None else self._dual.at_ms
        if self._multi_due(now):
            total += catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_MULTI_ASSETS")
        if _due(dual_at, now, mode):
            total += catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_POSITION_MODE")
        return total

    def _spent(self, now: int) -> int:
        window = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS")
        self._events = [(stamp, weight) for stamp, weight in self._events if now - stamp < window]
        return sum(weight for _stamp, weight in self._events)

    def _note_send(self, send_ms: int, weight: int) -> None:
        stamp = send_ms if self._mono_fn is self._clock else self._mono_fn()
        self._events.append((stamp, weight))

    def _note_header(self, weight: int | None) -> None:
        if weight is not None:
            self._last_weight = weight

    def _header_hot(self, weight: int | None) -> bool:
        if weight is None:
            return False
        return weight > catalog_int(self._settings, "ACCOUNT_SNAPSHOT_USED_WEIGHT_CEILING_1M")

    def _fresh_flag(self, cache: _FlagCache | None, now: int) -> bool | None:
        if cache is None:
            return None
        if now - cache.at_ms <= self._seconds("ACCOUNT_SNAPSHOT_MODE_REFRESH_S") * MS_PER_S:
            return cache.value
        return None

    def _budget_wait_ms(self, now: int) -> int:
        budget = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_BUDGET_1M")
        planned = self._planned(now)
        limit = self._seconds("ACCOUNT_SNAPSHOT_MAX_AGE_S") * MS_PER_S
        if planned > budget:
            return limit + 1
        window = catalog_int(self._settings, "ACCOUNT_SNAPSHOT_WEIGHT_WINDOW_MS")
        total = sum(weight for _stamp, weight in self._events)
        last_drop = now
        for stamp, weight in sorted(self._events):
            total -= weight
            last_drop = stamp
            if total + planned <= budget:
                break
        return max(0, last_drop + window - now)

    def _sleep_stales(self, now: int, sleep_ms: int) -> bool:
        limit = self._seconds("ACCOUNT_SNAPSHOT_MAX_AGE_S") * MS_PER_S
        if self._oldest_stamp is None:
            return sleep_ms > limit
        return now - self._oldest_stamp + sleep_ms > limit

    def _seconds(self, key: str) -> int:
        return catalog_int(self._settings, key)

    def _write_status(self, now: int, reason: str) -> None:
        folder = self._folder
        if folder is None:
            return
        payload = {
            "last_ok_ms": self._last_ok,
            "last_attempt_ms": now,
            "consecutive_failures": self._failures,
            "last_reason": reason,
            "used_weight_1m": self._last_weight,
        }
        _write_status(folder, payload)


def _success_log_line(reason: str, document: Mapping[str, object] | None) -> str:
    """Log ``ok`` unchanged. Any other published reason includes sorted incomplete codes."""
    if reason == "ok":
        return "ok"
    codes: list[str] = []
    if isinstance(document, Mapping):
        raw = document.get("incomplete_reasons")
        if isinstance(raw, list):
            codes = sorted(item for item in raw if isinstance(item, str) and item)
    if not codes:
        return reason
    return reason + " " + " ".join(codes)


def _trade_names(environ: Mapping[str, str]) -> bool:
    return any(name.startswith("BINANCE_TRADE_") for name in environ)


def _max_sequential_reads() -> int:
    """Longest chain of GETs one cycle can issue, taken from the read plan."""
    return len(_PREFIX_READS) + len(_BODY_READS)


def _config_fits(settings: TraderSettings) -> bool:
    """True when a snapshot cannot go stale during one slow cycle of reads."""
    age_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_MAX_AGE_S") * MS_PER_S
    slow_s = max(
        catalog_int(settings, "ACCOUNT_SNAPSHOT_WRITE_INTERVAL_S"),
        catalog_int(settings, "ACCOUNT_SNAPSHOT_FAST_INTERVAL_S"),
    )
    jitter_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_JITTER_MS")
    timeout_ms = catalog_int(settings, "ACCOUNT_SNAPSHOT_HTTP_TIMEOUT_MS")
    limit_ms = slow_s * MS_PER_S + jitter_ms + _max_sequential_reads() * timeout_ms
    return age_ms > limit_ms


def _due(stamp: int | None, now: int, seconds: int) -> bool:
    if stamp is None:
        return True
    return now - stamp >= seconds * MS_PER_S


def _prepare_dir(folder: Path) -> bool:
    """Create ``folder`` without following a symlink in any component."""
    try:
        current, parts = open_anchor(folder)
    except AccountSnapshotError:
        return False
    try:
        for part in parts:
            current = _open_or_make(current, part)
        os.fchmod(current, _DIR_MODE)
    except (AccountSnapshotError, OSError):
        os.close(current)
        return False
    os.close(current)
    return True


def _open_or_make(current: int, part: str) -> int:
    """Open ``part``, creating a directory when it is absent.

    On success ``current`` is closed and the child fd is returned. On failure
    ``current`` stays open.
    """
    if component_is_symlink(current, part):
        raise AccountSnapshotError("symlink")
    try:
        return open_component(current, part)
    except AccountSnapshotError:
        pass
    try:
        os.mkdir(part, _DIR_MODE, dir_fd=current)
    except OSError as exc:
        raise AccountSnapshotError("not_a_directory") from exc
    return open_component(current, part)


def _write_status(folder: Path, payload: Mapping[str, object]) -> None:
    if tuple(sorted(payload)) != _STATUS_FIELDS:
        return
    blob = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")
    try:
        dirfd = open_directory(folder)
    except AccountSnapshotError:
        return
    try:
        temporary = ".writer-status." + os.urandom(4).hex() + ".tmp"
        try:
            write_file_no_follow(dirfd, temporary, blob, SNAPSHOT_FILE_MODE)
            os.replace(temporary, _STATUS_NAME, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        except OSError:
            try:
                os.unlink(temporary, dir_fd=dirfd)
            except OSError:
                return
    finally:
        os.close(dirfd)


def _rows(timed: TimedBody | None) -> list[dict[str, object]] | None:
    if timed is None or not isinstance(timed.body, list):
        return None
    return [item for item in timed.body if isinstance(item, dict)]


def _send(timed: TimedBody | None) -> int | None:
    if timed is None:
        return None
    return timed.send_ms


def _recv(timed: TimedBody | None) -> int | None:
    if timed is None:
        return None
    return timed.recv_ms


def _summary(timed: TimedBody | None) -> dict[str, object] | None:
    rows, summary = _balance_parts(timed)
    if rows is None:
        return None
    return summary


def _balance_rows(timed: TimedBody | None) -> list[dict[str, object]] | None:
    rows, _summary_body = _balance_parts(timed)
    return rows


def _balance_parts(
    timed: TimedBody | None,
) -> tuple[list[dict[str, object]] | None, dict[str, object] | None]:
    if timed is None or not isinstance(timed.body, dict):
        return None, None
    wallet = timed.body.get("totalWalletBalance")
    available = timed.body.get("availableBalance")
    if wallet is None or available is None:
        return None, None
    return [{"asset": "USDT", "balance": wallet, "availableBalance": available}], dict(timed.body)


def _send_map(
    account: TimedBody | None,
    positions: TimedBody | None,
    orders: TimedBody | None,
    algos: TimedBody | None,
    configs: TimedBody | None,
) -> dict[str, int]:
    found: dict[str, int] = {}
    if _balance_rows(account) is not None:
        _put(found, "balance", account)
    if _summary(account) is not None:
        _put(found, "account_summary", account)
    _put(found, "positions", positions)
    _put(found, "open_orders", orders)
    _put(found, "algo_orders", algos)
    _put(found, "symbol_config", configs)
    return found


def _recv_map(
    account: TimedBody | None,
    positions: TimedBody | None,
    orders: TimedBody | None,
    algos: TimedBody | None,
    configs: TimedBody | None,
) -> dict[str, int]:
    found: dict[str, int] = {}
    if _balance_rows(account) is not None:
        _put_recv(found, "balance", account)
    if _summary(account) is not None:
        _put_recv(found, "account_summary", account)
    _put_recv(found, "positions", positions)
    _put_recv(found, "open_orders", orders)
    _put_recv(found, "algo_orders", algos)
    _put_recv(found, "symbol_config", configs)
    return found


def _put(found: dict[str, int], name: str, timed: TimedBody | None) -> None:
    if timed is None:
        return
    if _rows(timed) is not None or name in {"balance", "account_summary"}:
        found[name] = timed.send_ms


def _put_recv(found: dict[str, int], name: str, timed: TimedBody | None) -> None:
    if timed is not None and (_rows(timed) is not None or name in {"balance", "account_summary"}):
        found[name] = timed.recv_ms


def _permissions_ok(body: Mapping[str, object]) -> bool:
    if not all(isinstance(body.get(name), bool) for name in _PERMISSION_BOOLS):
        return False
    for name, value in body.items():
        if name in _READ_METADATA:
            continue
        if name.startswith("enable") or name.startswith("permits"):
            if value is not False:
                return False
    return True


def _played_symbols(*groups: list[dict[str, object]] | None) -> set[str]:
    found: set[str] = set()
    for rows in groups:
        if not rows:
            continue
        for row in rows:
            symbol = row.get("symbol")
            if not isinstance(symbol, str):
                continue
            text = symbol.strip().upper()
            if text:
                found.add(text)
    return found


def _filter_played(
    rows: list[dict[str, object]] | None,
    played: set[str],
) -> list[dict[str, object]] | None:
    if rows is None:
        return None
    kept: list[dict[str, object]] = []
    for row in rows:
        symbol = row.get("symbol")
        if isinstance(symbol, str) and symbol.strip().upper() in played:
            kept.append(row)
    return kept


def _section_resting(
    rows: list[dict[str, object]] | None,
    source: str,
    settings: TraderSettings,
) -> bool:
    if not rows:
        return False
    return any(is_resting_entry(row, source, settings) for row in rows)


def _oldest_send(
    orders: TimedBody,
    algos: TimedBody,
    account: TimedBody,
    positions: TimedBody,
    configs: TimedBody,
    brackets: TimedBody | None,
) -> int:
    stamps = [orders.send_ms, algos.send_ms, account.send_ms, positions.send_ms, configs.send_ms]
    if brackets is not None:
        stamps.append(brackets.send_ms)
    return min(stamps)


def _quantities(document: Mapping[str, object]) -> dict[tuple[str, str], Decimal] | None:
    rows = document.get("positions")
    if not isinstance(rows, list):
        return None
    found: dict[tuple[str, str], Decimal] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        symbol = row.get("symbol")
        side = row.get("position_side")
        raw = row.get("qty")
        if not isinstance(symbol, str) or not isinstance(raw, str):
            return None
        side_text = side if isinstance(side, str) else ""
        try:
            qty = Decimal(raw)
        except InvalidOperation:
            return None
        found[(symbol, side_text)] = qty
    return found


def _grew(
    previous: Mapping[tuple[str, str], Decimal],
    current: Mapping[tuple[str, str], Decimal],
) -> bool:
    for key, qty in current.items():
        if qty > previous.get(key, Decimal(0)):
            return True
    return False
