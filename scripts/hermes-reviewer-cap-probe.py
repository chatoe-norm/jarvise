#!/usr/bin/env python3
"""F2 gate: count every paid call one reviewer run makes on a real Hermes v0.23.4 gateway.

Local only, never on the VPS, no real key, no network. It lays out HERMES_HOME
the way the hermes container does (a default profile plus profiles/reviewer
installed by infra/docker/install_hermes_reviewer_profile.py), points every
OpenRouter base URL at a fake upstream on 127.0.0.1, starts the gateway from a
v0.23.4 source checkout with an allowlisted environment, and posts the exact
/p/reviewer/v1/runs body hermes-ingest sends. The upstream records EVERY
request (GET and POST, any path) and plays one scenario:

  stop          one normal completion
  length        every completion stops at the length limit
  error5xx      the first call gets HTTP 500, later calls complete
  error5xx_all  every call gets HTTP 500
  rate429_all   every call gets HTTP 429
  drop          the first call streams one chunk and drops the connection
  drop_all      every call streams one chunk and drops the connection
  empty_all     every call completes with empty content and zero output tokens

A POST is a model call that may bill. The gate passes when every scenario
makes exactly the calls listed in EXPECTED and every model call carries the
profile's extra_body.max_tokens. The report is written as JSON.

    python scripts/hermes-reviewer-cap-probe.py --hermes-src PATH [--python PY]
        [--profile FILE] [--report FILE] [--scenario NAME ...]
"""

from __future__ import annotations

import argparse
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
SOUL = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "SOUL.md"
INSTALLER = ROOT / "infra" / "docker" / "install_hermes_reviewer_profile.py"
LOOPBACK = "127.0.0.1"
KEY = "local-probe-api-key-0123456789abcdef"
# Model calls (POSTs) one run may make, by scenario. Any other count fails the gate.
EXPECTED = {
    "stop": 1,
    "length": 2,
    "error5xx": 2,
    "error5xx_all": 2,
    "rate429_all": 1,
    "drop": 2,
    "drop_all": 2,
    "empty_all": 1,
}
# docs/ops/hermes-reviewer.md derives the per-run cost bound from this number.
MAX_MODEL_CALLS_PER_RUN = 2
SCENARIOS = tuple(EXPECTED)
# The only variables the gateway sees. The box environment (tokens, keys) never reaches it.
ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "TZ", "PYTHONDONTWRITEBYTECODE")
SETTLE_S = 6.0


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    scenario = "stop"
    seen: list[dict[str, Any]] = []
    lock = threading.Lock()

    def log_message(self, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._record("GET", None)
        self._json(200, {"data": [{"id": "gpt-6.2-sol", "context_length": 400000}]})

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        index = self._record("POST", body)
        fail = self.scenario.endswith("_all") or index == 0
        if self.scenario.startswith("error5xx") and fail:
            self._json(500, {"error": {"message": "probe 500", "code": 500}})
            return
        if self.scenario == "rate429_all":
            self._json(429, {"error": {"message": "probe 429", "code": 429}})
            return
        finish = "length" if self.scenario == "length" else "stop"
        text = "" if self.scenario == "empty_all" else "{}"
        out = 0 if self.scenario == "empty_all" else 1
        if not body.get("stream"):
            self._json(
                200,
                {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": text},
                            "finish_reason": finish,
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": out, "total_tokens": 5 + out},
                },
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        first = {
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]
        }
        self._chunk(first, body)
        if self.scenario.startswith("drop") and fail:
            self.wfile.flush()
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        last = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 5, "completion_tokens": out, "total_tokens": 5 + out},
        }
        self._chunk(last, body)
        self.wfile.write(b"data: [DONE]\n\n")

    def _record(self, method: str, body: dict[str, Any] | None) -> int:
        with self.lock:
            posts = sum(1 for item in self.seen if item["method"] == "POST")
            entry: dict[str, Any] = {"method": method, "path": self.path}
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
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK, 0))
        return int(sock.getsockname()[1])


def _layout(home: Path, profile: Path, fake: str, port: int) -> int | None:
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
    return cap if isinstance(cap, int) else None


def run_scenario(name: str, hermes_src: str, python: str, profile: Path) -> dict[str, Any]:
    _Upstream.scenario = name
    _Upstream.seen = []
    upstream = ThreadingHTTPServer((LOOPBACK, 0), _Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    fake = f"http://{LOOPBACK}:{upstream.server_address[1]}/v1"
    home = Path(tempfile.mkdtemp(prefix=f"hermes-cap-{name}-"))
    port = _free_port()
    cap = _layout(home, profile, fake, port)
    env = {k: v for k, v in os.environ.items() if k in ENV_ALLOW}
    env.update(HOME=str(home), HERMES_HOME=str(home))
    with open(home / "gateway.log", "w", encoding="utf-8") as log:
        gateway = subprocess.Popen(
            [python, "-m", "gateway.run"], cwd=hermes_src, env=env, stdout=log, stderr=subprocess.STDOUT
        )
    base = f"http://{LOOPBACK}:{port}"
    started = time.monotonic()
    state: dict[str, Any] = {}
    try:
        for _ in range(120):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(1)
        else:
            return {"scenario": name, "error": "gateway did not start", "log": str(home / "gateway.log")}
        body = {
            "input": "say ok",
            "instructions": "Answer with one JSON object.",
            "provider": "openrouter",
            "model": "gpt-6.2-sol",
        }
        try:
            run = _call(base + "/p/reviewer/v1/runs", body)
        except urllib.error.HTTPError as exc:
            return {"scenario": name, "error": f"create {exc.code}", "log": str(home / "gateway.log")}
        for _ in range(300):
            state = _call(base + "/p/reviewer/v1/runs/" + run["run_id"])
            if state.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(1)
        time.sleep(SETTLE_S)  # any late auxiliary call lands inside the window
    finally:
        gateway.terminate()
        try:
            gateway.wait(15)
        except subprocess.TimeoutExpired:
            gateway.kill()
        upstream.shutdown()
    posts = [item for item in _Upstream.seen if item["method"] == "POST"]
    capped = [item for item in posts if item["body"].get("max_tokens") == cap]
    ok = (
        cap is not None
        and len(posts) == EXPECTED[name] <= MAX_MODEL_CALLS_PER_RUN
        and len(capped) == len(posts)
        and all(item["tools"] == 0 for item in posts)
    )
    return {
        "scenario": name,
        "status": state.get("status"),
        "cap": cap,
        "model_calls": len(posts),
        "expected_model_calls": EXPECTED[name],
        "seconds": round(time.monotonic() - started),
        "all_capped": len(capped) == len(posts),
        "max_message_bytes": max((item["message_bytes"] for item in posts), default=0),
        "requests": _Upstream.seen,
        "pass": ok,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hermes-src", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--profile", default=str(PROFILE))
    parser.add_argument("--report", default="")
    parser.add_argument("--scenario", action="append", choices=SCENARIOS)
    args = parser.parse_args()
    results = [
        run_scenario(name, args.hermes_src, args.python, Path(args.profile))
        for name in (args.scenario or SCENARIOS)
    ]
    commit = subprocess.run(
        ["git", "-C", args.hermes_src, "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    ).stdout.strip()
    sdk = subprocess.run(
        [args.python, "-c", "import openai, sys; print(openai.__version__, sys.version.split()[0])"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.split()
    profile = Path(args.profile).resolve()
    shown = profile.relative_to(ROOT) if profile.is_relative_to(ROOT) else profile
    report = {
        "hermes_commit": commit,
        "openai_sdk": sdk[:1],
        "python": sdk[1:],
        "max_model_calls_per_run": MAX_MODEL_CALLS_PER_RUN,
        "profile": str(shown),
        "results": results,
        "pass": all(item.get("pass") for item in results),
    }
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    print(text)
    print("PASS" if report["pass"] else "FAIL")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
