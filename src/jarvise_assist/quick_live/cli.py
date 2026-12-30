"""Owner-only Quick account commands. No orders and no key material in the output."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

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
    observe_keys,
    set_account_label,
    set_inert_override,
)
from jarvise_assist.quick_live.settings_inert import INERT_REGISTRY, default_inert_text, inert_by_name
from jarvise_assist.quick_live.soak_report import SoakReportError, exit_code_for, soak_report_payload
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


@quick_account_app.command("key-fp")
def key_fp_command(
    venue: Annotated[str, typer.Option("--venue", help="demo or live.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Print trade and read key fingerprints from the environment. No network, no write."""
    name = venue.strip().lower()
    if name not in {"demo", "live"}:
        _emit({"ok": False, "reason": "venue"})
        raise typer.Exit(code=2)
    from jarvise_assist.quick_live.identity import key_fingerprint
    from jarvise_assist.quick_live.probe import _auth_from_env

    try:
        trade = _auth_from_env(
            "BINANCE_TRADE_API_KEY",
            "BINANCE_TRADE_API_SECRET",
            "BINANCE_TRADE_PRIVATE_KEY_PATH",
            "BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE",
        )
        read = _auth_from_env(
            "BINANCE_API_KEY",
            "BINANCE_API_SECRET",
            "BINANCE_API_PRIVATE_KEY_PATH",
            "BINANCE_API_PRIVATE_KEY_PASSPHRASE",
        )
    except (OSError, TypeError, ValueError):
        _emit({"ok": False, "reason": "key_unavailable"})
        raise typer.Exit(code=2) from None
    if trade is None or read is None:
        _emit({"ok": False, "reason": "key_unavailable"})
        raise typer.Exit(code=2)
    trade_fp = key_fingerprint(name, trade.api_key)
    read_fp = key_fingerprint(name, read.api_key)
    stored_trade = stored_read = None
    match = False
    try:
        conn = open_db(db if db is not None else analytics_db_path())
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    try:
        row = conn.execute(
            "SELECT trade_key_fp, read_key_fp FROM assist_quick_account WHERE venue=?",
            (name,),
        ).fetchone()
        if row is not None:
            stored_trade = str(row["trade_key_fp"] or "")
            stored_read = str(row["read_key_fp"] or "")
            match = stored_trade == trade_fp and stored_read == read_fp
    finally:
        conn.close()
    _emit(
        {
            "ok": True,
            "venue": name,
            "trade_key_fp": trade_fp,
            "read_key_fp": read_fp,
            "stored_trade_key_fp": stored_trade,
            "stored_read_key_fp": stored_read,
            "match": match,
        }
    )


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
    if not yes:
        _emit({"ok": False, "reason": "confirm_with_yes"})
        raise typer.Exit(code=2)
    try:
        conn = open_db(db if db is not None else analytics_db_path())
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    try:
        row = conn.execute(
            """
            SELECT account_fp, trade_key_fp, read_key_fp, credential_era, rotation_pending,
                   confirmed_by_owner
            FROM assist_quick_account WHERE venue=?
            """,
            (venue.strip().lower(),),
        ).fetchone()
        if (
            row is not None
            and str(row["trade_key_fp"] or "") == trade_key_fp
            and str(row["read_key_fp"] or "") == read_key_fp
        ):
            _emit(
                {
                    "ok": True,
                    "reason": "already",
                    "account_fp": str(row["account_fp"]),
                    "credential_era": int(row["credential_era"]),
                    "rotation_pending": int(row["rotation_pending"]),
                    "confirmed_by_owner": int(row["confirmed_by_owner"]),
                }
            )
            return
        open_intent = conn.execute(
            """
            SELECT 1 FROM assist_quick_intent
            WHERE venue=? AND state NOT IN ('CLEANED', 'FLAT')
            LIMIT 1
            """,
            (venue.strip().lower(),),
        ).fetchone()
        if open_intent is not None:
            _emit({"ok": False, "reason": "open_intent"})
            raise typer.Exit(code=2)
        observed = observe_keys(conn, venue, trade_key_fp, read_key_fp, _wall_ms())
        if not observed.ok:
            _emit(_public_payload(observed))
            raise typer.Exit(code=2)
        result = confirm_rotation(conn, venue, trade_key_fp, read_key_fp, _wall_ms())
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(_public_payload(result))
    if not result.ok:
        raise typer.Exit(code=2)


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


def build_clear_external_reader(
    venue: str,
    conn: sqlite3.Connection,
    account_fp: str | None = None,
) -> tuple[Any, str | None]:
    """``(reader, None)`` or ``(None, reason)``. Nothing here is written.

    Paper, a missing read key, a PEM that cannot be opened, decrypted, or
    parsed, or a private key other than Ed25519 or RSA is ``reader_unavailable``.
    A read key whose fingerprint is missing or does not match
    ``assist_quick_account.read_key_fp`` for this venue and account is
    ``credential_mismatch``. The key material is never printed.
    Demo uses the same ``BINANCE_API_*`` names as live, and those values have
    to be keys for the demo host. An encrypted PEM uses
    ``BINANCE_API_PRIVATE_KEY_PASSPHRASE``.
    """
    name = venue.strip().lower()
    if name not in {"demo", "live"}:
        return None, "reader_unavailable"
    from cryptography.exceptions import UnsupportedAlgorithm

    from jarvise_assist.quick_live.probe import _auth_from_env

    try:
        auth = _auth_from_env(
            "BINANCE_API_KEY",
            "BINANCE_API_SECRET",
            "BINANCE_API_PRIVATE_KEY_PATH",
            "BINANCE_API_PRIVATE_KEY_PASSPHRASE",
        )
    except (OSError, TypeError, ValueError, UnsupportedAlgorithm):
        # TypeError: encrypted PEM and no password was passed.
        # UnsupportedAlgorithm: an OID this backend will not load.
        return None, "reader_unavailable"
    if auth is None:
        return None, "reader_unavailable"
    if not _read_key_matches(conn, name, account_fp, auth.api_key):
        return None, "credential_mismatch"
    if auth.private_key is not None:
        from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

        # sign_payload signs only these two. Any other loaded key raises TypeError
        # on the later signed read, which this command does not catch.
        if not isinstance(auth.private_key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
            return None, "reader_unavailable"
    from jarvise_assist.quick_live.reader import QuickLedgerReader
    from jarvise_assist.quick_live.transport import (
        DEMO_FAPI_BASE,
        LIVE_FAPI_BASE,
        QuickTransport,
        open_quick_client,
        require_venue_host,
        resolve_transport_settings,
    )

    base = LIVE_FAPI_BASE if name == "live" else DEMO_FAPI_BASE
    require_venue_host(name, base)
    client = open_quick_client(resolve_transport_settings(conn))
    try:
        transport = QuickTransport(
            base_url=base,
            client=client,
            venue=name,
            conn=conn,
            account_fp=account_fp or "quick",
        )
        return QuickLedgerReader(transport, auth), None
    except Exception:
        client.close()
        raise


def _read_key_matches(
    conn: sqlite3.Connection,
    venue: str,
    account_fp: str | None,
    api_key: str,
) -> bool:
    """True when the stored read fingerprint is this key. Same compare as the probe."""
    if account_fp is None or account_fp.strip() == "":
        return False
    from jarvise_assist.quick_live.identity import key_fingerprint

    row = conn.execute(
        """
        SELECT read_key_fp FROM assist_quick_account
        WHERE venue=? AND account_fp=?
        """,
        (venue, account_fp.strip()),
    ).fetchone()
    if row is None or row["read_key_fp"] is None or str(row["read_key_fp"]) == "":
        return False
    return str(row["read_key_fp"]) == key_fingerprint(venue, api_key)


def _built_reader(built: Any) -> tuple[Any, str | None]:
    """Accept the tuple this module returns, or a test double that returns the reader."""
    if isinstance(built, tuple) and len(built) == 2 and (built[0] is None or built[1] is None):
        return built
    if built is None:
        return None, "reader_unavailable"
    return built, None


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
    from jarvise_assist.quick_live.transport import QuickReadError

    if venue.strip().lower() == "paper":
        _emit({"ok": False, "reason": "reader_unavailable"})
        raise typer.Exit(code=2)
    conn = _open_conn(db)
    reader: Any = None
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
        reader, blocked = _built_reader(build_clear_external_reader(venue, conn, chosen))
        if reader is None:
            _emit({"ok": False, "reason": blocked or "reader_unavailable"})
            raise typer.Exit(code=2)
        try:
            result = clear_external_ownership(
                conn,
                venue=venue,
                account_fp=chosen,
                symbol=symbol,
                confirm=confirm,
                now_ms=_wall_ms(),
                reader=reader,
            )
        except QuickReadError:
            _emit({"ok": False, "reason": "reader_io"})
            raise typer.Exit(code=2) from None
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        closer = getattr(reader, "close", None)
        if closer is not None:
            closer()
        conn.close()
    if not result.ok:
        _emit({"ok": False, "reason": result.reason})
        raise typer.Exit(code=2)
    _emit({"ok": True, "reason": result.reason, "symbol": symbol.strip().upper()})


@quick_account_app.command("rearm-legacy")
def rearm_legacy_command(
    venue: Annotated[str, typer.Option("--venue", help="demo or live.")],
    symbol: Annotated[str, typer.Option("--symbol", help="Symbol of the released, detached or held intent.")],
    intent_id: Annotated[
        str, typer.Option("--intent-id", help="The exact intent to put back under the guard.")
    ],
    confirm: Annotated[str, typer.Option("--confirm", help="Exact text rearm:<SYMBOL>:<intent id>.")],
    account_fp: Annotated[
        str | None,
        typer.Option("--account-fp", help="Account fingerprint. Must match the intent when given."),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Ask the guard to re-arm a held legacy intent. Records a request and sends no order.

    Needs the exact confirm text and a Quick intent whose lifecycle, identity and
    attempt rows all match this venue, account and symbol. The guard completes
    the re-arm from a fresh checkpoint; nothing is adopted implicitly.
    """
    from jarvise_assist.quick_live.owner_actions import request_rearm

    name = venue.strip().lower()
    if name not in {"demo", "live"}:
        _emit({"ok": False, "reason": "venue"})
        raise typer.Exit(code=2)
    conn = _open_conn(db)
    try:
        row = conn.execute(
            "SELECT account_fp FROM assist_quick_intent WHERE intent_id=? AND venue=? AND symbol=?",
            (intent_id.strip(), name, symbol.strip().upper()),
        ).fetchone()
        if row is None:
            _emit({"ok": False, "reason": "no_intent"})
            raise typer.Exit(code=2)
        found = str(row["account_fp"])
        if account_fp is not None and account_fp.strip() != found:
            _emit({"ok": False, "reason": "mismatch"})
            raise typer.Exit(code=2)
        reason = request_rearm(
            conn,
            venue=name,
            account_fp=found,
            symbol=symbol,
            intent_id=intent_id.strip(),
            confirm=confirm.strip(),
            now_ms=_wall_ms(),
        )
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    if reason != "ok":
        _emit({"ok": False, "reason": reason})
        raise typer.Exit(code=2)
    _emit({"ok": True, "reason": "requested", "symbol": symbol.strip().upper()})


@quick_account_app.command("policy-check")
def policy_check_command(
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Read the Quick risk policy. Writes nothing. Exit 2 when an invariant fails."""
    conn = open_readonly(db)
    try:
        payload = _policy_payload(conn)
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(payload)
    if not payload["ok"]:
        raise typer.Exit(code=2)


@quick_account_app.command("streak-reenable")
def streak_reenable_command(
    venue: Annotated[str, typer.Option("--venue", help="demo, live, or paper.")],
    account_fp: Annotated[str, typer.Option("--account-fp", help="Account fingerprint.")],
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Clear the streak lock.")] = False,
) -> None:
    """Clear the bot-Quick streak lock. Does not clear the day cap.

    ``reenable_baseline_ms`` is the one wall reading this command takes, and
    the write stores that same integer. An admission whose clock is earlier
    than the stamp is refused.
    """
    if not yes:
        _emit({"ok": False, "reason": "confirm_with_yes"})
        raise typer.Exit(code=2)
    now_ms = _wall_ms()
    from jarvise_assist.quick_live.day_record import reenable_streak

    conn = _open_conn(db)
    try:
        ok, reason = reenable_streak(
            conn,
            venue=venue,
            account_fp=account_fp,
            now_ms=now_ms,
        )
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit({"ok": ok, "reason": reason, "reenable_baseline_ms": now_ms})
    if not ok:
        raise typer.Exit(code=2)


@quick_account_app.command("ledger-copy-check")
def ledger_copy_check_command(
    db: Annotated[Path, typer.Option("--db", help="SQLite file opened read-only.")],
) -> None:
    """Count Quick ledger-copy rows. Writes nothing. A hint is not D-1 evidence."""
    conn = open_readonly(db)
    try:
        payload = _ledger_copy_payload(conn)
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(payload)


@quick_account_app.command("spread-report")
def spread_report_command(
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    symbol: Annotated[str | None, typer.Option("--symbol", help="One symbol, e.g. BTCUSDT.")] = None,
    since_days: Annotated[
        int | None, typer.Option("--since-days", min=1, max=365, help="Only rows from the last N days.")
    ] = None,
    source: Annotated[
        str, typer.Option("--source", help="interval (default), confirm, or all.")
    ] = "interval",
) -> None:
    """Spread and mark-last sample percentiles. Read-only. Thresholds come from the registry."""
    conn = open_readonly(db)
    try:
        payload = spread_report_payload(
            conn, symbol=symbol, since_days=since_days, now_ms=_wall_ms(), source=source
        )
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    except ValueError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(payload)


_DISPATCH_VENUES: frozenset[str] = frozenset({"demo", "live", "paper"})
_DISPATCH_REPORT_ROWS_DEFAULT = 20
_DISPATCH_REPORT_ROWS_MAX = 500


@quick_account_app.command("dispatch-report")
def dispatch_report_command(
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    venue: Annotated[
        str | None, typer.Option("--venue", help="demo, live, or paper. Omit for every venue.")
    ] = None,
    since_days: Annotated[
        int | None, typer.Option("--since-days", min=1, max=365, help="Only rows from the last N days.")
    ] = None,
    rows: Annotated[
        int,
        typer.Option("--rows", min=1, max=_DISPATCH_REPORT_ROWS_MAX, help="Newest timing rows to print."),
    ] = _DISPATCH_REPORT_ROWS_DEFAULT,
) -> None:
    """Close/trim checkpoint-to-dispatch timing and stale_task counts. Read-only."""
    name = None if venue is None else venue.strip().lower()
    if name is not None and name not in _DISPATCH_VENUES:
        _emit({"ok": False, "reason": "venue"})
        raise typer.Exit(code=2)
    conn = open_readonly(db)
    try:
        payload = dispatch_report_payload(
            conn, venue=name, since_days=since_days, now_ms=_wall_ms(), rows=rows
        )
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(payload)


@quick_account_app.command("soak-report")
def soak_report_command(
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
    since_ms: Annotated[
        int | None, typer.Option("--since-ms", help="Run start in epoch milliseconds.")
    ] = None,
    until_ms: Annotated[
        int | None, typer.Option("--until-ms", help="Run end in epoch milliseconds. Default is now.")
    ] = None,
) -> None:
    """Dry-run soak verdict from stored paper evidence. Read-only."""
    conn = open_readonly(db)
    try:
        payload = soak_report_payload(conn, since_ms=since_ms, until_ms=until_ms, now_ms=_wall_ms())
    except SoakReportError as exc:
        _emit({"ok": False, "reason": str(exc)})
        raise typer.Exit(code=2) from None
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    finally:
        conn.close()
    _emit(payload)
    code = exit_code_for(payload)
    if code != 0:
        raise typer.Exit(code=code)


def dispatch_report_payload(
    conn: sqlite3.Connection,
    *,
    venue: str | None,
    since_days: int | None,
    now_ms: int,
    rows: int,
) -> dict[str, object]:
    """Read close/trim timing events and stale_task counts. Writes nothing."""
    since_ms = 0 if since_days is None else now_ms - since_days * 86_400_000
    clauses = ["created_at_ms >= ?"]
    params: list[object] = [since_ms]
    if venue is not None:
        clauses.append("venue = ?")
        params.append(venue)
    where = " WHERE " + " AND ".join(clauses)
    events = conn.execute(
        "SELECT id, attempt_id, venue, symbol, kind, detail_json, created_at_ms FROM assist_quick_event"
        + where
        + " ORDER BY id",
        params,
    ).fetchall()
    timing: list[dict[str, object]] = []
    report_rows: list[dict[str, object]] = []
    by_leg = {"close": 0, "trim": 0}
    by_result: dict[str, int] = {}
    ages: list[Decimal] = []
    reads: list[Decimal] = []
    over_valid = 0
    barrier = 0
    fence = 0
    fence_age = 0
    for event in events:
        detail = _event_detail(event["detail_json"])
        kind = str(event["kind"])
        step = detail.get("step")
        if kind == "protect_contract" and step == "dispatch_timing":
            timing.append(detail)
            report_rows.append(
                {
                    "attempt_id": event["attempt_id"],
                    "symbol": event["symbol"],
                    "venue": event["venue"],
                    "leg": detail.get("leg"),
                    "route": detail.get("route"),
                    "checkpoint_age_ms": detail.get("checkpoint_age_ms"),
                    "result": detail.get("result"),
                }
            )
            leg = detail.get("leg")
            if leg in by_leg:
                by_leg[str(leg)] += 1
            result = detail.get("result")
            if isinstance(result, str) and result:
                by_result[result] = by_result.get(result, 0) + 1
            age = _report_int(detail.get("checkpoint_age_ms"))
            if age is not None:
                ages.append(Decimal(age))
                valid = _report_int(detail.get("dispatch_valid_ms"))
                if valid is not None and age > valid:
                    over_valid += 1
            taken = _report_int(detail.get("checkpoint_taken_ms"))
            done = _report_int(detail.get("checkpoint_done_ms"))
            if taken is not None and done is not None:
                reads.append(Decimal(done - taken))
            continue
        if kind == "protect_contract" and step == "stale_task":
            barrier += 1
            continue
        if kind == "refusal" and detail.get("detail") == "stale_task":
            fence += 1
            age = _report_int(detail.get("checkpoint_age_ms"))
            valid = _report_int(detail.get("dispatch_valid_ms"))
            if age is not None and valid is not None and age > valid:
                fence_age += 1
    newest = list(reversed(report_rows[-rows:])) if rows else []
    return {
        "ok": True,
        "venue": venue,
        "since_ms": since_ms,
        "close_trim": {
            "count": len(timing),
            "by_leg": by_leg,
            "by_result": by_result,
            "age_ms": _percentiles(ages),
            "over_valid": over_valid,
            "read_ms": _percentiles(reads),
        },
        "stale_task": {
            "barrier_record_or_task": barrier,
            "fence": fence,
            "fence_checkpoint_age": fence_age,
            "total": barrier + fence,
        },
        "rows": newest,
    }


def _event_detail(raw: object) -> dict[str, object]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _report_int(raw: object) -> int | None:
    if type(raw) is int:
        return raw
    return None


_SPREAD_PERCENTILES: tuple[int, ...] = (50, 90, 99)
_SPREAD_SOURCES: frozenset[str] = frozenset({"interval", "confirm", "all"})


def spread_report_payload(
    conn: sqlite3.Connection,
    *,
    symbol: str | None,
    since_days: int | None,
    now_ms: int,
    source: str = "interval",
) -> dict[str, object]:
    """Per-symbol percentiles of spread, mark-last and quote age, plus threshold counts.

    Reads only ``assist_quick_spread_sample`` and the inert overrides. A row
    beyond a registry threshold is counted, never changed. ``source`` keeps
    interval rows apart from confirm rows, which are taken at Quick confirms
    only; ``all`` mixes them.
    """
    from jarvise_assist.quick_live.quote import decimal_text, load_thresholds, quote_flags

    thresholds = load_thresholds(conn)
    clauses: list[str] = []
    params: list[object] = []
    if symbol is not None:
        wanted = symbol.strip().upper()
        if not wanted or not wanted.isascii() or not wanted.isalnum():
            raise ValueError("symbol")
        clauses.append("symbol = ?")
        params.append(wanted)
    if source not in _SPREAD_SOURCES:
        raise ValueError("source")
    if source != "all":
        clauses.append("source = ?")
        params.append(source)
    if since_days is not None:
        clauses.append("ts_ms >= ?")
        params.append(now_ms - since_days * 86_400_000)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    rows = conn.execute(
        "SELECT symbol, venue, source, spread_bps, mark_last_dev_pct, quote_age_ms "
        "FROM assist_quick_spread_sample" + where + " ORDER BY symbol, ts_ms",
        params,
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(str(row["symbol"]), []).append(row)
    symbols: dict[str, object] = {}
    for name, items in sorted(grouped.items()):
        spreads = [_report_decimal(item["spread_bps"]) for item in items]
        devs = [_report_decimal(item["mark_last_dev_pct"]) for item in items]
        ages = [age for age in (_report_age(item["quote_age_ms"]) for item in items) if age is not None]
        over: dict[str, int] = {"spread": 0, "spread_hard": 0, "mark_last": 0, "stale": 0}
        sources: dict[str, int] = {}
        venues: set[str] = set()
        for item, spread, dev in zip(items, spreads, devs, strict=True):
            age = _report_age(item["quote_age_ms"])
            for flag in quote_flags(
                name,
                spread_bps=spread,
                mark_last_dev_pct=dev,
                quote_age_ms=None if age is None else int(age),
                thresholds=thresholds,
            ):
                over[flag] += 1
            sources[str(item["source"])] = sources.get(str(item["source"]), 0) + 1
            venues.add(str(item["venue"]))
        count = len(items)
        symbols[name] = {
            "count": count,
            "venues": sorted(venues),
            "sources": dict(sorted(sources.items())),
            "spread_bps": _percentiles([value for value in spreads if value is not None]),
            "mark_last_dev_pct": _percentiles([value for value in devs if value is not None]),
            "quote_age_ms": _percentiles(ages),
            "over": over,
            "over_pct": {
                key: decimal_text((Decimal(value) * 100 / Decimal(count)).quantize(Decimal("0.01")))
                for key, value in over.items()
            },
            "spread_limit_bps": decimal_text(thresholds.spread_limit(name)),
            "mark_last_limit_pct": decimal_text(thresholds.mark_last_limit(name)),
        }
    payload: dict[str, object] = {
        "ok": True,
        "rows": len(rows),
        "source": source,
        "symbols": symbols,
        "thresholds": {
            "quick_spread_bps_major": decimal_text(thresholds.spread_bps_major),
            "quick_spread_bps_paxg": decimal_text(thresholds.spread_bps_paxg),
            "quick_spread_hard_bps": decimal_text(thresholds.spread_hard_bps),
            "quick_spread_pct_of_stop": decimal_text(thresholds.spread_pct_of_stop),
            "quick_mark_last_dev_pct": decimal_text(thresholds.mark_last_dev_pct),
            "quick_mark_last_dev_pct_paxg": decimal_text(thresholds.mark_last_dev_pct_paxg),
            "quick_quote_max_age_rest_ms": thresholds.quote_max_age_ms,
        },
        "not_evaluated": ["quick_spread_pct_of_stop"],
    }
    if not rows:
        payload["reason"] = "no_samples"
    return payload


def _report_decimal(raw: object) -> Decimal | None:
    if raw is None:
        return None
    try:
        value = Decimal(str(raw))
    except ArithmeticError:
        return None
    # Same size bound as the parser, so a corrupt row cannot expand on output.
    if not value.is_finite() or abs(value.adjusted()) > 30:
        return None
    return value


def _report_age(raw: object) -> Decimal | None:
    if type(raw) is not int:
        return None
    return Decimal(raw)


def _percentiles(values: list[Decimal]) -> dict[str, str | None]:
    """Nearest-rank p50/p90/p99 and max. Empty input gives ``None`` values."""
    from jarvise_assist.quick_live.quote import decimal_text

    ordered = sorted(values)
    out: dict[str, str | None] = {}
    for pct in _SPREAD_PERCENTILES:
        if not ordered:
            out[f"p{pct}"] = None
            continue
        rank = -(-pct * len(ordered) // 100)
        out[f"p{pct}"] = decimal_text(ordered[max(rank, 1) - 1])
    out["max"] = decimal_text(ordered[-1]) if ordered else None
    return out


def open_readonly(db: Path | None) -> sqlite3.Connection:
    """Open SQLite with ``mode=ro``. This does not migrate and does not write."""
    from urllib.parse import quote

    target = db if db is not None else analytics_db_path()
    uri = "file:" + quote(str(target.resolve()), safe="/") + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        _emit({"ok": False, "reason": "db_error"})
        raise typer.Exit(code=2) from None
    conn.row_factory = sqlite3.Row
    return conn


_LEDGER_COPY_TABLES_SQL = """
SELECT name FROM sqlite_master
WHERE type='table' AND (name LIKE 'assist_quick_%' OR name = 'assist_exec_log')
ORDER BY name
"""

_UNRESOLVED_ATTEMPT_SQL = """
SELECT COUNT(*) AS n FROM assist_quick_attempt
WHERE leg != 'cancel'
  AND state != 'ABORTED'
  AND (terminal_outcome IS NULL OR terminal_outcome <> 'REJECTED')
  AND (
        dispatch_signed_ts_ms IS NOT NULL
        OR planned_used != 0
        OR state IN ('SENT', 'ACCEPTED_NOT_TERMINAL', 'UNKNOWN_HELD', 'TERMINAL')
      )
  AND NOT EXISTS (
        SELECT 1 FROM assist_quick_order_ref AS ref
        WHERE ref.attempt_id = assist_quick_attempt.attempt_id
      )
  AND NOT EXISTS (
        SELECT 1 FROM assist_quick_event AS event
        WHERE event.attempt_id = assist_quick_attempt.attempt_id
          AND event.kind = 'owner_clear'
      )
"""


def _copy_table_allowed(name: str) -> bool:
    """True only for ``assist_quick_%`` and ``assist_exec_log``. ``partner_*`` is refused."""
    if name.startswith("partner_"):
        return False
    return name.startswith("assist_quick_") or name == "assist_exec_log"


def _policy_payload(conn: sqlite3.Connection) -> dict[str, object]:
    from jarvise_assist.quick_config import get_quick_config
    from jarvise_assist.quick_live.policy import cap_u, load_policy_settings, validate_invariants
    from jarvise_assist.quick_live.repo import inert_overrides

    try:
        config = get_quick_config(conn)
        overrides = inert_overrides(conn)
        settings = load_policy_settings(overrides)
        risk = Decimal(str(config.values["quick_risk_pct"]))
        fee = Decimal(str(config.values["quick_fee_bps_per_side"]))
        failed = list(validate_invariants(settings, risk, fee))
        limit = cap_u(settings, risk)
    except (sqlite3.Error, KeyError, ValueError):
        return {
            "ok": False,
            "risk_pct": None,
            "fee_bps_per_side": None,
            "cap_u": None,
            "max_concurrent": None,
            "failed": ["settings_missing"],
            "repair_hint": "",
        }
    hint = ""
    if failed:
        hint = (
            "The seed quick_risk_pct is 1.0. At fee 6 bps and the default "
            "tolerance, lower quick_max_concurrent, raise quick_day_loss_cap_pct "
            "or quick_day_loss_cap_r to at least max_concurrent times risk_pct, "
            "or set quick_risk_pct to 0.5. At fee 30 bps the margin comparison "
            "can still fail a percent that passes at fee 6. Those visible "
            "risk and fee values are not checked when written; admission "
            "refuses them with policy_invalid."
        )
    return {
        "ok": not failed,
        "risk_pct": _plain_decimal(risk),
        "fee_bps_per_side": _plain_decimal(fee),
        "cap_u": None if limit is None else _plain_decimal(limit),
        "max_concurrent": settings.max_concurrent,
        "failed": failed,
        "repair_hint": hint,
    }


def _ledger_copy_payload(conn: sqlite3.Connection) -> dict[str, object]:
    present = [str(row["name"]) for row in conn.execute(_LEDGER_COPY_TABLES_SQL)]
    for name in present:
        if not _copy_table_allowed(name):
            raise sqlite3.Error("table")
    have = set(present)

    def count(table: str, sql: str) -> object:
        if table not in have:
            return "missing"
        row = conn.execute(sql).fetchone()
        return 0 if row is None else int(row[0])

    attempts: object
    if "assist_quick_attempt" not in have:
        attempts = "missing"
    else:
        attempts = {
            str(row["state"]): int(row["n"])
            for row in conn.execute(
                "SELECT state, COUNT(*) AS n FROM assist_quick_attempt GROUP BY state ORDER BY state"
            )
        }
    return {
        "ok": True,
        "note": "a ledger-copy hint is not D-1 evidence",
        "open_quick_trade": count(
            "assist_quick_trade",
            "SELECT COUNT(*) FROM assist_quick_trade WHERE status='open'",
        ),
        "open_quick_registration": count(
            "assist_quick_registration",
            "SELECT COUNT(*) FROM assist_quick_registration WHERE status='open'",
        ),
        "plans": count("assist_quick_intent_plan", "SELECT COUNT(*) FROM assist_quick_intent_plan"),
        "attempts_by_state": attempts,
        "fills": count("assist_quick_fill", "SELECT COUNT(*) FROM assist_quick_fill"),
        "unresolved_attempts": count("assist_quick_attempt", _UNRESOLVED_ATTEMPT_SQL),
        "exec_log_algo_order": count(
            "assist_exec_log",
            "SELECT COUNT(*) FROM assist_exec_log WHERE endpoint LIKE '%algoOrder%'",
        ),
    }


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
