"""Deploy waits for web /healthz instead of curling once."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX bash helper")

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "infra" / "deploy" / "healthz-wait.sh"
DEPLOY = ROOT / "infra" / "deploy" / "vps-deploy.sh"
OPS = ROOT / "docs" / "deploy" / "ops.md"

HEALTHY = '{"ok":true,"paper_only":true}'
SPACED = '{"ok":true,"paper_only" : true}'

SETTINGS = (
    "DEPLOY_HEALTHZ_ATTEMPTS",
    "DEPLOY_HEALTHZ_INTERVAL_S",
    "DEPLOY_HEALTHZ_TIMEOUT_S",
    "DEPLOY_HEALTHZ_CURL_MAX_TIME_S",
)

FAKE_CURL = """\
#!/bin/bash
# Test double. One response file per attempt: "http CODE" or "exit CODE", then a body.
set -euo pipefail
count_file="${CURL_COUNT_FILE:?}"
log_file="${CURL_ARGS_LOG:?}"
resp_dir="${CURL_RESP_DIR:?}"

printf '%s\\n' "$*" >> "$log_file"

n=0
if [[ -f "$count_file" ]]; then
  n=$(cat "$count_file")
fi
n=$((n + 1))
printf '%s\\n' "$n" > "$count_file"

outfile=""
write_out=""
max_time=""
prev=""
for arg in "$@"; do
  if [[ -n "$prev" ]]; then
    case "$prev" in
      -o|--output) outfile="$arg" ;;
      -w|--write-out) write_out="$arg" ;;
      --max-time|-m) max_time="$arg" ;;
    esac
    prev=""
    continue
  fi
  case "$arg" in
    --output=*|-o=*) outfile="${arg#*=}" ;;
    --write-out=*|-w=*) write_out="${arg#*=}" ;;
    --max-time=*|-m=*) max_time="${arg#*=}" ;;
    -o|--output|-w|--write-out|--max-time|-m) prev="$arg" ;;
  esac
done

# CURL_SLEEP_MAX_TIME=1 sleeps the --max-time the helper passed (a slow curl that
# honors the cap). CURL_SLEEP_S sleeps that many seconds even if --max-time is shorter.
if [[ -n "${CURL_SLEEP_MAX_TIME:-}" ]]; then
  if [[ -z "$max_time" ]]; then
    echo "fake curl: --max-time was not passed" >&2
    exit 99
  fi
  sleep "$max_time"
elif [[ -n "${CURL_SLEEP_S:-}" ]]; then
  sleep "$CURL_SLEEP_S"
fi

spec="$resp_dir/$n"
if [[ ! -f "$spec" ]]; then
  echo "fake curl: missing response $spec" >&2
  exit 99
fi
header=$(head -n 1 "$spec")
body=$(tail -n +2 "$spec")
kind=${header%% *}
code=${header#* }

if [[ "$kind" == "exit" ]]; then
  if [[ -n "$outfile" ]]; then
    : > "$outfile"
  fi
  if [[ "$write_out" == '%{http_code}' ]]; then
    printf '%s' "000"
  fi
  exit "$code"
fi

if [[ "$kind" != "http" ]]; then
  echo "fake curl: bad header $header" >&2
  exit 99
fi

if [[ -n "$outfile" ]]; then
  printf '%s' "$body" > "$outfile"
else
  printf '%s' "$body"
fi
if [[ "$write_out" == '%{http_code}' ]]; then
  printf '%s' "$code"
fi
exit 0
"""


def _prepare(tmp_path: Path, steps: list[tuple[str, str, str]]) -> None:
    curl = tmp_path / "curl"
    curl.write_text(FAKE_CURL, encoding="utf-8")
    curl.chmod(0o755)
    resp = tmp_path / "resp"
    resp.mkdir()
    for index, (kind, code, body) in enumerate(steps, start=1):
        (resp / str(index)).write_text(f"{kind} {code}\n{body}", encoding="utf-8")


def _run(
    tmp_path: Path,
    steps: list[tuple[str, str, str]],
    *,
    settings: dict[str, str] | None = None,
    use_fast_defaults: bool = True,
    timeout: float = 20,
) -> subprocess.CompletedProcess[str]:
    _prepare(tmp_path, steps)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
        "CURL_COUNT_FILE": str(tmp_path / "count"),
        "CURL_ARGS_LOG": str(tmp_path / "args"),
        "CURL_RESP_DIR": str(tmp_path / "resp"),
    }
    if use_fast_defaults:
        env.update(
            {
                "DEPLOY_HEALTHZ_ATTEMPTS": "3",
                "DEPLOY_HEALTHZ_INTERVAL_S": "1",
                "DEPLOY_HEALTHZ_TIMEOUT_S": "30",
                "DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "5",
            }
        )
    if settings:
        env.update(settings)
    return subprocess.run(
        ["bash", str(HELPER), "http://127.0.0.1:9/healthz"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=timeout,
    )


def _count(tmp_path: Path) -> int:
    path = tmp_path / "count"
    if not path.is_file():
        return 0
    raw = path.read_text(encoding="utf-8").strip()
    return int(raw or "0")


def _args(tmp_path: Path) -> str:
    path = tmp_path / "args"
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def test_success_on_first_try(tmp_path: Path) -> None:
    result = _run(tmp_path, [("http", "200", HEALTHY)])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == HEALTHY
    assert result.stdout.count(HEALTHY) == 1
    assert _count(tmp_path) == 1
    assert "attempt" not in result.stderr


def test_connection_refused_then_success(tmp_path: Path) -> None:
    steps = [("exit", "7", ""), ("exit", "7", ""), ("http", "200", HEALTHY)]
    result = _run(tmp_path, steps)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == HEALTHY
    assert result.stdout.count(HEALTHY) == 1
    assert _count(tmp_path) == 3
    assert "1/3" in result.stderr
    assert "2/3" in result.stderr
    assert "curl exit 7" in result.stderr
    assert "3/3" not in result.stderr


def test_paper_only_false_retries_then_fails(tmp_path: Path) -> None:
    body = '{"note":"true","paper_only":false,"pad":"' + ("x" * 180) + 'ENDMARKER"}'
    result = _run(tmp_path, [("http", "200", body)] * 3)
    assert result.returncode == 1
    assert result.stdout.strip() == ""
    assert _count(tmp_path) == 3
    assert "1/3" in result.stderr
    assert "3/3" in result.stderr
    assert "http 200" in result.stderr
    assert "ENDMARKER" not in result.stderr
    assert "paper_only" in result.stderr


def test_http_500_fails_after_attempts(tmp_path: Path) -> None:
    result = _run(tmp_path, [("http", "500", "unavailable")] * 3)
    assert result.returncode == 1
    assert result.stdout.strip() == ""
    assert _count(tmp_path) == 3
    assert "http 500" in result.stderr
    assert "3/3" in result.stderr
    assert result.stderr.strip().splitlines()[-1].find("http 500") >= 0


def test_missing_paper_only_fails(tmp_path: Path) -> None:
    result = _run(tmp_path, [("http", "200", '{"ok":true}')] * 3)
    assert result.returncode == 1
    assert result.stdout.strip() == ""
    assert _count(tmp_path) == 3
    assert "http 200" in result.stderr


def test_string_true_is_not_healthy(tmp_path: Path) -> None:
    body = '{"ok":true,"paper_only":"true"}'
    result = _run(tmp_path, [("http", "200", body)] * 2, settings={"DEPLOY_HEALTHZ_ATTEMPTS": "2"})
    assert result.returncode == 1
    assert result.stdout.strip() == ""
    assert _count(tmp_path) == 2
    assert "http 200" in result.stderr


def test_whitespace_around_colon_is_healthy(tmp_path: Path) -> None:
    result = _run(tmp_path, [("http", "200", SPACED)])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == SPACED
    assert _count(tmp_path) == 1


REJECTED_BODIES = [
    pytest.param('{"paper_only":true', id="malformed"),
    pytest.param('{"paper_only":false,"nested":{"paper_only":true}}', id="nested-only"),
    pytest.param('{"ok":true,"paper_only":false}', id="top-level-false"),
    pytest.param('{"ok":true,"paper_only":"true"}', id="string-true"),
    pytest.param('{"paper_only":1}', id="number-one"),
    pytest.param('[{"paper_only":true}]', id="top-level-array"),
]

ACCEPTED_BODIES = [
    pytest.param('{"ok":true,"paper_only":true,"live_trading":false}', id="extra-fields"),
    pytest.param('{"paper_only" :true}', id="space-before-colon"),
    pytest.param('{ "paper_only" : true }', id="spaces-around-key"),
    pytest.param('{\n  "ok": true,\n  "paper_only": true\n}', id="pretty"),
    pytest.param('\t{"paper_only":\ttrue}\n', id="tab-and-trailing-newline"),
]


@pytest.mark.parametrize("body", REJECTED_BODIES)
def test_only_top_level_boolean_true_is_healthy(tmp_path: Path, body: str) -> None:
    result = _run(
        tmp_path,
        [("http", "200", body)],
        settings={"DEPLOY_HEALTHZ_ATTEMPTS": "1"},
    )
    assert result.returncode == 1, result.stdout
    assert result.stdout.strip() == ""
    assert _count(tmp_path) == 1
    assert "http 200" in result.stderr


@pytest.mark.parametrize("body", ACCEPTED_BODIES)
def test_whitespace_and_extra_fields_stay_healthy(tmp_path: Path, body: str) -> None:
    result = _run(tmp_path, [("http", "200", body)])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == body.strip()
    assert _count(tmp_path) == 1


def test_missing_python3_fails_closed(tmp_path: Path) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("cat", "head", "mktemp", "rm", "sleep", "tail", "tr"):
        source = shutil.which(name)
        assert source is not None
        (tools / name).symlink_to(source)
    nested = '{"paper_only":false,"nested":{"paper_only":true}}'
    _prepare(tmp_path, [("http", "200", nested)])
    bash = shutil.which("bash")
    assert bash is not None
    result = subprocess.run(
        [bash, str(HELPER), "http://127.0.0.1:9/healthz"],
        capture_output=True,
        text=True,
        env={
            "PATH": f"{tmp_path}{os.pathsep}{tools}",
            "CURL_COUNT_FILE": str(tmp_path / "count"),
            "CURL_ARGS_LOG": str(tmp_path / "args"),
            "CURL_RESP_DIR": str(tmp_path / "resp"),
            "DEPLOY_HEALTHZ_ATTEMPTS": "3",
            "DEPLOY_HEALTHZ_INTERVAL_S": "1",
            "DEPLOY_HEALTHZ_TIMEOUT_S": "30",
            "DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "5",
        },
        check=False,
        timeout=10,
    )
    assert result.returncode == 1
    assert "python3" in result.stderr
    assert result.stdout.strip() == ""
    assert nested not in result.stdout
    assert _count(tmp_path) == 0


def _flag_values(log: str, flag: str) -> list[int]:
    return [int(value) for value in re.findall(rf"{re.escape(flag)} (\d+)", log)]


def test_curl_max_time_is_capped_to_remaining_budget(tmp_path: Path) -> None:
    started = time.monotonic()
    result = _run(
        tmp_path,
        [("exit", "7", "")] * 4,
        settings={
            "DEPLOY_HEALTHZ_ATTEMPTS": "4",
            "DEPLOY_HEALTHZ_INTERVAL_S": "1",
            "DEPLOY_HEALTHZ_TIMEOUT_S": "2",
            "DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "8",
            "CURL_SLEEP_MAX_TIME": "1",
        },
        timeout=20,
    )
    elapsed = time.monotonic() - started
    logged = _args(tmp_path)
    max_times = _flag_values(logged, "--max-time")
    connect_times = _flag_values(logged, "--connect-timeout")
    assert result.returncode == 1, result.stderr
    assert max_times, logged
    assert all(value <= 2 for value in max_times), logged
    assert all(value < 8 for value in max_times), logged
    assert connect_times == max_times, logged
    assert elapsed < 5.0, elapsed


def test_healthy_response_after_deadline_is_rejected(tmp_path: Path) -> None:
    started = time.monotonic()
    result = _run(
        tmp_path,
        [("http", "200", HEALTHY)],
        settings={
            "DEPLOY_HEALTHZ_ATTEMPTS": "4",
            "DEPLOY_HEALTHZ_INTERVAL_S": "1",
            "DEPLOY_HEALTHZ_TIMEOUT_S": "2",
            "DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "8",
            "CURL_SLEEP_S": "3",
        },
        timeout=15,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 1, result.stdout
    assert result.stdout.strip() == ""
    assert "deadline" in result.stderr
    assert _count(tmp_path) == 1
    assert elapsed < 8.0, elapsed


def test_interval_longer_than_remaining_does_not_oversleep(tmp_path: Path) -> None:
    started = time.monotonic()
    result = _run(
        tmp_path,
        [("exit", "7", "")] * 4,
        settings={
            "DEPLOY_HEALTHZ_ATTEMPTS": "4",
            "DEPLOY_HEALTHZ_INTERVAL_S": "8",
            "DEPLOY_HEALTHZ_TIMEOUT_S": "2",
            "DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "5",
        },
        timeout=20,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 1, result.stderr
    assert "deadline" in result.stderr
    assert elapsed < 5.0, elapsed
    assert _count(tmp_path) < 4


def test_attempt_budget_calls_curl_exactly_n_times(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        [("exit", "7", "")] * 4,
        settings={"DEPLOY_HEALTHZ_ATTEMPTS": "4", "DEPLOY_HEALTHZ_TIMEOUT_S": "30"},
    )
    assert result.returncode == 1
    assert _count(tmp_path) == 4
    for n in range(1, 5):
        assert f"{n}/4" in result.stderr
    assert "curl exit 7" in result.stderr.splitlines()[-1]


def test_deadline_stops_before_attempt_budget(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        [("exit", "7", "")] * 15,
        settings={
            "DEPLOY_HEALTHZ_ATTEMPTS": "15",
            "DEPLOY_HEALTHZ_INTERVAL_S": "1",
            "DEPLOY_HEALTHZ_TIMEOUT_S": "1",
        },
        timeout=8,
    )
    assert result.returncode == 1
    count = _count(tmp_path)
    assert 1 <= count < 15
    assert "deadline" in result.stderr
    assert "curl exit 7" in result.stderr


def test_curl_max_time_is_passed(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        [("http", "200", HEALTHY)],
        settings={"DEPLOY_HEALTHZ_CURL_MAX_TIME_S": "7"},
    )
    assert result.returncode == 0, result.stderr
    assert "--max-time 7" in _args(tmp_path)


def test_unset_settings_use_defaults(tmp_path: Path) -> None:
    result = _run(tmp_path, [("http", "200", HEALTHY)], use_fast_defaults=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == HEALTHY
    assert _count(tmp_path) == 1
    assert "--max-time 5" in _args(tmp_path)


@pytest.mark.parametrize("name", SETTINGS)
@pytest.mark.parametrize("value", ["0", "-1", "abc", ""])
def test_invalid_setting_exits_2(tmp_path: Path, name: str, value: str) -> None:
    result = _run(tmp_path, [("http", "200", HEALTHY)], settings={name: value})
    assert result.returncode == 2
    assert name in result.stderr
    assert _count(tmp_path) == 0


def test_helper_is_executable_and_documents_settings() -> None:
    assert HELPER.is_file()
    assert HELPER.stat().st_mode & stat.S_IXUSR
    header = HELPER.read_text(encoding="utf-8").split("set -euo pipefail", 1)[0]
    for name in SETTINGS:
        assert name in header
    assert "30" in header
    assert "90" in header


def test_vps_deploy_calls_helper_not_bare_curl() -> None:
    text = DEPLOY.read_text(encoding="utf-8")
    assert 'curl -fsS "http://${tailscale_ip}:8080/healthz"' not in text
    assert "curl -fsS" not in text
    assert 'bash infra/deploy/healthz-wait.sh "http://${tailscale_ip}:8080/healthz"' in text


def test_docs_note_running_script_is_replaced_by_git_checkout() -> None:
    header = HELPER.read_text(encoding="utf-8").split("set -euo pipefail", 1)[0]
    ops = OPS.read_text(encoding="utf-8")
    for label, text in (("helper", header), ("ops", ops)):
        assert "git checkout" in text, label
        assert "old single curl" in text, label
        assert "next deploy" in text, label


def test_ops_docs_list_settings_and_sudo_override() -> None:
    text = OPS.read_text(encoding="utf-8")
    for name in SETTINGS:
        assert name in text
    assert "sudo DEPLOY_HEALTHZ_ATTEMPTS=60 /opt/jarvise/infra/deploy/vps-deploy.sh" in text
    assert "30" in text
    assert "positive integer" in text
