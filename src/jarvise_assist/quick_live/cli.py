"""Owner-only Quick account commands. No orders and no key material in the output."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

import typer

from jarvise.charts import analytics_db_path
from jarvise_assist.quick_live.identity import normalise_account_label
from jarvise_assist.quick_live.repo import (
    AccountResult,
    bump_credential_era,
    confirm_rotation,
    set_account_label,
)
from jarvise_ingest.db import open_db

quick_account_app = typer.Typer(
    name="quick-account",
    help="Owner-only Quick account identity. No orders.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
)


def register_quick_account(parent: typer.Typer) -> None:
    parent.add_typer(quick_account_app, name="quick-account")


@quick_account_app.command("label")
def label_command(
    venue: Annotated[str, typer.Option("--venue", help="demo, live, or paper.")],
    label: Annotated[str, typer.Option("--label", help="Owner account label. Stored only as a fingerprint.")],
    trade_key_fp: Annotated[str, typer.Option("--trade-key-fp", help="Trade-key fingerprint, 32 hex chars.")],
    read_key_fp: Annotated[str, typer.Option("--read-key-fp", help="Read-key fingerprint, 32 hex chars.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Write the account row.")] = False,
) -> None:
    """Set the owner-confirmed label for one venue."""
    try:
        normalised = normalise_account_label(label)
    except (TypeError, ValueError) as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None

    def write(conn: sqlite3.Connection) -> AccountResult:
        return set_account_label(
            conn,
            venue=venue,
            label=label,
            trade_key_fp=trade_key_fp,
            read_key_fp=read_key_fp,
            now_ms=_wall_ms(),
        )

    _run(db, yes, write, preview={"normalised_label": normalised})


@quick_account_app.command("bump-era")
def bump_era_command(
    venue: Annotated[str, typer.Option("--venue", help="demo, live, or paper.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Bump the credential era.")] = False,
) -> None:
    """Add one to the venue credential era. Keys and the pending flag stay."""

    def write(conn: sqlite3.Connection) -> AccountResult:
        return bump_credential_era(conn, venue, _wall_ms())

    _run(db, yes, write)


@quick_account_app.command("confirm-rotation")
def confirm_rotation_command(
    venue: Annotated[str, typer.Option("--venue", help="demo, live, or paper.")],
    trade_key_fp: Annotated[str, typer.Option("--trade-key-fp", help="Current trade-key fingerprint.")],
    read_key_fp: Annotated[str, typer.Option("--read-key-fp", help="Current read-key fingerprint.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Confirm this venue's key rotation.")] = False,
) -> None:
    """Accept the current key fingerprints for this venue and bump the era."""

    def write(conn: sqlite3.Connection) -> AccountResult:
        return confirm_rotation(conn, venue, trade_key_fp, read_key_fp, _wall_ms())

    _run(db, yes, write)


def _run(
    db: Path | None,
    yes: bool,
    write: Callable[[sqlite3.Connection], AccountResult],
    preview: dict[str, object] | None = None,
) -> None:
    if not yes:
        payload: dict[str, object] = {"ok": False, "reason": "confirm_with_yes"}
        if preview:
            payload.update(preview)
        _emit(payload)
        raise typer.Exit(code=2)
    try:
        conn = open_db(db if db is not None else analytics_db_path())
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    try:
        try:
            result = write(conn)
        except ValueError as exc:
            _emit({"ok": False, "reason": str(exc)})
            raise typer.Exit(code=2) from None
        except sqlite3.Error:
            _emit({"ok": False, "reason": "db_error"})
            raise typer.Exit(code=2) from None
    finally:
        conn.close()
    payload = _public_payload(result)
    _emit(payload)
    if not result.ok:
        raise typer.Exit(code=2)


def _public_payload(result: AccountResult) -> dict[str, object]:
    payload: dict[str, object] = {"ok": result.ok, "reason": result.reason}
    if result.account_fp is not None:
        payload["account_fp"] = result.account_fp
    if result.credential_era is not None:
        payload["credential_era"] = result.credential_era
    if result.rotation_pending is not None:
        payload["rotation_pending"] = result.rotation_pending
    if result.confirmed_by_owner is not None:
        payload["confirmed_by_owner"] = result.confirmed_by_owner
    if result.normalised_label is not None:
        payload["normalised_label"] = result.normalised_label
    return payload


def _emit(payload: dict[str, object]) -> None:
    typer.echo(json.dumps(payload, sort_keys=True))


def _wall_ms() -> int:
    return int(time.time() * 1000)
