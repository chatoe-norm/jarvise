"""Owner-only venue-window commands. No orders and no env values in the output."""

from __future__ import annotations

import time
from typing import Annotated

import typer

from jarvise.charts import analytics_db_path
from jarvise_assist import venue_window as venue_window_mod
from jarvise_assist.venue_window import (
    read_db_window,
    read_redis_mirror,
    set_window_state,
    show_window,
    window_labels,
    window_set_rejection,
)
from jarvise_ingest.db import open_db

venue_window_app = typer.Typer(
    name="venue-window",
    help="Owner-only Main venue window. No orders.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    pretty_exceptions_show_locals=False,
)


def register_venue_window(parent: typer.Typer) -> None:
    parent.add_typer(venue_window_app, name="venue-window")


def _db_file_missing() -> bool:
    return not analytics_db_path().is_file()


@venue_window_app.command("show")
def venue_window_show() -> None:
    """Print DB, Redis, and effective window state. Read-only. Does not create a database."""
    if _db_file_missing():
        typer.echo(
            venue_window_mod.format_show(
                venue_window_mod.WindowRead(kind="unreadable"),
                venue_window_mod.read_redis_mirror(),
            )
        )
        return
    typer.echo(show_window())


@venue_window_app.command("set")
def venue_window_set(
    state: Annotated[str, typer.Argument(help="closed, freeze_new, or blocked")],
    confirm: Annotated[str, typer.Option("--confirm", help="Must equal venue-window:<state>")],
    reason: Annotated[str, typer.Option("--reason", help="Audit reason. Not a secret.")],
) -> None:
    """Write the window row and audit row, then the Redis mirror once. No retry."""
    rejection = window_set_rejection(state, confirm, reason)
    if rejection is not None:
        typer.echo(rejection, err=True)
        raise typer.Exit(code=2)
    if _db_file_missing():
        typer.echo("database missing", err=True)
        raise typer.Exit(code=2)
    conn = open_db(analytics_db_path())
    try:
        outcome = set_window_state(
            conn,
            state=state,
            confirm=confirm,
            reason=reason,
            now_ms=int(time.time() * 1000),
        )
    finally:
        conn.close()
    if not outcome.wrote:
        typer.echo(outcome.message, err=True)
        raise typer.Exit(code=2)
    db_label, _, effective = window_labels(read_db_window(), read_redis_mirror())
    typer.echo(f"db: {db_label}")
    typer.echo("audit: written")
    typer.echo(f"redis: {outcome.redis}")
    typer.echo(f"effective: {effective}")
    if outcome.redis != "ok":
        raise typer.Exit(code=1)
