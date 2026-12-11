"""Read-only export of decision-time cards, outcomes, funding, and spot bars.

Run ``python -m jarvise_assist.hermes_eval_export --db <ledger-copy>``.
The ledger is opened with ``mode=ro&immutable=1`` and ``PRAGMA query_only=ON``.
A ``-wal`` or ``-shm`` file beside the copy is ``unclean_copy``. A missing
path is ``missing_db`` and is not created.

SQL identifiers come from ``ALLOWLIST`` only. Outcome rows are a separate
file. ``pnl_usdt`` is not selected: results of this export are prices, R, and
rates, not money amounts.

The window is ``EVAL_WINDOW_START_MS`` / ``EVAL_WINDOW_END_MS``. When both
are 0, pass ``--lock-date-ms``. This module does not read the clock for that
window. ``generated_at`` is supplied by the caller; the CLI stamps it.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import time
from collections.abc import Sequence
from pathlib import Path

from jarvise_trader.eval.cards import (
    CARDS_FILE,
    FILE_NAMES,
    FUNDING_FILE,
    MANIFEST_FILE,
    OUTCOMES_FILE,
    SCHEMA_VERSION,
    SPOT_BARS_FILE,
    EvalCard,
    EvalSchemaError,
    FundingRow,
    SpotBar,
    dump_json,
    format_stored_number,
    parse_cards_document,
    parse_funding_document,
    parse_spot_document,
    sha256_bytes,
    verify_manifest,
)
from jarvise_trader.eval.history import EvalConfigError, resolve_eval_window
from jarvise_trader.eval.outcomes import (
    OutcomeRow,
    OutcomeSchemaError,
    parse_outcomes_document,
    validate_outcomes_file,
)
from jarvise_trader.settings import TraderSettings, load_trader_settings
from jarvise_trader.sources import INTERVAL_MS
from jarvise_trader.startup import StartupCheckError, check_trader_process_env, ensure_trader_process_env

_SIGNAL_COLUMNS = (
    "id",
    "analysis_id",
    "symbol",
    "side",
    "entry",
    "stop",
    "target",
    "leverage",
    "leverage_capped",
    "uncapped_leverage",
    "created_at_ms",
    "expires_at_ms",
    "status",
    "sent_at_ms",
)
_TRACK_COLUMNS = (
    "signal_id",
    "kind",
    "cohort",
    "block_reason",
    "exit_at_ms",
    "exit_px",
    "exit_reason",
    "gross_r",
)
_ANALYSIS_COLUMNS = ("analysis_id", "confidence_score")
_FUNDING_COLUMNS = ("symbol", "timestamp", "funding_rate", "ingested_at")
_SPOT_COLUMNS = ("symbol", "timestamp", "timeframe", "open", "high", "low", "close", "volume")

ALLOWLIST: dict[str, tuple[str, ...]] = {
    "assist_signal": _SIGNAL_COLUMNS,
    "assist_track": _TRACK_COLUMNS,
    "analysis_output": _ANALYSIS_COLUMNS,
    "derivatives_analytics": _FUNDING_COLUMNS,
    "market_technicals": _SPOT_COLUMNS,
}
_TABLE_ORDER = tuple(ALLOWLIST)
_CARD_SIGNAL = (
    "id",
    "analysis_id",
    "symbol",
    "side",
    "entry",
    "stop",
    "target",
    "leverage",
    "leverage_capped",
    "uncapped_leverage",
    "created_at_ms",
    "expires_at_ms",
)
_CARD_TRACK = ("kind", "cohort", "block_reason")
_OUTCOME_SIGNAL = ("id", "status", "sent_at_ms")
_OUTCOME_TRACK = ("exit_at_ms", "exit_px", "exit_reason", "gross_r")
_KINDS = frozenset({"sent", "blocked"})
_WRITE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|REPLACE|ATTACH|DETACH|CREATE|DROP|ALTER|VACUUM)\b", re.IGNORECASE
)
_FORBIDDEN_SQL = ("qty", "notional", "loss_at_stop", "balance_usdt", "pnl_usdt", "funding_usdt")


class EvalExportError(RuntimeError):
    """The export refused the copy or a row. The message is a code."""


def sql_statements(*, kind_count: int, symbol_count: int) -> tuple[str, ...]:
    """SQL this exporter can run. Identifiers are allowlist constants."""
    statements = [
        "PRAGMA query_only=ON",
        *(_table_info(table) for table in _TABLE_ORDER),
        _card_sql(kind_count),
        _outcome_sql(kind_count),
    ]
    if symbol_count:
        statements.append(_funding_sql(symbol_count))
        statements.append(_spot_sql(symbol_count))
    return tuple(_guard(statement) for statement in statements)


def open_ledger_copy(path: Path) -> sqlite3.Connection:
    """Open an existing copy read-only. Do not create the file or a sidecar."""
    if not isinstance(path, Path):
        path = Path(path)
    if not path.is_file():
        raise EvalExportError("missing_db")
    text = os.fspath(path)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(text + suffix):
            raise EvalExportError("unclean_copy")
    absolute = path if path.is_absolute() else path.resolve()
    try:
        conn = sqlite3.connect(f"{absolute.as_uri()}?mode=ro&immutable=1", uri=True)
    except sqlite3.Error:
        raise EvalExportError("ledger_open_failed") from None
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def export_eval(
    db_path: Path,
    *,
    out: Path | None = None,
    lock_date_ms: int | None = None,
    settings: TraderSettings | None = None,
    generated_at_ms: int,
    sql_log: list[str] | None = None,
) -> Path:
    """Write the five export files. Returns the output directory."""
    ensure_trader_process_env()
    if type(generated_at_ms) is not int or generated_at_ms < 0:
        raise EvalExportError("generated_at")
    resolved = load_trader_settings(None) if settings is None else settings
    if not isinstance(resolved, TraderSettings):
        raise EvalExportError("settings_type")
    try:
        start_ms, end_ms = resolve_eval_window(resolved, lock_date_ms=lock_date_ms)
    except EvalConfigError as exc:
        raise EvalExportError(str(exc)) from None
    kinds = _kinds(resolved)
    cohort = resolved.EVAL_COHORT
    if not isinstance(cohort, str) or cohort == "":
        raise EvalExportError("cohort")
    history_bars = resolved.EMA200_HISTORY_BARS
    if type(history_bars) is not int or history_bars < 1:
        raise EvalExportError("history_bars")
    destination = Path(str(resolved.EVAL_INPUT_DIR)) if out is None else Path(out)
    conn = open_ledger_copy(Path(db_path))
    try:
        log: list[str] = [_guard("PRAGMA query_only=ON")]
        _require_columns(conn, log)
        card_sql = _guard(_card_sql(len(kinds)))
        outcome_sql = _guard(_outcome_sql(len(kinds)))
        log.append(card_sql)
        log.append(outcome_sql)
        window_params = (cohort, *kinds, start_ms, end_ms)
        card_rows = conn.execute(card_sql, window_params).fetchall()
        outcome_rows = conn.execute(outcome_sql, window_params).fetchall()
        cards = tuple(
            sorted(
                (_card_from_row(row) for row in card_rows),
                key=lambda card: (card.created_at_ms, card.id),
            )
        )
        outcomes = tuple(sorted((_outcome_from_row(row) for row in outcome_rows), key=lambda item: item.id))
        if {card.id for card in cards} != {item.id for item in outcomes}:
            raise EvalExportError("outcome_mismatch")
        symbols = tuple(sorted({card.symbol for card in cards}))
        funding_db: list[sqlite3.Row] = []
        spot_db: list[sqlite3.Row] = []
        if symbols:
            first = min(card.created_at_ms for card in cards)
            seed_4h = first - history_bars * INTERVAL_MS["4h"]
            seed_1h = first - history_bars * INTERVAL_MS["1h"]
            funding_sql = _guard(_funding_sql(len(symbols)))
            spot_sql = _guard(_spot_sql(len(symbols)))
            log.append(funding_sql)
            log.append(spot_sql)
            funding_db = list(conn.execute(funding_sql, (start_ms, end_ms, *symbols)))
            spot_db = list(conn.execute(spot_sql, (seed_4h, end_ms, seed_1h, end_ms, *symbols)))
        funding = tuple(
            sorted((_funding_from_row(row) for row in funding_db), key=lambda item: (item.symbol, item.at_ms))
        )
        spots = tuple(
            sorted(
                (_spot_from_row(row) for row in spot_db),
                key=lambda item: (item.symbol, item.interval, item.open_time),
            )
        )
    finally:
        conn.close()
    if sql_log is not None:
        sql_log.extend(log)
    _write_dir(
        destination,
        cards=cards,
        outcomes=outcomes,
        funding=funding,
        spots=spots,
        settings=resolved,
        generated_at_ms=generated_at_ms,
    )
    return destination


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry. Names only when the process env is refused."""
    result = check_trader_process_env()
    if not result.ok:
        print("fail")
        for name in result.offending_names:
            print(name)
        return 1
    parser = argparse.ArgumentParser(prog="hermes_eval_export")
    parser.add_argument("--db", required=True)
    parser.add_argument("--out", default=None)
    parser.add_argument("--lock-date-ms", type=int, default=None)
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 2
    try:
        destination = export_eval(
            Path(args.db),
            out=Path(args.out) if args.out else None,
            lock_date_ms=args.lock_date_ms,
            settings=load_trader_settings(os.environ, quiet=True),
            generated_at_ms=_generated_at_ms(),
        )
    except StartupCheckError as exc:
        print("fail")
        for name in exc.offending_names:
            print(name)
        return 1
    except (EvalExportError, EvalSchemaError, OutcomeSchemaError) as exc:
        print(str(exc))
        return 1
    print(destination)
    return 0


def _generated_at_ms() -> int:
    return time.time_ns() // 1_000_000


def _write_dir(
    destination: Path,
    *,
    cards: tuple[EvalCard, ...],
    outcomes: tuple[OutcomeRow, ...],
    funding: tuple[FundingRow, ...],
    spots: tuple[SpotBar, ...],
    settings: TraderSettings,
    generated_at_ms: int,
) -> None:
    rows = {
        CARDS_FILE: [card.to_json() for card in cards],
        OUTCOMES_FILE: [row.to_json() for row in outcomes],
        FUNDING_FILE: [row.to_json() for row in funding],
        SPOT_BARS_FILE: [bar.to_json() for bar in spots],
    }
    documents = {name: {"schema_version": SCHEMA_VERSION, "rows": body} for name, body in rows.items()}
    parse_cards_document(documents[CARDS_FILE])
    parse_outcomes_document(documents[OUTCOMES_FILE])
    parse_funding_document(documents[FUNDING_FILE])
    parse_spot_document(documents[SPOT_BARS_FILE])
    blobs = {name: dump_json(body) for name, body in documents.items()}
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": generated_at_ms,
        "coin_trend": _coin_trend(settings),
        "files": {
            role: {"name": name, "sha256": sha256_bytes(blobs[name]), "rows": len(rows[name])}
            for role, name in FILE_NAMES.items()
        },
    }
    destination.mkdir(parents=True, exist_ok=True)
    for name, blob in blobs.items():
        (destination / name).write_bytes(blob)
    (destination / MANIFEST_FILE).write_bytes(dump_json(manifest))
    verify_manifest(destination)
    validate_outcomes_file(destination)


def _coin_trend(settings: TraderSettings) -> dict[str, object]:
    from jarvise_trader.catalog import settings_catalog

    body: dict[str, object] = {}
    for spec in settings_catalog():
        if spec.key.startswith("COIN_TREND_"):
            body[spec.key] = _json_setting(getattr(settings, spec.key))
    return body


def _json_setting(value: object) -> object:
    if isinstance(value, tuple):
        return [_json_setting(item) for item in value]
    if isinstance(value, bool) or isinstance(value, (str, int)) or value is None:
        return value
    if isinstance(value, float):
        return value
    raise EvalExportError("coin_trend_type")


def _kinds(settings: TraderSettings) -> tuple[str, ...]:
    kinds = settings.EVAL_CARD_KINDS
    if not isinstance(kinds, tuple) or not kinds or any(item not in _KINDS for item in kinds):
        raise EvalExportError("card_kinds")
    return kinds


def _require_columns(conn: sqlite3.Connection, log: list[str]) -> None:
    for table in _TABLE_ORDER:
        statement = _guard(_table_info(table))
        log.append(statement)
        found = {str(row["name"]) for row in conn.execute(statement)}
        for column in ALLOWLIST[table]:
            if column not in found:
                raise EvalExportError(f"missing_column table={table} column={column}")


def _card_from_row(row: sqlite3.Row) -> EvalCard:
    analysis_id = row["analysis_id"]
    score = row["confidence_score"]
    if analysis_id is None or score is None:
        confidence: object = "confidence_unknown"
    else:
        confidence = format_stored_number(score)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [
            {
                "id": row["id"],
                "analysis_id": analysis_id if analysis_id else None,
                "symbol": row["symbol"],
                "side": row["side"],
                "entry": format_stored_number(row["entry"]),
                "stop": format_stored_number(row["stop"]),
                "target": format_stored_number(row["target"]),
                "leverage": row["leverage"],
                "leverage_capped": _capped(row["leverage_capped"]),
                "uncapped_leverage": row["uncapped_leverage"],
                "created_at_ms": row["created_at_ms"],
                "expires_at_ms": row["expires_at_ms"],
                "kind": row["kind"],
                "cohort": row["cohort"],
                "block_reason": row["block_reason"] if row["block_reason"] else None,
                "confidence": confidence,
            }
        ],
    }
    try:
        return parse_cards_document(payload)[0]
    except EvalSchemaError as exc:
        raise EvalExportError(str(exc)) from None


def _outcome_from_row(row: sqlite3.Row) -> OutcomeRow:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [
            {
                "id": row["id"],
                "status": row["status"],
                "sent_at_ms": row["sent_at_ms"],
                "exit_at_ms": row["exit_at_ms"],
                "exit_px": None if row["exit_px"] is None else format_stored_number(row["exit_px"]),
                "exit_reason": row["exit_reason"] if row["exit_reason"] else None,
                "gross_r": None if row["gross_r"] is None else format_stored_number(row["gross_r"]),
            }
        ],
    }
    try:
        return parse_outcomes_document(payload)[0]
    except OutcomeSchemaError as exc:
        raise EvalExportError(str(exc)) from None


def _funding_from_row(row: sqlite3.Row) -> FundingRow:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [
            {
                "symbol": row["symbol"],
                "at_ms": row["timestamp"],
                "rate": format_stored_number(row["funding_rate"]),
            }
        ],
    }
    try:
        return parse_funding_document(payload)[0]
    except EvalSchemaError as exc:
        raise EvalExportError(str(exc)) from None


def _spot_from_row(row: sqlite3.Row) -> SpotBar:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [
            {
                "symbol": row["symbol"],
                "interval": row["timeframe"],
                "open_time": row["timestamp"],
                "open": format_stored_number(row["open"]),
                "high": format_stored_number(row["high"]),
                "low": format_stored_number(row["low"]),
                "close": format_stored_number(row["close"]),
                "volume": format_stored_number(row["volume"]),
            }
        ],
    }
    try:
        return parse_spot_document(payload)[0]
    except EvalSchemaError as exc:
        raise EvalExportError(str(exc)) from None


def _capped(value: object) -> bool:
    if value == 0:
        return False
    if value == 1:
        return True
    raise EvalExportError("leverage_capped")


def _table_info(table: str) -> str:
    _known_table(table)
    return f"PRAGMA table_info({table})"


def _card_sql(kind_count: int) -> str:
    return (
        "SELECT "
        + _columns("s", "assist_signal", _CARD_SIGNAL)
        + ", "
        + _columns("t", "assist_track", _CARD_TRACK)
        + ", "
        + _columns("a", "analysis_output", ("confidence_score",))
        + " FROM assist_signal AS s"
        + " INNER JOIN assist_track AS t ON t.signal_id = s.id"
        + " LEFT JOIN analysis_output AS a ON a.analysis_id = s.analysis_id"
        + f" WHERE t.cohort = ? AND t.kind IN ({_qmarks(kind_count)})"
        + " AND s.created_at_ms >= ? AND s.created_at_ms < ?"
    )


def _outcome_sql(kind_count: int) -> str:
    return (
        "SELECT "
        + _columns("s", "assist_signal", _OUTCOME_SIGNAL)
        + ", "
        + _columns("t", "assist_track", _OUTCOME_TRACK)
        + " FROM assist_signal AS s"
        + " INNER JOIN assist_track AS t ON t.signal_id = s.id"
        + f" WHERE t.cohort = ? AND t.kind IN ({_qmarks(kind_count)})"
        + " AND s.created_at_ms >= ? AND s.created_at_ms < ?"
    )


def _funding_sql(symbol_count: int) -> str:
    _known_table("derivatives_analytics")
    return (
        "SELECT d.symbol, d.timestamp, d.funding_rate"
        " FROM derivatives_analytics AS d"
        " INNER JOIN ("
        "SELECT symbol, timestamp, MIN(ingested_at) AS ingested_at"
        " FROM derivatives_analytics"
        " WHERE timestamp >= ? AND timestamp < ? AND symbol IN ("
        + _qmarks(symbol_count)
        + ") AND funding_rate IS NOT NULL"
        " GROUP BY symbol, timestamp"
        ") AS picked"
        " ON d.symbol = picked.symbol AND d.timestamp = picked.timestamp"
        " AND d.ingested_at = picked.ingested_at"
    )


def _spot_sql(symbol_count: int) -> str:
    _known_table("market_technicals")
    return (
        "SELECT symbol, timestamp, timeframe, open, high, low, close, volume"
        " FROM market_technicals"
        " WHERE ((timeframe = '4h' AND timestamp >= ? AND timestamp < ?)"
        " OR (timeframe = '1h' AND timestamp >= ? AND timestamp < ?))"
        " AND symbol IN (" + _qmarks(symbol_count) + ")"
    )


def _columns(alias: str, table: str, columns: tuple[str, ...]) -> str:
    _known_table(table)
    if not alias.isidentifier():
        raise EvalExportError("sql_ident")
    allowed = ALLOWLIST[table]
    parts: list[str] = []
    for column in columns:
        if column not in allowed or not column.isidentifier():
            raise EvalExportError("sql_column")
        parts.append(f"{alias}.{column}")
    return ", ".join(parts)


def _known_table(table: str) -> None:
    if table not in ALLOWLIST or not table.isidentifier():
        raise EvalExportError("sql_ident")
    folded = table.lower()
    if folded.startswith("partner") or "kyc" in folded:
        raise EvalExportError("sql_ident")


def _qmarks(count: int) -> str:
    if type(count) is not int or count < 1:
        raise EvalExportError("sql_placeholders")
    return ", ".join("?" for _ in range(count))


def _guard(sql: str) -> str:
    folded = sql.lower()
    if _WRITE.search(sql) or "partner" in folded or "kyc" in folded:
        raise EvalExportError("sql_rejected")
    for column in _FORBIDDEN_SQL:
        if re.search(rf"\b{column}\b", folded):
            raise EvalExportError("sql_rejected")
    if not (
        folded.startswith("select")
        or folded.startswith("pragma query_only")
        or folded.startswith("pragma table_info")
    ):
        raise EvalExportError("sql_rejected")
    return sql


if __name__ == "__main__":
    raise SystemExit(main())
