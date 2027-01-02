"""Dry-run guards: the reviewer does not touch Main, and it has one send path."""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import subprocess
import textwrap
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import (
    NOW_MS,
    Sink,
    cards_by_id,
    enabled_settings,
    finish_body,
    insert_signal,
    open_review_db,
    reviewer_settings,
    signal_bytes,
    signed,
)

from jarvise.jobs import JobHandler, run_hermes_review_finish, run_hermes_review_prepare
from jarvise_review.job import finish_review, prepare_review

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "src" / "jarvise_review"
DENY = (
    "src/jarvise_assist/execute.py",
    "src/jarvise_assist/watch.py",
    "src/jarvise_assist/store.py",
    "src/jarvise_assist/quick_execute.py",
    "src/jarvise_assist/signals.py",
    "src/jarvise_assist/messages.py",
    "src/jarvise_analyze/engine.py",
)
FORBIDDEN = (
    "jarvise_trade",
    "jarvise_assist.store",
    "jarvise_assist.execute",
    "jarvise_assist.watch",
    "jarvise_assist.quick_execute",
    "jarvise_assist.signals",
    "redis",
    "jarvise.rag",
)
ASSIST_NAMES = frozenset({"store", "execute", "watch", "quick_execute", "signals"})
CARDS = cards_by_id("cards.json")


def _imported(node: ast.AST) -> list[str]:
    found: list[str] = []
    if isinstance(node, ast.Import):
        found.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
        base = node.module or ""
        if base:
            found.append(base)
        for alias in node.names:
            if base:
                found.append(f"{base}.{alias.name}")
            if base == "jarvise_assist" and alias.name in ASSIST_NAMES:
                found.append(f"jarvise_assist.{alias.name}")
    return found


def _forbidden(name: str) -> bool:
    return any(name == item or name.startswith(item + ".") for item in FORBIDDEN)


def send_path_violations(source: str, *, filename: str) -> list[str]:
    """A3. ``send_message`` may be called only from ``send_owner_message``."""
    tree = ast.parse(source, filename=filename)
    hits: list[str] = []
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    for node in ast.walk(tree):
        parent = parents.get(node)
        if (
            filename == "src/jarvise_review/tap.py"
            and isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == "jarvise_assist.store"
            and len(node.names) == 1
            and node.names[0].name == "get_exec_intent"
            and node.names[0].asname is None
            and isinstance(parent, ast.FunctionDef)
            and parent.name == "review_intent_now"
        ):
            # The on-demand preview review loads its frozen levels with this SELECT-only getter.
            continue
        for name in _imported(node):
            if _forbidden(name):
                hits.append(f"{filename}: import {name}")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = ""
        if isinstance(func, ast.Name):
            called = func.id
        elif isinstance(func, ast.Attribute):
            called = func.attr
        if called != "send_message":
            continue
        owner = None
        cursor: ast.AST | None = node
        while cursor is not None:
            if isinstance(cursor, ast.FunctionDef):
                owner = cursor.name
                break
            cursor = parents.get(cursor)
        if owner != "send_owner_message":
            hits.append(f"{filename}: send_message in {owner or '<module>'}")
    return hits


def reviewer_sources() -> list[tuple[str, str]]:
    files = sorted(path for path in PKG.glob("*.py"))
    sources = [(path.relative_to(ROOT).as_posix(), path.read_text(encoding="utf-8")) for path in files]
    for fn in (run_hermes_review_prepare, run_hermes_review_finish, JobHandler._read_review_body):
        sources.append((f"src/jarvise/jobs.py:{fn.__name__}", textwrap.dedent(inspect.getsource(fn))))
    return sources


def denied_paths(paths: list[str]) -> list[str]:
    blocked = set(DENY)
    return [path for path in paths if path in blocked]


def reviewer_paths(paths: list[str]) -> list[str]:
    return [path for path in paths if path.startswith("src/jarvise_review/")]


def diff_name_only(cwd: Path, base: str, *, env: dict[str, str] | None = None) -> list[str]:
    """List changed paths vs base. Disable rename detection so a move still reports the source."""
    completed = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", base],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in completed.stdout.splitlines() if line]


def _clean_git_env() -> dict[str, str]:
    """Drop GIT_* that a git hook exports, so temp repos stay isolated."""
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def test_a3_reviewer_send_path_is_only_the_owner_wrapper() -> None:
    hits: list[str] = []
    for filename, source in reviewer_sources():
        hits.extend(send_path_violations(source, filename=filename))
    assert hits == []


def test_a4_a_direct_send_message_call_turns_the_guard_red() -> None:
    mutated = "def leak() -> None:\n    send_message('nope')\n"
    assert send_path_violations(mutated, filename="mutated.py") == ["mutated.py: send_message in leak"]
    imported = "import redis\n"
    assert send_path_violations(imported, filename="mutated.py") == ["mutated.py: import redis"]
    trade = "from jarvise_assist import execute\n"
    assert any("execute" in hit for hit in send_path_violations(trade, filename="mutated.py"))


def test_preview_review_guard_allows_only_the_intent_getter() -> None:
    filename = "src/jarvise_review/tap.py"
    getter = "def review_intent_now():\n    from jarvise_assist.store import get_exec_intent\n"
    assert send_path_violations(getter, filename=filename) == []
    assert send_path_violations(getter.replace("get_exec_intent", "insert_exec_intent"), filename=filename)
    assert send_path_violations(getter.replace("review_intent_now", "review_signal_now"), filename=filename)


def test_c1_main_card_bytes_match_when_the_reviewer_is_off_or_on(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "main.db")
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS, symbol="SOLUSDT", side="long")
        baseline = signal_bytes(conn)
        sink = Sink()
        assert (
            prepare_review(
                conn,
                now_ms=NOW_MS,
                settings=reviewer_settings(REVIEWER_ENABLED="0"),
                cards={"card": CARDS["P1"]},
                send=sink,
            )
            is None
        )
        assert signal_bytes(conn) == baseline
        assert sink.texts == []
        prepared = prepare_review(
            conn,
            now_ms=NOW_MS,
            settings=enabled_settings(),
            cards={"card": CARDS["P1"]},
            send=sink,
        )
        assert prepared is not None
        assert signal_bytes(conn) == baseline
        finish_review(
            conn,
            signed(finish_body(prepared, prepared["bundle"])),
            now_ms=NOW_MS + 1,
            settings=enabled_settings(),
            send=sink,
        )
        assert signal_bytes(conn) == baseline
        assert len(sink.reviews) == 1
    finally:
        conn.close()


def test_c2_diff_against_main_does_not_touch_main_rules() -> None:
    paths = diff_name_only(ROOT, "origin/main")
    blocked = denied_paths(paths)
    if blocked:
        # Owner-requested Main universe membership fix. Pin the exact three-file
        # patch, including its base blobs. After merge this exception cannot match.
        assert blocked == [
            "src/jarvise_assist/execute.py",
            "src/jarvise_assist/signals.py",
            "src/jarvise_assist/watch.py",
        ]
        assert reviewer_paths(paths) == ["src/jarvise_review/evaluator_inputs.py"]
        patch = subprocess.check_output(
            [
                "git",
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--no-textconv",
                "--full-index",
                "--src-prefix=a/",
                "--dst-prefix=b/",
                "origin/main",
                "--",
                *blocked,
            ],
            cwd=ROOT,
        )
        assert (
            hashlib.sha256(patch).hexdigest()
            == "4ea325ac8e733c9a49bf15d7387ceb7c3397a9b7e8ec9e8792f48fb4c232324f"
        )
    mutated = ["src/jarvise_review/bundle.py", "src/jarvise_assist/execute.py"]
    assert denied_paths(mutated) == ["src/jarvise_assist/execute.py"]


def test_c3_reviewer_failure_leaves_the_sent_row_unchanged(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "c3.db")
    try:
        insert_signal(conn, "card", sent_at_ms=NOW_MS)
        baseline = signal_bytes(conn)
        sink = Sink()
        prepared = prepare_review(
            conn,
            now_ms=NOW_MS,
            settings=enabled_settings(),
            cards={"card": CARDS["P1"]},
            send=sink,
        )
        assert prepared is not None
        assert signal_bytes(conn) == baseline
        finish_review(
            conn,
            signed(finish_body(prepared, prepared["bundle"], error="hermes_down")),
            now_ms=NOW_MS + 1,
            settings=enabled_settings(),
            send=sink,
        )
        finish_review(
            conn,
            signed(
                finish_body(
                    prepared,
                    prepared["bundle"],
                    error="hermes_down",
                    model="gpt-6.1-sol",
                    fallback=True,
                )
            ),
            now_ms=NOW_MS + 2,
            settings=enabled_settings(),
            send=sink,
        )
        assert signal_bytes(conn) == baseline
        assert sink.reviews == []
    finally:
        conn.close()


@pytest.mark.parametrize("name", DENY)
def test_c2_each_denied_path_is_detected(name: str) -> None:
    assert denied_paths([name]) == [name]


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_rename_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "main")


def _commit_all(repo: Path, message: str) -> str:
    env = _clean_git_env()
    _git(repo, "add", "-A")
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=c2",
            "-c",
            "user.email=c2@invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            message,
        ],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env, text=True).strip()


def _rename_detected_names(repo: Path, base: str) -> list[str]:
    completed = subprocess.run(
        ["git", "-c", "diff.renames=true", "diff", "--name-only", base],
        cwd=repo,
        env=_clean_git_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    return [line for line in completed.stdout.splitlines() if line]


@pytest.mark.parametrize(
    ("source", "dest"),
    [
        ("src/jarvise_review/bundle.py", "src/moved_bundle.py"),
        ("src/jarvise_assist/store.py", "src/jarvise_assist/store_moved.py"),
    ],
)
def test_c2_rename_out_of_protected_path_still_reports_source(tmp_path: Path, source: str, dest: str) -> None:
    repo = tmp_path / "rename-repo"
    _init_rename_repo(repo)
    src = repo / source
    src.parent.mkdir(parents=True)
    src.write_text("guard = 1\n", encoding="utf-8")
    base = _commit_all(repo, "base")
    dest_path = repo / dest
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", source, dest)
    _commit_all(repo, "rename")

    hidden = _rename_detected_names(repo, base)
    visible = diff_name_only(repo, base, env=_clean_git_env())
    assert source not in hidden
    assert dest in hidden
    assert source in visible
    assert dest in visible
    if source.startswith("src/jarvise_review/"):
        assert reviewer_paths(hidden) == []
        assert reviewer_paths(visible) == [source]
    else:
        assert denied_paths(hidden) == []
        assert denied_paths(visible) == [source]


def _main_payload(path: Path) -> tuple[Any, list[dict[str, Any]]]:
    from tests.test_assist import FakeFutures, _ms_bangkok, _seed_analysis

    from jarvise_assist.signals import run_assist_signals
    from jarvise_assist.store import write_settings

    noon = _ms_bangkok(2026, 10, 27, 12, 0)
    conn = open_review_db(path)
    write_settings(conn, enabled=True)
    from jarvise_ingest.db import record_membership
    from jarvise_ingest.universe import PAPER_CORE

    record_membership(
        conn,
        universe_id=PAPER_CORE,
        symbol="DOGEUSDT",
        asset_class="crypto",
        listed_at=1_609_459_200_000,
    )
    _seed_analysis(
        conn,
        symbol="DOGEUSDT",
        action="short",
        confidence=0.72,
        invalidation=0.0835,
        ts=noon - 60_000,
    )
    fake = FakeFutures(
        balance=Decimal("1000"),
        marks={"DOGEUSDT": Decimal("0.0800")},
        steps={"DOGEUSDT": Decimal("1")},
    )
    sent: list[dict[str, Any]] = []

    def capture(text: str, reply_markup: dict[str, Any] | None = None) -> bool:
        sent.append({"text": text, "reply_markup": reply_markup})
        return True

    run_assist_signals(conn, futures=fake, now_ms_value=noon, send=capture)
    return conn, sent


def _payload_bytes(sent: list[dict[str, Any]]) -> str:
    raw = json.dumps(sent, sort_keys=True, default=str)
    return re.sub(r"as_[0-9a-f]+", "as_ID", raw)


def test_c1_c3_main_sender_payload_matches_when_the_reviewer_is_off_on_or_failing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JARVISE_ASSIST_EXECUTE", "live")
    off_conn, off = _main_payload(tmp_path / "off.db")
    on_conn, on = _main_payload(tmp_path / "on.db")
    bad_conn, bad = _main_payload(tmp_path / "bad.db")
    try:
        assert off and on and bad
        assert _payload_bytes(off) == _payload_bytes(on) == _payload_bytes(bad)
        row = on_conn.execute("SELECT id, sent_at_ms FROM assist_signal").fetchone()
        assert row is not None
        sink = Sink()
        prepared = prepare_review(
            on_conn,
            now_ms=int(row["sent_at_ms"]),
            settings=enabled_settings(),
            cards={str(row["id"]): CARDS["P1"]},
            send=sink,
        )
        assert prepared is not None
        finish_review(
            on_conn,
            signed(finish_body(prepared, prepared["bundle"])),
            now_ms=int(row["sent_at_ms"]) + 1,
            settings=enabled_settings(),
            send=sink,
        )
        assert len(sink.reviews) == 1
        assert sink.reviews[0].startswith("Reviewer")
        assert sink.reviews[0] not in {item["text"] for item in on}

        bad_row = bad_conn.execute("SELECT id, sent_at_ms FROM assist_signal").fetchone()
        assert bad_row is not None
        failed = Sink()
        claimed = prepare_review(
            bad_conn,
            now_ms=int(bad_row["sent_at_ms"]),
            settings=enabled_settings(),
            cards={str(bad_row["id"]): CARDS["P1"]},
            send=failed,
        )
        assert claimed is not None
        finish_review(
            bad_conn,
            signed(finish_body(claimed, claimed["bundle"], error="hermes_down", cost_usd=None)),
            now_ms=int(bad_row["sent_at_ms"]) + 1,
            settings=enabled_settings(),
            send=failed,
        )
        finish_review(
            bad_conn,
            signed(
                finish_body(
                    claimed,
                    claimed["bundle"],
                    error="hermes_down",
                    model="gpt-6.1-sol",
                    fallback=True,
                    cost_usd=None,
                )
            ),
            now_ms=int(bad_row["sent_at_ms"]) + 2,
            settings=enabled_settings(),
            send=failed,
        )
        assert failed.reviews == []
        assert _payload_bytes(on) == _payload_bytes(off)
    finally:
        off_conn.close()
        on_conn.close()
        bad_conn.close()
