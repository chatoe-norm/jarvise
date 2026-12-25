#!/usr/bin/env python3
"""F2 gate: count every paid call one reviewer run makes on a real Hermes v0.23.4 gateway.

Local only, never on the VPS, no real key, no network. It lays out HERMES_HOME
the way the hermes container does (a default profile plus profiles/reviewer
installed by infra/docker/install_hermes_reviewer_profile.py), points every
OpenRouter base URL at a fake upstream on 127.0.0.1, starts the gateway with an
allowlisted environment, and drives /p/reviewer/v1/runs the way hermes-ingest
does: create, poll, and stop at REVIEWER_TIMEOUT_S. The upstream records EVERY
request (GET and POST, any path).

Two targets:

  --hermes-src PATH   a v0.23.4 source checkout, run with --python
  --rootfs PATH       the production image (Dockerfile.hermes FROM digest,
                      plus its jarvise layers) unpacked to PATH; the gateway
                      runs there as the image runs it ("hermes gateway run",
                      HERMES_HOME=/opt/data) inside an unprivileged user,
                      mount and pid namespace (unshare -rmpf + chroot). The
                      namespace user is uid 0, so HERMES_ALLOW_ROOT_GATEWAY=1
                      is the one variable production does not set

A scenario is the upstream's answer to each model call in turn; the last one
repeats for any further call:

  ok        a normal completion          length   stops at the length limit
  e500      HTTP 500                     e429     HTTP 429
  drop      one chunk, then the TCP connection drops
  empty     empty content, zero output tokens
  hang      accepts the request and answers nothing until HANG_S
  reason    completes; 900 output tokens of which 800 are reasoning tokens
  reason_cut  stops at the length limit with no visible text; every output
            token is a reasoning token
  full      stops at the length limit with a full-cap answer: max_tokens
            bytes of text and max_tokens output tokens
  full_ok   completes with a full-cap answer

Some scenarios send a 32 KiB bundle (the REVIEWER_MAX_BODY_BYTES ceiling) or
advertise a small context window, so compression would run if it could.

A POST is a model call that may bill. The gate passes when every scenario makes
exactly the calls in EXPECTED (never more than MAX_MODEL_CALLS_PER_RUN), every
model call carries the profile's max_tokens and no tools and no other output
bound, the prompt overhead stays under REVIEWER_PROMPT_OVERHEAD_BYTES, the
reasoning run reports its reasoning tokens inside output_tokens, and Hermes did
not rewrite the installed profile. The report is written as JSON.

    python scripts/hermes-reviewer-cap-probe.py (--hermes-src PATH [--python PY] | --rootfs PATH)
        [--profile FILE] [--report FILE] [--scenario NAME ...]
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jarvise_intel.hermes_profile import (  # noqa: E402
    REVIEWER_MAX_MODEL_CALLS_PER_RUN,
    REVIEWER_PROMPT_OVERHEAD_BYTES,
)
from jarvise_intel.review import _INSTRUCTIONS  # noqa: E402
from jarvise_intel.review_settings import DEFAULT_REVIEW_TIMEOUT_S, MAX_REVIEW_BODY_BYTES  # noqa: E402

PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
INSTALLER = ROOT / "infra" / "docker" / "install_hermes_reviewer_profile.py"
LOOPBACK = "127.0.0.1"
KEY = "local-probe-api-key-0123456789abcdef"
# hermes-ingest stops a run at REVIEWER_TIMEOUT_S (default 60 s).
DEADLINE_S = float(DEFAULT_REVIEW_TIMEOUT_S)
HANG_S = 150.0
# Calls are counted until this long after the run ends (or after a hang closes).
SETTLE_S = 8.0
OBSERVE_HANG_S = HANG_S + 20.0
REASONING_TOKENS = 800
REASON_OUTPUT_TOKENS = 900
SMALL_CONTEXT = 64_000
IMAGE_PATH = (
    "/opt/hermes/bin:/opt/hermes/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
)


@dataclass(frozen=True)
class Scenario:
    calls: tuple[str, ...]
    expected: int
    big: bool = False
    context: int = 400_000


# Model calls (POSTs) one run may make, by scenario. Any other count fails the gate.
# Round 7: the profile sets model.streaming false. With streaming on (round 6),
# a failed stream was re-sent once as a non-stream call and a length stop then
# added a call: e500_then_length made 3 calls on the production image. A length
# stop ends the one-iteration turn with no answer, so Hermes asks for a summary
# (call 2) and retries an empty summary once (call 3).
SCENARIOS: dict[str, Scenario] = {
    "stop": Scenario(("ok",), 1),
    "length": Scenario(("length",), 2),
    "error5xx": Scenario(("e500", "ok"), 1),
    "error5xx_all": Scenario(("e500",), 1),
    "rate429_all": Scenario(("e429",), 1),
    "drop": Scenario(("drop", "ok"), 1),
    "drop_all": Scenario(("drop",), 1),
    "empty_all": Scenario(("empty",), 1),
    # Round 7: two faults in one run.
    "e500_then_length": Scenario(("e500", "length"), 1),
    "drop_then_length": Scenario(("drop", "length"), 1),
    "length_then_e500": Scenario(("length", "e500"), 2),
    "length_then_drop": Scenario(("length", "drop"), 2),
    "e429_then_e500": Scenario(("e429", "e500"), 1),
    "e500_then_drop": Scenario(("e500", "drop"), 1),
    "drop_then_e500": Scenario(("drop", "e500"), 1),
    "empty_then_length": Scenario(("empty", "length"), 1),
    "length_then_empty": Scenario(("length", "empty"), 3),
    # Round 7: a call that hangs past the ingest deadline.
    "hang": Scenario(("hang", "ok"), 1),
    "hang_all": Scenario(("hang",), 1),
    # Round 7: reasoning tokens, a max-size bundle, a small context window.
    "reasoning": Scenario(("reason",), 1),
    # Reasoning used the whole budget: length with no visible text.
    "reasoning_cut": Scenario(("reason_cut",), 3),
    "big_stop": Scenario(("ok",), 1, big=True),
    "big_length": Scenario(("length",), 2, big=True),
    "big_small_context": Scenario(("ok",), 1, big=True, context=SMALL_CONTEXT),
    # Round 9: the first call returns a full-cap answer. The resend check
    # measures how much of the earlier answers each later call sends again.
    "full_stop": Scenario(("full_ok",), 1, big=True),
    "full_length": Scenario(("full",), 2, big=True),
    "full_length_then_empty": Scenario(("full", "empty"), 3, big=True),
}
# docs/ops/hermes-reviewer.md derives the per-run cost bound from this number.
MAX_MODEL_CALLS_PER_RUN = REVIEWER_MAX_MODEL_CALLS_PER_RUN
# The only host variables the gateway sees. The box environment (tokens, keys) never reaches it.
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ", "PYTHONDONTWRITEBYTECODE")


def filler(size: int) -> str:
    """size bytes of varied ASCII text. A run of one character trips Hermes'
    repeated-text guard, which would end the run after one call."""
    words: list[str] = []
    total = 0
    index = 0
    while total < size:
        word = hashlib.sha256(str(index).encode()).hexdigest()[: 4 + index % 9]
        words.append(word)
        total += len(word) + 1
        index += 1
    return " ".join(words)[:size]


def big_bundle() -> str:
    """A bundle-shaped JSON string of exactly MAX_REVIEW_BODY_BYTES bytes, as hermes-ingest sends it."""
    head = '{"pad":"'
    tail = '"}'
    return head + "x" * (MAX_REVIEW_BODY_BYTES - len(head) - len(tail)) + tail


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    scenario = SCENARIOS["stop"]
    seen: list[dict[str, Any]] = []
    lock = threading.Lock()
    closing = threading.Event()

    def log_message(self, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._record("GET", None)
        self._json(200, {"data": [{"id": "gpt-6.2-sol", "context_length": self.scenario.context}]})

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        index = self._record("POST", body)
        calls = self.scenario.calls
        action = calls[min(index, len(calls) - 1)]
        if action == "hang":
            self.closing.wait(HANG_S)
            self.close_connection = True
            return
        if action == "e500":
            self._json(500, {"error": {"message": "probe 500", "code": 500}})
            return
        if action == "e429":
            self._json(429, {"error": {"message": "probe 429", "code": 429}})
            return
        finish = "length" if action in ("length", "reason_cut", "full") else "stop"
        text = "" if action in ("empty", "reason_cut") else "{}"
        out = {"empty": 0, "reason": REASON_OUTPUT_TOKENS, "reason_cut": REASON_OUTPUT_TOKENS}.get(action, 1)
        if action in ("full", "full_ok"):
            # Round 9: an answer as long as the cap allows (one byte per token).
            out = int(body.get("max_tokens") or 0)
            text = filler(out)
        usage: dict[str, Any] = {"prompt_tokens": 5, "completion_tokens": out, "total_tokens": 5 + out}
        if action == "reason":
            usage["completion_tokens_details"] = {"reasoning_tokens": REASONING_TOKENS}
        if action == "reason_cut":
            usage["completion_tokens_details"] = {"reasoning_tokens": REASON_OUTPUT_TOKENS}
        if not body.get("stream"):
            message: dict[str, Any] = {"role": "assistant", "content": text}
            if action in ("reason", "reason_cut"):
                message["reasoning"] = "r" * 64
            self._json(
                200,
                {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model"),
                    "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                    "usage": usage,
                },
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        if action in ("reason", "reason_cut"):
            self._chunk(
                {"choices": [{"index": 0, "delta": {"role": "assistant", "reasoning": "r" * 64}}]}, body
            )
        first = {
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]
        }
        self._chunk(first, body)
        if action == "drop":
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        self._chunk({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage}, body)
        self.wfile.write(b"data: [DONE]\n\n")

    def _record(self, method: str, body: dict[str, Any] | None) -> int:
        with self.lock:
            posts = sum(1 for item in self.seen if item["method"] == "POST")
            entry: dict[str, Any] = {"method": method, "path": self.path, "t": round(time.monotonic(), 1)}
            if body is not None:
                entry["body"] = {k: v for k, v in body.items() if k not in ("messages", "tools", "input")}
                entry["messages"] = len(body.get("messages") or [])
                entry["message_bytes"] = len(
                    json.dumps(body.get("messages") or [], ensure_ascii=False).encode()
                )
                entry["tools"] = len(body.get("tools") or [])
            self.seen.append(entry)
            return posts

    def _chunk(self, chunk: dict[str, Any], body: dict[str, Any]) -> None:
        chunk.update(id="x", object="chat.completion.chunk", created=1, model=body.get("model"))
        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _call(url: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {
        "Authorization": "Bearer " + KEY,
        "Content-Type": "application/json",
        "Idempotency-Key": "probe",
    }
    req = urllib.request.Request(
        url, data=data, headers=headers, method="POST" if data is not None else "GET"
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _layout(home: Path, profile: Path, fake: str, port: int) -> tuple[int | None, str]:
    """Default profile plus the installed reviewer profile, all OpenRouter URLs on the fake."""
    default = {
        "model": {"default": "gpt-6.2-sol", "provider": "openrouter"},
        "fallback_providers": [],
        "memory": {"memory_enabled": False, "user_profile_enabled": False},
        "platform_toolsets": {"api_server": []},
        "platforms": {"api_server": {"enabled": True}},
        "auxiliary": {"free_only": True, "title_generation": {"enabled": False}},
    }
    (home / "config.yaml").write_text(yaml.safe_dump(default), encoding="utf-8")
    (home / ".env").write_text(
        f"API_SERVER_ENABLED=true\nAPI_SERVER_KEY=default-{KEY}\nAPI_SERVER_HOST={LOOPBACK}\n"
        f"API_SERVER_PORT={port}\nOPENROUTER_API_KEY=sk-or-probe-not-a-key\nOPENROUTER_BASE_URL={fake}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [sys.executable, str(INSTALLER), "--home", str(home), "--source", str(profile.parent)], check=True
    )
    installed = home / "profiles" / "reviewer" / "config.yaml"
    config = yaml.safe_load(installed.read_text(encoding="utf-8"))
    entry = (config.get("providers") or {}).get(config["model"]["provider"])
    cap = None
    if isinstance(entry, dict):
        entry["base_url"] = fake
        cap = (entry.get("extra_body") or {}).get("max_tokens")
    installed.write_text(yaml.safe_dump(config), encoding="utf-8")
    (home / "profiles" / "reviewer" / ".env").write_text(
        f"API_SERVER_KEY={KEY}\nOPENROUTER_API_KEY=sk-or-probe-not-a-key\nOPENROUTER_BASE_URL={fake}\n",
        encoding="utf-8",
    )
    return (cap if isinstance(cap, int) else None), _sha(installed)


def _start(target: dict[str, str], home: Path, log: Any) -> subprocess.Popen[bytes]:
    if "rootfs" not in target:
        env = {k: v for k, v in os.environ.items() if k in ENV_ALLOW}
        env.update(HOME=str(home), HERMES_HOME=str(home))
        return subprocess.Popen(
            [target["python"], "-m", "gateway.run"],
            cwd=target["src"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    # Production image: the image's own env for the gateway, nothing from the host.
    image_env = [
        f"PATH={IMAGE_PATH}",
        "PYTHONUNBUFFERED=1",
        "PYTHONDONTWRITEBYTECODE=1",
        "HERMES_HOME=/opt/data",
        "HOME=/opt/data",
        "HERMES_WRITE_SAFE_ROOT=/opt/data",
        "XDG_RUNTIME_DIR=/tmp/hermes-runtime",
        "PYTHONPATH=/opt/jarvise/src",
        "LANG=C.UTF-8",
        # The namespace maps the box user to uid 0, and the image refuses a root
        # gateway; production drops to the hermes user. Nothing else differs.
        "HERMES_ALLOW_ROOT_GATEWAY=1",
    ]
    script = (
        'set -e; R="$1"; H="$2"; shift 2; mount -t proc proc "$R/proc"; mount --rbind /dev "$R/dev"; '
        'mount --bind "$H" "$R/opt/data"; mkdir -p "$R/tmp/hermes-runtime"; '
        'exec /usr/sbin/chroot "$R" /usr/bin/env -i "$@" /bin/sh -c '
        "'cd /opt/data && exec /opt/hermes/.venv/bin/hermes gateway run'"
    )
    return subprocess.Popen(
        [
            "unshare",
            "-rmpf",
            "--kill-child",
            "/bin/sh",
            "-c",
            script,
            "sh",
            target["rootfs"],
            str(home),
            *image_env,
        ],
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
        stdout=log,
        stderr=subprocess.STDOUT,
    )


def resend_within_envelope(grown: list[int], cap: int | None) -> bool:
    """Round 9: call n (from 0) carries at most the overhead and n earlier
    full-cap answers beyond the input, the resend the worst case prices
    (hermes_profile.worst_case_run_tokens). grown is each call's message bytes
    beyond the input."""
    if cap is None:
        return False
    return all(extra <= REVIEWER_PROMPT_OVERHEAD_BYTES + index * cap for index, extra in enumerate(grown))


def report_passes(results: list[dict[str, Any]]) -> bool:
    """The gate: at least one case ran and every case passed."""
    return bool(results) and all(item.get("pass") for item in results)


def call_count_ok(calls: int, expected: int) -> bool:
    """The scenario's POST count: its expected count (or any, for -1) within 1..max.

    A case with no upstream call proves nothing, so it fails (r7 LOW 5).
    """
    if expected >= 0 and calls != expected:
        return False
    return 1 <= calls <= MAX_MODEL_CALLS_PER_RUN


def run_scenario(name: str, target: dict[str, str], profile: Path) -> dict[str, Any]:
    scenario = SCENARIOS[name]
    _Upstream.scenario = scenario
    _Upstream.seen = []
    _Upstream.closing = threading.Event()
    upstream = ThreadingHTTPServer((LOOPBACK, 0), _Upstream)
    upstream.daemon_threads = True
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    fake = f"http://{LOOPBACK}:{upstream.server_address[1]}/v1"
    home = Path(tempfile.mkdtemp(prefix=f"hermes-cap-{name}-"))
    os.chmod(home, 0o755)
    port = _free_port()
    cap, installed_sha = _layout(home, profile, fake, port)
    with open(home / "gateway.log", "w", encoding="utf-8") as log:
        gateway = _start(target, home, log)
    base = f"http://{LOOPBACK}:{port}"
    state: dict[str, Any] = {}
    stopped = False
    input_text = big_bundle() if scenario.big else "say ok"
    try:
        for _ in range(180):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(1)
        else:
            return {"scenario": name, "error": "gateway did not start", "log": str(home / "gateway.log")}
        started = time.monotonic()
        body = {
            "input": input_text,
            "instructions": _INSTRUCTIONS,
            "provider": "openrouter",
            "model": "gpt-6.2-sol",
        }
        try:
            run = _call(base + "/p/reviewer/v1/runs", body)
        except urllib.error.HTTPError as exc:
            return {"scenario": name, "error": f"create {exc.code}", "log": str(home / "gateway.log")}
        run_url = base + "/p/reviewer/v1/runs/" + run["run_id"]
        while True:
            state = _call(run_url)
            if state.get("status") in ("completed", "failed", "cancelled"):
                break
            if not stopped and time.monotonic() - started >= DEADLINE_S:
                # hermes-ingest's stop at its deadline (gateway.stop_run).
                try:
                    _call(run_url + "/stop", {})
                except urllib.error.HTTPError:
                    pass
                stopped = True
            if time.monotonic() - started >= DEADLINE_S + 60:
                break
            time.sleep(1)
        ended = time.monotonic() - started
        observe = OBSERVE_HANG_S if "hang" in scenario.calls else ended + SETTLE_S
        while time.monotonic() - started < observe:
            time.sleep(0.5)
        _Upstream.closing.set()
        time.sleep(SETTLE_S if "hang" in scenario.calls else 0)
        seconds = round(time.monotonic() - started)
    finally:
        _Upstream.closing.set()
        gateway.terminate()
        try:
            gateway.wait(15)
        except subprocess.TimeoutExpired:
            gateway.kill()
        upstream.shutdown()
    served_after = _sha(home / "profiles" / "reviewer" / "config.yaml")
    posts = [item for item in _Upstream.seen if item["method"] == "POST"]
    capped = [item for item in posts if item["body"].get("max_tokens") == cap]
    other_bounds = [
        key
        for item in posts
        for key in ("max_completion_tokens", "max_output_tokens", "reasoning", "reasoning_effort", "thinking")
        if key in item["body"]
    ]
    input_bytes = len(json.dumps(input_text, ensure_ascii=False).encode())
    # The first call's prompt beyond the input; later calls may add earlier answers.
    overhead = posts[0]["message_bytes"] - input_bytes if posts else 0
    grown = [item["message_bytes"] - input_bytes for item in posts]
    resend_ok = resend_within_envelope(grown, cap)
    usage = state.get("usage") if isinstance(state.get("usage"), dict) else {}
    reasoning_ok = name != "reasoning" or usage.get("output_tokens") == REASON_OUTPUT_TOKENS
    checks = {
        "count": call_count_ok(len(posts), scenario.expected),
        "capped": cap is not None and len(capped) == len(posts),
        "no_tools": all(item["tools"] == 0 for item in posts),
        "no_other_output_bound": other_bounds == [],
        "overhead": overhead <= REVIEWER_PROMPT_OVERHEAD_BYTES,
        "resend_within_envelope": resend_ok,
        "reasoning_in_output": reasoning_ok,
        "no_stream": all(not item["body"].get("stream") for item in posts),
        "profile_unchanged": served_after == installed_sha,
    }
    return {
        "scenario": name,
        "calls": list(scenario.calls),
        "big_bundle": scenario.big,
        "context_length": scenario.context,
        "status": state.get("status"),
        "stopped_at_deadline": stopped,
        "usage": usage,
        "cap": cap,
        "model_calls": len(posts),
        "expected_model_calls": scenario.expected,
        "seconds": seconds,
        "max_message_bytes": max((item["message_bytes"] for item in posts), default=0),
        "prompt_overhead_bytes": overhead,
        "message_bytes_beyond_input": grown,
        "other_output_bounds": other_bounds,
        "checks": checks,
        "requests": _Upstream.seen,
        "pass": all(checks.values()),
    }


def _image_facts(rootfs: Path) -> dict[str, Any]:
    run = [
        "unshare",
        "-rm",
        "/usr/sbin/chroot",
        str(rootfs),
        "/opt/hermes/.venv/bin/python",
        "-c",
        "import openai, sys; print(openai.__version__, sys.version.split()[0])",
    ]
    out = subprocess.run(run, capture_output=True, text=True, check=False).stdout.split()
    manifest = rootfs.parent / "manifest.json"
    patched = (
        "gateway/run_turn_runner.py",
        "gateway/platforms/api_server_runs.py",
        "gateway/session_results.py",
    )
    return {
        "image_manifest_sha256": _sha(manifest) if manifest.is_file() else None,
        "openai_sdk": out[:1],
        "python": out[1:],
        "patched_files_sha256": {p: _sha(rootfs / "opt" / "hermes" / p) for p in patched},
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument("--hermes-src")
    where.add_argument("--rootfs")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--profile", default=str(PROFILE))
    parser.add_argument("--report", default="")
    parser.add_argument("--scenario", action="append", choices=tuple(SCENARIOS))
    parser.add_argument(
        "--sweep",
        default="",
        help="comma-separated actions: also run every sequence of --depth of them (expected: at most the max)",
    )
    parser.add_argument("--depth", type=int, default=3)
    parser.add_argument(
        "--shard", default="0/1", help="K/N: run every Nth sweep sequence from K (parallel runs)"
    )
    args = parser.parse_args()
    try:
        shard, shards = (int(part) for part in args.shard.split("/"))
    except ValueError:
        parser.error("--shard must be K/N")
    if not 0 <= shard < shards:
        # r8 LOW 5: a shard outside 0..N-1 runs nothing.
        parser.error("--shard K/N needs 0 <= K < N")
    if args.rootfs:
        target = {"rootfs": str(Path(args.rootfs).resolve())}
    else:
        target = {"src": args.hermes_src, "python": args.python}
    names = args.scenario or list(SCENARIOS)
    if args.sweep:
        actions = args.sweep.split(",")
        names = []
        for index, seq in enumerate(itertools.product(actions, repeat=args.depth)):
            if index % shards != shard:
                continue
            name = "sweep:" + ",".join(seq)
            SCENARIOS[name] = Scenario(tuple(seq), -1)
            names.append(name)
    results = []
    for name in names:
        result = run_scenario(name, target, Path(args.profile))
        print(name, result.get("model_calls"), "PASS" if result.get("pass") else "FAIL", flush=True)
        results.append(result)
    profile = Path(args.profile).resolve()
    shown = profile.relative_to(ROOT) if profile.is_relative_to(ROOT) else profile
    report: dict[str, Any] = {
        "target": "image" if args.rootfs else "source",
        "sweep": {"actions": args.sweep.split(","), "depth": args.depth, "shard": args.shard}
        if args.sweep
        else None,
        "max_model_calls_per_run": MAX_MODEL_CALLS_PER_RUN,
        "profile": str(shown),
        "profile_sha256": _sha(profile),
        "deadline_s": DEADLINE_S,
        "results": results,
        # r8 LOW 5: a report with no case proves nothing (all([]) is true).
        "pass": report_passes(results),
    }
    if args.rootfs:
        report.update(_image_facts(Path(args.rootfs)))
    else:
        report["hermes_commit"] = subprocess.run(
            ["git", "-C", args.hermes_src, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
        ).stdout.strip()
        sdk = subprocess.run(
            [args.python, "-c", "import openai, sys; print(openai.__version__, sys.version.split()[0])"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        report.update(openai_sdk=sdk[:1], python=sdk[1:])
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print("PASS" if report["pass"] else "FAIL")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
