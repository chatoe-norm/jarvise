#!/usr/bin/env python3
"""Container reads shared by the deploy steps (stdlib only; never prints env values).

ps_rows reads every container of project jarvise from one 'docker ps -a' call
(each row, so a multi-row service is judged on all of them); observe adds
'docker inspect'. settle() is the readiness rule: exactly one running
non-one-off container (optionally one that was not there before the up, on an
expected image id), with a healthcheck, healthy, then the same id, StartedAt and
RestartCount, still healthy, across a settle window. verify_same() re-checks a
settled snapshot later (whole-run verification).
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

PROJECT = "jarvise"
STOPPED = frozenset({"created", "exited", "dead"})

Runner = Callable[[list[str], float], "subprocess.CompletedProcess[str]"]


class DeployError(Exception):
    pass


def run_cmd(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run CMD with a hard timeout; a timeout or a missing binary is exit 124/127."""
    if timeout <= 0:
        return subprocess.CompletedProcess(cmd, 124, "", "no time left in the admitted span")
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timed out after {int(timeout)}s")
    except OSError as exc:
        return subprocess.CompletedProcess(cmd, 127, "", f"{cmd[0]}: {exc.strerror}")


_LABEL_START = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*=")


def parse_labels(text: str) -> dict[str, str]:
    """docker ps 'Labels' (k=v,k=v); a value may itself hold commas (config_files)."""
    out: dict[str, str] = {}
    last = ""
    for part in (text or "").split(","):
        if _LABEL_START.match(part):
            key, _, value = part.partition("=")
            out[key] = value
            last = key
        elif last:
            out[last] += "," + part
    return out


@dataclass(frozen=True)
class Row:
    id: str
    service: str
    state: str
    oneoff: bool
    config_files: str


def ps_rows(runner: Runner, timeout: float = 60) -> list[Row]:
    done = runner(
        [
            "docker",
            "ps",
            "-a",
            "--no-trunc",
            "--filter",
            f"label=com.docker.compose.project={PROJECT}",
            "--format",
            "{{json .}}",
        ],
        timeout,
    )
    if done.returncode != 0:
        raise DeployError("docker ps failed")
    rows: list[Row] = []
    for line in done.stdout.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as exc:
            raise DeployError("docker ps output is not JSON") from exc
        labels = raw.get("Labels")
        labels = labels if isinstance(labels, dict) else parse_labels(str(labels or ""))
        rows.append(
            Row(
                id=str(raw.get("ID") or ""),
                service=str(raw.get("Service") or labels.get("com.docker.compose.service", "")),
                state=str(raw.get("State") or "").lower(),
                oneoff=labels.get("com.docker.compose.oneoff", "").lower() == "true",
                config_files=labels.get("com.docker.compose.project.config_files", ""),
            )
        )
    return rows


def writer_active(rows: Iterable[Row], service: str) -> bool:
    """True when ANY container of SERVICE (one-off included) is not stopped."""
    return any(r.state not in STOPPED for r in rows if r.service == service)


@dataclass(frozen=True)
class Obs:
    id: str
    status: str
    image: str
    started: str
    restarts: int
    health: str | None  # None: the container has no healthcheck


def inspect(runner: Runner, ids: list[str], timeout: float = 60) -> dict[str, Obs]:
    if not ids:
        return {}
    done = runner(["docker", "inspect", *ids], timeout)
    if done.returncode != 0:
        raise DeployError("docker inspect failed")
    try:
        items = json.loads(done.stdout)
    except ValueError as exc:
        raise DeployError("docker inspect output is not JSON") from exc
    out: dict[str, Obs] = {}
    for item in items:
        state = item.get("State") or {}
        health = state.get("Health")
        out[str(item.get("Id"))] = Obs(
            id=str(item.get("Id")),
            status=str(state.get("Status") or "").lower(),
            image=str(item.get("Image") or ""),
            started=str(state.get("StartedAt") or ""),
            restarts=int(item.get("RestartCount") or 0),
            health=str(health.get("Status")).lower() if isinstance(health, dict) else None,
        )
    return out


def observe(runner: Runner, service: str, timeout: float = 60) -> list[Obs]:
    """Inspect of every non-one-off container of SERVICE."""
    ids = [r.id for r in ps_rows(runner, timeout) if r.service == service and not r.oneoff]
    found = inspect(runner, ids, timeout)
    return [found[i] for i in ids if i in found]


def _one_running(service: str, seen: list[Obs]) -> Obs | None:
    bad = [o for o in seen if o.status in ("restarting", "dead", "removing")]
    if bad:
        raise DeployError(f"{service}: a container is {bad[0].status}")
    running = [o for o in seen if o.status == "running"]
    if len(running) > 1:
        raise DeployError(f"{service}: more than one running container")
    return running[0] if running else None


def settle(
    service: str,
    look: Callable[[], list[Obs]],
    *,
    wait_s: float,
    settle_s: float,
    fresh_from: frozenset[str] | None = None,
    image: str | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    poll: float = 3.0,
) -> Obs:
    """Wait for SERVICE to be healthy, then require it to stay so; see the module doc."""
    deadline = clock() + wait_s
    first: Obs | None = None
    while True:
        cur = _one_running(service, look())
        if cur is not None:
            if fresh_from is not None and cur.id in fresh_from:
                raise DeployError(f"{service}: the container was not replaced (same id as before the up)")
            if image is not None and cur.image != image:
                raise DeployError(f"{service}: runs image {cur.image[:19]}, not the built {image[:19]}")
            if cur.health is None:
                raise DeployError(f"{service}: the container has no healthcheck")
            if first is None:
                first = cur
            elif (cur.id, cur.started, cur.restarts) != (first.id, first.started, first.restarts):
                raise DeployError(f"{service}: the container restarted or was replaced while starting")
            if cur.health == "healthy":
                break
        elif first is not None:
            raise DeployError(f"{service}: the container stopped while starting")
        if clock() >= deadline:
            state = "not running" if cur is None else f"health {cur.health}"
            raise DeployError(f"{service}: not healthy within {int(wait_s)}s ({state})")
        sleep(min(poll, max(0.0, deadline - clock())))
    end = clock() + settle_s
    while clock() < end:
        sleep(min(poll, max(0.0, end - clock())))
        verify_same(service, first, look())
    return first


def verify_same(service: str, snap: Obs, seen: list[Obs]) -> None:
    cur = _one_running(service, seen)
    if cur is None:
        raise DeployError(f"{service}: no longer running")
    if (cur.id, cur.started, cur.restarts) != (snap.id, snap.started, snap.restarts):
        raise DeployError(f"{service}: restarted or was replaced after it settled")
    if cur.health != "healthy":
        raise DeployError(f"{service}: health {cur.health} after it settled")
