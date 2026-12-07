"""Owner-only shared-admission commands. No orders and no env values in the output."""

from __future__ import annotations

import time
from typing import Annotated

import typer

from jarvise.charts import analytics_db_path
from jarvise_assist.shared_admission import (
    format_show,
    set_rejection,
    set_shared_admission,
    stored_admission_mode,
)
from jarvise_ingest.db import open_db

shared_admission_app = typer.Typer(
    name="shared-admission",
    help="Owner-only Main/Quick shared admission mode. No orders.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
)


def register_shared_admission(parent: typer.Typer) -> None:
    parent.add_typer(shared_admission_app, name="shared-admission")


def _db_file_missing() -> bool:
    return not analytics_db_path().is_file()


@shared_admission_app.command("show")
def shared_admission_show() -> None:
    """Print the admission mode. A missing file is not created. An existing database is migrated."""
    if _db_file_missing():
        typer.echo(format_show(None))
        return
    conn = open_db(analytics_db_path())
    try:
        typer.echo(format_show(stored_admission_mode(conn)))
    finally:
        conn.close()


@shared_admission_app.command("set")
def shared_admission_set(
    mode: Annotated[str, typer.Argument(help="observe or enforced")],
    confirm: Annotated[str, typer.Option("--confirm", help="Must equal shared-admission:<mode>")],
    reason: Annotated[str, typer.Option("--reason", help="Audit reason. Not a secret.")],
) -> None:
    """Write the mode and one audit row. No retry."""
    rejection = set_rejection(mode, confirm, reason)
    if rejection is not None:
        typer.echo(rejection, err=True)
        raise typer.Exit(code=2)
    if _db_file_missing():
        typer.echo("database missing", err=True)
        raise typer.Exit(code=2)
    conn = open_db(analytics_db_path())
    try:
        outcome = set_shared_admission(
            conn,
            mode=mode,
            confirm=confirm,
            reason=reason,
            now_ms=int(time.time() * 1000),
        )
    finally:
        conn.close()
    if not outcome.ok:
        typer.echo(outcome.reason, err=True)
        raise typer.Exit(code=2)
    typer.echo(format_show(outcome.reason))
    typer.echo("audit: written")
