#!/usr/bin/env python3
"""F2 probe: does the reviewer profile cap a real Hermes v0.23.4 /v1/runs call?

Local only. It starts a fake OpenAI-compatible upstream on 127.0.0.1, points
OPENROUTER_BASE_URL and the profile's provider base_url at it, starts a local
Hermes gateway from a source checkout, posts one /v1/runs with the explicit
provider Jarvise sends, and checks the upstream chat/completions body.
No real key and no network are used. Never run it on the VPS.

    python scripts/hermes-reviewer-cap-probe.py --hermes-src PATH [--python PY] [--profile FILE]

PY must import the Hermes checkout (its deps installed). Exit 0 when the main
call carries extra_body.max_tokens from the profile, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
LOOPBACK = "127.0.0.1"
KEY = "local-probe-key-0123456789"
BODIES: list[dict] = []


class _Upstream(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        return

    def do_GET(self) -> None:
        self._json({"data": [{"id": "gpt-6.2-sol", "context_length": 128000}]})

    def do_POST(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(size) or b"{}")
        BODIES.append({k: v for k, v in body.items() if k not in ("messages", "tools")})
        if not body.get("stream"):
            self._json(
                {
                    "id": "x",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "{}"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
                }
            )
            return
        chunks = [
            {
                "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": "{}"}, "finish_reason": None}
                ]
            },
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
            },
        ]
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in chunks:
            chunk.update(id="x", object="chat.completion.chunk", created=1, model=body.get("model"))
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def _json(self, payload: dict) -> None:
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _call(url: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hermes-src", required=True)
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--profile", default=str(PROFILE))
    args = parser.parse_args()

    upstream = HTTPServer((LOOPBACK, 0), _Upstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    fake = f"http://{LOOPBACK}:{upstream.server_address[1]}/v1"

    config = yaml.safe_load(Path(args.profile).read_text(encoding="utf-8"))
    name = config["model"]["provider"]
    expected = None
    entry = (config.get("providers") or {}).get(name)
    if isinstance(entry, dict):
        entry["base_url"] = fake
        expected = (entry.get("extra_body") or {}).get("max_tokens")
    home = tempfile.mkdtemp(prefix="hermes-cap-probe-")
    Path(home, "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    port = 18000 + os.getpid() % 1000
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("OPENAI_", "ANTHROPIC_", "OPENROUTER_", "BINANCE"))
    }
    env.update(
        HERMES_HOME=home,
        OPENROUTER_API_KEY="sk-or-probe-not-a-key",
        OPENROUTER_BASE_URL=fake,
        API_SERVER_ENABLED="true",
        API_SERVER_KEY=KEY,
        API_SERVER_HOST=LOOPBACK,
        API_SERVER_PORT=str(port),
    )
    log = open(Path(home, "gateway.log"), "w", encoding="utf-8")
    gateway = subprocess.Popen(
        [args.python, "-m", "gateway.run"], cwd=args.hermes_src, env=env, stdout=log, stderr=subprocess.STDOUT
    )
    base = f"http://{LOOPBACK}:{port}"
    try:
        for _ in range(90):
            try:
                urllib.request.urlopen(base + "/health", timeout=1)
                break
            except OSError:
                time.sleep(1)
        else:
            print("gateway did not start; see", Path(home, "gateway.log"))
            return 1
        run = _call(base + "/v1/runs", {"input": "say ok", "model": "gpt-6.2-sol", "provider": "openrouter"})
        for _ in range(60):
            state = _call(base + "/v1/runs/" + run["run_id"])
            if state.get("status") in ("completed", "failed", "cancelled"):
                break
            time.sleep(1)
    finally:
        gateway.terminate()
        try:
            gateway.wait(10)
        except subprocess.TimeoutExpired:
            gateway.kill()
    main_calls = [b for b in BODIES if b.get("stream")]
    print(json.dumps({"expected_max_tokens": expected, "status": state.get("status"), "upstream": BODIES}))
    ok = (
        bool(main_calls) and expected is not None and all(b.get("max_tokens") == expected for b in main_calls)
    )
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
