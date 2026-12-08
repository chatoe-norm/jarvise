"""Owner-only Quick account commands. No orders and no key material in the output."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import typer

from jarvise.charts import analytics_db_path
from jarvise_assist.quick_live.identity import normalise_account_label
from jarvise_assist.quick_live.policy import PolicyInvalid
from jarvise_assist.quick_live.repo import (
    AccountResult,
    SettingResult,
    bump_credential_era,
    clear_inert_override,
    confirm_rotation,
    inert_overrides,
    set_account_label,
    set_inert_override,
)
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY, default_inert_text, inert_by_name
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


def register_quick_demo_probe(parent: typer.Typer) -> None:
    """Demo-only probe. The command itself refuses every non-demo host."""
    from jarvise_assist.quick_live.probe import register_probe

    register_probe(parent)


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


@quick_account_app.command("setting")
def setting_command(
    action: Annotated[str, typer.Argument(help="show, set, or clear.")],
    key: Annotated[str | None, typer.Argument(help="Setting key or alias.")] = None,
    value: Annotated[str | None, typer.Argument(help="New value for set.")] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Write or clear the override.")] = False,
) -> None:
    """Show, set, or clear one hidden inert setting. Writes need --yes."""
    verb = action.strip().lower()
    if verb not in {"show", "set", "clear"}:
        _emit({"ok": False, "reason": "action"})
        raise typer.Exit(code=2)
    if verb == "show" and value is not None:
        _emit({"ok": False, "reason": "unexpected_value"})
        raise typer.Exit(code=2)
    if verb == "clear" and value is not None:
        _emit({"ok": False, "reason": "unexpected_value"})
        raise typer.Exit(code=2)
    if verb == "set" and (key is None or value is None):
        _emit({"ok": False, "reason": "value" if key is not None else "unknown"})
        raise typer.Exit(code=2)
    if verb in {"set", "clear"} and key is None:
        _emit({"ok": False, "reason": "unknown"})
        raise typer.Exit(code=2)
    conn = _open_conn(db)
    try:
        if verb == "show":
            _show_setting(conn, key)
            return
        assert key is not None
        result: SettingResult
        if verb == "set":
            assert value is not None
            result = set_inert_override(conn, key, value, _wall_ms(), apply=yes)
        else:
            result = clear_inert_override(conn, key, _wall_ms(), apply=yes)
    except PolicyInvalid as exc:
        _emit(
            {
                "ok": False,
                "reason": "policy_invalid",
                "detail": list(exc.reasons),
                "risk_pct": _plain_decimal(exc.risk_pct),
                "fee_bps_per_side": _plain_decimal(exc.fee_bps_per_side),
            }
        )
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    if not result.ok or result.key is None or result.value is None:
        _emit({"ok": False, "reason": result.reason})
        raise typer.Exit(code=2)
    if not yes:
        _emit(
            {
                "ok": False,
                "reason": "confirm_with_yes",
                "key": result.key,
                "value": result.value,
            }
        )
        raise typer.Exit(code=2)
    _emit({"key": result.key, "value": result.value})


@quick_account_app.command("clear-unresolved")
def clear_unresolved_command(
    attempt_id: Annotated[str, typer.Option("--attempt-id", help="Stuck attempt id.")],
    confirm: Annotated[str, typer.Option("--confirm", help="Exact confirm string for this attempt.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Clear one stuck unresolved attempt. The confirm string must match exactly."""
    from jarvise_assist.quick_live.ledger import clear_unresolved_attempt

    conn = _open_conn(db)
    try:
        result = clear_unresolved_attempt(conn, attempt_id=attempt_id, confirm=confirm, now_ms=_wall_ms())
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    if not result.ok:
        _emit({"ok": False, "reason": result.reason})
        raise typer.Exit(code=2)
    _emit({"ok": True, "reason": result.reason, "attempt_id": attempt_id})


@quick_account_app.command("list-unresolved")
def list_unresolved_command(
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """List stuck maybe-sent attempts that have no order ref. No secrets."""
    from jarvise_assist.quick_live.ledger import list_unresolved_attempts

    conn = _open_conn(db)
    try:
        rows = list_unresolved_attempts(conn)
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit({"attempts": list(rows)})


@quick_account_app.command("clear-external")
def clear_external_command(
    venue: Annotated[str, typer.Option("--venue", help="demo, live, or paper.")],
    symbol: Annotated[str, typer.Option("--symbol", help="Symbol Quick held.")],
    confirm: Annotated[str, typer.Option("--confirm", help="Exact confirm string for this symbol.")],
    account_fp: Annotated[
        str | None,
        typer.Option(
            "--account-fp", help="Account fingerprint. Required when the symbol is on more than one."
        ),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Acknowledge a flat external close. Refuses without a fresh account read."""
    from jarvise_assist.quick_live.ledger import clear_external_ownership

    conn = _open_conn(db)
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT account_fp FROM assist_quick_intent_plan
            WHERE venue=? AND symbol=?
            ORDER BY account_fp
            """,
            (venue.strip().lower(), symbol.strip().upper()),
        ).fetchall()
        accounts = [str(row["account_fp"]) for row in rows]
        chosen = None if account_fp is None else account_fp.strip()
        if chosen is not None:
            if chosen not in accounts:
                _emit({"ok": False, "reason": "missing"})
                raise typer.Exit(code=2)
        elif len(accounts) == 1:
            chosen = accounts[0]
        elif len(accounts) == 0:
            _emit({"ok": False, "reason": "missing"})
            raise typer.Exit(code=2)
        else:
            _emit({"ok": False, "reason": "ambiguous"})
            raise typer.Exit(code=2)
        if chosen is None:
            _emit({"ok": False, "reason": "missing"})
            raise typer.Exit(code=2)
        result = clear_external_ownership(
            conn,
            venue=venue,
            account_fp=chosen,
            symbol=symbol,
            confirm=confirm,
            now_ms=_wall_ms(),
        )
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    if not result.ok:
        _emit({"ok": False, "reason": result.reason})
        raise typer.Exit(code=2)
    _emit({"ok": True, "reason": result.reason, "symbol": symbol.strip().upper()})


@quick_account_app.command("clear-algo-child")
def clear_algo_child_command(
    attempt_id: Annotated[str, typer.Option("--attempt-id", help="Attempt that lost the child id.")],
    exchange_id: Annotated[str, typer.Option("--exchange-id", help="Contested child order id.")],
    confirm: Annotated[str, typer.Option("--confirm", help="Exact confirm string for this child.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Clear one permanent algo-child conflict. Does not send or change the ref."""
    from jarvise_assist.quick_live.ledger import clear_algo_child_conflict

    conn = _open_conn(db)
    try:
        result = clear_algo_child_conflict(
            conn,
            attempt_id=attempt_id,
            exchange_id=exchange_id,
            confirm=confirm,
            now_ms=_wall_ms(),
        )
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    if not result.ok:
        _emit({"ok": False, "reason": result.reason})
        raise typer.Exit(code=2)
    _emit({"ok": True, "reason": result.reason, "attempt_id": attempt_id})


def _show_setting(conn: sqlite3.Connection, key: str | None) -> None:
    stored = inert_overrides(conn)
    if key is None:
        rows = [
            {"key": entry.key, "value": stored.get(entry.key, default_inert_text(entry.key))}
            for entry in INERT_REGISTRY
        ]
        _emit({"settings": rows})
        return
    entry = inert_by_name(key)
    if entry is None:
        _emit({"ok": False, "reason": "unknown"})
        raise typer.Exit(code=2)
    _emit({"key": entry.key, "value": stored.get(entry.key, default_inert_text(entry.key))})


def _open_conn(db: Path | None) -> sqlite3.Connection:
    try:
        return open_db(db if db is not None else analytics_db_path())
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None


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


def _plain_decimal(value: Decimal) -> str:
    """Decimal text with a trailing zero stripped, for the setting command."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _emit(payload: dict[str, object]) -> None:
    typer.echo(json.dumps(payload, sort_keys=True))


def _wall_ms() -> int:
    return int(time.time() * 1000)
