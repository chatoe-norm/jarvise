#!/usr/bin/env python3
"""Compose-derived deploy inputs and the live-flag guard (stdlib only; never prints values).

  compose_guard.py freeze --out F
      Resolve the effective configuration ONCE per deploy ('docker compose config
      --format json' with the deploy's own args: project jarvise, --env-file
      .env, the two repo compose files, and the hermes profile so the Hermes
      targets are in the same file) into F (mode 0600), and prove it
      round-trips: the same config read back through frozen_args(F) must be
      identical (so '$' escaping and absolute paths survive), and Compose's own
      'config --hash *' must give the same hash for every service from F as
      from the repo args. Guard, build,
      preflight, owners and every 'up' then use F, so an edit to .env or the
      compose files after the guard cannot slip in. The paper 'up' still names
      its services and passes no profile.
  compose_guard.py preflight --config-file F
      Refuse an unset or default n8n password and a web port not bound to a
      host IP (TAILSCALE_IP); print the web /healthz URL. Names only.
  compose_guard.py build-services --config-file F SERVICE...
      The SERVICEs with a build: section, one per (image, build) pair, so an
      image shared by several services (jarvise-worker:local) is built once.
  compose_guard.py live-flags [--config-file F] [--baseline-file B]
      Refused live-flag NAMES for jobs/web, one per line (exit 0 even when some
      are refused; exit 2 when anything could not be read).
  compose_guard.py baseline --out B
      The running JARVISE_ASSIST_EXECUTE mode of jobs/web (mode words only).
  compose_guard.py paper-services [--config-file F]
      Services without a profile (the paper stack).
  compose_guard.py image --config-file F SERVICE
      services.SERVICE.image (never a dependency's image).
  compose_guard.py mkrun [--root DIR] [--clear-stale]
      A private run directory (DIR must be 0700, owned by this user, not a
      symlink). --clear-stale (only under the deploy lock) first removes the run.*
      directories a killed deploy left behind (they hold resolved secrets).

Guard option 1 (owner, 2026-12-14): JARVISE_LIVE_TRADING, JARVISE_ASSIST_REDUCE
and JARVISE_ASSIST_CANCEL_OWNER must be off; JARVISE_QUICK_EXECUTE off or dryrun;
JARVISE_ASSIST_EXECUTE must equal the mode the ONE live (running, restarting
or paused) non-one-off container of that service has (captured before the
writers are stopped): any change is refused, live->off included (owner ruling
Q1, 2026-12-14 22:27 ICT). With no live container only off is allowed; more
than one live container is ambiguous and refused.
Values are read exactly as the app reads them: (v or "").strip().lower(), no
quote stripping (src/jarvise_assist/execute.py assist_execute_mode). "Off" is
empty/0/off/false/no; an absent variable is off. For JARVISE_ASSIST_EXECUTE
the known words are those plus dryrun, testnet and live; the effective mode is
testnet or live as named, anything else known is off (as in the app). An
unknown word, wanted or running, is refused (fail closed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_containers import DeployError, Runner, ps_rows, run_cmd  # noqa: E402

COMPOSE = [
    "docker", "compose", "--project-name", "jarvise", "--env-file", ".env",
    "-f", "docker-compose.yml", "-f", "docker-compose.prod.yml",
]  # fmt: skip
WRITERS = ("jobs", "web")
RUN_ROOT = "/var/lib/jarvise/deploy"
FREEZE_PROFILES = ("hermes",)  # one frozen file per deploy holds the paper and the Hermes services
DEFAULT_JARVISE_UID = 1000
DEFAULT_HERMES_UID = 10000
MAX_ID = 2**32 - 2  # 4294967295 is the 'leave unchanged' value of chown(2), never an owner

OFF = frozenset({"", "0", "off", "false", "no"})
STRICT: dict[str, frozenset[str]] = {
    "JARVISE_LIVE_TRADING": OFF,
    "JARVISE_QUICK_EXECUTE": OFF | {"dryrun"},
    "JARVISE_ASSIST_REDUCE": OFF,
    "JARVISE_ASSIST_CANCEL_OWNER": OFF,
}
ASSIST_EXECUTE = "JARVISE_ASSIST_EXECUTE"
ASSIST_WORDS = OFF | {"dryrun", "testnet", "live"}  # known raw words; others are refused
LIVE_STATES = frozenset({"running", "restarting", "paused"})

Baseline = dict[str, "str | None"]  # service -> running mode, None when there is no baseline


class GuardError(Exception):
    pass


def norm(value: object) -> str:
    """The app's own parse: (v or "").strip().lower(); quotes are part of the value."""
    return ("" if value is None else str(value)).strip().lower()


def mode(value: object) -> str | None:
    """The effective JARVISE_ASSIST_EXECUTE mode (off/testnet/live); None for an unknown word."""
    v = norm(value)
    if v not in ASSIST_WORDS:
        return None
    return v if v in ("testnet", "live") else "off"


def effective_env(service: dict) -> dict[str, str]:
    env = service.get("environment") or {}
    if isinstance(env, list):
        out: dict[str, str] = {}
        for item in env:
            key, _, value = str(item).partition("=")
            out[key] = value
        return out
    return {str(k): ("" if v is None else str(v)) for k, v in env.items()}


def refused_flags(config: dict, baseline: Baseline) -> list[str]:
    services = config.get("services") or {}
    refused: set[str] = set()
    for svc in WRITERS:
        if svc not in services:
            raise GuardError(f"service {svc} is missing from the compose config")
        env = effective_env(services[svc] or {})
        for name, allowed in STRICT.items():
            if norm(env.get(name, "")) not in allowed:
                refused.add(name)
        want = mode(env.get(ASSIST_EXECUTE, ""))
        if svc not in baseline:
            raise GuardError(f"no running-mode baseline for {svc}")
        base = baseline[svc]
        ok = want is not None and (want == "off" if base is None else want == base)
        if not ok:
            refused.add(ASSIST_EXECUTE)
    return sorted(refused)


def capture_baseline(runner: Runner = run_cmd) -> Baseline:
    """Mode of the one running non-one-off container per writer. Read errors raise."""
    try:
        rows = ps_rows(runner)
    except DeployError as exc:
        raise GuardError(str(exc)) from exc
    out: Baseline = {}
    for svc in WRITERS:
        ids = [r.id for r in rows if r.service == svc and r.state in LIVE_STATES and not r.oneoff]
        if len(ids) > 1:
            raise GuardError(f"{svc}: more than one live container; the running mode is ambiguous")
        if not ids:
            out[svc] = None
            continue
        done = runner(["docker", "inspect", "--format", "{{json .Config.Env}}", ids[0]], 60)
        if done.returncode != 0:
            raise GuardError(f"docker inspect failed for {svc}")
        try:
            items = json.loads(done.stdout)
        except ValueError as exc:
            raise GuardError("container inspect is not JSON") from exc
        env = dict(str(i).partition("=")[::2] for i in items or [])
        running = mode(env.get(ASSIST_EXECUTE, ""))
        out[svc] = "unknown" if running is None else running  # unknown: never equal to a wanted mode
    return out


def paper_services(config: dict) -> list[str]:
    return [n for n, s in (config.get("services") or {}).items() if not (s or {}).get("profiles")]


def service_image(config: dict, service: str) -> str:
    svc = (config.get("services") or {}).get(service)
    image = svc.get("image") if isinstance(svc, dict) else None
    if not isinstance(image, str) or not image.strip():
        raise GuardError(f"service {service} has no image in the compose config")
    return image.strip()


def _build_arg(config: dict, service: str, name: str, default: int) -> int:
    svc = (config.get("services") or {}).get(service) or {}
    raw = ((svc.get("build") or {}) if isinstance(svc, dict) else {}).get("args") or {}
    value = raw.get(name) if isinstance(raw, dict) else None
    if value is None or str(value).strip() == "":
        return default
    text = str(value).strip()
    if not re.fullmatch(r"[0-9]{1,10}", text) or int(text) > MAX_ID:  # ASCII decimal only
        raise GuardError(f"services.{service}.build.args.{name} is not a valid id")
    return int(text)


def owners(config: dict) -> tuple[int, int, int, int]:
    """JARVISE_UID, JARVISE_GID (jobs build args) and HERMES_UID, HERMES_GID (hermes build args)."""
    return (
        _build_arg(config, "jobs", "JARVISE_UID", DEFAULT_JARVISE_UID),
        _build_arg(config, "jobs", "JARVISE_GID", DEFAULT_JARVISE_UID),
        _build_arg(config, "hermes", "HERMES_UID", DEFAULT_HERMES_UID),
        _build_arg(config, "hermes", "HERMES_GID", DEFAULT_HERMES_UID),
    )


def preflight(config: dict) -> str:
    """Refuse unsafe inputs (names only); return the web /healthz URL."""
    services = config.get("services") or {}
    pw = effective_env(services.get("n8n") or {}).get("N8N_BASIC_AUTH_PASSWORD", "")
    if not pw or pw == "change-me":
        raise GuardError("N8N_BASIC_AUTH_PASSWORD is unset or still 'change-me'")
    for port in (services.get("web") or {}).get("ports") or []:
        if not isinstance(port, dict) or str(port.get("target")) != "8080":
            continue
        host = str(port.get("host_ip") or "")
        published = str(port.get("published") or "")
        if host in ("", "0.0.0.0", "::") or not published.isdigit():
            break
        return f"http://{f'[{host}]' if ':' in host else host}:{published}/healthz"
    raise GuardError("web port 8080 is not bound to a host IP (TAILSCALE_IP is empty in .env)")


def build_services(config: dict, services: list[str]) -> list[str]:
    known = config.get("services") or {}
    seen: set[str] = set()
    out: list[str] = []
    for name in services:
        svc = known.get(name)
        if not isinstance(svc, dict):
            raise GuardError(f"service {name} is missing from the compose config")
        if not svc.get("build") or name in out:
            continue
        key = json.dumps([svc.get("image"), svc["build"]], sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(name)
    return out


def _parse(text: str) -> dict:
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise GuardError("compose config is not JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise GuardError("compose config has no services")
    return data


def _config(cmd: list[str], runner: Runner) -> dict:
    done = runner([*cmd, "config", "--format", "json"], 120)
    if done.returncode != 0:
        raise GuardError("docker compose config failed")
    return _parse(done.stdout)


def frozen_args(path: str | Path, profiles: list[str] = (), project_dir: str | None = None) -> list[str]:
    """Compose args that read only the frozen file (no .env, no repo compose files)."""
    path = Path(path)
    args = [
        "docker", "compose", "--project-name", "jarvise",
        "--project-directory", project_dir or os.getcwd(),
        "--env-file", str(path.parent / "empty.env"), "-f", str(path),
    ]  # fmt: skip
    for p in profiles:
        args += ["--profile", p]
    return args


def _repo_args(profiles: list[str] = ()) -> list[str]:
    cmd = list(COMPOSE)
    for p in profiles:
        cmd += ["--profile", p]
    return cmd


def live_config(profiles: list[str] = (), runner: Runner = run_cmd) -> dict:
    return _config(_repo_args(profiles), runner)


def config_hashes(cmd: list[str], runner: Runner) -> dict[str, str]:
    """'docker compose config --hash *': Compose's own per-service config hash."""
    done = runner([*cmd, "config", "--hash", "*"], 120)
    if done.returncode != 0:
        raise GuardError("docker compose config --hash failed")
    out: dict[str, str] = {}
    for line in done.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 2 or parts[0] in out:
            raise GuardError("docker compose config --hash output is not 'SERVICE HASH' lines")
        out[parts[0]] = parts[1]
    return out


def same_hashes(data: dict, frozen: str | Path, profiles: list[str], runner: Runner) -> None:
    """The frozen file must give Compose's OWN config hash for every service, the one
    the repo args give (real-Compose evidence beyond the JSON round-trip). Running
    containers' config-hash labels are not compared: they lag the repo by design."""
    repo = config_hashes(_repo_args(profiles), runner)
    mine = config_hashes(frozen_args(frozen, profiles), runner)
    services = set(data.get("services") or {})
    if set(repo) != services or set(mine) != services:
        raise GuardError("docker compose config --hash does not list exactly the frozen services")
    differ = sorted(s for s in services if repo[s] != mine[s])
    if differ:
        raise GuardError(
            f"the frozen config hashes differently for: {' '.join(differ)}; refusing to deploy from it"
        )


def freeze(out: str | Path, profiles: list[str] = FREEZE_PROFILES, runner: Runner = run_cmd) -> dict:
    out = Path(out)
    data = live_config(profiles, runner)
    (out.parent / "empty.env").touch(mode=0o600, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
    if _config(frozen_args(out, profiles), runner) != data:
        raise GuardError("the frozen compose config does not round-trip; refusing to deploy from it")
    same_hashes(data, out, profiles, runner)
    return data


def load_frozen(path: str | Path) -> dict:
    try:
        return _parse(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise GuardError("the frozen compose config cannot be read") from exc


def private_dir(path: str | Path) -> Path:
    """Create PATH 0700 if absent; refuse a symlink, another owner, or group/other access."""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise GuardError(f"{path} must be a 0700 directory owned by the deploy user")
    return path


def mkrun(root: str | Path = RUN_ROOT, clear_stale: bool = False) -> Path:
    root = private_dir(root)
    if clear_stale:
        for entry in root.iterdir():
            if entry.name.startswith("run.") and entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry, ignore_errors=True)
    return Path(tempfile.mkdtemp(prefix="run.", dir=root))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "freeze",
            "live-flags",
            "baseline",
            "paper-services",
            "image",
            "mkrun",
            "preflight",
            "build-services",
        ),
    )
    parser.add_argument("services", nargs="*")
    parser.add_argument("--config-file", default="")
    parser.add_argument("--baseline-file", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--root", default=RUN_ROOT)
    parser.add_argument("--clear-stale", action="store_true")
    # parse_intermixed_args: on Python 3.12.x parse_args drops positionals that follow
    # an option placed between the subcommand and the service list.
    args = parser.parse_intermixed_args(argv)

    def config() -> dict:
        return load_frozen(args.config_file) if args.config_file else live_config()

    try:
        if args.command == "freeze":
            if not args.out:
                raise GuardError("freeze needs --out")
            freeze(args.out)
        elif args.command == "live-flags":
            if args.baseline_file:
                base = json.loads(Path(args.baseline_file).read_text(encoding="utf-8"))
            else:
                base = capture_baseline()
            for name in refused_flags(config(), base):
                print(name)
        elif args.command == "baseline":
            base = capture_baseline()
            fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(base, fh)
        elif args.command == "paper-services":
            for name in paper_services(config()):
                print(name)
        elif args.command == "image":
            if len(args.services) != 1:
                raise GuardError("image takes exactly one service")
            print(service_image(config(), args.services[0]))
        elif args.command == "preflight":
            print(preflight(config()))
        elif args.command == "build-services":
            for name in build_services(config(), args.services):
                print(name)
        else:
            print(mkrun(args.root, clear_stale=args.clear_stale))
    except (GuardError, OSError, ValueError) as exc:
        print(f"compose_guard: {exc if isinstance(exc, GuardError) else type(exc).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
