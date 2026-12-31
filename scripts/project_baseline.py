"""Offline Jarvise inventory and optional aggregate metrics for a quiescent paper snapshot."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

# A shared editable install may point at a different worktree's Jobs API.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from jarvise.jobs import ROUTES
from jarvise_ingest.db import STARTING_PAPER_EQUITY, list_paper_orders_asc
from jarvise_intel.review_settings import REVIEW_PATH
from jarvise_paper.feedback import AUTO_SOURCES, WINDOW_30D_MS, _bucket_stats
from jarvise_paper.metrics import _max_drawdown_pct, loss_lesson, reconstruct_closed_trades

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / "infra/n8n/workflows"
POST_TARGETS = {
    f"http://jobs:8090{path}"
    for (method, path), handler in ROUTES.items()
    if method == "POST" and not handler.endswith("_legacy")
} | {"http://hermes-ingest:8092/ingest", f"http://hermes-ingest:8092{REVIEW_PATH}"}


def inspect_workflow(workflow: dict) -> dict:
    """Follow actual n8n edges including IF branches and error outputs."""
    nodes = {node["name"]: node for node in workflow["nodes"]}
    if len(nodes) != len(workflow["nodes"]):
        raise ValueError("duplicate node name")
    starts = [name for name, node in nodes.items() if node["type"] == "n8n-nodes-base.scheduleTrigger"]
    if len(starts) != 1:
        raise ValueError("expected one schedule trigger")
    edges = workflow["connections"]
    if edges.keys() - nodes.keys():
        raise ValueError("unknown edge source")
    pending = starts.copy()
    seen = set()
    while pending:
        name = pending.pop()
        if name not in nodes:
            raise ValueError("unknown edge destination")
        if name in seen:
            continue
        seen.add(name)
        for branch in edges.get(name, {}).get("main", []):
            pending.extend(link["node"] for link in branch)
    if seen != nodes.keys():
        raise ValueError("unreachable node")

    targets = []
    for node in nodes.values():
        if node["type"] == "n8n-nodes-base.httpRequest":
            params = node["parameters"]
            if params.get("method") != "POST" or params.get("url") not in POST_TARGETS:
                raise ValueError("unrecognized or retired HTTP target")
            targets.append(params["url"].removeprefix("http://"))
    return {
        "nodes": len(nodes),
        "template_active": workflow["active"],
        "schedule": nodes[starts[0]]["parameters"]["rule"]["interval"],
        "timezone": workflow.get("settings", {}).get("timezone"),
        "targets": targets,
    }


def inventory(directory: Path = WORKFLOWS) -> dict:
    workflows = {}
    counts = Counter()
    targets = Counter()
    for path in sorted(directory.glob("*.json")):
        try:
            workflow = json.loads(path.read_text(encoding="utf-8-sig"))
            row = inspect_workflow(workflow)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
        workflows[path.stem] = row
        counts.update(node["type"].removeprefix("n8n-nodes-base.") for node in workflow["nodes"])
        targets.update(row["targets"])
    if not workflows:
        raise ValueError("no workflow templates")
    return {
        "workflow_count": len(workflows),
        "node_count": counts.total(),
        "node_types": counts,
        "template_active_count": sum(row["template_active"] for row in workflows.values()),
        "unique_post_targets": len(targets),
        "workflows": workflows,
    }


def checkout_head() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def paper_snapshot(path: Path, as_of_ms: int) -> dict:
    """Only read fills. The regular metrics entrypoint syncs outcomes to the ledger."""
    path = path.resolve(strict=True)
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("use a standalone offline snapshot without pending SQLite journals")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        orders = [o for o in list_paper_orders_asc(conn) if o["ts"] <= as_of_ms]
        last_approval = None
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='approval_queue'"
        ).fetchone():
            last_approval = conn.execute(
                "SELECT MAX(created_at_ms) FROM approval_queue WHERE created_at_ms <= ?", (as_of_ms,)
            ).fetchone()[0]

    start_ms = as_of_ms - WINDOW_30D_MS
    last_fill = orders[-1]["ts"] if orders else None
    latest = max((ts for ts in (last_fill, last_approval) if ts is not None), default=None)
    observed = latest is not None and latest >= start_ms
    trades, unmatched, remaining = reconstruct_closed_trades(orders)
    sources = {o["order_id"]: str(o["decision_source"] or "").strip() or "unknown" for o in orders}
    recent = defaultdict(list)
    for trade in trades:
        source = sources[trade["open_order_id"]]
        trade["decision_source"] = source
        if trade["close_ts"] >= start_ms:
            recent[source].append(trade["pnl_usd"])
    auto = [p for src in AUTO_SOURCES for p in recent.get(src, [])]
    pnls = [t["pnl_usd"] for t in trades]
    lesson = loss_lesson(trades)
    return {
        "source_file": path.name,
        "as_of_ms": as_of_ms,
        "window_30d": {
            "start_ms": start_ms,
            "status": "observed" if observed else "stale" if latest is not None else "no_evidence",
            "last_approval_created_ms": last_approval,
            "last_activity_ms": latest,
            "activity_age_days": round((as_of_ms - latest) / 86_400_000, 2) if latest is not None else None,
            "note": (
                "Only events in this offline file are counted. Full coverage is unverified."
                if observed
                else "No paper activity evidence in this window. Trading activity is unknown."
            ),
        },
        "first_fill_ms": orders[0]["ts"] if orders else None,
        "last_fill_ms": last_fill,
        "fills": len(orders),
        "unmatched": unmatched,
        "open_legs": remaining,
        "all_closed": _bucket_stats(pnls),
        "realized_net_usd": round(sum(pnls), 8) if pnls else None,
        "realized_max_drawdown_pct": _max_drawdown_pct(pnls, start=STARTING_PAPER_EQUITY),
        "losses_by_exit": lesson["by_exit"],
        "by_decision_source_30d": (
            {src: _bucket_stats(values) for src, values in recent.items()} if observed else None
        ),
        "auto_30d": _bucket_stats(auto) if observed else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paper-snapshot", type=Path, help="Standalone, offline local SQLite file")
    parser.add_argument("--as-of", type=datetime.fromisoformat, help="ISO timestamp with timezone")
    args = parser.parse_args()
    if args.as_of and (args.as_of.tzinfo is None or not args.paper_snapshot):
        parser.error("--as-of needs a timezone and --paper-snapshot")
    try:
        report = {"scope": "local_files_only", "checkout_head": checkout_head(), "n8n": inventory()}
        if args.paper_snapshot:
            cutoff = args.as_of or datetime.now(UTC)
            report["paper"] = paper_snapshot(args.paper_snapshot, int(cutoff.timestamp() * 1000))
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
