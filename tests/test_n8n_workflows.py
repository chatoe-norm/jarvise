"""n8n workflows that wake an OpenClaw agent must wait for that run."""

import json
import os
import re
import stat
import subprocess
from pathlib import Path

from jarvise.jobs import JOB_TIMEOUTS_S

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "infra" / "n8n" / "workflows"
COMPOSE = ROOT / "docker-compose.yml"
PROD = ROOT / "docker-compose.prod.yml"


def _service_block(text: str, service: str) -> str:
    match = re.search(rf"^  {service}:\n(.*?)(?=^  [a-z][\w-]*:\n|^networks:\n|\Z)", text, re.M | re.S)
    assert match, f"service {service!r} not found"
    return match.group(1)


def _networks(block: str) -> set[str]:
    match = re.search(r"^    networks: \[(.*)\]", block, re.M)
    assert match, "networks list missing"
    return {part.strip() for part in match.group(1).split(",") if part.strip()}


def test_openclaw_network_excludes_redis_jobs_web() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    openclaw = _networks(_service_block(text, "openclaw"))
    assert openclaw == {"openclaw_net"}
    for isolated in ("redis", "jobs", "web"):
        assert "openclaw_net" not in _networks(_service_block(text, isolated))
        assert openclaw.isdisjoint(_networks(_service_block(text, isolated)))
    for shared in ("n8n", "qdrant"):
        nets = _networks(_service_block(text, shared))
        assert "openclaw_net" in nets
        assert "jarvise_net" in nets
    block = _service_block(text, "openclaw")
    assert "mem_limit: 4g" in block
    assert "cpus: 2.0" in block
    assert "NODE_OPTIONS=--max-old-space-size=3072" in block
    assert "stop_grace_period: 90s" in block
    assert "REDIS_URL" not in block
    prod = PROD.read_text(encoding="utf-8")
    assert "${TAILSCALE_IP:?Set TAILSCALE_IP to the VPS Tailscale IPv4}:${OPENCLAW_PORT:-18789}:18789" in prod


def test_openclaw_mcp_servers_exclude_redis() -> None:
    """mcpServers must not launch a Redis MCP; compose openclaw has no REDIS_URL."""
    cfg = json.loads((ROOT / "config" / "openclaw" / "openclaw.json").read_text(encoding="utf-8"))
    servers = cfg.get("mcpServers") or {}
    assert isinstance(servers, dict)
    for name, entry in servers.items():
        blob = " ".join(
            [
                str(name),
                str((entry or {}).get("command") or ""),
                *([str(a) for a in (entry or {}).get("args") or []]),
            ]
        ).lower()
        assert "redis" not in blob, name
        assert "redis_url" not in blob, name
    block = _service_block(COMPOSE.read_text(encoding="utf-8"), "openclaw")
    assert "REDIS_URL" not in block


def test_jobs_workflows_send_token_placeholder() -> None:
    files = sorted(WORKFLOWS.glob("*.json"))
    callers: list[str] = []
    for path in files:
        workflow = json.loads(path.read_text(encoding="utf-8"))
        for node in workflow.get("nodes", []):
            if node.get("type") != "n8n-nodes-base.httpRequest":
                continue
            params = node.get("parameters") or {}
            url = params.get("url")
            if not isinstance(url, str) or "jobs:8090" not in url:
                continue
            headers = {
                item.get("name"): item.get("value")
                for item in (params.get("headerParameters") or {}).get("parameters") or []
            }
            assert headers.get("X-Jarvise-Token") == "__JARVISE_JOBS_TOKEN__", path.name
            callers.append(path.name)
    assert len(callers) >= 9
    assert "jarvise-live-reconcile.json" in callers
    assert "jarvise-shadow-veto.json" in callers
    assert "jarvise-weekly-report.json" in callers
    assert "jarvise-forward-h3.json" in callers
    shadow = json.loads((WORKFLOWS / "jarvise-shadow-veto.json").read_text(encoding="utf-8"))
    assert shadow["id"] == "jrvsShadowVeto4h1"
    shadow_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in shadow["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert shadow_timeout >= 360000
    weekly = json.loads((WORKFLOWS / "jarvise-weekly-report.json").read_text(encoding="utf-8"))
    assert weekly["id"] == "jrvsWeeklyReport1"
    assert weekly["settings"]["timezone"] == "Asia/Bangkok"
    cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in weekly["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert cron == "0 8 * * 1"
    weekly_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in weekly["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert weekly_timeout >= JOB_TIMEOUTS_S["weekly_report"] * 1000
    forward = json.loads((WORKFLOWS / "jarvise-forward-h3.json").read_text(encoding="utf-8"))
    assert forward["id"] == "jrvsForwardH3Daily"
    assert forward["settings"]["timezone"] == "UTC"
    forward_cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in forward["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert forward_cron == "40 0 * * *"
    forward_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in forward["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert forward_timeout >= 360000
    assert forward_timeout >= JOB_TIMEOUTS_S["forward_h3"] * 1000
    assist = json.loads((WORKFLOWS / "jarvise-assist-signal.json").read_text(encoding="utf-8"))
    assert assist["id"] == "jrvsAssistSignal4h"
    assert assist["settings"]["timezone"] == "Asia/Bangkok"
    assist_cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in assist["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert assist_cron == "25 0,4,8,12,16,20 * * *"

    def _job_timeout(url_part: str) -> int:
        return next(
            node["parameters"]["options"]["timeout"]
            for node in assist["nodes"]
            if node.get("type") == "n8n-nodes-base.httpRequest"
            and url_part in str((node.get("parameters") or {}).get("url"))
        )

    assist_timeout = _job_timeout("/jobs/assist-signal")
    assert assist_timeout >= 360000
    assert assist_timeout >= JOB_TIMEOUTS_S["assist_signal"] * 1000
    explore_timeout = _job_timeout("/jobs/assist-explore")
    assert explore_timeout >= JOB_TIMEOUTS_S["assist_explore"] * 1000
    explore_node = next(
        node
        for node in assist["nodes"]
        if "/jobs/assist-explore" in str((node.get("parameters") or {}).get("url"))
    )
    assert explore_node.get("onError") == "continueRegularOutput"
    assert assist["connections"]["After paper-run slots"]["main"][0][0]["node"] == "POST assist explore"
    assert assist["connections"]["POST assist explore"]["main"][0][0]["node"] == "POST assist signal"
    morning = json.loads((WORKFLOWS / "jarvise-assist-morning.json").read_text(encoding="utf-8"))
    assert morning["id"] == "jrvsAssistMorning1"
    assert morning["settings"]["timezone"] == "Asia/Bangkok"
    morning_cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in morning["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert morning_cron == "20 8 * * *"
    morning_name = next(
        node["name"] for node in morning["nodes"] if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert morning_name == "Daily 08:20 Bangkok"
    morning_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in morning["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert morning_timeout >= 360000
    assert "jarvise-assist-signal.json" in callers
    assert "jarvise-assist-morning.json" in callers
    assert "jarvise-assist-watch.json" in callers
    watch = json.loads((WORKFLOWS / "jarvise-assist-watch.json").read_text(encoding="utf-8"))
    assert watch["id"] == "jrvsAssistWatch5m"
    assert watch["settings"]["timezone"] == "Asia/Bangkok"
    watch_cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in watch["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert watch_cron == "*/5 * * * *"
    watch_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in watch["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert watch_timeout >= 360000
    assert watch_timeout >= JOB_TIMEOUTS_S["assist_watch"] * 1000
    assist_weekly = json.loads((WORKFLOWS / "jarvise-assist-weekly.json").read_text(encoding="utf-8"))
    assert assist_weekly["id"] == "jrvsAssistWeekly1"
    assert assist_weekly["settings"]["timezone"] == "Asia/Bangkok"
    assist_weekly_cron = next(
        node["parameters"]["rule"]["interval"][0]["expression"]
        for node in assist_weekly["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
    )
    assert assist_weekly_cron == "30 8 * * 1"
    assist_weekly_timeout = next(
        node["parameters"]["options"]["timeout"]
        for node in assist_weekly["nodes"]
        if node.get("type") == "n8n-nodes-base.httpRequest"
    )
    assert assist_weekly_timeout >= JOB_TIMEOUTS_S["assist_weekly"] * 1000
    assert "jarvise-assist-weekly.json" in callers
    script = (ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh").read_text(encoding="utf-8")
    assert "JARVISE_JOBS_TOKEN" in script
    assert "jarvise-live-reconcile.json" in script
    assert 'echo "$JARVISE_JOBS_TOKEN"' not in script
    assert "echo $JARVISE_JOBS_TOKEN" not in script


def test_hook_agent_http_timeout_covers_timeout_seconds() -> None:
    files = sorted(WORKFLOWS.glob("*.json"))
    assert files, "expected workflow JSON under infra/n8n/workflows"
    checked = 0
    for path in files:
        workflow = json.loads(path.read_text(encoding="utf-8"))
        for node in workflow.get("nodes", []):
            if node.get("type") != "n8n-nodes-base.httpRequest":
                continue
            params = node.get("parameters") or {}
            url = params.get("url")
            if not isinstance(url, str) or "/hooks/agent" not in url:
                continue
            body_raw = params.get("jsonBody")
            if not isinstance(body_raw, str):
                continue
            try:
                body = json.loads(body_raw)
            except json.JSONDecodeError:
                continue
            if "timeoutSeconds" not in body:
                continue
            seconds = int(body["timeoutSeconds"])
            timeout_ms = int(params["options"]["timeout"])
            assert timeout_ms >= seconds * 1000, (
                f"{path.name} node {node.get('name')}: timeout {timeout_ms} ms < timeoutSeconds {seconds}"
            )
            checked += 1
    assert checked >= 1


def test_shadow_veto_cron_follows_paper_run_slots() -> None:
    """Paper-run fires at 00,04,08,12,16,20 Asia/Bangkok :00:54. Shadow is 10-30 min later."""
    shadow = json.loads((WORKFLOWS / "jarvise-shadow-veto.json").read_text(encoding="utf-8"))
    assert shadow["settings"]["timezone"] == "Asia/Bangkok"
    expression = next(
        item["expression"]
        for node in shadow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
        if item.get("field") == "cronExpression"
    )
    minute_s, hour_s, _dom, _month, _dow = expression.split()
    assert minute_s == "15"
    hours = [int(part) for part in hour_s.split(",")]
    assert hours == [0, 4, 8, 12, 16, 20]
    gap_s = (15 * 60) - 54
    assert 10 * 60 <= gap_s <= 30 * 60


def test_news_backfill_workflow_is_inactive_and_placeholder_only() -> None:
    path = WORKFLOWS / "jarvise-news-backfill.json"
    raw = path.read_text(encoding="utf-8")
    workflow = json.loads(raw)
    assert workflow["id"] == "jrvsNewsBackfill0720"
    assert workflow["name"] == "Jarvise news ingest backfill"
    assert workflow["active"] is False
    assert workflow["settings"]["timezone"] == "Asia/Bangkok"
    assert workflow["meta"]["jarvise"]["paper_only"] is True
    assert workflow["meta"]["jarvise"]["no_order_placement"] is True
    cron = next(
        item["expression"]
        for node in workflow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
        if item.get("field") == "cronExpression"
    )
    assert cron == "20 7,19 * * *"
    bearers = re.findall(r'Bearer\s+([^"\s]+)', raw)
    assert bearers == ["__OPENCLAW_HOOK_TOKEN__"]
    assert raw.count("__JARVISE_JOBS_TOKEN__") == 1
    assert raw.count("__OPENCLAW_HOOK_TOKEN__") == 1
    assert "sk-" not in raw
    assert "eyJ" not in raw
    assert "ghp_" not in raw
    assert re.search(r"\b[0-9a-fA-F]{32,}\b", raw) is None
    assert "retryOnFail" not in raw
    assert "maxTries" not in raw
    assert "waitBetweenTries" not in raw

    check = next(node for node in workflow["nodes"] if node["name"] == "POST digest slot check")
    assert check["parameters"]["url"] == "http://jobs:8090/jobs/digest-slot-check"
    assert check["parameters"]["options"]["timeout"] == 30000
    headers = {item["name"]: item["value"] for item in check["parameters"]["headerParameters"]["parameters"]}
    assert headers["X-Jarvise-Token"] == "__JARVISE_JOBS_TOKEN__"

    gate = next(node for node in workflow["nodes"] if node["type"] == "n8n-nodes-base.if")
    assert gate["typeVersion"] >= 2
    assert gate["name"] == "Fire if digest missing"
    condition = gate["parameters"]["conditions"]["conditions"][0]
    assert condition["leftValue"] == "={{ $json.fire }}"
    assert condition["operator"]["type"] == "boolean"
    assert condition["operator"]["operation"] == "true"

    hook = next(node for node in workflow["nodes"] if node["name"] == "POST OpenClaw backfill hook")
    assert "retryOnFail" not in hook
    assert hook["parameters"]["url"] == "http://openclaw:18789/hooks/agent"
    assert hook["parameters"]["options"]["timeout"] >= 600000
    assert hook["parameters"]["options"]["timeout"] == 660000
    body = hook["parameters"]["jsonBody"]
    assert isinstance(body, str) and body.startswith("=")
    assert "Write /home/node/.openclaw/workspace-ingest/digests/' + $json.file" in body
    assert "n8n news-ingest-backfill" in body
    assert "timeoutSeconds: 600 }" in body
    assert "agentId: 'ingest'" in body
    assert "deliver: false" in body
    assert "sessionMode: 'isolated'" in body

    assert workflow["connections"]["07:20 and 19:20 ICT"]["main"][0][0]["node"] == "POST digest slot check"
    assert workflow["connections"]["POST digest slot check"]["main"][0][0]["node"] == "Fire if digest missing"
    outputs = workflow["connections"]["Fire if digest missing"]["main"]
    assert outputs[0][0]["node"] == "POST OpenClaw backfill hook"
    assert outputs[1] == []
    parents = [
        source
        for source, spec in workflow["connections"].items()
        for group in spec["main"]
        for link in group
        if link["node"] == "POST OpenClaw backfill hook"
    ]
    assert parents == ["Fire if digest missing"]


def test_jobs_render_skips_news_backfill() -> None:
    script = (ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh").read_text(encoding="utf-8")
    assert 'skip = {"jarvise-live-reconcile.json", "jarvise-news-backfill.json"}' in script
    assert script.index("jarvise-news-backfill.json") < script.index('if "jobs:8090" not in raw')


def _run_backfill_render(tmp_path: Path, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = ROOT / "infra" / "docker" / "render-n8n-news-backfill.sh"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    env.update(extra)
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, check=False)


def test_news_backfill_render_refuses_without_tokens(tmp_path: Path) -> None:
    script = (ROOT / "infra" / "docker" / "render-n8n-news-backfill.sh").read_text(encoding="utf-8")
    assert "JARVISE_JOBS_TOKEN" in script
    assert "data/openclaw/hook-token" in script
    assert "chmod 700" in script
    assert "0o600" in script
    assert 'echo "$JARVISE_JOBS_TOKEN"' not in script
    assert "echo $JARVISE_JOBS_TOKEN" not in script
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("echo "):
            continue
        assert "docker " not in stripped
        assert "n8n " not in stripped

    missing = _run_backfill_render(tmp_path, {})
    assert missing.returncode != 0
    assert "unset" in missing.stderr

    short = _run_backfill_render(tmp_path, {"JARVISE_JOBS_TOKEN": "short"})
    assert short.returncode != 0
    assert "too short" in short.stderr

    placeholder = _run_backfill_render(tmp_path, {"JARVISE_JOBS_TOKEN": "__JARVISE_JOBS_TOKEN__"})
    assert placeholder.returncode != 0
    assert "placeholder" in placeholder.stderr

    absent = _run_backfill_render(
        tmp_path,
        {"JARVISE_JOBS_TOKEN": "j" * 16, "JARVISE_HOOK_TOKEN_FILE": str(tmp_path / "missing-hook")},
    )
    assert absent.returncode != 0
    assert "missing" in absent.stderr

    hook = tmp_path / "hook-token"
    hook.write_text("too-short-hook\n", encoding="utf-8")
    brief = _run_backfill_render(
        tmp_path,
        {"JARVISE_JOBS_TOKEN": "j" * 16, "JARVISE_HOOK_TOKEN_FILE": str(hook)},
    )
    assert brief.returncode != 0
    assert "too short" in brief.stderr
    assert "too-short-hook" not in brief.stdout + brief.stderr


def test_news_backfill_render_replaces_placeholders_without_printing(tmp_path: Path) -> None:
    jobs = "J" * 24
    hook_token = "H" * 40
    hook = tmp_path / "hook-token"
    hook.write_text(hook_token + "\n", encoding="utf-8")
    proc = _run_backfill_render(
        tmp_path,
        {"JARVISE_JOBS_TOKEN": jobs, "JARVISE_HOOK_TOKEN_FILE": str(hook)},
    )
    assert proc.returncode == 0, proc.stderr
    assert jobs not in proc.stdout
    assert hook_token not in proc.stdout
    assert jobs not in proc.stderr
    assert hook_token not in proc.stderr
    rendered: Path | None = None
    try:
        line = next(item for item in proc.stdout.splitlines() if item.startswith("rendered_file="))
        rendered = Path(line.split("=", 1)[1])
        assert rendered.is_file()
        assert stat.S_IMODE(rendered.stat().st_mode) == 0o600
        assert stat.S_IMODE(rendered.parent.stat().st_mode) == 0o700
        blob = rendered.read_text(encoding="utf-8")
        assert "__JARVISE_JOBS_TOKEN__" not in blob
        assert "__OPENCLAW_HOOK_TOKEN__" not in blob
        assert jobs in blob
        assert hook_token in blob
        assert json.loads(blob)["active"] is False
    finally:
        if rendered is not None and rendered.exists():
            rendered.unlink()
        if rendered is not None and rendered.parent.name.startswith("jarvise-n8n-news-backfill"):
            rendered.parent.rmdir()
