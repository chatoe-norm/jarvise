"""Check the owner walkthrough against templates and exercise the offline paper report."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from jarvise_paper.feedback import WINDOW_30D_MS

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def baseline(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import project_baseline

    return project_baseline


def _stated_int(doc: str, pattern: str) -> int:
    match = re.search(pattern, doc)
    assert match is not None, pattern
    return int(match.group(1))


def test_walkthrough_covers_each_reachable_workflow(baseline):
    doc = (ROOT / "docs/project-walkthrough.md").read_text(encoding="utf-8")
    rows = re.findall(r"\(\.\./infra/n8n/workflows/([\w-]+)\.json\) \| (\d+) \|", doc)
    inventory = baseline.inventory()
    assert len(rows) == inventory["workflow_count"]
    assert {name: int(n) for name, n in rows} == {
        name: row["nodes"] for name, row in inventory["workflows"].items()
    }
    node_types = inventory["node_types"]
    assert _stated_int(doc, r"ทั้ง (\d+) workflows") == inventory["workflow_count"]
    assert _stated_int(doc, r"มี (\d+) nodes") == inventory["node_count"]
    assert _stated_int(doc, r"Schedule Trigger (\d+)") == node_types["scheduleTrigger"]
    assert _stated_int(doc, r"HTTP Request (\d+)") == node_types["httpRequest"]
    assert _stated_int(doc, r"IF (\d+)") == node_types["if"]
    assert _stated_int(doc, r"Code (\d+)") == node_types["code"]
    assert _stated_int(doc, r"POST รวม (\d+) ปลายทาง") == inventory["unique_post_targets"]
    assert {name for name, row in inventory["workflows"].items() if row["template_active"]} == {
        "jarvise-ingest-schedule",
        "jarvise-rag-refresh",
    }


def test_reviewer_error_branch_is_part_of_graph(baseline):
    path = baseline.WORKFLOWS / "jarvise-hermes-reviewer.json"
    workflow = json.loads(path.read_text(encoding="utf-8"))
    del workflow["connections"]["POST hermes review"]["main"][1]
    # The release remains reachable through the non-200 branch until both edges disappear.
    assert baseline.inspect_workflow(workflow)["nodes"] == 12
    del workflow["connections"]["Review answered 200"]["main"][1]
    with pytest.raises(ValueError, match="unreachable"):
        baseline.inspect_workflow(workflow)


@pytest.mark.parametrize("change", ["duplicate", "bad_target", "legacy", "missing_node"])
def test_invalid_templates_fail_without_echoing_parameters(baseline, change):
    wf = json.loads((baseline.WORKFLOWS / "jarvise-paper-run.json").read_text(encoding="utf-8"))
    if change == "duplicate":
        wf["nodes"].append(wf["nodes"][0])
    elif change == "missing_node":
        wf["connections"]["Every 4h"]["main"][0][0]["node"] = "unknown"
    else:
        path = "hermes-review/prepare" if change == "legacy" else "unknown?token=redact_me"
        wf["nodes"][1]["parameters"]["url"] = f"http://jobs:8090/jobs/{path}"
    with pytest.raises(ValueError) as error:
        baseline.inspect_workflow(wf)
    assert "redact_me" not in str(error.value)


def test_paper_snapshot_pairs_before_window_and_never_syncs_outcomes(baseline, tmp_path):
    path = tmp_path / "paper.db"
    cutoff = WINDOW_30D_MS + 100
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            """CREATE TABLE paper_orders (order_id, ts, symbol, timeframe, side, qty, price,
               fee_usd, fee_bps, slip_bps, analysis_id, reason, approval_id, decision_source,
               initial_stop_price)"""
        )
        conn.executemany(
            """INSERT INTO paper_orders (order_id, ts, symbol, qty, price, fee_usd, reason, decision_source)
               VALUES (?, ?, 'TEST', 1, ?, 0.5, ?, ?)""",
            [
                ("a", 1, 100, "open_long", "auto_claude"),
                ("b", 100, 97, "stop_hit", None),
                ("c", 101, 100, "open_long", "manual"),
                ("d", cutoff, 110, "close_manual", None),
                ("e", cutoff + 1, 120, "open_long", "auto_rule"),
            ],
        )
        conn.commit()

    original = path.read_bytes()
    before = set(tmp_path.iterdir())
    report = baseline.paper_snapshot(path, cutoff)
    assert report["fills"] == 4
    assert report["source_file"] == "paper.db"
    assert report["window_30d"]["status"] == "observed"
    assert report["unmatched"] == report["open_legs"] == 0
    assert report["auto_30d"]["expected_value_ev"] == -4
    assert report["by_decision_source_30d"]["manual"]["expected_value_ev"] == 9
    assert report["realized_net_usd"] == 5
    assert report["realized_max_drawdown_pct"] == 0.04
    assert report["losses_by_exit"]["stop_hit"]["n"] == 1
    later = baseline.paper_snapshot(path, cutoff + 1)
    assert later["auto_30d"]["closed_trades"] == 0
    assert later["auto_30d"]["expected_value_ev"] is None
    assert later["open_legs"] == 1
    empty = baseline.paper_snapshot(path, 0)
    assert empty["realized_net_usd"] is None
    assert empty["window_30d"]["status"] == "no_evidence"
    assert empty["auto_30d"] is None
    stale = baseline.paper_snapshot(path, cutoff + 1 + WINDOW_30D_MS + 1)
    assert stale["window_30d"]["status"] == "stale"
    assert stale["auto_30d"] is None
    assert stale["by_decision_source_30d"] is None
    assert stale["all_closed"] == report["all_closed"]
    assert path.read_bytes() == original
    assert set(tmp_path.iterdir()) == before


def test_approval_is_separate_activity_evidence_with_an_inclusive_cutoff(baseline, tmp_path):
    path = tmp_path / "paper.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            """CREATE TABLE paper_orders (order_id, ts, symbol, timeframe, side, qty, price,
               fee_usd, fee_bps, slip_bps, analysis_id, reason, approval_id, decision_source,
               initial_stop_price)"""
        )
        conn.execute("CREATE TABLE approval_queue (created_at_ms INTEGER)")
        conn.executemany("INSERT INTO approval_queue VALUES (?)", [(100,), (WINDOW_30D_MS + 102,)])
        conn.commit()

    report = baseline.paper_snapshot(path, WINDOW_30D_MS + 100)
    assert report["last_fill_ms"] is None
    assert report["window_30d"]["last_approval_created_ms"] == 100
    assert report["window_30d"]["activity_age_days"] == 30
    assert report["window_30d"]["status"] == "observed"
    assert report["auto_30d"]["closed_trades"] == 0
    assert baseline.paper_snapshot(path, WINDOW_30D_MS + 101)["auto_30d"] is None


@pytest.mark.parametrize("suffix", ["-journal", "-wal"])
def test_snapshot_refuses_sqlite_sidecars_with_pending_data(baseline, tmp_path, suffix):
    snapshot = tmp_path / "snapshot.db"
    snapshot.touch()
    (tmp_path / f"snapshot.db{suffix}").write_bytes(b"pending")
    with pytest.raises(ValueError, match="standalone"):
        baseline.paper_snapshot(snapshot, 0)
