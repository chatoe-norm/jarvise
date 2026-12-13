"""A deploy recreates already-running Hermes containers only when they are stale."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "infra" / "deploy" / "hermes-redeploy.sh"
WINDOW = ROOT / "infra" / "deploy" / "deploy-window.sh"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"

_BLOCK = re.compile(r"# >>> hermes-stale\n(.*?)# <<< hermes-stale\n", re.S)
BKK = timezone(timedelta(hours=7))
COMMIT = 1_700_000_000
OLD = "sha256:aaaaaaaaaaaa1111"
NEW = "sha256:bbbbbbbbbbbb2222"
TAG = "jarvise-hermes:local"

HERMES_SETTINGS = (
    "DEPLOY_HERMES_WAIT_S",
    "DEPLOY_HERMES_WAIT_S_MAX",
    "DEPLOY_HERMES_CLOCK_SKEW_S",
    "DEPLOY_HERMES_CLOCK_SKEW_S_MAX",
)

FAKE_DOCKER = r"""#!/bin/bash
set -euo pipefail
log="${DOCKER_ARGV_LOG:?}"
state="${DOCKER_STATE_DIR:?}"
printf '%s\n' "$*" >> "$log"

for arg in "$@"; do
  case "$arg" in
    down|--no-cache|-v|exec)
      echo "fake docker: forbidden $arg" >&2
      exit 98
      ;;
  esac
done

strip() { tr -d '\n'; }

image_field() {
  awk -v t="$1" -v f="$2" '$1 == t { print $f; exit }' "$state/images"
}

cmd="${1:-}"
if [[ "$cmd" == "ps" ]]; then
  project=""
  service=""
  running="no"
  for arg in "$@"; do
    case "$arg" in
      label=com.docker.compose.project=*)
        project="${arg#label=com.docker.compose.project=}"
        ;;
      label=com.docker.compose.service=*)
        service="${arg#label=com.docker.compose.service=}"
        ;;
      status=running) running="yes" ;;
    esac
  done
  if [[ "$project" != "jarvise" || "$running" != "yes" || -z "$service" ]]; then
    exit 0
  fi
  if [[ -f "$state/running/$service" ]]; then
    strip < "$state/running/$service"
    printf '\n'
  fi
  exit 0
fi

if [[ "$cmd" == "inspect" ]]; then
  format=""
  prev=""
  cid=""
  for arg in "$@"; do
    if [[ "$prev" == "--format" ]]; then
      format="$arg"
    fi
    prev="$arg"
    cid="$arg"
  done
  if [[ "$format" != '{{.State.Status}}|{{.Image}}|{{.Config.Image}}|{{.State.StartedAt}}' ]]; then
    echo "fake docker: unexpected inspect format" >&2
    exit 97
  fi
  cdir="$state/c/$cid"
  if [[ ! -d "$cdir" ]]; then
    echo "fake docker: unknown container $cid" >&2
    exit 1
  fi
  status=$(strip < "$cdir/status")
  image_id=$(strip < "$cdir/image_id")
  config_image=$(strip < "$cdir/config_image")
  started_at=$(strip < "$cdir/started_at")
  if [[ -f "$state/up-done-$cid" ]]; then
    n=0
    if [[ -f "$state/post-$cid" ]]; then
      n=$(strip < "$state/post-$cid")
    fi
    n=$((n + 1))
    printf '%s\n' "$n" > "$state/post-$cid"
    if [[ "${DOCKER_UP_MODE:-fresh}" == "recheck-stale" && "$n" -ge 2 ]]; then
      image_id=$(strip < "$state/pre-$cid")
    fi
  fi
  printf '%s|%s|%s|%s\n' "$status" "$image_id" "$config_image" "$started_at"
  exit 0
fi

if [[ "$cmd" == "image" ]]; then
  format=""
  prev=""
  tag=""
  for arg in "$@"; do
    if [[ "$prev" == "--format" ]]; then
      format="$arg"
    fi
    prev="$arg"
    tag="$arg"
  done
  if [[ "${2:-}" != "inspect" || "$format" != '{{.Id}}|{{.Created}}' ]]; then
    echo "fake docker: unexpected image inspect" >&2
    exit 97
  fi
  iid=$(image_field "$tag" 2)
  created=$(image_field "$tag" 3)
  if [[ -z "$iid" || -z "$created" ]]; then
    echo "fake docker: unknown image $tag" >&2
    exit 1
  fi
  printf '%s|%s\n' "$iid" "$created"
  exit 0
fi

if [[ "$cmd" == "compose" ]]; then
  has_profile="no"
  prev=""
  sub=""
  svc=""
  for arg in "$@"; do
    if [[ "$prev" == "--profile" && "$arg" == "hermes" ]]; then
      has_profile="yes"
    fi
    if [[ "$arg" == "build" || "$arg" == "up" ]]; then
      sub="$arg"
    fi
    prev="$arg"
    svc="$arg"
  done
  if [[ "$has_profile" != "yes" ]]; then
    echo "fake docker: compose without the hermes profile" >&2
    exit 97
  fi
  if [[ "$sub" == "build" ]]; then
    exit 0
  fi
  if [[ "$sub" != "up" ]]; then
    echo "fake docker: unexpected compose" >&2
    exit 97
  fi
  for need in --no-deps --force-recreate --wait --wait-timeout; do
    found="no"
    for arg in "$@"; do
      if [[ "$arg" == "$need" ]]; then
        found="yes"
      fi
    done
    if [[ "$found" != "yes" ]]; then
      echo "fake docker: up missing $need" >&2
      exit 97
    fi
  done
  if [[ "$svc" == -* || -z "$svc" || "$svc" == "up" ]]; then
    echo "fake docker: up without a service" >&2
    exit 97
  fi
  if [[ ! -f "$state/running/$svc" ]]; then
    echo "fake docker: refusing to start $svc" >&2
    exit 1
  fi
  cid=$(strip < "$state/running/$svc")
  cdir="$state/c/$cid"
  tag=$(strip < "$cdir/config_image")
  new_id=$(image_field "$tag" 2)
  mode="${DOCKER_UP_MODE:-fresh}"
  printf '%s\n' "$(strip < "$cdir/image_id")" > "$state/pre-$cid"
  case "$mode" in
    fresh|recheck-stale|unparseable-created)
      printf '%s\n' "$new_id" > "$cdir/image_id"
      printf '%s\n' "${DOCKER_UP_STARTED_AT:?}" > "$cdir/started_at"
      printf '%s\n' "running" > "$cdir/status"
      ;;
    started-old)
      printf '%s\n' "$new_id" > "$cdir/image_id"
      printf '%s\n' "running" > "$cdir/status"
      ;;
    image-mismatch)
      printf '%s\n' "${DOCKER_UP_STARTED_AT:?}" > "$cdir/started_at"
      printf '%s\n' "running" > "$cdir/status"
      ;;
    unparseable-started)
      printf '%s\n' "$new_id" > "$cdir/image_id"
      printf '%s\n' "not-a-time" > "$cdir/started_at"
      printf '%s\n' "running" > "$cdir/status"
      ;;
    *)
      echo "fake docker: unknown mode $mode" >&2
      exit 97
      ;;
  esac
  if [[ "$mode" == "unparseable-created" ]]; then
    awk -v t="$tag" 'BEGIN { OFS = " " } $1 == t { $3 = "not-a-time" } { print }' \
      "$state/images" > "$state/images.new"
    mv "$state/images.new" "$state/images"
  fi
  printf '1\n' > "$state/up-done-$cid"
  exit 0
fi

echo "fake docker: unexpected $*" >&2
exit 97
"""


def _need() -> None:
    if sys.platform == "win32" or shutil.which("bash") is None or shutil.which("git") is None:
        pytest.skip("POSIX bash and git")


def _bash() -> str:
    bash = shutil.which("bash")
    assert bash is not None
    return bash


def _env_base() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and not key.startswith("DEPLOY_")
    }


def _git(repo: Path, *args: str, when: int | None = None) -> str:
    env = _env_base()
    if when is not None:
        stamp = f"{when} +0000"
        env["GIT_AUTHOR_DATE"] = stamp
        env["GIT_COMMITTER_DATE"] = stamp
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _rfc3339(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bkk(hour: int, minute: int, second: int = 0) -> int:
    return int(datetime(2026, 6, 15, hour, minute, second, tzinfo=BKK).timestamp())


def _repo(tmp_path: Path, files: list[tuple[str, int]]) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    sha = ""
    for rel, when in files:
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"pin {rel} {when}\n", encoding="utf-8")
        _git(repo, "add", rel)
        _git(repo, "commit", "-q", "-m", rel, when=when)
        sha = _git(repo, "rev-parse", "HEAD")
    return repo, sha


def _install(tmp_path: Path) -> tuple[Path, Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(FAKE_DOCKER, encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    (bindir / "sleep").write_text(
        '#!/bin/bash\nprintf \'%s\\n\' "$1" >> "${SLEEP_LOG:?}"\n',
        encoding="utf-8",
    )
    (bindir / "sleep").chmod(0o755)
    (bindir / "date").write_text(
        "#!/bin/bash\n"
        'for arg in "$@"; do\n'
        '  if [[ "$arg" == "-d" || "$arg" == "--date" ]]; then\n'
        "    echo 'date -d is forbidden' >&2\n"
        "    exit 99\n"
        "  fi\n"
        "done\n"
        'exec /bin/date "$@"\n',
        encoding="utf-8",
    )
    (bindir / "date").chmod(0o755)
    return bindir, tmp_path / "docker.log", tmp_path / "sleep.log"


def _write_state(state: Path, rows: list[dict[str, str]]) -> None:
    (state / "running").mkdir(parents=True)
    (state / "c").mkdir()
    images: dict[str, tuple[str, str]] = {}
    for row in rows:
        if row.get("running") == "no":
            continue
        cid = row["cid"]
        (state / "running" / row["service"]).write_text(cid + "\n", encoding="utf-8")
        cdir = state / "c" / cid
        cdir.mkdir()
        (cdir / "status").write_text("running\n", encoding="utf-8")
        (cdir / "image_id").write_text(row["image_id"] + "\n", encoding="utf-8")
        (cdir / "config_image").write_text(row["tag"] + "\n", encoding="utf-8")
        (cdir / "started_at").write_text(row["started_at"] + "\n", encoding="utf-8")
        images[row["tag"]] = (row["built_id"], row["created"])
    lines = [f"{tag} {iid} {created}" for tag, (iid, created) in images.items()]
    (state / "images").write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _events(log: str) -> list[str]:
    events: list[str] = []
    for line in log.splitlines():
        if line == "window":
            events.append("window")
        elif " build " in line:
            events.append("build " + line.split(" build ", 1)[1])
        elif " up " in line:
            events.append("up " + line.split()[-1])
    return events


def _assert_named_only(log: str) -> None:
    assert "--no-cache" not in log
    assert "docker exec" not in log
    for line in log.splitlines():
        tokens = line.split()
        assert "down" not in tokens
        assert "-v" not in tokens
        if " up " in line:
            assert "--no-deps" in line
            assert "--force-recreate" in line
            assert "--wait" in line
            assert "--wait-timeout" in line
            assert "--profile" in tokens
            assert tokens[tokens.index("--profile") + 1] == "hermes"
            assert not tokens[-1].startswith("-")


def _run(
    tmp_path: Path,
    *,
    files: list[tuple[str, int]] | None = None,
    rows: list[dict[str, str]] | None = None,
    services: str = "hermes",
    paths: str = "infra/docker/Dockerfile.hermes",
    start: int = COMMIT + 1000,
    mode: str = "fresh",
    up_started: int = COMMIT + 2000,
    now: int | None = None,
    extra: dict[str, str] | None = None,
    args: list[str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    _need()
    bindir, log, sleep_log = _install(tmp_path)
    repo, sha = _repo(tmp_path, files or [("infra/docker/Dockerfile.hermes", COMMIT)])
    state = tmp_path / "state"
    if rows is not None:
        _write_state(state, rows)
    else:
        _write_state(state, [])
    env = _env_base()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["DOCKER_ARGV_LOG"] = str(log)
    env["DOCKER_STATE_DIR"] = str(state)
    env["DOCKER_UP_MODE"] = mode
    env["DOCKER_UP_STARTED_AT"] = _rfc3339(up_started)
    env["SLEEP_LOG"] = str(sleep_log)
    env["DEPLOY_WINDOW_NOW_EPOCH"] = str(now if now is not None else _bkk(3, 0, 0))
    env["DEPLOY_HERMES_SERVICES"] = services
    env["DEPLOY_HERMES_PATHS"] = paths
    if extra:
        env.update(extra)
    if args is None:
        cmd = [_bash(), str(HELPER), sha, str(start)]
    else:
        cmd = [_bash(), str(HELPER), *args]
    proc = subprocess.run(
        cmd,
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    return proc, text


def _row(
    service: str,
    *,
    tag: str = TAG,
    image_id: str = OLD,
    built_id: str = NEW,
    started: int = COMMIT + 100,
    created: int = COMMIT + 500,
    running: str = "yes",
    cid: str = "",
) -> dict[str, str]:
    return {
        "service": service,
        "cid": cid or f"cid-{service}",
        "tag": tag,
        "image_id": image_id,
        "built_id": built_id,
        "started_at": _rfc3339(started),
        "created": _rfc3339(created),
        "running": running,
    }


def _stale_block(body: str) -> subprocess.CompletedProcess[str]:
    _need()
    match = _BLOCK.search(HELPER.read_text(encoding="utf-8"))
    assert match is not None
    script = match.group(1) + "\n" + body + "\n"
    return subprocess.run(
        [_bash(), "-c", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_stale_by_image_id_recreates_only_the_named_service(tmp_path: Path) -> None:
    proc, log = _run(tmp_path, rows=[_row("hermes")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["build hermes", "up hermes"]
    _assert_named_only(log)
    assert "--wait-timeout" in log
    assert "120" in log
    assert f"pre-recreate image {OLD}" in proc.stdout
    assert "bbbbbbbbbbbb" in proc.stdout
    assert "super-secret" not in proc.stdout + proc.stderr + log


def test_stale_by_started_at_recreates(tmp_path: Path) -> None:
    proc, log = _run(
        tmp_path,
        rows=[_row("hermes", image_id=NEW, built_id=NEW, started=COMMIT - 10000)],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["build hermes", "up hermes"]
    _assert_named_only(log)


def test_not_stale_does_not_recreate(tmp_path: Path) -> None:
    proc, log = _run(
        tmp_path,
        rows=[_row("hermes", image_id=NEW, built_id=NEW, started=COMMIT + 100)],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["build hermes"]
    assert " up " not in log
    assert "bbbbbbbbbbbb" in proc.stdout


def test_nanos_started_at_equal_to_the_commit_is_not_stale(tmp_path: Path) -> None:
    row = _row("hermes", image_id=NEW, built_id=NEW, started=COMMIT)
    row["started_at"] = "2023-11-14T22:13:20.123456789Z"
    proc, log = _run(tmp_path, rows=[row])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["build hermes"]
    assert " up " not in log


def test_service_that_is_not_running_is_not_started(tmp_path: Path) -> None:
    proc, log = _run(
        tmp_path,
        services="jarvise-context-mcp hermes",
        rows=[
            _row("jarvise-context-mcp", tag="jarvise-worker:local", running="no"),
            _row("hermes"),
        ],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "jarvise-context-mcp is not running; not starting it" in proc.stdout
    assert _events(log) == ["build hermes", "up hermes"]
    _assert_named_only(log)


def test_no_running_service_exits_0(tmp_path: Path) -> None:
    proc, log = _run(tmp_path, rows=[_row("hermes", running="no")])
    assert proc.returncode == 0, proc.stderr
    assert "no Hermes-profile service is running" in proc.stdout
    assert " build " not in log
    assert " up " not in log


def test_dashboard_proxy_is_recreated_without_a_build(tmp_path: Path) -> None:
    proc, log = _run(
        tmp_path,
        services="hermes-dashboard-proxy",
        rows=[_row("hermes-dashboard-proxy")],
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["up hermes-dashboard-proxy"]
    assert " build " not in log
    _assert_named_only(log)


def test_two_stale_services_recreate_in_order_between_windows(tmp_path: Path) -> None:
    logger = tmp_path / "window.sh"
    logger.write_text(
        "#!/bin/bash\nprintf 'window\\n' >> \"${DOCKER_ARGV_LOG:?}\"\nexit 0\n",
        encoding="utf-8",
    )
    logger.chmod(0o755)
    proc, log = _run(
        tmp_path,
        files=[
            ("infra/docker/Dockerfile.hermes-egress", COMMIT),
            ("infra/docker/Dockerfile.hermes", COMMIT),
        ],
        services="hermes-egress hermes",
        paths="infra/docker/Dockerfile.hermes-egress infra/docker/Dockerfile.hermes",
        rows=[
            _row("hermes-egress", tag="jarvise-hermes-egress:local", cid="cid-egress"),
            _row("hermes", cid="cid-hermes"),
        ],
        extra={"DEPLOY_WINDOW_SH": str(logger)},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == [
        "build hermes-egress hermes",
        "window",
        "up hermes-egress",
        "window",
        "up hermes",
    ]
    _assert_named_only(log)


def test_bind_mount_commit_does_not_require_a_newer_image(tmp_path: Path) -> None:
    t1 = COMMIT
    t2 = COMMIT + 3600
    proc, log = _run(
        tmp_path,
        files=[
            ("infra/docker/Dockerfile.hermes", t1),
            ("infra/docker/hermes-dashboard-proxy.py", t2),
        ],
        services="hermes-dashboard-proxy",
        paths="infra/docker/Dockerfile.hermes infra/docker/hermes-dashboard-proxy.py",
        rows=[
            _row(
                "hermes-dashboard-proxy",
                image_id=NEW,
                built_id=NEW,
                started=t1 + 100,
                created=t1 + 10,
            )
        ],
        start=t2 + 1000,
        up_started=t2 + 2000,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _events(log) == ["up hermes-dashboard-proxy"]
    assert f"reference {t1} " in proc.stdout
    assert "newest bake-input commit" in proc.stdout
    assert f"newest Hermes-path commit time {t2}" in proc.stdout
    assert f"deployed commit time {t2}" in proc.stdout


def test_window_refusal_blocks_recreate(tmp_path: Path) -> None:
    proc, log = _run(
        tmp_path,
        rows=[_row("hermes")],
        now=_bkk(0, 18, 0),
        extra={"DEPLOY_WINDOW_MAX_WAIT_S": "1"},
    )
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "DEPLOY_WINDOW_MAX_WAIT_S" in proc.stdout
    assert _events(log) == ["build hermes"]
    assert " up " not in log


def test_started_at_older_than_deploy_start_fails(tmp_path: Path) -> None:
    proc, log = _run(tmp_path, rows=[_row("hermes")], mode="started-old")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "hermes" in proc.stdout
    assert "StartedAt" in proc.stdout
    assert str(COMMIT + 1000) in proc.stdout
    assert " up " in log


def test_image_created_older_than_the_commit_fails(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes", created=COMMIT - 100)])
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "Created" in proc.stdout
    assert str(COMMIT - 100) in proc.stdout
    assert f"reference {COMMIT} " in proc.stdout


def test_image_id_mismatch_after_recreate_fails(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes")], mode="image-mismatch")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert OLD in proc.stdout
    assert NEW in proc.stdout
    assert "does not match built image" in proc.stdout


def test_unparseable_started_at_fails(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes")], mode="unparseable-started")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "StartedAt not-a-time is not a timestamp" in proc.stdout


def test_unparseable_created_fails(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes")], mode="unparseable-created")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "Created not-a-time is not a timestamp" in proc.stdout


def test_still_stale_after_recreate_fails(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes")], mode="recheck-stale")
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "still stale" in proc.stdout
    assert OLD in proc.stdout
    assert NEW in proc.stdout


def test_dotenv_wait_is_used_and_secret_is_not_printed(tmp_path: Path) -> None:
    secret = "super-secret-value"
    _need()
    bindir, log, sleep_log = _install(tmp_path)
    repo, sha = _repo(tmp_path, [("infra/docker/Dockerfile.hermes", COMMIT)])
    (repo / ".env").write_text(
        f"DEPLOY_HERMES_WAIT_S=121\nJARVISE_HERMES_API_KEY={secret}\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    _write_state(state, [_row("hermes")])
    env = _env_base()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["DOCKER_ARGV_LOG"] = str(log)
    env["DOCKER_STATE_DIR"] = str(state)
    env["DOCKER_UP_MODE"] = "fresh"
    env["DOCKER_UP_STARTED_AT"] = _rfc3339(COMMIT + 2000)
    env["SLEEP_LOG"] = str(sleep_log)
    env["DEPLOY_WINDOW_NOW_EPOCH"] = str(_bkk(3, 0, 0))
    env["DEPLOY_HERMES_SERVICES"] = "hermes"
    env["DEPLOY_HERMES_PATHS"] = "infra/docker/Dockerfile.hermes"
    proc = subprocess.run(
        [_bash(), str(HELPER), sha, str(COMMIT + 1000)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    text = log.read_text(encoding="utf-8")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--wait-timeout 121" in text
    blob = proc.stdout + proc.stderr + text
    assert secret not in blob


def test_env_wait_overrides_dotenv_and_the_secret_stays_hidden(tmp_path: Path) -> None:
    secret = "super-secret-value"
    _need()
    bindir, log, sleep_log = _install(tmp_path)
    repo, sha = _repo(tmp_path, [("infra/docker/Dockerfile.hermes", COMMIT)])
    (repo / ".env").write_text(
        f"DEPLOY_HERMES_WAIT_S=121\nJARVISE_HERMES_API_KEY={secret}\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    _write_state(state, [_row("hermes")])
    env = _env_base()
    env["PATH"] = f"{bindir}{os.pathsep}{env.get('PATH', '')}"
    env["DOCKER_ARGV_LOG"] = str(log)
    env["DOCKER_STATE_DIR"] = str(state)
    env["DOCKER_UP_MODE"] = "fresh"
    env["DOCKER_UP_STARTED_AT"] = _rfc3339(COMMIT + 2000)
    env["SLEEP_LOG"] = str(sleep_log)
    env["DEPLOY_WINDOW_NOW_EPOCH"] = str(_bkk(3, 0, 0))
    env["DEPLOY_HERMES_SERVICES"] = "hermes"
    env["DEPLOY_HERMES_PATHS"] = "infra/docker/Dockerfile.hermes"
    env["DEPLOY_HERMES_WAIT_S"] = "200"
    proc = subprocess.run(
        [_bash(), str(HELPER), sha, str(COMMIT + 1000)],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    text = log.read_text(encoding="utf-8")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "--wait-timeout 200" in text
    assert "--wait-timeout 121" not in text
    assert secret not in proc.stdout + proc.stderr + text


def test_invalid_dotenv_wait_names_the_variable_and_hides_the_secret(tmp_path: Path) -> None:
    secret = "super-secret-value"
    _need()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".env").write_text(
        f"DEPLOY_HERMES_WAIT_S=0\nJARVISE_HERMES_API_KEY={secret}\n",
        encoding="utf-8",
    )
    env = _env_base()
    proc = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 3
    assert "invalid DEPLOY_HERMES_WAIT_S:" in proc.stderr
    assert secret not in proc.stdout + proc.stderr


@pytest.mark.parametrize("name", HERMES_SETTINGS)
@pytest.mark.parametrize("value", ("0", "-1", "abc", "", "08"))
def test_invalid_hermes_setting_exits_3(tmp_path: Path, name: str, value: str) -> None:
    _need()
    env = _env_base()
    env[name] = value
    proc = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 3
    assert f"invalid {name}:" in proc.stderr


def test_hermes_bounds_are_overridable(tmp_path: Path) -> None:
    _need()
    env = _env_base()
    env["DEPLOY_HERMES_WAIT_S"] = "901"
    over = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert over.returncode == 3
    assert "DEPLOY_HERMES_WAIT_S_MAX" in over.stderr
    env["DEPLOY_HERMES_WAIT_S_MAX"] = "901"
    ok = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert ok.returncode == 0, ok.stderr
    skew = _env_base()
    skew["DEPLOY_HERMES_CLOCK_SKEW_S"] = "301"
    skew["DEPLOY_HERMES_CLOCK_SKEW_S_MAX"] = "301"
    skew_ok = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=skew,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert skew_ok.returncode == 0, skew_ok.stderr


def test_bad_service_and_path_settings_do_not_echo_the_value(tmp_path: Path) -> None:
    _need()
    env = _env_base()
    env["DEPLOY_HERMES_SERVICES"] = "hermes;rm"
    bad = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad.returncode == 3
    assert "DEPLOY_HERMES_SERVICES" in bad.stderr
    assert "rm" not in bad.stderr
    env = _env_base()
    env["DEPLOY_HERMES_PATHS"] = "../secret-path"
    paths = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert paths.returncode == 3
    assert "DEPLOY_HERMES_PATHS" in paths.stderr
    assert "secret-path" not in paths.stderr
    env = _env_base()
    env["DEPLOY_HERMES_SERVICES"] = "hermes hermes"
    dup = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert dup.returncode == 3
    assert "duplicate 'hermes'" in dup.stderr


def test_check_settings_does_not_run_docker_or_require_paths(tmp_path: Path) -> None:
    _need()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text("#!/bin/bash\nexit 99\n", encoding="utf-8")
    (bindir / "docker").chmod(0o755)
    env = {"PATH": str(bindir)}
    proc = subprocess.run(
        [_bash(), str(HELPER), "--check-settings"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    extra = subprocess.run(
        [_bash(), str(HELPER), "--check-settings", "extra"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert extra.returncode == 2


def test_malformed_arguments_exit_2(tmp_path: Path) -> None:
    _need()
    bad_sha = subprocess.run(
        [_bash(), str(HELPER), "abc", "1"],
        cwd=tmp_path,
        env=_env_base(),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_sha.returncode == 2
    assert "40 lowercase hex" in bad_sha.stderr
    bad_start = subprocess.run(
        [_bash(), str(HELPER), "a" * 40, "0"],
        cwd=tmp_path,
        env=_env_base(),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_start.returncode == 2
    assert "positive integer" in bad_start.stderr


def test_unknown_commit_fails_closed(tmp_path: Path) -> None:
    proc, _log = _run(tmp_path, rows=[_row("hermes")], args=["b" * 40, str(COMMIT + 1000)])
    assert proc.returncode == 1
    assert "::error::" in proc.stdout
    assert "not a commit" in proc.stdout


def test_missing_path_is_dropped_without_printing_it(tmp_path: Path) -> None:
    missing = "config/not-in-this-checkout"
    proc, log = _run(
        tmp_path,
        rows=[_row("hermes", image_id=NEW, built_id=NEW)],
        paths=f"infra/docker/Dockerfile.hermes {missing}",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "dropped 1" in proc.stdout
    assert missing not in proc.stdout + proc.stderr + log
    assert " up " not in log


def test_service_is_stale_and_image_created_ok() -> None:
    same = _stale_block(f"service_is_stale {NEW} {NEW} {COMMIT} {COMMIT}")
    assert same.returncode == 1
    older = _stale_block(f"service_is_stale {NEW} {NEW} {COMMIT - 1} {COMMIT}")
    assert older.returncode == 0
    mismatch = _stale_block(f"service_is_stale {OLD} {NEW} {COMMIT} {COMMIT}")
    assert mismatch.returncode == 0
    no_commit = _stale_block(f"service_is_stale {NEW} {NEW} {COMMIT} ''")
    assert no_commit.returncode == 1
    bad = _stale_block(f"service_is_stale '' {NEW} {COMMIT} {COMMIT}")
    assert bad.returncode == 2
    exact = _stale_block("image_created_ok 95 100 5")
    assert exact.returncode == 0
    short = _stale_block("image_created_ok 94 100 5")
    assert short.returncode == 1
    junk = _stale_block("image_created_ok no 100 5")
    assert junk.returncode == 2


def test_default_list_includes_context_mcp_and_drops_mcp_example() -> None:
    text = HELPER.read_text(encoding="utf-8")
    assert "jarvise-context-mcp" in text
    assert "src/jarvise_context_mcp" in text
    default = text.split("default_paths=", 1)[1].split("\n", 1)[0]
    assert " mcp" not in f" {default} "
    assert default.strip('"').split()[-1] == "src/jarvise_context_mcp"


def _code(path: Path) -> str:
    lines: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        if " #" in line:
            line = line.split(" # ", 1)[0]
        lines.append(line)
    return "\n".join(lines)


def test_scripts_do_not_call_destructive_actions() -> None:
    for path in (WINDOW, HELPER, DEPLOY):
        code = _code(path)
        folded = code.lower()
        assert "docker exec" not in folded
        assert "--no-cache" not in code
        assert "learningyard" not in folded
        assert re.search(r"(^|[^\w-])down([^\w-]|$)", code) is None
        for line in code.splitlines():
            tokens = line.split()
            for token in tokens:
                if token == "-v":
                    assert "awk " in line or "command -v" in line, line


def test_vps_deploy_orders_the_window_and_the_hermes_recreate() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert text.index("deploy_start_epoch=$(date +%s)") < text.index("git fetch origin main")
    assert text.index("bash infra/deploy/deploy-window.sh\n") < text.index('"${COMPOSE[@]}" stop jobs web')
    healthz = text.index('bash infra/deploy/healthz-wait.sh "http://${tailscale_ip}:8080/healthz"')
    call = text.index('bash infra/deploy/hermes-redeploy.sh "${deploy_sha}" "${deploy_start_epoch}"')
    assert healthz < call
    build = text.index('"${COMPOSE[@]}" build')
    assert text.index("bash infra/deploy/deploy-window.sh --check-settings") < build
    assert text.index("bash infra/deploy/hermes-redeploy.sh --check-settings") < build
    assert text.count("healthz-wait.sh --check-settings") == 1
    assert "# >>> deploy-sha" in text and "# <<< deploy-sha" in text
    assert "resolve_deploy_sha()" in text
    assert 'git checkout -f -B main "$deploy_sha"' in text
    assert "# >>> retire-openclaw" in text and "# <<< retire-openclaw" in text
    assert "retire_openclaw_service()" in text
    assert "COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.prod.yml)" in text
    assert "--profile" not in text
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "--profile" not in workflow
    assert "timeout-minutes: 80" in workflow
    assert "cancel-in-progress: false" in workflow


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executable bit")
def test_helpers_are_executable() -> None:
    for path in (HELPER, WINDOW):
        assert path.is_file()
        assert path.stat().st_mode & stat.S_IXUSR
