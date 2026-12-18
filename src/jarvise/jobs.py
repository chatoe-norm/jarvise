"""Internal job HTTP API for n8n. Docker network only. Paper only. No order placement."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import parse_qs

from jarvise.charts import export_candle_graphs
from jarvise.digest_slot import evaluate_digest_slot
from jarvise.disk import disk_edge_alerted, disk_free
from jarvise.ops_watch import (
    digest_edge_alerted,
    digest_status,
    fetch_openrouter_credit,
    openrouter_edge_alerted,
)
from jarvise.rag import doctrine_snippets, publish_redis_status
from jarvise_analyze.engine import htf_timeframe
from jarvise_assist.execute import (
    assist_execute_mode,
    build_trade_client,
    run_exec_recovery,
)
from jarvise_assist.explore import execute_explore
from jarvise_assist.listen import start_listener_thread
from jarvise_assist.market_scan import configured_top_n, market_scan_enabled, run_market_scan
from jarvise_assist.quick_live.monitor import start_quick_monitor
from jarvise_assist.signals import run_assist_morning, run_assist_signals
from jarvise_assist.watch import run_assist_watch
from jarvise_assist.weekly import run_assist_weekly
from jarvise_ingest.db import (
    count_indicator_ready,
    count_market,
    ensure_paper_account,
    list_approvals,
    list_paper_positions,
    open_db,
    universe_as_of,
)
from jarvise_ingest.health import ingest_health
from jarvise_ingest.indicators import warm_from
from jarvise_notify import (
    notify_auto_decide,
    notify_digest_freshness,
    notify_disk_space,
    notify_ingest_health,
    notify_job_failure,
    notify_openrouter_credit,
    notify_pending_digest,
    notify_risk_halt,
)
from jarvise_notify.telegram import send_message
from jarvise_notify.weekly import WEEKLY_BUILD_FAILURE, build_weekly_report, notify_weekly_build_failure
from jarvise_obs.metrics import observe_job, render_prometheus, set_gauge
from jarvise_paper.auto_decide import run_auto_decide
from jarvise_paper.forward_h3 import REDIS_KEY as FORWARD_H3_REDIS_KEY
from jarvise_paper.forward_h3 import run_forward_h3_job
from jarvise_paper.risk_monitor import run_risk_monitor as paper_risk_monitor
from jarvise_paper.shadow_veto import digest_dir, run_shadow
from jarvise_risk import kill_switch_state
from jarvise_trade import live_risk_tick, live_trading_enabled, reconcile_live_orders
from jarvise_web.quick_watchdog import publish_guard_gauges, read_guard_health

logger = logging.getLogger(__name__)

# Subprocess wall-clock limits (seconds). A hung CLI must never wedge n8n or the health probe.
JOB_TIMEOUTS_S: dict[str, float] = {
    "ingest": 900.0,
    "paper_run": 300.0,
    "paper_expire": 120.0,
    "rag": 900.0,
    # Four GDELT queries, 8 s apart, with rate-limit backoff: a few minutes at worst.
    "news_reaction": 420.0,
    "shadow_veto": 300.0,
    "forward_h3": 300.0,
    "assist_signal": 300.0,
    "assist_explore": 90.0,
    "assist_scan": 240.0,
    "assist_morning": 180.0,
    "assist_watch": 300.0,
    "assist_weekly": 180.0,
    "weekly_report": 120.0,
    "hermes_firecrawl_monitor": 60.0,
}
# Single-flight lock TTLs (seconds): a crashed holder frees the lock automatically.
JOB_LOCK_TTL_S: dict[str, int] = {
    "ingest": 1200,
    "paper_run": 600,
    "paper_expire": 300,
    "rag": 1200,
    "news_reaction": 600,
    "paper_pending_digest": 120,
    "paper_auto_decide": 900,
    "live_reconcile": 300,
    "shadow_veto": 300,
    "forward_h3": 360,
    "assist_signal": 360,
    "assist_explore": 90,
    "assist_scan": 270,
    "assist_morning": 240,
    "assist_watch": 360,
    "assist_weekly": 240,
    "weekly_report": 180,
    "context_snapshot": 120,
    "hermes_firecrawl_monitor": 120,
}
TIMEOUT_EXIT_CODE = 124


def kill_switch_engaged() -> bool:
    """Fail closed: unset REDIS_URL, missing driver, or a connection error all count as engaged."""
    return bool(kill_switch_state(strict=True)["engaged"])


def _skipped() -> dict[str, Any]:
    state = kill_switch_state(strict=True)
    if state["known"]:
        reason = "kill_switch engaged"
    else:
        reason = f"kill_switch unreadable: {state.get('error') or 'unknown'}"
    return {
        "ok": False,
        "skipped": True,
        "reason": reason,
        "kill_switch_known": bool(state["known"]),
        "paper_only": True,
        "at_ms": int(time.time() * 1000),
    }


def _fenv(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


def _publish_best_effort(key: str, payload: dict[str, Any]) -> None:
    try:
        publish_redis_status(key, payload)
    except Exception:  # noqa: BLE001 — Redis down must not turn a 409/payload into a dropped connection
        return


def job_timeout_s(job: str) -> float:
    return _fenv(f"JARVISE_JOB_TIMEOUT_{job.upper()}_S", JOB_TIMEOUTS_S.get(job, 600.0))


# Same start as the stored 4h series. Daily EMA200 stays NULL until this history exists.
HTF_BACKFILL_SINCE = "2021-01-01"


def ema200_warmup_bars() -> int:
    """First bar index where EMA200 is published (seed influence below the floor)."""
    return warm_from(199, 2 / 201)


def htf_needs_history_backfill(stats: list[tuple[int, int]], *, warmup_bars: int) -> bool:
    """True when any symbol is still short of the EMA200 warm-up.

    ``stats`` entries are ``(row_count, ema200_ready_count)``. An empty list means
    the series has not been stored yet.
    """
    if not stats:
        return True
    return any(ready < 1 and rows < warmup_bars for rows, ready in stats)


def ingest_timeframe_args(*, symbols: str, timeframe: str, backfill: bool) -> list[str]:
    """CLI args for one ingest timeframe. Only a short HTF series uses ``--since``."""
    cmd = [
        sys.executable,
        "-m",
        "jarvise",
        "ingest",
        "--symbol",
        symbols,
        "--timeframe",
        timeframe,
    ]
    if backfill:
        cmd.extend(["--since", HTF_BACKFILL_SINCE])
    else:
        cmd.extend(["--limit", "200"])
    cmd.append("--json")
    return cmd


def _analytics_db_path() -> Path:
    raw = (os.environ.get("JARVISE_DB") or "").strip()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[2] / "data" / "analytics" / "jarvise.db"


_QUICK_HEALTH_WARNED = False


def _quick_guard_health_body(now_ms: int) -> dict[str, Any]:
    """Coarse guard fields. A read failure leaves the probe at 200.

    The warning is once per failure streak. ``read_guard_health`` keeps the
    database wait inside one second and usually returns the fallback itself.
    """
    global _QUICK_HEALTH_WARNED
    body: dict[str, Any] = {
        "ok": True,
        "paper_only": True,
        "quick_guard_ok": False,
        "quick_guard_last_ok_age_s": None,
    }
    try:
        snap = read_guard_health(_analytics_db_path(), now_ms)
    except Exception as exc:
        if not _QUICK_HEALTH_WARNED:
            logger.warning("quick guard health failed: %s", type(exc).__name__)
            _QUICK_HEALTH_WARNED = True
        return body
    _QUICK_HEALTH_WARNED = False
    body["quick_guard_ok"] = snap.ok
    body["quick_guard_last_ok_age_s"] = snap.last_ok_age_s
    return body


def htf_symbol_stats(symbols: str, timeframe: str) -> list[tuple[int, int]]:
    """``(rows, ema200_ready)`` per symbol. Missing database counts as no stored bars."""
    path = _analytics_db_path()
    if not path.is_file():
        return []
    conn = open_db(path)
    try:
        stats: list[tuple[int, int]] = []
        for raw in symbols.split(","):
            sym = raw.strip().upper()
            if not sym:
                continue
            stats.append(
                (
                    count_market(conn, sym, timeframe),
                    count_indicator_ready(conn, sym, timeframe, column="ema_200"),
                )
            )
        return stats
    finally:
        conn.close()


class _TimedOut:
    """Stand-in for CompletedProcess when the subprocess hit its wall-clock limit."""

    returncode = TIMEOUT_EXIT_CODE

    def __init__(self, job: str, timeout_s: float, partial_stdout: str, partial_stderr: str) -> None:
        self.stdout = partial_stdout
        self.stderr = f"timeout after {timeout_s:.0f}s running {job}\n{partial_stderr}".strip()
        self.job = job
        self.timeout_s = timeout_s


def _run_cmd(job: str, cmd: list[str]) -> Any:
    """subprocess.run with a hard timeout; on timeout alert the owner and return a failure shape."""
    timeout_s = job_timeout_s(job)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        notify_job_failure(job, f"timeout after {timeout_s:.0f}s")
        return _TimedOut(job, timeout_s, out, err)


_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_LOCAL_LOCKS_GUARD = threading.Lock()


def _local_lock(job: str) -> threading.Lock:
    with _LOCAL_LOCKS_GUARD:
        lock = _LOCAL_LOCKS.get(job)
        if lock is None:
            lock = threading.Lock()
            _LOCAL_LOCKS[job] = lock
        return lock


_RELEASE_IF_OWNER = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""


@contextlib.contextmanager
def single_flight(job: str) -> Iterator[bool]:
    """Yield True when this process holds the job lock, False when another run is active.

    Redis ``SET jarvise:lock:<job> <token> NX EX <ttl>`` coordinates across processes
    (jobs container, manual CLI, worker). When Redis is unavailable, fall back to an
    in-process lock so a single jobs process still never overlaps itself.
    """
    ttl = JOB_LOCK_TTL_S.get(job, 600)
    key = f"jarvise:lock:{job}"
    token = secrets.token_hex(8)
    redis_url = os.environ.get("REDIS_URL")
    client = None
    if redis_url:
        try:
            import redis

            client = redis.Redis.from_url(
                redis_url, decode_responses=True, socket_connect_timeout=3, socket_timeout=3
            )
            acquired = bool(client.set(key, token, nx=True, ex=ttl))
        except Exception:  # noqa: BLE001 — Redis down → local fallback below
            client = None
    if client is None:
        local = _local_lock(job)
        acquired = local.acquire(blocking=False)
        try:
            yield acquired
        finally:
            if acquired:
                local.release()
        return
    try:
        yield acquired
    finally:
        if acquired:
            try:
                client.eval(_RELEASE_IF_OWNER, 1, key, token)
            except Exception:  # noqa: BLE001 — TTL will free it
                pass


def _running(job: str) -> dict[str, Any]:
    return {
        "ok": False,
        "skipped": True,
        "reason": f"{job}_running",
        "paper_only": True,
        "at_ms": int(time.time() * 1000),
    }


def _finish_cli_payload(job: str, proc: Any, key: str) -> tuple[int, dict[str, Any]]:
    payload = _parse_stdout(proc)
    payload["paper_only"] = True
    payload["exit_code"] = proc.returncode
    if proc.returncode == TIMEOUT_EXIT_CODE:
        payload["ok"] = False
        payload["error"] = f"timeout after {job_timeout_s(job):.0f}s"
    _publish_best_effort(key, payload)
    return proc.returncode, payload


def _export_ingest_charts(symbols: str, timeframes: list[str]) -> dict[str, Any]:
    """Draw stored candles after ingest. A write failure does not change the ingest exit code."""
    names = [part.strip().upper() for part in symbols.split(",") if part.strip()]
    try:
        return export_candle_graphs(_analytics_db_path(), names, timeframes)
    except Exception as exc:
        return {"ok": False, "error": type(exc).__name__, "detail": str(exc)}


def resolve_active_ingest_symbols() -> str:
    env_raw = os.environ.get("JARVISE_INGEST_SYMBOLS") or "BTCUSDT,ETHUSDT"
    env_syms = [s.strip().upper() for s in env_raw.split(",") if s.strip()]
    db_syms: list[str] = []
    path = _analytics_db_path()
    universe_id = os.environ.get("JARVISE_PAPER_UNIVERSE") or "paper_core"
    if path.exists():
        try:
            conn = open_db(path)
            try:
                now_ms = int(time.time() * 1000)
                db_syms = universe_as_of(conn, universe_id, now_ms)
            finally:
                conn.close()
        except Exception:
            pass
    combined = list(env_syms)
    for s in db_syms:
        if s not in combined:
            combined.append(s)
    if not combined:
        combined = ["BTCUSDT", "ETHUSDT"]
    return ",".join(combined)


def run_ingest() -> tuple[int, dict[str, Any]]:
    if kill_switch_engaged():
        payload = _skipped()
        _publish_best_effort("jarvise:ingest:last", payload)
        return 3, payload
    with single_flight("ingest") as acquired:
        if not acquired:
            return 3, _running("ingest")
        symbols = resolve_active_ingest_symbols()
        paper_tf = os.environ.get("JARVISE_PAPER_TIMEFRAME") or "4h"
        # 1h microstructure + paper TF + 1d HTF for analyzer MTF confirm (T2.3).
        timeframes = ["1h"]
        if paper_tf not in timeframes:
            timeframes.append(paper_tf)
        htf = htf_timeframe()
        if htf not in timeframes:
            timeframes.append(htf)

        by_tf: dict[str, Any] = {}
        exit_code = 0
        timed_out = False
        warmup = ema200_warmup_bars()
        for tf in timeframes:
            backfill = tf == htf and htf_needs_history_backfill(
                htf_symbol_stats(symbols, tf),
                warmup_bars=warmup,
            )
            cmd = ingest_timeframe_args(symbols=symbols, timeframe=tf, backfill=backfill)
            proc = _run_cmd("ingest", cmd)
            by_tf[tf] = _parse_stdout(proc)
            if proc.returncode != 0:
                exit_code = proc.returncode
            if proc.returncode == TIMEOUT_EXIT_CODE:
                timed_out = True

        payload = {
            "ok": exit_code == 0,
            "paper_only": True,
            "exit_code": exit_code,
            "timeframes": by_tf,
            "at_ms": int(time.time() * 1000),
        }
        if timed_out:
            payload["error"] = f"timeout after {job_timeout_s('ingest'):.0f}s"
        # Prefer primary 1h shape at top-level for older Pipeline readers when single-tf.
        if "1h" in by_tf and isinstance(by_tf["1h"], dict):
            for key in ("db", "market_technicals", "errors", "duration_s"):
                if key in by_tf["1h"]:
                    payload[key] = by_tf["1h"][key]
        payload["candle_graphs"] = _export_ingest_charts(symbols, timeframes)
        _publish_best_effort("jarvise:ingest:last", payload)
        return exit_code, payload


def run_rag_refresh() -> tuple[int, dict[str, Any]]:
    if kill_switch_engaged():
        payload = _skipped()
        _publish_best_effort("jarvise:rag:last", payload)
        return 3, payload
    with single_flight("rag") as acquired:
        if not acquired:
            return 3, _running("rag")
        cmd = [sys.executable, "-m", "jarvise", "rag", "refresh", "--output", "json"]
        proc = _run_cmd("rag", cmd)
        # CLI also publishes; mirror ingest so Redis stays JSON even if CLI publish is skipped.
        return _finish_cli_payload("rag", proc, "jarvise:rag:last")


def run_forward_h3() -> tuple[int, dict[str, Any]]:
    """Daily H3 forward replay on an isolated ledger copy. Never writes the live DB."""
    with single_flight("forward_h3") as acquired:
        if not acquired:
            return 3, _running("forward_h3")
        now = int(time.time() * 1000)
        try:
            payload = run_forward_h3_job(now_ms=now)
        except Exception as exc:  # noqa: BLE001 — publish failure instead of hanging the lock
            payload = {
                "ok": False,
                "paper_only": True,
                "error": f"{type(exc).__name__}: {exc}",
                "at_ms": now,
            }
        payload["at_ms"] = int(payload.get("at_ms") or now)
        _publish_best_effort(FORWARD_H3_REDIS_KEY, payload)
        return (0 if payload.get("ok") else 1), payload


def run_assist_explore_job() -> tuple[int, dict[str, Any]]:
    """Write explore candles and analysis. Sends nothing and places no orders."""
    with single_flight("assist_explore") as acquired:
        if not acquired:
            return 3, _running("assist_explore")
        now = int(time.time() * 1000)
        path = _analytics_db_path()
        if not path.exists():
            payload = {
                "ok": False,
                "error": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:assist_explore:last", payload)
            return 1, payload
        try:
            payload = execute_explore(main_path=path, now_ms_value=now)
        except Exception as exc:  # noqa: BLE001
            payload = {
                "ok": False,
                "paper_only": True,
                "error": f"{type(exc).__name__}: {exc}",
                "at_ms": now,
            }
        at_ms = payload.get("at_ms")
        payload["at_ms"] = int(at_ms) if isinstance(at_ms, (int, float)) else now
        _publish_best_effort("jarvise:assist_explore:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_assist_scan_job() -> tuple[int, dict[str, Any]]:
    """Refresh the isolated market cache when the owner enables scanning."""
    if not market_scan_enabled():
        return 0, {"ok": True, "status": "disabled"}
    with single_flight("assist_scan") as acquired:
        if not acquired:
            return 3, _running("assist_scan")
        try:
            payload = run_market_scan(
                _analytics_db_path(),
                top_n=configured_top_n(),
                now_ms=int(time.time() * 1000),
                budget_s=JOB_TIMEOUTS_S["assist_scan"] - 10.0,
            )
        except Exception:  # noqa: BLE001 — report local storage failures to the job caller
            logging.getLogger(__name__).exception("assist scan job failed")
            return 1, {"ok": False, "status": "failed"}
        return (0 if payload["ok"] else 1), payload


def run_assist_signal_job() -> tuple[int, dict[str, Any]]:
    """Read-only futures advice after paper-run. Never places orders."""
    with single_flight("assist_signal") as acquired:
        if not acquired:
            return 3, _running("assist_signal")
        now = int(time.time() * 1000)
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "error": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:assist_signal:last", payload)
            return 1, payload
        conn = open_db(path)
        try:
            payload = run_assist_signals(conn, now_ms_value=now)
        except Exception as exc:  # noqa: BLE001
            payload = {
                "ok": False,
                "paper_only": True,
                "error": f"{type(exc).__name__}: {exc}",
                "at_ms": now,
            }
        finally:
            conn.close()
        at_ms = payload.get("at_ms")
        payload["at_ms"] = int(at_ms) if isinstance(at_ms, (int, float)) else now
        _publish_best_effort("jarvise:assist_signal:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_assist_watch_job() -> tuple[int, dict[str, Any]]:
    """Futures position watch every 5 minutes.

    Watch advice stays read-only. Recovery may place ``-slr`` or the existing
    ``-cls`` only for an intent the owner already tapped — never a new entry.
    """
    with single_flight("assist_watch") as acquired:
        if not acquired:
            return 3, _running("assist_watch")
        now = int(time.time() * 1000)
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "error": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:assist_watch:last", payload)
            return 1, payload
        conn = open_db(path)
        try:
            payload = run_assist_watch(conn, now_ms_value=now)
        except Exception as exc:  # noqa: BLE001
            payload = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "paper_only": True,
                "at_ms": now,
            }
        try:
            now_recovery = int(time.time() * 1000)
            if assist_execute_mode() in {"testnet", "live"}:
                trade, _reason = build_trade_client()
                if trade is not None:
                    recovery = run_exec_recovery(conn, trade, now_recovery, send=send_message)
                    payload["exec_recovery"] = recovery
        except Exception as exc:  # noqa: BLE001
            logger.exception("assist exec recovery failed")
            payload["exec_recovery"] = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            conn.close()
        at_ms = payload.get("at_ms")
        payload["at_ms"] = int(at_ms) if isinstance(at_ms, (int, float)) else now
        _publish_best_effort("jarvise:assist_watch:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_assist_morning_job() -> tuple[int, dict[str, Any]]:
    """08:20 Bangkok batch (after the 08:00 paper-run): send or expire held overnight signals."""
    with single_flight("assist_morning") as acquired:
        if not acquired:
            return 3, _running("assist_morning")
        now = int(time.time() * 1000)
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "error": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:assist_morning:last", payload)
            return 1, payload
        conn = open_db(path)
        try:
            try:
                payload = run_assist_morning(conn, now_ms_value=now)
            except Exception as exc:  # noqa: BLE001
                payload = {
                    "ok": False,
                    "paper_only": True,
                    "error": f"{type(exc).__name__}: {exc}",
                    "at_ms": now,
                }
            try:
                from jarvise_assist.futures import build_futures_client
                from jarvise_assist.partner_audit import run_partner_audit_job

                payload["partner_audit"] = run_partner_audit_job(
                    conn,
                    client=build_futures_client(),
                    now_ms=now,
                    send=lambda text: send_message(text),
                    state_path=path.with_name("partner_audit_state.json"),
                )
            except Exception as exc:  # noqa: BLE001
                payload["partner_audit"] = {
                    "ok": False,
                    "status": "error",
                    "error": type(exc).__name__,
                }
        finally:
            conn.close()
        at_ms = payload.get("at_ms")
        payload["at_ms"] = int(at_ms) if isinstance(at_ms, (int, float)) else now
        _publish_best_effort("jarvise:assist_morning:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_assist_weekly_job() -> tuple[int, dict[str, Any]]:
    """Monday 08:30 Bangkok assist weekly summary. Never places orders."""
    with single_flight("assist_weekly") as acquired:
        if not acquired:
            return 3, _running("assist_weekly")
        now = int(time.time() * 1000)
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "error": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:assist_weekly:last", payload)
            return 1, payload
        conn = open_db(path)
        try:
            payload = run_assist_weekly(conn, now_ms_value=now)
        except Exception as exc:  # noqa: BLE001
            payload = {
                "ok": False,
                "paper_only": True,
                "error": f"{type(exc).__name__}: {exc}",
                "at_ms": now,
            }
        finally:
            conn.close()
        at_ms = payload.get("at_ms")
        payload["at_ms"] = int(at_ms) if isinstance(at_ms, (int, float)) else now
        _publish_best_effort("jarvise:assist_weekly:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_shadow_veto() -> tuple[int, dict[str, Any]]:
    """Update the counterfactual track and request on-time verdicts. Does not fill or approve."""
    if kill_switch_engaged():
        payload = _skipped()
        _publish_best_effort("jarvise:shadow_veto:last", payload)
        return 3, payload
    with single_flight("shadow_veto") as acquired:
        if not acquired:
            return 3, _running("shadow_veto")
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        now = int(time.time() * 1000)
        if not path.exists():
            payload = {
                "ok": False,
                "skipped": True,
                "reason": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort("jarvise:shadow_veto:last", payload)
            return 1, payload
        conn = open_db(path)
        try:
            payload = run_shadow(
                conn,
                now_ms=now,
                directory=digest_dir(),
                kill_switch_check=kill_switch_engaged,
            )
        except Exception as exc:  # noqa: BLE001 — publish the failure instead of hanging the lock
            payload = {"ok": False, "paper_only": True, "error": f"{type(exc).__name__}: {exc}", "at_ms": now}
        finally:
            conn.close()
        payload["at_ms"] = now
        _publish_best_effort("jarvise:shadow_veto:last", payload)
        if payload.get("skipped"):
            return 3, payload
        return (0 if payload.get("ok") else 1), payload


def run_news_reaction() -> tuple[int, dict[str, Any]]:
    """Refresh the Home news context (GDELT watchlist + Hermes digests).

    Research only: reads headlines and stored daily candles, writes the report beside the
    analytics DB. It never touches approvals, the ledger or doctrine, so it runs even while
    the kill switch is engaged.
    """
    with single_flight("news_reaction") as acquired:
        if not acquired:
            return 3, _running("news_reaction")
        cmd = [sys.executable, "-m", "jarvise", "context", "news-reaction", "--output", "json"]
        proc = _run_cmd("news_reaction", cmd)
        return _finish_cli_payload("news_reaction", proc, "jarvise:news:last")


def run_paper_run() -> tuple[int, dict[str, Any]]:
    if kill_switch_engaged():
        payload = _skipped()
        _publish_best_effort("jarvise:paper:last", payload)
        return 3, payload
    with single_flight("paper_run") as acquired:
        if not acquired:
            return 3, _running("paper_run")
        universe = os.environ.get("JARVISE_PAPER_UNIVERSE") or "paper_core"
        timeframe = os.environ.get("JARVISE_PAPER_TIMEFRAME") or "4h"
        cmd = [
            sys.executable,
            "-m",
            "jarvise",
            "paper",
            "run",
            "--universe",
            universe,
            "--timeframe",
            timeframe,
            "--json",
        ]
        proc = _run_cmd("paper_run", cmd)
        return _finish_cli_payload("paper_run", proc, "jarvise:paper:last")


def run_paper_expire() -> tuple[int, dict[str, Any]]:
    if kill_switch_engaged():
        payload = _skipped()
        _publish_best_effort("jarvise:paper:expire:last", payload)
        return 3, payload
    with single_flight("paper_expire") as acquired:
        if not acquired:
            return 3, _running("paper_expire")
        cmd = [sys.executable, "-m", "jarvise", "paper", "expire", "--json"]
        proc = _run_cmd("paper_expire", cmd)
        return _finish_cli_payload("paper_expire", proc, "jarvise:paper:expire:last")


def run_paper_pending_digest() -> tuple[int, dict[str, Any]]:
    """Hourly soft-fail Telegram digest of pending approvals. Never blocks on kill-switch."""
    with single_flight("paper_pending_digest") as acquired:
        if not acquired:
            return 3, _running("paper_pending_digest")
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": True,
                "sent": False,
                "reason": "no_database",
                "count": 0,
                "paper_only": True,
            }
            _publish_best_effort("jarvise:paper:digest:last", payload)
            return 0, payload
        conn = open_db(path)
        try:
            rows = list_approvals(conn, status="pending", limit=100)
            open_symbols = {str(pos.get("symbol") or "").upper() for pos in list_paper_positions(conn)}
        finally:
            conn.close()
        result = notify_pending_digest(rows, open_symbols=open_symbols)
        payload = {**result, "paper_only": True}
        _publish_best_effort("jarvise:paper:digest:last", payload)
        return 0, payload


def run_ingest_health() -> tuple[int, dict[str, Any]]:
    """Read-only warm-up/freshness check; alert only. Never triggers ingest, ignores kill-switch."""
    raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
    path = Path(raw)
    timeframe = os.environ.get("JARVISE_PAPER_TIMEFRAME") or "4h"
    symbols = [s for s in resolve_active_ingest_symbols().split(",") if s.strip()]
    max_age = _fenv("JARVISE_INGEST_HEALTH_MAX_AGE_MIN", 60.0)
    disk = disk_free(path)
    disk_alert: str | None = None
    digest = digest_status(digest_dir())
    credit = fetch_openrouter_credit(os.environ.get("OPENROUTER_API_KEY") or "")
    digest_alert: str | None = None
    openrouter_alert: str | None = None
    if not path.exists():
        payload: dict[str, Any] = {
            "ok": False,
            "timeframe": timeframe,
            "symbols": {},
            "alerts": [f"database missing: {path}"],
            "at_ms": int(time.time() * 1000),
            "paper_only": True,
        }
    else:
        conn = open_db(path)
        try:
            payload = ingest_health(conn, symbols, timeframe, max_age_min=max_age)
            ensure_paper_account(conn)
            if disk.get("disk_error"):
                payload["disk_error"] = disk["disk_error"]
            else:
                edge = disk_edge_alerted(conn, bool(disk.get("disk_low")))
                if edge == "low":
                    if notify_disk_space(
                        low=True,
                        free_pct=disk.get("disk_free_pct"),
                        free_bytes=disk.get("disk_free_bytes"),
                    ):
                        disk_alert = "low"
                elif edge == "ok":
                    if notify_disk_space(
                        low=False,
                        free_pct=disk.get("disk_free_pct"),
                        free_bytes=disk.get("disk_free_bytes"),
                    ):
                        disk_alert = "ok"
            digest_edge = digest_edge_alerted(conn, bool(digest["digest_stale"]))
            if digest_edge == "stale":
                if notify_digest_freshness(
                    stale=True,
                    hours=digest.get("digest_age_h"),
                    filename=digest.get("digest_newest"),
                ):
                    digest_alert = "stale"
            elif digest_edge == "ok":
                if notify_digest_freshness(
                    stale=False,
                    hours=digest.get("digest_age_h"),
                    filename=digest.get("digest_newest"),
                ):
                    digest_alert = "ok"
            credit_edge = openrouter_edge_alerted(
                conn,
                low=bool(credit["openrouter_low"]),
                error=credit.get("openrouter_error"),
                remaining=credit.get("openrouter_remaining"),
            )
            if credit_edge == "low":
                if notify_openrouter_credit(kind="low", remaining=credit.get("openrouter_remaining")):
                    openrouter_alert = "low"
            elif credit_edge == "error":
                if notify_openrouter_credit(kind="error", status=str(credit.get("openrouter_error") or "")):
                    openrouter_alert = "error"
            elif credit_edge == "ok":
                if notify_openrouter_credit(kind="ok", remaining=credit.get("openrouter_remaining")):
                    openrouter_alert = "ok"
        finally:
            conn.close()
    payload["disk_free_bytes"] = disk.get("disk_free_bytes")
    payload["disk_total_bytes"] = disk.get("disk_total_bytes")
    payload["disk_free_pct"] = disk.get("disk_free_pct")
    payload["disk_low"] = bool(disk.get("disk_low"))
    if disk.get("disk_error"):
        payload["disk_error"] = disk["disk_error"]
    payload["disk_alert"] = disk_alert
    payload.update(digest)
    payload.update(credit)
    payload["digest_alert"] = digest_alert
    payload["openrouter_alert"] = openrouter_alert
    payload["telegram_sent"] = notify_ingest_health(payload)
    _publish_best_effort("jarvise:ingest:health", payload)
    return 0, payload


def run_digest_slot_check() -> tuple[int, dict[str, Any]]:
    """Missed Hermes digest check plus one Redis claim. Ignores the kill switch.

    Same posture as ingest health: this does not ingest, enqueue, or place orders,
    and a missed digest should still be visible while the switch is engaged.
    HTTP 200 carries ``fire: false`` when the check refuses, including when Redis
    is down, so n8n can branch on the body instead of treating fail-closed as an error.
    """
    return 0, evaluate_digest_slot()


def run_paper_auto_decide() -> tuple[int, dict[str, Any]]:
    """Second-layer Claude review of pending paper candidates. Paper only; flag default off.

    Single-flight: a second trigger while a run is in progress is refused (409) and does not
    touch Redis. Any crash inside the run still publishes a payload and alerts the owner.
    """
    key = "jarvise:paper_auto:last"
    now = int(time.time() * 1000)
    with single_flight("paper_auto_decide") as acquired:
        if not acquired:
            return 3, {
                "ok": False,
                "skipped": True,
                "reason": "auto_decide_running",
                "paper_only": True,
                "at_ms": now,
            }
        unreadable = False
        try:
            engaged = kill_switch_engaged()
        except Exception:  # noqa: BLE001 — cannot read the switch → fail closed
            engaged = True
            unreadable = True
        if engaged:
            payload = {**_skipped(), "reason": "kill_switch unreadable"} if unreadable else _skipped()
            _publish_best_effort(key, payload)
            return 3, payload
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "skipped": True,
                "reason": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort(key, payload)
            return 1, payload
        conn = open_db(path)
        try:
            payload = run_auto_decide(conn, kill_switch_check=kill_switch_engaged)
        except Exception as exc:  # noqa: BLE001 — never leave Redis/Telegram silent on a crashed run
            payload = {"ok": False, "paper_only": True, "error": f"{type(exc).__name__}: {exc}", "at_ms": now}
        finally:
            conn.close()
        payload["telegram_sent"] = notify_auto_decide(payload)
        _publish_best_effort(key, payload)
        if payload.get("skipped") and payload.get("reason") == "live_trading_enabled":
            return 3, payload
        return (0 if payload.get("ok") else 1), payload


def run_live_reconcile() -> tuple[int, dict[str, Any]]:
    """Read-only venue reconciliation of open live orders. Runs regardless of kill-switch
    (it places nothing) and is a no-op when live has never been enabled."""
    key = "jarvise:live:reconcile:last"
    now = int(time.time() * 1000)
    with single_flight("live_reconcile") as acquired:
        if not acquired:
            return 3, _running("live_reconcile")
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": True,
                "skipped": True,
                "reason": "no_database",
                "open": 0,
                "read_only": True,
                "at_ms": now,
            }
            _publish_best_effort(key, payload)
            return 0, payload
        conn = open_db(path)
        try:
            payload = reconcile_live_orders(conn, now_ms=now)
        except Exception as exc:  # noqa: BLE001
            payload = {"ok": False, "read_only": True, "error": f"{type(exc).__name__}: {exc}", "at_ms": now}
        finally:
            conn.close()
        _publish_best_effort(key, payload)
        return (0 if payload.get("ok") else 1), payload


def run_risk_monitor() -> tuple[int, dict[str, Any]]:
    """MTM + stop exits + daily halt. Runs even when kill-switch is engaged (stops reduce risk).

    With live trading on, also reconciles live orders, halts on the live day-loss cap, and
    flattens live spot positions while the kill-switch is engaged — even if the paper pass failed.
    """
    key = "jarvise:risk_monitor:last"
    now = int(time.time() * 1000)
    with single_flight("risk_monitor") as acquired:
        if not acquired:
            return 3, _running("risk_monitor")
        raw = os.environ.get("JARVISE_DB") or "data/analytics/jarvise.db"
        path = Path(raw)
        if not path.exists():
            payload = {
                "ok": False,
                "skipped": True,
                "reason": "no_database",
                "paper_only": True,
                "at_ms": now,
            }
            _publish_best_effort(key, payload)
            return 1, payload
        was_engaged = False
        try:
            was_engaged = kill_switch_engaged()
        except Exception:  # noqa: BLE001 — an unreadable switch already fail-closes
            was_engaged = True
        conn = open_db(path)
        try:
            try:
                payload = paper_risk_monitor(conn, now_ms=now)
            except Exception as exc:  # noqa: BLE001
                payload = {
                    "ok": False,
                    "paper_only": True,
                    "error": f"{type(exc).__name__}: {exc}",
                    "at_ms": now,
                }
            if live_trading_enabled():
                try:
                    live = live_risk_tick(conn, now_ms=now)
                except Exception as exc:  # noqa: BLE001
                    live = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    notify_job_failure("risk_monitor (live flatten)", str(live["error"]))
                payload = {
                    **payload,
                    "ok": bool(payload.get("ok")) and bool(live.get("ok")),
                    "paper_only": False,
                    "live": live,
                }
        finally:
            conn.close()
        if payload.get("halted") and not was_engaged:
            notify_risk_halt(str(payload.get("halt_reason") or "halt"))
        _publish_best_effort(key, payload)
        return (0 if payload.get("ok") else 1), payload


def run_weekly_report() -> tuple[int, dict[str, Any]]:
    """Read-only owner report. Still sends when the kill switch is on."""
    with single_flight("weekly_report") as acquired:
        if not acquired:
            return 3, _running("weekly_report")
        try:
            payload = build_weekly_report(send=True)
        except Exception as exc:  # noqa: BLE001
            sent = notify_weekly_build_failure()
            payload = {
                "ok": False,
                "paper_only": True,
                "text": WEEKLY_BUILD_FAILURE,
                "telegram_sent": sent["telegram_sent"],
                "telegram_error": sent["telegram_error"],
                "error": f"{type(exc).__name__}: {exc}",
            }
        _publish_best_effort("jarvise:weekly_report:last", payload)
        return (0 if payload.get("ok") else 1), payload


def run_context_snapshot() -> tuple[int, dict[str, Any]]:
    """Copy allowlisted tables into the Hermes context snapshot. The ledger stays read-only."""
    from jarvise.context_snapshot import write_context_snapshot

    with single_flight("context_snapshot") as acquired:
        if not acquired:
            return 3, _running("context_snapshot")
        payload = write_context_snapshot()
        # Same exit code as single_flight overlap: the jobs HTTP handler maps 3 to 409.
        if payload.get("error") == "snapshot_busy":
            return 3, payload
        return (0 if payload.get("ok") else 1), payload


def run_hermes_external_fetch() -> tuple[int, dict[str, Any]]:
    """Refresh Hermes external context sqlite (session clock + optional macro demos)."""
    from jarvise.hermes_external.fetch import run_hermes_external_fetch_body

    with single_flight("hermes_external_fetch") as acquired:
        if not acquired:
            return 3, _running("hermes_external_fetch")
        payload = run_hermes_external_fetch_body()
        return (0 if payload.get("ok") else 1), payload


def run_hermes_firecrawl_monitor() -> tuple[int, dict[str, Any]]:
    """Monthly Firecrawl budget check for Hermes. Missing API key is a no-op."""
    from jarvise.hermes.firecrawl_monitor import run_hermes_firecrawl_monitor_body

    with single_flight("hermes_firecrawl_monitor") as acquired:
        if not acquired:
            return 3, _running("hermes_firecrawl_monitor")
        payload = run_hermes_firecrawl_monitor_body()
        return (0 if payload.get("ok") else 1), payload


def run_doctrine_search(query: str, limit: int) -> dict[str, Any]:
    """GET-only doctrine lookup for web cards and the auto-decide brief."""
    hits = doctrine_snippets(query, limit=limit)
    return {"ok": True, "query": query, "hits": hits, "paper_only": True}


def _parse_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    text = (proc.stdout or "").strip()
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {
        "ok": proc.returncode == 0,
        "stdout": text[-2000:],
        "stderr": (proc.stderr or "")[-2000:],
    }


def reviewer_auth_failure(token: str, header: str) -> str | None:
    """Reviewer routes fail closed when the jobs token is unset.

    Other jobs routes still allow an empty token. This function is the check
    those three routes call after that older allow-if-unset path.
    """
    if token == "":
        return "jobs_token_unset"
    try:
        if secrets.compare_digest(header, token):
            return None
    except (TypeError, ValueError):
        return "unauthorized"
    return "unauthorized"


def run_hermes_review_prepare() -> tuple[int, dict[str, Any]]:
    """Claim the next sent Main card. Enabled 0 is a no-op."""
    from jarvise_review.job import prepare_review
    from jarvise_review.settings_view import load_reviewer_settings

    conn = open_db(_analytics_db_path())
    try:
        review = prepare_review(
            conn,
            now_ms=int(time.time() * 1000),
            settings=load_reviewer_settings(),
        )
    finally:
        conn.close()
    if review is None:
        return 0, {"ok": True, "review": None}
    return 0, {"ok": True, "review": review}


def run_hermes_review_release(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """/review did not return 200. Only 429 busy refunds; anything else is spent (N1)."""
    from jarvise_review.job import release_unstarted
    from jarvise_review.settings_view import load_reviewer_settings

    if body.get("_rejected"):
        return 0, {
            "ok": False,
            "rejected": True,
            "reason": body.get("reason") or "bad_body",
            "sent": False,
        }
    conn = open_db(_analytics_db_path())
    try:
        result = release_unstarted(
            conn,
            body,
            now_ms=int(time.time() * 1000),
            settings=load_reviewer_settings(),
        )
    finally:
        conn.close()
    return 0, result


def run_hermes_review_finish(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """Settle one claim from the stored bundle. A rejected body sends nothing."""
    from jarvise_review.job import finish_review
    from jarvise_review.settings_view import load_reviewer_settings

    if body.get("_rejected"):
        return 0, {
            "ok": False,
            "rejected": True,
            "reason": body.get("reason") or "bad_body",
            "sent": False,
        }
    conn = open_db(_analytics_db_path())
    try:
        result = finish_review(
            conn,
            body,
            now_ms=int(time.time() * 1000),
            settings=load_reviewer_settings(),
        )
    finally:
        conn.close()
    return 0, result


ROUTES = {
    ("GET", "/healthz"): "health",
    ("GET", "/metrics"): "metrics",
    ("GET", "/doctrine"): "doctrine",
    ("POST", "/jobs/ingest"): "ingest",
    ("POST", "/jobs/rag-refresh"): "rag",
    ("POST", "/jobs/paper-run"): "paper_run",
    ("POST", "/jobs/paper-expire"): "paper_expire",
    ("POST", "/jobs/paper-pending-digest"): "paper_pending_digest",
    ("POST", "/jobs/ingest-health"): "ingest_health",
    ("POST", "/jobs/digest-slot-check"): "digest_slot_check",
    ("POST", "/jobs/paper-auto-decide"): "paper_auto_decide",
    ("POST", "/jobs/live-reconcile"): "live_reconcile",
    ("POST", "/jobs/risk-monitor"): "risk_monitor",
    ("POST", "/jobs/news-reaction"): "news_reaction",
    ("POST", "/jobs/shadow-veto"): "shadow_veto",
    ("POST", "/jobs/forward-h3"): "forward_h3",
    ("POST", "/jobs/assist-explore"): "assist_explore",
    ("POST", "/jobs/assist-scan"): "assist_scan",
    ("POST", "/jobs/assist-signal"): "assist_signal",
    ("POST", "/jobs/assist-morning"): "assist_morning",
    ("POST", "/jobs/assist-watch"): "assist_watch",
    ("POST", "/jobs/assist-weekly"): "assist_weekly",
    ("POST", "/jobs/weekly-report"): "weekly_report",
    ("POST", "/jobs/context-snapshot"): "context_snapshot",
    ("POST", "/jobs/hermes-firecrawl-monitor"): "hermes_firecrawl_monitor",
    ("POST", "/jobs/hermes-external-fetch"): "hermes_external_fetch",
    # Item 5: the reviewer contract is versioned in the path. An n8n workflow
    # or a jobs build from before contract 2 gets 404 or 410 and changes
    # nothing, so a partial deploy fails closed (the claim expires, spent).
    ("POST", "/jobs/hermes-review/v2/prepare"): "hermes_review_prepare",
    ("POST", "/jobs/hermes-review/v2/finish"): "hermes_review_finish",
    ("POST", "/jobs/hermes-review/v2/release"): "hermes_review_release",
    ("POST", "/jobs/hermes-review/prepare"): "hermes_review_legacy",
    ("POST", "/jobs/hermes-review/finish"): "hermes_review_legacy",
    ("POST", "/jobs/hermes-review/release"): "hermes_review_legacy",
}


class JobHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch()

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _authorized(self) -> bool:
        token = os.environ.get("JARVISE_JOBS_TOKEN") or ""
        if not token:
            return True
        got = self.headers.get("X-Jarvise-Token") or ""
        try:
            return secrets.compare_digest(got, token)
        except (TypeError, ValueError):
            return False

    def _dispatch(self) -> None:
        path = self.path.split("?", 1)[0]
        action = ROUTES.get((self.command, path))
        # Compose probes GET /healthz with no header. The jobs token still gates
        # metrics, doctrine, and every POST.
        if action != "health" and not self._authorized():
            self._send(401, {"ok": False, "error": "unauthorized"})
            return
        if action == "health":
            now_ms = int(time.time() * 1000)
            self._send(200, _quick_guard_health_body(now_ms))
            return
        if action == "metrics":
            ks = kill_switch_state(strict=False)
            set_gauge("jarvise_kill_switch", 1.0 if ks.get("engaged") else 0.0)
            try:
                publish_guard_gauges(_analytics_db_path())
            except Exception as exc:
                logger.warning("quick guard metrics failed: %s", type(exc).__name__)
            metrics_body = render_prometheus()
            self._send_text(200, metrics_body)
            return
        if action == "doctrine":
            params = parse_qs(self.path.partition("?")[2])
            query = (params.get("q") or [""])[0]
            try:
                limit = int((params.get("limit") or ["3"])[0])
            except ValueError:
                limit = 3
            self._send(200, run_doctrine_search(query, limit))
            return
        if action == "hermes_review_legacy":
            from jarvise_intel.review_settings import REVIEW_CONTRACT

            self._send(410, {"ok": False, "error": "contract", "contract": REVIEW_CONTRACT, "sent": False})
            return
        if action in {"hermes_review_prepare", "hermes_review_finish", "hermes_review_release"}:
            failure = reviewer_auth_failure(
                os.environ.get("JARVISE_JOBS_TOKEN") or "",
                self.headers.get("X-Jarvise-Token") or "",
            )
            if failure == "jobs_token_unset":
                self._send(503, {"ok": False, "error": "jobs_token_unset", "sent": False})
                return
            if failure is not None:
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            started = time.monotonic()
            if action == "hermes_review_prepare":
                code, payload = run_hermes_review_prepare()
            elif action == "hermes_review_release":
                code, payload = run_hermes_review_release(self._read_review_body())
            else:
                code, payload = run_hermes_review_finish(self._read_review_body())
            observe_job(action, ok=(code == 0), duration_s=time.monotonic() - started)
            self._send(200 if code == 0 else 500, payload)
            return
        runners = {
            "ingest": run_ingest,
            "rag": run_rag_refresh,
            "paper_run": run_paper_run,
            "paper_expire": run_paper_expire,
            "paper_pending_digest": run_paper_pending_digest,
            "ingest_health": run_ingest_health,
            "digest_slot_check": run_digest_slot_check,
            "paper_auto_decide": run_paper_auto_decide,
            "live_reconcile": run_live_reconcile,
            "risk_monitor": run_risk_monitor,
            "news_reaction": run_news_reaction,
            "shadow_veto": run_shadow_veto,
            "forward_h3": run_forward_h3,
            "assist_explore": run_assist_explore_job,
            "assist_scan": run_assist_scan_job,
            "assist_signal": run_assist_signal_job,
            "assist_morning": run_assist_morning_job,
            "assist_watch": run_assist_watch_job,
            "assist_weekly": run_assist_weekly_job,
            "weekly_report": run_weekly_report,
            "context_snapshot": run_context_snapshot,
            "hermes_firecrawl_monitor": run_hermes_firecrawl_monitor,
            "hermes_external_fetch": run_hermes_external_fetch,
        }
        runner = runners.get(action or "")
        if runner is None or action is None:
            self._send(404, {"ok": False, "error": "not found"})
            return
        started = time.monotonic()
        code, payload = runner()
        observe_job(action, ok=(code == 0), duration_s=time.monotonic() - started)
        if action == "ingest_health":
            self._send(200 if code == 0 else 500, payload)
        else:
            self._send(200 if code == 0 else 409 if code == 3 else 500, payload)

    def _send(self, status: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_review_body(self) -> dict[str, Any]:
        from jarvise_review.settings_view import load_reviewer_settings, review_int

        cap = review_int(load_reviewer_settings(), "REVIEWER_JOBS_MAX_BODY_BYTES")
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except (TypeError, ValueError):
            return {"_rejected": True, "reason": "bad_body"}
        if length < 0 or length > cap:
            return {"_rejected": True, "reason": "body_too_large"}
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            return {"_rejected": True, "reason": "bad_body"}
        if not isinstance(payload, dict):
            return {"_rejected": True, "reason": "bad_body"}
        return payload

    def _send_text(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve(host: str = "0.0.0.0", port: int = 8090) -> None:
    ThreadingHTTPServer((host, port), JobHandler).serve_forever()


def configure_process_logging(*, stream: TextIO | None = None) -> None:
    """Send jarvise_assist INFO+ to stdout so docker compose logs jobs shows execute/listener."""
    log = logging.getLogger("jarvise_assist")
    if any(isinstance(h, logging.StreamHandler) for h in log.handlers):
        return
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def main() -> None:
    configure_process_logging()
    # Daemon thread: long-poll Telegram inside jobs (single SQLite writer process).
    start_listener_thread()
    start_quick_monitor()
    port = int(os.environ.get("JOBS_PORT", "8090"))
    serve(port=port)


if __name__ == "__main__":
    main()
