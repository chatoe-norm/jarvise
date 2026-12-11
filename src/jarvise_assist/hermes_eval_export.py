"""Read-only export of decision-time cards, outcomes, funding, and spot bars.

Run ``python -m jarvise_assist.hermes_eval_export --db <ledger-copy>``.
The ledger is opened with ``mode=ro&immutable=1`` and ``PRAGMA query_only=ON``.
A symlink, including a symlinked parent other than the macOS ``/var`` and
``/tmp`` prefixes, is ``linked_db``. ``-wal``, ``-shm``, and ``-journal``
files beside the real path are ``unclean_copy``. A missing path is
``missing_db`` and is not created.

SQL identifiers come from ``ALLOWLIST`` only. Outcome rows are a separate
file. ``pnl_usdt`` is not selected: results of this export are prices, R, and
rates, not money amounts.

A card with ``sent_at_ms`` set and ``sent_at_ms > created_at_ms`` was promoted
after the hold. The later prices were not known at ``created_at_ms``, so the
row is ``promoted_later`` and is left out of ``cards.json``, ``outcomes.json``,
and the spot and funding queries. The manifest records
``excluded.promoted_later``. ``sent_at_ms`` is selected only for that test
and is not written on a card. A null ``sent_at_ms``, or one equal to
``created_at_ms``, is not promoted.

Funding is read for the card pair and its base coin (``BTCUSDT`` and ``BTC``).
The quote strip keeps the longest suffix among ``USDT``, ``USDC``, ``BUSD``,
and ``USD``, and only when the remainder is non-empty, so ``BTCBUSD`` is
``BTC``. A symbol with no recognised quote stays as it is. The file stores
the card pair.
Two different non-null rates for one normalised symbol and timestamp are
``funding_collision``. Identical rates collapse. One source symbol keeps the
earliest ``ingested_at``. Two card pairs that share a base are
``funding_alias_collision``.

Spot history starts at the interval boundary at or before the first decision,
minus ``EMA200_HISTORY_BARS`` intervals. The query then uses the earlier of
that seed and the window start, so an unaligned decision still has a full
closed-bar seed and a late first card does not drop the requested window.

A symlinked output directory is ``linked_output_dir``. A symlinked target
(cards, outcomes, funding, spot bars, or the manifest) is ``linked_output``
and is not followed. A target that is the input ledger path, or the same
file identity (``st_dev`` and ``st_ino``, so a hard link is caught), is
``output_is_input``. That includes a ledger that sits in the output directory
under one of those file names. Each file is written to a new temporary file
in that directory and ``os.replace``d onto the target, so a regular file is
replaced without truncating a hard link that has another name. A refusal
writes no output file.

The window is ``EVAL_WINDOW_START_MS`` / ``EVAL_WINDOW_END_MS``. When both
are 0, pass ``--lock-date-ms``. This module does not read the clock for that
window. ``generated_at`` is supplied by the caller; the CLI stamps it.
``excluded`` is part of the manifest digest. Only ``generated_at`` is left out.
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import tempfile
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


def sql_statements(
    *,
    kind_count: int,
    symbol_count: int,
    funding_symbol_count: int | None = None,
) -> tuple[str, ...]:
    """SQL this exporter can run. Identifiers are allowlist constants."""
    funding_count = symbol_count if funding_symbol_count is None else funding_symbol_count
    statements = [
        "PRAGMA query_only=ON",
        *(_table_info(table) for table in _TABLE_ORDER),
        _card_sql(kind_count),
        _outcome_sql(kind_count),
    ]
    if funding_count:
        statements.append(_funding_sql(funding_count))
    if symbol_count:
        statements.append(_spot_sql(symbol_count))
    return tuple(_guard(statement) for statement in statements)


_SYSTEM_SYMLINKS = {"/var": "/private/var", "/tmp": "/private/tmp"}
_SIDECARS = ("-wal", "-shm", "-journal")
# Longest suffix first. ``USD`` is after ``BUSD``, so ``BTCBUSD`` is ``BTC``.
_QUOTES = ("USDT", "USDC", "BUSD", "USD")


def open_ledger_copy(path: Path) -> sqlite3.Connection:
    """Open an existing copy read-only. Do not create the file or a sidecar.

    A symlink is refused before the file is opened. Sidecars are checked
    beside the real path, and that same path is the one SQLite opens.
    """
    if not isinstance(path, Path):
        path = Path(path)
    text = os.fspath(path)
    if _linked_copy(text):
        raise EvalExportError("linked_db")
    real = os.path.realpath(text)
    if not os.path.isfile(real):
        raise EvalExportError("missing_db")
    for suffix in _SIDECARS:
        if os.path.exists(real + suffix):
            raise EvalExportError("unclean_copy")
    try:
        conn = sqlite3.connect(f"{Path(real).as_uri()}?mode=ro&immutable=1", uri=True)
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
        kept_cards, promoted_cards = _without_promoted(card_rows)
        kept_outcomes, promoted_outcomes = _without_promoted(outcome_rows)
        if promoted_cards != promoted_outcomes:
            raise EvalExportError("outcome_mismatch")
        promoted_later = len(promoted_cards)
        cards = tuple(
            sorted(
                (_card_from_row(row) for row in kept_cards),
                key=lambda card: (card.created_at_ms, card.id),
            )
        )
        outcomes = tuple(sorted((_outcome_from_row(row) for row in kept_outcomes), key=lambda item: item.id))
        if {card.id for card in cards} != {item.id for item in outcomes}:
            raise EvalExportError("outcome_mismatch")
        symbols = tuple(sorted({card.symbol for card in cards}))
        funding_db: list[sqlite3.Row] = []
        spot_db: list[sqlite3.Row] = []
        if symbols:
            _reject_funding_alias(symbols)
            first = min(card.created_at_ms for card in cards)
            seed_4h = _spot_lower_bound(first, INTERVAL_MS["4h"], history_bars, start_ms)
            seed_1h = _spot_lower_bound(first, INTERVAL_MS["1h"], history_bars, start_ms)
            funding_symbols = _funding_query_symbols(symbols)
            funding_sql = _guard(_funding_sql(len(funding_symbols)))
            spot_sql = _guard(_spot_sql(len(symbols)))
            log.append(funding_sql)
            log.append(spot_sql)
            funding_db = list(conn.execute(funding_sql, (start_ms, end_ms, *funding_symbols)))
            spot_db = list(conn.execute(spot_sql, (seed_4h, end_ms, seed_1h, end_ms, *symbols)))
        funding = _collapse_funding(funding_db, symbols)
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
        ledger_path=Path(db_path),
        cards=cards,
        outcomes=outcomes,
        funding=funding,
        spots=spots,
        settings=resolved,
        generated_at_ms=generated_at_ms,
        promoted_later=promoted_later,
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


_OUTPUT_NAMES = (*FILE_NAMES.values(), MANIFEST_FILE)


def _write_dir(
    destination: Path,
    *,
    ledger_path: Path,
    cards: tuple[EvalCard, ...],
    outcomes: tuple[OutcomeRow, ...],
    funding: tuple[FundingRow, ...],
    spots: tuple[SpotBar, ...],
    settings: TraderSettings,
    generated_at_ms: int,
    promoted_later: int,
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
        "excluded": {"promoted_later": promoted_later},
    }
    payloads = tuple((name, blobs[name]) for name in FILE_NAMES.values())
    payloads = (*payloads, (MANIFEST_FILE, dump_json(manifest)))
    _refuse_output_targets(destination, ledger_path, _OUTPUT_NAMES)
    for name, blob in payloads:
        _replace_file(destination / name, blob)
    verify_manifest(destination)
    validate_outcomes_file(destination)


def _refuse_output_targets(destination: Path, ledger_path: Path, names: tuple[str, ...]) -> None:
    """Refuse a linked output or a target that is the input ledger.

    Checks finish before any output file is written. The directory itself
    being a symlink is not followed.
    """
    dest_text = os.fspath(destination)
    if os.path.islink(dest_text):
        raise EvalExportError("linked_output_dir")
    if not os.path.isdir(dest_text):
        destination.mkdir(parents=True, exist_ok=True)
    real_ledger = os.path.realpath(os.fspath(ledger_path))
    ledger_stat = os.stat(real_ledger)
    ledger_id = (ledger_stat.st_dev, ledger_stat.st_ino)
    dest_real = os.path.realpath(dest_text)
    ledger_name = os.path.basename(real_ledger)
    if os.path.dirname(real_ledger) == dest_real and ledger_name in names:
        raise EvalExportError("output_is_input")
    for name in names:
        target_text = os.fspath(destination / name)
        if os.path.islink(target_text):
            raise EvalExportError("linked_output")
        if not os.path.lexists(target_text):
            continue
        info = os.stat(target_text, follow_symlinks=False)
        same_inode = (info.st_dev, info.st_ino) == ledger_id
        if same_inode or os.path.realpath(target_text) == real_ledger:
            raise EvalExportError("output_is_input")


def _replace_file(path: Path, blob: bytes) -> None:
    """Write ``blob`` to a new file, then rename it onto ``path``.

    The temporary file is created with ``O_EXCL`` in the same directory.
    ``os.replace`` changes the directory entry, so a hard link under another
    name keeps its old bytes. The temporary file is removed if the replace
    does not finish.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=os.fspath(path.parent))
    try:
        try:
            _write_all(fd, blob)
        finally:
            os.close(fd)
        os.replace(tmp_name, os.fspath(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_all(fd: int, blob: bytes) -> None:
    offset = 0
    while offset < len(blob):
        written = os.write(fd, blob[offset:])
        if written <= 0:
            raise OSError("short write")
        offset += written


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
        + _columns("s", "assist_signal", _CARD_SIGNAL + ("sent_at_ms",))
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
        + _columns("s", "assist_signal", _OUTCOME_SIGNAL + ("created_at_ms",))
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
        "SELECT "
        + _columns(
            "d",
            "derivatives_analytics",
            ("symbol", "timestamp", "funding_rate", "ingested_at"),
        )
        + " FROM derivatives_analytics AS d"
        + " WHERE d.timestamp >= ? AND d.timestamp < ? AND d.symbol IN ("
        + _qmarks(symbol_count)
        + ") AND d.funding_rate IS NOT NULL"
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


def _linked_copy(text: str) -> bool:
    """True when the caller path walks through a symlink.

    macOS resolves ``/var`` to ``/private/var`` and ``/tmp`` to ``/private/tmp``.
    Those two prefixes are the system path, not a ledger the caller linked.
    Every other symlink, including a linked parent directory, is refused.
    """
    if os.path.islink(text):
        return True
    absolute = os.path.abspath(text)
    parts = Path(absolute).parts
    walked = parts[0]
    for part in parts[1:]:
        walked = os.path.join(walked, part)
        if not os.path.islink(walked):
            continue
        if _SYSTEM_SYMLINKS.get(walked) == os.path.realpath(walked):
            continue
        return True
    return False


def _promoted_later(sent_at_ms: object, created_at_ms: object) -> bool:
    if sent_at_ms is None:
        return False
    if type(sent_at_ms) is not int or type(created_at_ms) is not int:
        raise EvalExportError("promoted_later")
    return sent_at_ms > created_at_ms


def _without_promoted(rows: Sequence[sqlite3.Row]) -> tuple[list[sqlite3.Row], set[str]]:
    kept: list[sqlite3.Row] = []
    excluded: set[str] = set()
    for row in rows:
        card_id = row["id"]
        if not isinstance(card_id, str):
            raise EvalExportError("promoted_later")
        if _promoted_later(row["sent_at_ms"], row["created_at_ms"]):
            excluded.add(card_id)
        else:
            kept.append(row)
    return kept, excluded


def _spot_lower_bound(first_decision: int, interval_ms: int, history_bars: int, window_start: int) -> int:
    """Earliest spot open the query may use for one interval.

    ``aligned`` is the boundary at or before the first decision. The seed is
    ``history_bars`` intervals before that boundary, which still leaves that
    many closed bars when ``first_decision`` is not itself aligned. The bound
    is then the earlier of the seed and ``window_start``.
    """
    if interval_ms <= 0 or history_bars < 1:
        raise EvalExportError("history_bars")
    aligned = (first_decision // interval_ms) * interval_ms
    seed_open = aligned - history_bars * interval_ms
    if window_start < seed_open:
        return window_start
    return seed_open


def _base_coin(symbol: str) -> str:
    """Strip the longest recognised quote. Leave a bare symbol unchanged."""
    coin = symbol.upper()
    for quote in sorted(_QUOTES, key=len, reverse=True):
        if coin.endswith(quote) and len(coin) > len(quote):
            return coin[: -len(quote)]
    return coin


def _reject_funding_alias(symbols: Sequence[str]) -> None:
    owner: dict[str, str] = {}
    for symbol in symbols:
        base = _base_coin(symbol)
        previous = owner.get(base)
        if previous is not None and previous != symbol:
            raise EvalExportError(f"funding_alias_collision symbol={base}")
        owner[base] = symbol


def _funding_query_symbols(symbols: Sequence[str]) -> tuple[str, ...]:
    found: set[str] = set()
    for symbol in symbols:
        found.add(symbol)
        found.add(_base_coin(symbol))
    return tuple(sorted(found))


def _collapse_funding(rows: Sequence[sqlite3.Row], card_symbols: Sequence[str]) -> tuple[FundingRow, ...]:
    """Keep the earliest ingest per source, then one rate per base and time."""
    pair_for_base = {_base_coin(symbol): symbol for symbol in card_symbols}
    earliest: dict[tuple[str, int], tuple[int, str]] = {}
    for row in rows:
        source = row["symbol"]
        timestamp = row["timestamp"]
        ingested = row["ingested_at"]
        if not isinstance(source, str) or type(timestamp) is not int or type(ingested) is not int:
            raise EvalExportError("funding_row")
        try:
            rate = format_stored_number(row["funding_rate"])
        except EvalSchemaError as exc:
            raise EvalExportError(str(exc)) from None
        key = (source, timestamp)
        current = earliest.get(key)
        if current is None or ingested < current[0]:
            earliest[key] = (ingested, rate)
            continue
        if ingested == current[0] and rate != current[1]:
            raise EvalExportError(f"funding_collision symbol={_base_coin(source)} timestamp={timestamp}")
    chosen: dict[tuple[str, int], str] = {}
    for source, timestamp in sorted(earliest):
        _ingested, rate = earliest[(source, timestamp)]
        base = _base_coin(source)
        key = (base, timestamp)
        current_rate = chosen.get(key)
        if current_rate is None:
            chosen[key] = rate
            continue
        if current_rate != rate:
            raise EvalExportError(f"funding_collision symbol={base} timestamp={timestamp}")
    exported: list[FundingRow] = []
    for base, timestamp in sorted(chosen):
        pair = pair_for_base.get(base)
        if pair is None:
            raise EvalExportError(f"funding_collision symbol={base} timestamp={timestamp}")
        exported.append(_funding_from_values(pair, timestamp, chosen[(base, timestamp)]))
    return tuple(sorted(exported, key=lambda item: (item.symbol, item.at_ms)))


def _funding_from_values(symbol: str, at_ms: int, rate: str) -> FundingRow:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "rows": [{"symbol": symbol, "at_ms": at_ms, "rate": rate}],
    }
    try:
        return parse_funding_document(payload)[0]
    except EvalSchemaError as exc:
        raise EvalExportError(str(exc)) from None


if __name__ == "__main__":
    raise SystemExit(main())
