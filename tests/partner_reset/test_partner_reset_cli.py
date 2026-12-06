"""CLI dry-run stays read-only. Apply uses the printed phrase."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from tests.partner_reset.support import REASON, FakeFutures, fresh, prod_shaped
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_ingest.universe_cli import connect_readonly

runner = CliRunner()


def test_dry_run_is_readonly_and_apply_exits(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    ids = prod_shaped(conn)
    conn.close()
    client = FakeFutures("1000")
    monkeypatch.setattr("jarvise_assist.futures.build_futures_client", lambda **_kwargs: client)
    opened: list[sqlite3.Connection] = []
    real = connect_readonly

    def spy(db_path: Path) -> sqlite3.Connection:
        ro = real(db_path)
        opened.append(ro)
        try:
            ro.execute("CREATE TABLE cli_should_not_write(x)")
        except sqlite3.OperationalError:
            pass
        else:
            raise AssertionError("dry-run connection accepted a write")
        return ro

    monkeypatch.setattr("jarvise_ingest.universe_cli.connect_readonly", spy)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    dry = runner.invoke(
        app,
        [
            "assist",
            "partner-reset",
            "--db",
            str(path),
            "--reset-id",
            "cli",
            "--seed",
            f"{ids['admin']}=1000",
            "--retire",
            ids["toto"],
            "--json",
        ],
    )
    assert dry.exit_code == 0, dry.output
    payload = json.loads(dry.stdout)
    assert payload["confirm_phrase"] == "RESET PARTNER LEDGER cli 1000 RETIRE 1"
    assert payload["nav_seed"] == "1.00"
    assert opened
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert not (path.parent / "backups").exists()

    bad = runner.invoke(
        app,
        ["assist", "partner-reset", "--db", str(path), "--reset-id", "cli", "--seed", "nope", "--json"],
    )
    assert bad.exit_code == 2

    applied = runner.invoke(
        app,
        [
            "assist",
            "partner-reset",
            "--db",
            str(path),
            "--reset-id",
            "cli",
            "--seed",
            f"{ids['admin']}=1000",
            "--retire",
            ids["toto"],
            "--apply",
            "--confirm",
            payload["confirm_phrase"],
            "--reason",
            REASON,
            "--json",
        ],
    )
    assert applied.exit_code == 0, applied.output
    again = runner.invoke(
        app,
        [
            "assist",
            "partner-reset",
            "--db",
            str(path),
            "--reset-id",
            "cli",
            "--seed",
            f"{ids['admin']}=1000",
            "--retire",
            ids["toto"],
            "--apply",
            "--confirm",
            payload["confirm_phrase"],
            "--reason",
            REASON,
            "--json",
        ],
    )
    assert again.exit_code == 3, again.output
