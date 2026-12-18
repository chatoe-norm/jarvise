"""n8n workflow contracts. Hermes digest workflows stay inactive and carry placeholders only."""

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


def test_compose_has_no_openclaw_service_or_network() -> None:
    text = COMPOSE.read_text(encoding="utf-8")
    assert re.search(r"^  openclaw:\n", text, re.M) is None
    assert "openclaw_net" not in text
    assert "OPENCLAW_" not in text
    for name in ("redis", "jobs", "web", "n8n", "qdrant"):
        assert "openclaw_net" not in _networks(_service_block(text, name))
    jobs = _service_block(text, "jobs")
    assert "./data/hermes/digests:/digests:ro" in jobs
    assert "./data/hermes/digests:/app/data/hermes/digests:ro" in jobs
    assert "JARVISE_NEWS_DIGEST_DIR=/digests" in jobs
    assert "JARVISE_SHADOW_DIGEST_DIR=/digests" in jobs
    assert "workspace-ingest" not in jobs
    prod = PROD.read_text(encoding="utf-8")
    assert "openclaw" not in prod.lower()
    assert "OPENCLAW_" not in prod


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


def test_workflows_have_no_openclaw_hook() -> None:
    files = sorted(WORKFLOWS.glob("*.json"))
    assert files, "expected workflow JSON under infra/n8n/workflows"
    for path in files:
        raw = path.read_text(encoding="utf-8").lower()
        assert "hooks/agent" not in raw, path.name
        assert "openclaw" not in raw, path.name
        assert "__openclaw_hook_token__" not in raw, path.name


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


def _assert_small_retry(node: dict[str, object]) -> None:
    assert node.get("retryOnFail") is True
    tries = node.get("maxTries")
    wait = node.get("waitBetweenTries")
    assert isinstance(tries, int) and 1 <= tries <= 3
    assert isinstance(wait, int) and 0 < wait <= 5000


def _n8n_engine_tries(node: dict[str, object]) -> int:
    """n8n 2.40 runs at least two attempts when retryOnFail is true."""
    if node.get("retryOnFail") is True:
        raw = node.get("maxTries")
        assert isinstance(raw, int) and raw >= 1
        return max(2, raw)
    assert node.get("retryOnFail") is False
    return 1


def _assert_placeholder_only(raw: str) -> None:
    assert "sk-" not in raw
    assert "eyJ" not in raw
    assert "ghp_" not in raw
    assert re.search(r"\b[0-9a-fA-F]{32,}\b", raw) is None


def test_hermes_ingest_workflow_is_inactive() -> None:
    path = WORKFLOWS / "jarvise-hermes-ingest.json"
    raw = path.read_text(encoding="utf-8")
    workflow = json.loads(raw)
    assert workflow["id"] == "jrvsHermesIngest0719"
    assert workflow["active"] is False
    assert workflow["settings"]["timezone"] == "Asia/Bangkok"
    assert not (WORKFLOWS / "jarvise-news-ingest.json").exists()
    cron = next(
        item["expression"]
        for node in workflow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
        if item.get("field") == "cronExpression"
    )
    assert cron == "0 7,19 * * *"
    assert raw.count("__JARVISE_HERMES_INGEST_TOKEN__") == 1
    _assert_placeholder_only(raw)
    post = next(node for node in workflow["nodes"] if node["name"] == "POST Hermes ingest")
    assert post.get("retryOnFail") is False
    assert "maxTries" not in post
    assert "waitBetweenTries" not in post
    assert _n8n_engine_tries(post) == 1
    assert post["parameters"]["url"] == "http://hermes-ingest:8092/ingest"
    timeout = post["parameters"]["options"]["timeout"]
    assert timeout == 660000
    gap_ms = 20 * 60 * 1000
    # One attempt fits the 20 minute gap before backfill. The engine floor of
    # two attempts (max(2, maxTries) when retryOnFail is true) does not.
    assert timeout * _n8n_engine_tries(post) < gap_ms
    assert timeout * max(2, 1) + 5000 >= gap_ms
    assert "slot: $json.slot" in post["parameters"]["jsonBody"]
    assert "maxTries is 1" not in str(post.get("notes"))


def test_hermes_backfill_workflow_is_inactive_and_placeholder_only() -> None:
    path = WORKFLOWS / "jarvise-hermes-backfill.json"
    raw = path.read_text(encoding="utf-8")
    workflow = json.loads(raw)
    assert workflow["id"] == "jrvsHermesBackfill0720"
    assert workflow["name"] == "Jarvise Hermes news backfill"
    assert workflow["active"] is False
    assert workflow["settings"]["timezone"] == "Asia/Bangkok"
    assert workflow["meta"]["jarvise"]["paper_only"] is True
    assert workflow["meta"]["jarvise"]["no_order_placement"] is True
    assert not (WORKFLOWS / "jarvise-news-backfill.json").exists()
    cron = next(
        item["expression"]
        for node in workflow["nodes"]
        if node.get("type") == "n8n-nodes-base.scheduleTrigger"
        for item in node["parameters"]["rule"]["interval"]
        if item.get("field") == "cronExpression"
    )
    assert cron == "20 7,19 * * *"
    bearers = re.findall(r'Bearer\s+([^"\s]+)', raw)
    assert bearers == ["__JARVISE_HERMES_INGEST_TOKEN__"]
    assert raw.count("__JARVISE_JOBS_TOKEN__") == 1
    assert raw.count("__JARVISE_HERMES_INGEST_TOKEN__") == 1
    _assert_placeholder_only(raw)

    check = next(node for node in workflow["nodes"] if node["name"] == "POST digest slot check")
    assert check.get("retryOnFail") is False
    assert "maxTries" not in check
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

    hook = next(node for node in workflow["nodes"] if node["name"] == "POST Hermes ingest")
    _assert_small_retry(hook)
    assert hook["maxTries"] == 2
    engine_tries = _n8n_engine_tries(hook)
    assert engine_tries == max(2, hook["maxTries"])
    assert _n8n_engine_tries({"retryOnFail": True, "maxTries": 1}) == 2
    assert hook["parameters"]["url"] == "http://hermes-ingest:8092/ingest"
    timeout = hook["parameters"]["options"]["timeout"]
    wait = hook["waitBetweenTries"]
    assert isinstance(wait, int)
    assert timeout == 660000
    # 07:20 backfill until the next primary at 19:00 is 11h40m.
    next_primary_ms = (11 * 60 + 40) * 60 * 1000
    assert timeout * engine_tries + wait < next_primary_ms
    body = hook["parameters"]["jsonBody"]
    assert isinstance(body, str) and body.startswith("=")
    assert "slot: $json.slot_label" in body

    assert workflow["connections"]["07:20 and 19:20 ICT"]["main"][0][0]["node"] == "POST digest slot check"
    assert workflow["connections"]["POST digest slot check"]["main"][0][0]["node"] == "Fire if digest missing"
    outputs = workflow["connections"]["Fire if digest missing"]["main"]
    assert outputs[0][0]["node"] == "POST Hermes ingest"
    assert outputs[1] == []
    predecessors = [
        source
        for source, payload in workflow["connections"].items()
        for outs in payload.get("main") or []
        for link in outs or []
        if link.get("node") == "POST Hermes ingest"
    ]
    assert predecessors == ["Fire if digest missing"]


def test_jobs_render_skips_hermes_digest_workflows() -> None:
    script = (ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh").read_text(encoding="utf-8")
    assert "jarvise-hermes-backfill.json" in script
    assert "jarvise-hermes-ingest.json" in script
    assert "jarvise-hermes-reviewer.json" in script
    assert script.index("jarvise-hermes-reviewer.json") < script.index('if "jobs:8090" not in raw')
    assert "jarvise-news-backfill.json" not in script
    assert "docker cp " not in script
    assert "umask 077" in script
    assert "mktemp -d" in script
    assert "cat > /tmp/" not in script
    assert script.index("jarvise-hermes-backfill.json") < script.index('if "jobs:8090" not in raw')
    assert "trap " in script
    assert "&& docker exec jarvise-n8n-1 n8n publish:workflow --id=" in script
    assert not (ROOT / "infra" / "docker" / "render-n8n-news-backfill.sh").exists()


def test_jobs_render_import_trap_chains_publish(tmp_path: Path) -> None:
    token = "J" * 24
    script = ROOT / "infra" / "docker" / "render-n8n-jobs-workflows.sh"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "JARVISE_JOBS_TOKEN": token,
    }
    proc = subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, check=False)
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert token not in combined
    assert "docker cp " not in proc.stdout
    assert "trap " in proc.stdout
    assert 'rm -rf "$d"' in proc.stdout
    assert "&& docker exec jarvise-n8n-1 n8n publish:workflow --id=" in proc.stdout
    assert "After every import above exits 0:" in proc.stdout
    rendered = tmp_path / "jarvise-n8n-jobs-rendered"
    if rendered.is_dir():
        for child in rendered.iterdir():
            child.unlink()
        rendered.rmdir()


def _run_hermes_render(tmp_path: Path, extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = ROOT / "infra" / "docker" / "render-n8n-hermes-ingest.sh"
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    env.update(extra)
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env, check=False)


def test_hermes_render_refuses_without_tokens(tmp_path: Path) -> None:
    script = (ROOT / "infra" / "docker" / "render-n8n-hermes-ingest.sh").read_text(encoding="utf-8")
    assert "JARVISE_JOBS_TOKEN" in script
    assert "JARVISE_HERMES_INGEST_TOKEN" in script
    assert "JARVISE_HERMES_REVIEW_TOKEN" in script
    assert "chmod 700" in script
    assert "0o600" in script
    assert "docker cp " not in script
    assert "docker exec -i jarvise-n8n-1" in script
    assert "umask 077" in script
    assert "mktemp -d" in script
    assert "trap " in script
    assert 'rm -rf \\"\\$d\\"' in script
    assert "exits 0" in script
    assert "cat > /tmp/" not in script
    assert "/tmp/${name}" not in script
    assert "does not activate" in script
    assert 'echo "$JARVISE_JOBS_TOKEN"' not in script
    assert "echo $JARVISE_JOBS_TOKEN" not in script
    assert 'echo "$JARVISE_HERMES_INGEST_TOKEN"' not in script
    assert 'echo "$JARVISE_HERMES_REVIEW_TOKEN"' not in script
    assert "echo $JARVISE_HERMES_REVIEW_TOKEN" not in script
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("echo "):
            continue
        assert "docker " not in stripped
        assert "n8n " not in stripped

    missing = _run_hermes_render(tmp_path, {})
    assert missing.returncode != 0
    assert "unset" in missing.stderr

    short = _run_hermes_render(
        tmp_path, {"JARVISE_HERMES_INGEST_TOKEN": "short", "JARVISE_JOBS_TOKEN": "j" * 16}
    )
    assert short.returncode != 0
    assert "too short" in short.stderr

    placeholder = _run_hermes_render(
        tmp_path,
        {
            "JARVISE_HERMES_INGEST_TOKEN": "__JARVISE_HERMES_INGEST_TOKEN__",
            "JARVISE_JOBS_TOKEN": "j" * 16,
        },
    )
    assert placeholder.returncode != 0
    assert "placeholder" in placeholder.stderr


def test_hermes_render_replaces_placeholders_without_printing(tmp_path: Path) -> None:
    jobs = "J" * 24
    ingest = "H" * 40
    proc = _run_hermes_render(
        tmp_path,
        {
            "JARVISE_JOBS_TOKEN": jobs,
            "JARVISE_HERMES_INGEST_TOKEN": ingest,
            "JARVISE_HERMES_REVIEW_TOKEN": "R" * 24,
        },
    )
    assert proc.returncode == 0, proc.stderr
    combined = proc.stdout + proc.stderr
    assert jobs not in combined
    assert ingest not in combined
    assert "R" * 24 not in combined
    assert "docker cp " not in proc.stdout
    assert "does not activate" in proc.stdout
    assert "trap " in proc.stdout
    assert 'rm -rf "$d"' in proc.stdout
    assert "exits 0" in proc.stdout
    assert "publish:workflow" not in proc.stdout
    rendered_dir: Path | None = None
    try:
        line = next(item for item in proc.stdout.splitlines() if item.startswith("rendered "))
        rendered_dir = Path(line.split(" under ", 1)[1].split(" (", 1)[0])
        assert rendered_dir.is_dir()
        assert stat.S_IMODE(rendered_dir.stat().st_mode) == 0o700
        for name in ("jarvise-hermes-ingest.json", "jarvise-hermes-backfill.json"):
            path = rendered_dir / name
            assert path.is_file()
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            blob = path.read_text(encoding="utf-8")
            assert "__JARVISE_HERMES_INGEST_TOKEN__" not in blob
            assert "__JARVISE_JOBS_TOKEN__" not in blob
            assert ingest in blob
            if name.endswith("backfill.json"):
                assert jobs in blob
            assert json.loads(blob)["active"] is False
    finally:
        if rendered_dir is not None and rendered_dir.is_dir():
            for child in rendered_dir.iterdir():
                child.unlink()
            rendered_dir.rmdir()


def test_market_scan_workflow_runs_after_each_utc_close():
    workflow = json.loads((WORKFLOWS / "jarvise-assist-scan.json").read_text(encoding="utf-8"))
    assert workflow["id"].startswith("jrvsAssistScan")
    assert workflow["settings"]["timezone"] == "UTC"
    assert workflow["active"] is False
    cron, request = workflow["nodes"]
    assert cron["parameters"]["rule"]["interval"] == [
        {"field": "cronExpression", "expression": "7 0,4,8,12,16,20 * * *"}
    ]
    assert request["parameters"]["url"] == "http://jobs:8090/jobs/assist-scan"
    assert request["parameters"]["method"] == "POST"
    assert request["parameters"]["options"]["timeout"] > JOB_TIMEOUTS_S["assist_scan"] * 1000
