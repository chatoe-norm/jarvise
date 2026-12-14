#!/usr/bin/env python3
"""Bangkok no-deploy windows and the admitted span (stdlib only).

Windows use ICT wall time (UTC+7, fixed; no DST), inclusive of every second in
these minutes:
  morning batch  08:13:00-08:21:59, clear at 08:22:00
  scan slots     minutes :18-:26 of hours 00, 04, 08, 12, 16, 20, clear at :27:00
Hour 08 chains: 08:22 is still inside the 08:18-08:26 slot, so a wait that
starts at 08:13 runs until 08:27.

wait(need, ...) admits a span of NEED seconds: a window that starts before
now + NEED counts as active, so the whole span (stop grace, recreate,
readiness, the reserved recovery time) ends before the next window. It sleeps
until such a slot opens, refuses (WindowError) when the wait would exceed
max_wait seconds or end past a monotonic deadline, and returns the span end on
the monotonic clock. Elapsed time is always monotonic; wall time is read only
to place the windows. Callers cap every mutating command to that span end.

  deploy_window.py wait --need N [--max-wait S]
  deploy_window.py shim [--check-settings | --need N]   (deploy-window.sh)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable

ICT_OFFSET_S = 7 * 3600
DAY = 86400
MORNING = (8 * 3600 + 13 * 60, 8 * 3600 + 22 * 60)  # [start, end) seconds of the ICT day
SCAN_HOURS = (0, 4, 8, 12, 16, 20)
SCAN_MINUTES = (18 * 60, 27 * 60)  # [start, end) seconds of the scan hour
NEED_MAX_S = 7200
MAX_WAIT_DEFAULT_S = 1800
MAX_WAIT_MAX_S = 3600
POLL_S = 15


class WindowError(Exception):
    pass


def _day_intervals(day_start: int) -> list[tuple[int, int]]:
    """[start, end) epochs of every window of the ICT day that starts at day_start."""
    out = [(day_start + MORNING[0], day_start + MORNING[1])]
    for hour in SCAN_HOURS:
        base = day_start + hour * 3600
        out.append((base + SCAN_MINUTES[0], base + SCAN_MINUTES[1]))
    return out


def _intervals_near(epoch: int) -> list[tuple[int, int]]:
    local = epoch + ICT_OFFSET_S
    day_start = local - local % DAY - ICT_OFFSET_S
    out: list[tuple[int, int]] = []
    for d in (-1, 0, 1, 2):
        out.extend(_day_intervals(day_start + d * DAY))
    return out


def next_clear(epoch: float, need: float) -> int:
    """The first epoch >= EPOCH whose span [t, t + need) touches no window."""
    t = int(epoch)
    span = max(1, int(need) + (0 if float(need).is_integer() else 1))
    for _ in range(64):
        hit = [end for start, end in _intervals_near(t) if start < t + span and end > t]
        if not hit:
            return t
        t = max(hit)
    raise WindowError("no clear slot found")  # unreachable with the fixed table


def is_blackout(epoch: float) -> bool:
    return next_clear(epoch, 1) != int(epoch)


def wait(
    need: float,
    *,
    max_wait: float = MAX_WAIT_DEFAULT_S,
    deadline: float | None = None,
    clock: Callable[[], float] = time.time,
    mono: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True),
    poll: float = POLL_S,
) -> float:
    """Sleep until a span of NEED seconds is clear; return its end (monotonic)."""
    if need <= 0 or need > NEED_MAX_S:
        raise WindowError(f"need must be 1..{NEED_MAX_S} seconds")
    started = mono()
    while True:
        now = clock()
        clear = next_clear(now, need)
        gap = max(0.0, clear - now) if clear > int(now) else 0.0
        if gap == 0.0:
            end = mono() + need
            if deadline is not None and end > deadline:
                raise WindowError(f"the {int(need)}s span would end past the run deadline")
            return end
        if mono() - started + gap > max_wait:
            raise WindowError(
                f"waiting {int(gap)}s for a clear {int(need)}s slot exceeds the {int(max_wait)}s limit"
            )
        if deadline is not None and mono() + gap + need > deadline:
            raise WindowError(f"waiting {int(gap)}s for a clear {int(need)}s slot passes the run deadline")
        log(f"::notice::no-deploy window (ICT): waiting {int(gap)}s for a clear {int(need)}s slot")
        sleep(min(gap, poll))


def _shim(argv: list[str]) -> int:
    """deploy-window.sh compatibility (the launcher of the first rollout calls it)."""
    if argv not in ([], ["--check-settings"]) and not (len(argv) == 2 and argv[0] == "--need"):
        print("usage: deploy-window.sh [--check-settings | --need SECONDS]", file=sys.stderr)
        return 2
    raw = os.environ.get("DEPLOY_WINDOW_MAX_WAIT_S")
    max_wait = MAX_WAIT_DEFAULT_S
    if raw is not None:
        if not raw.isdigit() or raw.startswith("0") or len(raw) > 18 or int(raw) > MAX_WAIT_MAX_S:
            print("deploy-window: DEPLOY_WINDOW_MAX_WAIT_S is invalid", file=sys.stderr)
            return 3
        max_wait = int(raw)
    if argv == ["--check-settings"]:
        return 0
    need = 1
    if argv:
        if not argv[1].isdigit() or argv[1].startswith("0") or int(argv[1]) > NEED_MAX_S:
            print("deploy-window: --need must be a positive integer, at most 7200", file=sys.stderr)
            return 3
        need = int(argv[1])
    # Test-only: DEPLOY_WINDOW_NOW_EPOCH freezes the start and sleep(1) advances
    # it. Do not set it on the VPS (vps-deploy.sh unsets every DEPLOY_WINDOW_*).
    frozen = os.environ.get("DEPLOY_WINDOW_NOW_EPOCH")
    clock, mono, sleep = time.time, time.monotonic, time.sleep
    if frozen is not None:
        if not frozen.isdigit():
            print("deploy-window: DEPLOY_WINDOW_NOW_EPOCH is invalid", file=sys.stderr)
            return 3
        slept = [0.0]

        def _sleep(s: float) -> None:
            subprocess.run(["sleep", str(int(s))], check=False)
            slept[0] += int(s)

        clock = lambda: int(frozen) + slept[0]  # noqa: E731
        mono = lambda: slept[0]  # noqa: E731
        sleep = _sleep
    try:
        wait(need, max_wait=max_wait, clock=clock, mono=mono, sleep=sleep)
    except WindowError as exc:
        print(f"::error::deploy refused: {exc} (DEPLOY_WINDOW_MAX_WAIT_S)", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["shim"]:
        return _shim(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("wait",))
    parser.add_argument("--need", type=int, required=True)
    parser.add_argument("--max-wait", type=int, default=MAX_WAIT_DEFAULT_S)
    args = parser.parse_args(argv)
    try:
        wait(args.need, max_wait=args.max_wait)
    except WindowError as exc:
        print(f"::error::deploy refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
