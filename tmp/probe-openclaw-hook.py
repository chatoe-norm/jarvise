"""Probe OpenClaw /hooks/agent without printing the token or starting a real turn."""

import subprocess
import urllib.error
import urllib.request
from pathlib import Path

raw = subprocess.check_output(
    [
        "docker",
        "inspect",
        "-f",
        "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
        "jarvise-openclaw-1",
    ],
    text=True,
)
ip = raw.split()[0]
url = f"http://{ip}:18789/hooks/agent"
print("target", url)
token = Path("/opt/jarvise/data/openclaw/hook-token").read_text(encoding="utf-8").strip()
req = urllib.request.Request(
    url,
    data=b"{}",
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    },
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read(500).decode("utf-8", "replace")
        print("status", resp.status)
        print("body", body[:300])
except urllib.error.HTTPError as exc:
    body = exc.read(500).decode("utf-8", "replace")
    print("status", exc.code)
    print("body", body[:300])
