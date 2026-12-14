#!/usr/bin/env python3
"""Compose-derived deploy guards (stdlib only; never prints values).

  compose_guard.py live-flags       refused live flag NAMES for jobs/web, one per line
  compose_guard.py paper-services   services that have no profile (the paper stack)
  compose_guard.py extra-hash [--profile P] SERVICE...
                                    "SERVICE HASH" over the networks and named
                                    volumes the service references

Each reads the effective configuration from "docker compose config --format
json" (project jarvise, the two repo compose files, .env), run here, or from
--config-file for tests. live-flags also reads the environment of the existing
jobs/web containers (docker inspect) for the ASSIST_EXECUTE comparison. Exit 0
success, 2 when the configuration or a container could not be read (fail
closed). Values are never printed: only flag and service names.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

COMPOSE = [
    "docker", "compose", "--project-name", "jarvise",
    "-f", "docker-compose.yml", "-f", "docker-compose.prod.yml",
]  # fmt: skip
WRITERS = ("jobs", "web")

OFF = frozenset({"", "0", "off", "false", "no"})
# Policy per flag: the values allowed in the effective jobs/web environment.
POLICY: dict[str, frozenset[str]] = {
    "JARVISE_LIVE_TRADING": OFF,
    "JARVISE_QUICK_EXECUTE": OFF | {"dryrun"},
    "JARVISE_ASSIST_REDUCE": OFF,
    "JARVISE_ASSIST_CANCEL_OWNER": OFF,
}
# JARVISE_ASSIST_EXECUTE, owner decision 2026-12-14 ("ok guard", option 1):
#   "keep_running": off is always allowed, and so is the value the running
#                   container already has (including live); any other value in
#                   the effective config is refused.
#   "refuse_live":  only off/empty/dryrun is allowed, so live is refused.
# Switching the policy is this one constant.
ASSIST_EXECUTE = "JARVISE_ASSIST_EXECUTE"
ASSIST_EXECUTE_POLICY = "keep_running"


class GuardError(Exception):
    pass


def norm(value: object) -> str:
    text = "" if value is None else str(value).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text.lower()


def effective_env(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        out: dict[str, str] = {}
        for item in env:
            key, _, value = str(item).partition("=")
            out[key] = value
        return out
    return {str(k): ("" if v is None else str(v)) for k, v in env.items()}


def container_env(items: object) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        key, _, value = str(item).partition("=")
        out[key] = value
    return out


def refused_flags(config: dict, running: dict[str, dict[str, str]]) -> list[str]:
    services = config.get("services") or {}
    refused: list[str] = []
    for svc in WRITERS:
        if svc not in services:
            raise GuardError(f"service {svc} is missing from the compose config")
        env = effective_env(services[svc])
        for name, allowed in POLICY.items():
            if name in env and norm(env[name]) not in allowed:
                refused.append(name)
        if ASSIST_EXECUTE in env:
            value = norm(env[ASSIST_EXECUTE])
            base = norm(running.get(svc, {}).get(ASSIST_EXECUTE, ""))
            if ASSIST_EXECUTE_POLICY == "keep_running":
                ok = value in OFF or value == base
            else:
                ok = value in OFF or value == "dryrun"
            if not ok:
                refused.append(ASSIST_EXECUTE)
    return sorted(set(refused))


def paper_services(config: dict) -> list[str]:
    return [n for n, s in (config.get("services") or {}).items() if not (s or {}).get("profiles")]


def extra_hash(config: dict, service: str) -> str:
    svc = (config.get("services") or {}).get(service) or {}
    nets = svc.get("networks")
    names = sorted(nets if isinstance(nets, (list, dict)) else []) or ["default"]
    top_nets = config.get("networks") or {}
    top_vols = config.get("volumes") or {}
    vols = sorted(
        {
            v.get("source")
            for v in (svc.get("volumes") or [])
            if isinstance(v, dict) and v.get("type") == "volume" and v.get("source")
        }
    )
    doc = {
        "networks": {n: top_nets.get(n) for n in names},
        "volumes": {v: top_vols.get(v) for v in vols},
    }
    return hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()[:32]


def run(cmd: list[str]) -> str:
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GuardError(f"{cmd[0]} {cmd[1]} could not run ({type(exc).__name__})") from exc
    if done.returncode != 0:
        raise GuardError(f"{' '.join(cmd[:3])} failed")
    return done.stdout


def load_config(args: argparse.Namespace, profiles: list[str]) -> dict:
    if args.config_file:
        text = Path(args.config_file).read_text(encoding="utf-8")
    else:
        cmd = list(COMPOSE)
        for p in profiles:
            cmd += ["--profile", p]
        text = run(cmd + ["config", "--format", "json"])
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GuardError("compose config is not JSON") from exc
    if not isinstance(data, dict):
        raise GuardError("compose config is not an object")
    return data


def running_env(args: argparse.Namespace) -> dict[str, dict[str, str]]:
    if args.running_file:
        raw = json.loads(Path(args.running_file).read_text(encoding="utf-8"))
        return {k: container_env(v) for k, v in raw.items()}
    out: dict[str, dict[str, str]] = {}
    for svc in WRITERS:
        ids = run(COMPOSE + ["ps", "-a", "-q", svc]).split()
        if not ids:
            continue
        text = run(["docker", "inspect", "--format", "{{json .Config.Env}}", ids[0]])
        out[svc] = container_env(json.loads(text))
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("live-flags", "paper-services", "extra-hash"))
    parser.add_argument("services", nargs="*")
    parser.add_argument("--config-file", default="")
    parser.add_argument("--running-file", default="")
    parser.add_argument("--profile", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        config = load_config(args, args.profile)
        if args.command == "live-flags":
            for name in refused_flags(config, running_env(args)):
                print(name)
        elif args.command == "paper-services":
            for name in paper_services(config):
                print(name)
        else:
            for svc in args.services:
                print(svc, extra_hash(config, svc))
    except GuardError as exc:
        print(f"compose_guard: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
