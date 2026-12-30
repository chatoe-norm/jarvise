"""Owner-only Quick account CLI and the rotation sequence. No key values."""

from __future__ import annotations

import json
from pathlib import Path

from tests.quick_live.support import LIVE_MAIN_FP, NEW_READ_FP, NEW_TRADE_FP, READ_FP, TRADE_FP, identity
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_live.identity import keys_accepted, rotation_policy
from jarvise_assist.quick_live.repo import observe_keys, stamp_intent
from jarvise_ingest.db import open_db

runner = CliRunner()


def _invoke(args: list[str]) -> object:
    return runner.invoke(app, args)


def test_label_requires_yes_and_stores_fingerprint_only(tmp_path: Path) -> None:
    db = tmp_path / "acct.db"
    open_db(db).close()
    refused = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "label",
            "--venue",
            "live",
            "--label",
            "  Main  ",
            "--trade-key-fp",
            TRADE_FP,
            "--read-key-fp",
            READ_FP,
            "--db",
            str(db),
        ],
    )
    assert refused.exit_code == 2
    preview = json.loads(refused.stdout)
    assert preview["reason"] == "confirm_with_yes"
    assert preview["normalised_label"] == "Main"
    conn = open_db(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM assist_quick_account").fetchone()[0] == 0
    finally:
        conn.close()

    wrote = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "label",
            "--venue",
            "live",
            "--label",
            "  Main  ",
            "--trade-key-fp",
            TRADE_FP,
            "--read-key-fp",
            READ_FP,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert wrote.exit_code == 0
    payload = json.loads(wrote.stdout)
    assert payload["ok"] is True
    assert payload["account_fp"] == LIVE_MAIN_FP
    assert payload["normalised_label"] == "Main"
    assert payload["confirmed_by_owner"] == 1
    assert TRADE_FP not in wrote.stdout
    assert READ_FP not in wrote.stdout
    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account").fetchone()
        blob = "|".join("" if value is None else str(value) for value in row)
        assert "Main" not in blob
        assert row["account_fp"] == LIVE_MAIN_FP
        assert row["fp_source"] == "label"
        assert int(row["credential_era"]) == 0
    finally:
        conn.close()


def test_bad_fingerprint_is_not_echoed(tmp_path: Path) -> None:
    db = tmp_path / "bad.db"
    open_db(db).close()
    secret = "not-a-fingerprint-and-not-hex"
    result = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "label",
            "--venue",
            "live",
            "--label",
            "Main",
            "--trade-key-fp",
            secret,
            "--read-key-fp",
            READ_FP,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert result.exit_code == 2
    assert secret not in result.stdout
    assert json.loads(result.stdout)["reason"] == "invalid fingerprint"


def test_rotation_sequence_survives_restart(tmp_path: Path) -> None:
    db = tmp_path / "rot.db"
    open_db(db).close()
    labelled = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "label",
            "--venue",
            "live",
            "--label",
            "Main",
            "--trade-key-fp",
            TRADE_FP,
            "--read-key-fp",
            READ_FP,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert labelled.exit_code == 0
    bumped = runner.invoke(
        app,
        ["assist", "quick-account", "bump-era", "--venue", "live", "--db", str(db), "--yes"],
    )
    assert bumped.exit_code == 0
    assert json.loads(bumped.stdout)["credential_era"] == 1

    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='live'").fetchone()
        assert row["trade_key_fp"] == TRADE_FP
        assert row["read_key_fp"] == READ_FP
        assert int(row["rotation_pending"]) == 0
        assert int(row["credential_era"]) == 1
        assert row["account_fp"] == LIVE_MAIN_FP
        seen = observe_keys(conn, "live", NEW_TRADE_FP, NEW_READ_FP, 2_000)
        assert seen.ok and seen.reason == "pending" and seen.credential_era == 1
        assert seen.rotation_pending == 1
        stored = conn.execute(
            "SELECT trade_key_fp, read_key_fp, rotation_pending, credential_era FROM assist_quick_account"
        ).fetchone()
        assert stored["trade_key_fp"] == TRADE_FP and stored["read_key_fp"] == READ_FP
        assert int(stored["credential_era"]) == 1 and int(stored["rotation_pending"]) == 1
        era = 1
        assert rotation_policy(1, "protective", None, era) == "allow"
        assert rotation_policy(1, "entry", None, era) == "refuse"
        assert rotation_policy(1, "increase", None, era) == "refuse"
        assert keys_accepted(NEW_TRADE_FP, NEW_READ_FP, TRADE_FP, READ_FP, 1) is False
        assert stamp_intent(conn, identity(LIVE_MAIN_FP, era=era), 2_100).reason == "rotation_pending"
        reverted = observe_keys(conn, "live", TRADE_FP, READ_FP, 2_200)
        assert reverted.rotation_pending == 1
        assert keys_accepted(TRADE_FP, READ_FP, TRADE_FP, READ_FP, 1) is False
    finally:
        conn.close()

    confirmed = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "confirm-rotation",
            "--venue",
            "live",
            "--trade-key-fp",
            NEW_TRADE_FP,
            "--read-key-fp",
            NEW_READ_FP,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert confirmed.exit_code == 0
    body = json.loads(confirmed.stdout)
    assert body["credential_era"] == 2
    assert body["rotation_pending"] == 0
    assert body["account_fp"] == LIVE_MAIN_FP
    assert NEW_TRADE_FP not in confirmed.stdout
    assert NEW_READ_FP not in confirmed.stdout

    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='live'").fetchone()
        assert row["account_fp"] == LIVE_MAIN_FP
        assert row["trade_key_fp"] == NEW_TRADE_FP
        assert row["read_key_fp"] == NEW_READ_FP
        assert int(row["credential_era"]) == 2
        assert int(row["rotation_pending"]) == 0
        assert keys_accepted(NEW_TRADE_FP, NEW_READ_FP, row["trade_key_fp"], row["read_key_fp"], 0)
        assert rotation_policy(0, "entry", None, 2) == "allow"
        assert rotation_policy(0, "protective", None, 2) == "allow"
        assert rotation_policy(0, "entry", 1, 2) == "refuse"
        assert stamp_intent(
            conn,
            identity(LIVE_MAIN_FP, era=2, trade_key_fp=NEW_TRADE_FP, read_key_fp=NEW_READ_FP),
            3_000,
        ).ok
    finally:
        conn.close()

    restarted = open_db(db)
    try:
        row = restarted.execute("SELECT * FROM assist_quick_account WHERE venue='live'").fetchone()
        assert int(row["credential_era"]) == 2
        assert int(row["rotation_pending"]) == 0
        assert keys_accepted(NEW_TRADE_FP, NEW_READ_FP, row["trade_key_fp"], row["read_key_fp"], 0)
        assert rotation_policy(0, "entry", 1, int(row["credential_era"])) == "refuse"
        assert rotation_policy(0, "protective", 1, int(row["credential_era"])) == "refuse"
    finally:
        restarted.close()


def _label_demo(db: Path) -> str:
    labelled = runner.invoke(
        app,
        [
            "assist",
            "quick-account",
            "label",
            "--venue",
            "demo",
            "--label",
            "Demo",
            "--trade-key-fp",
            TRADE_FP,
            "--read-key-fp",
            READ_FP,
            "--db",
            str(db),
            "--yes",
        ],
    )
    assert labelled.exit_code == 0, labelled.output
    return str(json.loads(labelled.stdout)["account_fp"])


def _confirm_demo(db: Path, trade_fp: str, read_fp: str, *, yes: bool) -> object:
    args = [
        "assist",
        "quick-account",
        "confirm-rotation",
        "--venue",
        "demo",
        "--trade-key-fp",
        trade_fp,
        "--read-key-fp",
        read_fp,
        "--db",
        str(db),
    ]
    if yes:
        args.append("--yes")
    return runner.invoke(app, args)


def test_confirm_rotation_observes_new_keys_and_keeps_account_fp(tmp_path: Path) -> None:
    db = tmp_path / "confirm.db"
    open_db(db).close()
    account_fp = _label_demo(db)

    refused = _confirm_demo(db, NEW_TRADE_FP, NEW_READ_FP, yes=False)
    assert refused.exit_code == 2
    assert json.loads(refused.stdout)["reason"] == "confirm_with_yes"
    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row["trade_key_fp"] == TRADE_FP
        assert row["read_key_fp"] == READ_FP
        assert int(row["credential_era"]) == 0
        assert int(row["rotation_pending"]) == 0
        assert row["account_fp"] == account_fp
    finally:
        conn.close()

    same = _confirm_demo(db, TRADE_FP, READ_FP, yes=True)
    assert same.exit_code == 0, same.output
    assert json.loads(same.stdout)["reason"] == "already"
    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row["trade_key_fp"] == TRADE_FP
        assert int(row["credential_era"]) == 0
        assert int(row["rotation_pending"]) == 0
    finally:
        conn.close()

    confirmed = _confirm_demo(db, NEW_TRADE_FP, NEW_READ_FP, yes=True)
    assert confirmed.exit_code == 0, confirmed.output
    body = json.loads(confirmed.stdout)
    assert body["ok"] is True
    assert body["account_fp"] == account_fp
    assert body["credential_era"] == 1
    assert body["rotation_pending"] == 0
    assert NEW_TRADE_FP not in confirmed.stdout
    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row["trade_key_fp"] == NEW_TRADE_FP
        assert row["read_key_fp"] == NEW_READ_FP
        assert row["account_fp"] == account_fp
        assert int(row["credential_era"]) == 1
    finally:
        conn.close()


def test_confirm_rotation_refuses_open_intent(tmp_path: Path) -> None:
    db = tmp_path / "open-intent.db"
    open_db(db).close()
    account_fp = _label_demo(db)
    conn = open_db(db)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent (
                intent_id, venue, account_fp, symbol, origin, state, position_flat, updated_at_ms
            ) VALUES ('intent-open', 'demo', ?, 'BTCUSDT', 'quick', 'CLAIMED', 0, 1)
            """,
            (account_fp,),
        )
        conn.commit()
    finally:
        conn.close()

    refused = _confirm_demo(db, NEW_TRADE_FP, NEW_READ_FP, yes=True)
    assert refused.exit_code == 2
    assert json.loads(refused.stdout)["reason"] == "open_intent"
    conn = open_db(db)
    try:
        row = conn.execute("SELECT * FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row["trade_key_fp"] == TRADE_FP
        assert row["read_key_fp"] == READ_FP
        assert int(row["credential_era"]) == 0
        assert int(row["rotation_pending"]) == 0
        assert row["account_fp"] == account_fp
    finally:
        conn.close()
