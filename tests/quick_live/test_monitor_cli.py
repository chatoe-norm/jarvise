"""Read-only monitor commands, migration 55, and the additive ledger wrapper."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import dsa, ec, ed448, ed25519
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.test_ledger import VENUE, WALL, ExchangeBook, _account, _admit
from tests.quick_live.test_ledger_matrix import _deal, _ingest, _own, _trade
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.quick_live import cli as cli_mod
from jarvise_assist.quick_live.cli import (
    _LEDGER_COPY_TABLES_SQL,
    _copy_table_allowed,
    open_readonly,
)
from jarvise_assist.quick_live.errors import READ_FAIL_CLOSED, reason_th
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.ledger import (
    _tracked_symbols,
    external_confirm,
    resolve_ledger_settings,
    tracked_symbols,
)
from jarvise_assist.quick_live.transport import QuickReadError
from jarvise_ingest.db import (
    _ASSIST_QUICK_MONITOR_SQL,
    SCHEMA_VERSION,
    _migrate_assist_quick_monitor,
    migrate,
    open_db,
    schema_version,
)

pytestmark = pytest.mark.usefixtures("_no_socket")

runner = CliRunner()
_TABLES = (
    "assist_quick_feed_state",
    "assist_quick_equity_sample",
    "assist_quick_spread_sample",
    "assist_quick_alert_state",
)


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    for name in (
        "BINANCE_API_KEY",
        "BINANCE_API_SECRET",
        "BINANCE_API_PRIVATE_KEY_PATH",
        "BINANCE_TRADE_API_KEY",
        "BINANCE_TRADE_PRIVATE_KEY_PATH",
    ):
        monkeypatch.delenv(name, raising=False)


def _invoke(args: list[str]):
    return runner.invoke(app, args)


def _body(result) -> dict[str, object]:
    return json.loads(result.stdout)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _clearable(tmp_path: Path, name: str, *, flat: bool):
    conn, fp = _account(tmp_path, name)
    assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
    _own(conn, fp, "55", client_id="cid-entry")
    book = ExchangeBook()
    _trade(book, 11, "1", order_id="55")
    if flat:
        _trade(book, 15, "-1", order_id="999")
        book.set_position("0")
    else:
        # An owner sale through zero is a generation boundary. The ordered
        # allocation cannot place it, so it stays an ownership hit while the
        # book is not flat. (A plain partial sale is allocated, see PR-5a.)
        _trade(book, 15, "-1.5", order_id="999")
        book.set_position("-0.5")
    assert _ingest(conn, fp, book).ok
    conn.close()
    return tmp_path / name, book


def _events(path: Path) -> int:
    conn = open_db(path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM assist_quick_event").fetchone()[0])
    finally:
        conn.close()


def test_clear_external_matrix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, book = _clearable(tmp_path, "clear.db", flat=True)
    monkeypatch.setattr(
        "jarvise_assist.quick_live.cli.build_clear_external_reader",
        lambda venue, conn, account_fp=None: book,
    )
    cleared = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ]
    )
    assert cleared.exit_code == 0, cleared.stdout
    assert _body(cleared)["ok"] is True

    again = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ]
    )
    assert again.exit_code == 2
    assert _body(again)["reason"] == "already_cleared"

    mismatch_db, mismatch_book = _clearable(tmp_path, "mismatch.db", flat=True)
    before = _events(mismatch_db)
    digest = _sha(mismatch_db)
    monkeypatch.setattr(
        "jarvise_assist.quick_live.cli.build_clear_external_reader",
        lambda venue, conn, account_fp=None: mismatch_book,
    )
    mismatch = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            "nope",
            "--db",
            str(mismatch_db),
        ]
    )
    assert mismatch.exit_code == 2
    assert _body(mismatch)["reason"] == "confirm"
    assert _events(mismatch_db) == before
    assert _sha(mismatch_db) == digest

    held_db, held_book = _clearable(tmp_path, "held.db", flat=False)
    monkeypatch.setattr(
        "jarvise_assist.quick_live.cli.build_clear_external_reader",
        lambda venue, conn, account_fp=None: held_book,
    )
    held = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(held_db),
        ]
    )
    assert held.exit_code == 2
    assert _body(held)["reason"] == "not_flat"

    class _Boom(ExchangeBook):
        def server_time_ms(self) -> int:
            raise QuickReadError(reason_th(READ_FAIL_CLOSED))

    io_db, _io_book = _clearable(tmp_path, "io.db", flat=True)
    monkeypatch.setattr(
        "jarvise_assist.quick_live.cli.build_clear_external_reader",
        lambda venue, conn, account_fp=None: _Boom(),
    )
    failed = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(io_db),
        ]
    )
    assert failed.exit_code == 2
    assert _body(failed)["reason"] == "reader_io"


def test_clear_external_unavailable_and_ambiguous(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}
    original = cli_mod.build_clear_external_reader

    def _factory(*_args: object, **_kwargs: object) -> None:
        calls["n"] += 1
        return None

    monkeypatch.setattr(cli_mod, "build_clear_external_reader", _factory)
    missing = tmp_path / "missing.db"
    paper = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "paper",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(missing),
        ]
    )
    assert paper.exit_code == 2
    assert _body(paper)["reason"] == "reader_unavailable"
    assert calls["n"] == 0
    assert not missing.exists()
    assert "BINANCE" not in paper.stdout

    db, _book = _clearable(tmp_path, "creds.db", flat=True)
    monkeypatch.setattr(cli_mod, "build_clear_external_reader", original)
    for name in (
        "BINANCE_API_KEY",
        "BINANCE_API_SECRET",
        "BINANCE_API_PRIVATE_KEY_PATH",
    ):
        os.environ.pop(name, None)
    digest = _sha(db)
    bare = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ]
    )
    assert bare.exit_code == 2
    assert _body(bare)["reason"] == "reader_unavailable"
    assert _sha(db) == digest
    assert "read-secret" not in bare.stdout

    conn = open_db(db)
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_intent_plan (
                intent_id, venue, account_fp, symbol, side, planned_qty, planned_risk_u,
                planned_margin, planned_algo_slots, unit_usdt, generation_start_trade_id, created_at_ms
            ) VALUES ('intent-other', 'demo', 'other-account', 'BTCUSDT', 'long', '1', '1', '0', 0, '1', 0, ?)
            """,
            (WALL,),
        )
        conn.commit()
    finally:
        conn.close()
    ambiguous = _invoke(
        [
            "assist",
            "quick-account",
            "clear-external",
            "--venue",
            "demo",
            "--symbol",
            "BTCUSDT",
            "--confirm",
            external_confirm("BTCUSDT"),
            "--db",
            str(db),
        ]
    )
    assert ambiguous.exit_code == 2
    assert _body(ambiguous)["reason"] == "ambiguous"


def test_policy_check_is_read_only(tmp_path: Path) -> None:
    db = tmp_path / "policy.db"
    open_db(db).close()
    digest = _sha(db)
    failed = _invoke(["assist", "quick-account", "policy-check", "--db", str(db)])
    assert failed.exit_code == 2
    body = _body(failed)
    assert body["ok"] is False
    assert body["risk_pct"] == "1"
    assert body["failed"]
    assert "0.5" in str(body["repair_hint"])
    assert _sha(db) == digest
    conn = open_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE assist_quick_settings SET risk_pct=0.4 WHERE id=1")
    finally:
        conn.close()
    writer = open_db(db)
    try:
        writer.execute("UPDATE assist_quick_settings SET risk_pct=0.5 WHERE id=1")
        writer.commit()
    finally:
        writer.close()
    passed = _invoke(["assist", "quick-account", "policy-check", "--db", str(db)])
    assert passed.exit_code == 0, passed.stdout
    ok_body = _body(passed)
    assert ok_body["ok"] is True
    assert ok_body["risk_pct"] == "0.5"
    assert ok_body["failed"] == []


def test_ledger_copy_check_allow_list_and_missing_tables(tmp_path: Path) -> None:
    assert _copy_table_allowed("partner_kyc") is False
    assert _copy_table_allowed("assist_exec_log") is True
    assert _copy_table_allowed("assist_quick_intent_plan") is True
    assert "partner" not in _LEDGER_COPY_TABLES_SQL
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    digest = _sha(empty)
    hinted = _invoke(["assist", "quick-account", "ledger-copy-check", "--db", str(empty)])
    assert hinted.exit_code == 0, hinted.stdout
    body = _body(hinted)
    assert body["note"] == "a ledger-copy hint is not D-1 evidence"
    assert body["open_quick_trade"] == "missing"
    assert body["plans"] == "missing"
    assert body["attempts_by_state"] == "missing"
    assert _sha(empty) == digest
    full = tmp_path / "full.db"
    conn = open_db(full)
    try:
        conn.execute(
            """
            INSERT INTO assist_exec_log (intent_id, step, endpoint, created_at_ms)
            VALUES ('intent-1', 'query', '/fapi/v1/algoOrder', 1)
            """
        )
        conn.commit()
    finally:
        conn.close()
    digest = _sha(full)
    copied = _invoke(["assist", "quick-account", "ledger-copy-check", "--db", str(full)])
    assert copied.exit_code == 0, copied.stdout
    counted = _body(copied)
    assert counted["exec_log_algo_order"] == 1
    assert counted["plans"] == 0
    assert counted["open_quick_trade"] == 0
    assert _sha(full) == digest
    assert "partner_kyc" not in copied.stdout


def test_migration_55_is_idempotent_and_an_old_db_opens(tmp_path: Path) -> None:
    blob = "\n".join(_ASSIST_QUICK_MONITOR_SQL).upper()
    assert "ALTER " not in blob
    assert "INSERT " not in blob
    assert "DELETE " not in blob
    for statement in _ASSIST_QUICK_MONITOR_SQL:
        assert "IF NOT EXISTS" in statement
    path = tmp_path / "fifty-five.db"
    conn = open_db(path)
    try:
        assert SCHEMA_VERSION == 58
        assert schema_version(conn) == 58
        for name in _TABLES:
            assert conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
        changes = conn.total_changes
        _migrate_assist_quick_monitor(conn)
        conn.commit()
        assert conn.total_changes == changes
        assert migrate(conn) == []
        conn.execute("PRAGMA user_version = 54")
        for name in _TABLES:
            conn.execute(f"DROP TABLE {name}")
        conn.commit()
        applied = migrate(conn)
        assert applied == [
            "55:assist_quick_monitor",
            "56:assist_quick_policy",
            "57:hermes_review",
            "58:assist_quick_setup_legs",
        ]
        assert schema_version(conn) == 58
        for name in _TABLES:
            assert conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0] == 0
    finally:
        conn.close()
    again = open_db(path)
    try:
        assert schema_version(again) == 58
    finally:
        again.close()


def _git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        pytest.skip(f"git failed ({exc}); not fetching")


def test_tracked_symbols_matches_the_private_set(tmp_path: Path) -> None:
    conn, fp = _account(tmp_path, "track.db")
    try:
        assert _admit(conn, ExchangeBook(), fp, proposal=_deal(cap="100")).ok
        settings = resolve_ledger_settings(None, conn)
        assert set(tracked_symbols(conn, VENUE, fp, now_ms=WALL)) == set(
            _tracked_symbols(conn, VENUE, fp, settings, now_ms=WALL)
        )
    finally:
        conn.close()


def test_ledger_diff_against_merge_base_is_additive() -> None:
    """PR-7b replaces the caller day cap, so ledger.py is no longer append-only.

    The monitor's ``tracked_symbols`` stays. This test does not fetch.
    """
    text = (Path(__file__).resolve().parents[2] / "src/jarvise_assist/quick_live/ledger.py").read_text(
        encoding="utf-8"
    )
    assert "def tracked_symbols(" in text
    assert "assess_policy(" in text


def _clear_args(db: Path) -> list[str]:
    return [
        "assist",
        "quick-account",
        "clear-external",
        "--venue",
        "demo",
        "--symbol",
        "BTCUSDT",
        "--confirm",
        external_confirm("BTCUSDT"),
        "--db",
        str(db),
    ]


def _read_env(monkeypatch: pytest.MonkeyPatch, key: str, *, pem: str | None) -> None:
    monkeypatch.setenv("BINANCE_API_KEY", key)
    monkeypatch.delenv("BINANCE_API_SECRET", raising=False)
    if pem is None:
        monkeypatch.setenv("BINANCE_API_SECRET", "secret-value")
        monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PATH", raising=False)
    else:
        monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PATH", pem)


def test_clear_external_refuses_a_read_key_that_does_not_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "fp-mismatch.db", flat=True)
    digest = _sha(db)
    _read_env(monkeypatch, "not-the-stored-key", pem=None)
    refused = _invoke(_clear_args(db))
    assert refused.exit_code == 2
    assert _body(refused)["reason"] == "credential_mismatch"
    assert _sha(db) == digest
    assert "not-the-stored-key" not in refused.stdout
    assert "secret-value" not in refused.stdout


def test_clear_external_refuses_when_no_read_fingerprint_is_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "fp-empty.db", flat=True)
    conn = open_db(db)
    try:
        conn.execute("UPDATE assist_quick_account SET read_key_fp='' WHERE venue='demo'")
        conn.commit()
    finally:
        conn.close()
    digest = _sha(db)
    _read_env(monkeypatch, "demo-read-key", pem=None)
    refused = _invoke(_clear_args(db))
    assert refused.exit_code == 2
    assert _body(refused)["reason"] == "credential_mismatch"
    assert _sha(db) == digest
    assert "demo-read-key" not in refused.stdout


def test_clear_external_missing_pem_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "pem.db", flat=True)
    missing = tmp_path / "missing.pem"
    digest = _sha(db)
    _read_env(monkeypatch, "demo-read-key", pem=str(missing))
    refused = _invoke(_clear_args(db))
    assert refused.exit_code == 2
    assert _body(refused)["reason"] == "reader_unavailable"
    assert _sha(db) == digest
    assert str(missing) not in refused.stdout
    assert "Traceback" not in refused.stdout


def test_clear_external_malformed_pem_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "bad-pem.db", flat=True)
    pem = tmp_path / "bad.pem"
    pem.write_text("not-a-private-key\n", encoding="utf-8")
    digest = _sha(db)
    _read_env(monkeypatch, "demo-read-key", pem=str(pem))
    refused = _invoke(_clear_args(db))
    assert refused.exit_code == 2
    assert _body(refused)["reason"] == "reader_unavailable"
    assert _sha(db) == digest
    assert "not-a-private-key" not in refused.stdout
    assert "Traceback" not in refused.stdout
    assert "ValueError" not in refused.stdout
    assert "cryptography" not in refused.stdout


# Not a real passphrase. Encryption password for the throwaway PEM only.
_TEST_PEM_PASSPHRASE = b"clear-external-test-passphrase"


def _write_unencrypted_pkcs8(path: Path, key: PrivateKeyTypes) -> None:
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )


def _throwaway_unsupported_key(kind: str) -> PrivateKeyTypes:
    if kind == "ec":
        return ec.generate_private_key(ec.SECP256R1())
    if kind == "dsa":
        return dsa.generate_private_key(key_size=2048)
    if kind == "ed448":
        return ed448.Ed448PrivateKey.generate()
    raise AssertionError(kind)


def _pin_demo_read_key(db: Path, api_key: str) -> str:
    """Store this API key's fingerprint and return the demo account id."""
    conn = open_db(db)
    try:
        row = conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row is not None
        conn.execute(
            "UPDATE assist_quick_account SET read_key_fp=? WHERE venue='demo'",
            (key_fingerprint("demo", api_key),),
        )
        conn.commit()
        return str(row["account_fp"])
    finally:
        conn.close()


def _write_encrypted_ed25519_pem(path: Path) -> None:
    key = ed25519.Ed25519PrivateKey.generate()
    path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.BestAvailableEncryption(_TEST_PEM_PASSPHRASE),
        )
    )


def _write_unsupported_algorithm_pem(path: Path) -> None:
    """PKCS#8 with OID 1.2.3.4.5. This backend raises UnsupportedAlgorithm."""
    der = bytes.fromhex("3011020100300606042a030405040401020304")
    body = base64.encodebytes(der)
    path.write_bytes(b"-----BEGIN PRIVATE KEY-----\n" + body + b"-----END PRIVATE KEY-----\n")


def _assert_clear_refused(refused, db: Path, digest: str, banned: tuple[str, ...]) -> None:
    assert refused.exception is None or isinstance(refused.exception, SystemExit)
    assert refused.exit_code == 2
    assert _body(refused) == {"ok": False, "reason": "reader_unavailable"}
    assert _sha(db) == digest
    visible = refused.stdout + refused.stderr
    assert "Traceback" not in visible
    for token in (
        "TypeError",
        "ValueError",
        "UnsupportedAlgorithm",
        "OSError",
        "cryptography",
        *banned,
    ):
        assert token not in visible


def test_clear_external_encrypted_pem_without_passphrase_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "enc-pem.db", flat=True)
    pem = tmp_path / "encrypted.pem"
    _write_encrypted_ed25519_pem(pem)
    digest = _sha(db)
    _read_env(monkeypatch, "demo-read-key", pem=str(pem))
    monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", raising=False)
    refused = _invoke(_clear_args(db))
    _assert_clear_refused(
        refused,
        db,
        digest,
        (str(pem), _TEST_PEM_PASSPHRASE.decode("ascii"), "Password was not given"),
    )


def test_clear_external_encrypted_pem_wrong_passphrase_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "enc-pem-wrong.db", flat=True)
    pem = tmp_path / "encrypted.pem"
    _write_encrypted_ed25519_pem(pem)
    digest = _sha(db)
    wrong = "clear-external-wrong-passphrase"
    _read_env(monkeypatch, "demo-read-key", pem=str(pem))
    monkeypatch.setenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", wrong)
    refused = _invoke(_clear_args(db))
    _assert_clear_refused(
        refused,
        db,
        digest,
        (
            str(pem),
            _TEST_PEM_PASSPHRASE.decode("ascii"),
            wrong,
            "Incorrect password",
            "Password was not given",
        ),
    )


def test_clear_external_unsupported_pem_algorithm_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _book = _clearable(tmp_path, "unsupported-pem.db", flat=True)
    pem = tmp_path / "unsupported.pem"
    _write_unsupported_algorithm_pem(pem)
    with pytest.raises(UnsupportedAlgorithm):
        serialization.load_pem_private_key(pem.read_bytes(), password=None)
    digest = _sha(db)
    _read_env(monkeypatch, "demo-read-key", pem=str(pem))
    monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", raising=False)
    refused = _invoke(_clear_args(db))
    _assert_clear_refused(
        refused,
        db,
        digest,
        (str(pem), "Unknown key type", "1.2.3.4.5"),
    )


@pytest.mark.parametrize(
    ("kind", "loaded_name"),
    [("ec", "ECPrivateKey"), ("dsa", "DSAPrivateKey"), ("ed448", "Ed448PrivateKey")],
)
def test_clear_external_unsupported_signing_key_is_reader_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, loaded_name: str
) -> None:
    db, _book = _clearable(tmp_path, f"{kind}.db", flat=True)
    api_key = "demo-read-key"
    _pin_demo_read_key(db, api_key)
    pem = tmp_path / f"{kind}.pem"
    _write_unencrypted_pkcs8(pem, _throwaway_unsupported_key(kind))
    loaded = serialization.load_pem_private_key(pem.read_bytes(), password=None)
    assert type(loaded).__name__ == loaded_name
    digest = _sha(db)
    _read_env(monkeypatch, api_key, pem=str(pem))
    monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", raising=False)
    refused = _invoke(_clear_args(db))
    _assert_clear_refused(
        refused,
        db,
        digest,
        (str(pem), loaded_name, "Unsupported private key", "PRIVATE KEY"),
    )


def test_clear_external_ed25519_pem_builds_a_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, _book = _clearable(tmp_path, "ed25519.db", flat=True)
    api_key = "demo-read-key"
    pem = tmp_path / "ed25519.pem"
    _write_unencrypted_pkcs8(pem, ed25519.Ed25519PrivateKey.generate())
    account_fp = _pin_demo_read_key(db, api_key)
    digest = _sha(db)
    conn = open_db(db)
    try:
        opened: dict[str, object] = {}

        def _open(_settings: object) -> httpx.Client:
            client = httpx.Client(
                transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
                trust_env=False,
                follow_redirects=False,
            )
            opened["client"] = client
            return client

        monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _open)
        _read_env(monkeypatch, api_key, pem=str(pem))
        monkeypatch.delenv("BINANCE_API_PRIVATE_KEY_PASSPHRASE", raising=False)
        reader, reason = cli_mod.build_clear_external_reader("demo", conn, account_fp)
        try:
            assert reason is None and reader is not None
            assert isinstance(reader._auth.private_key, ed25519.Ed25519PrivateKey)
            reader.close()
            assert reader._transport._client.is_closed is True
        finally:
            client = opened.get("client")
            if isinstance(client, httpx.Client) and not client.is_closed:
                client.close()
    finally:
        conn.close()
    assert _sha(db) == digest


def test_clear_external_reader_matches_and_closes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db, _book = _clearable(tmp_path, "match.db", flat=True)
    key = "demo-read-key"
    conn = open_db(db)
    try:
        row = conn.execute("SELECT account_fp FROM assist_quick_account WHERE venue='demo'").fetchone()
        assert row is not None
        conn.execute(
            "UPDATE assist_quick_account SET read_key_fp=? WHERE venue='demo'",
            (key_fingerprint("demo", key),),
        )
        conn.commit()
        opened: dict[str, object] = {}

        def _open(_settings: object) -> httpx.Client:
            client = httpx.Client(
                transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
                trust_env=False,
                follow_redirects=False,
            )
            opened["client"] = client
            return client

        monkeypatch.setattr("jarvise_assist.quick_live.transport.open_quick_client", _open)
        _read_env(monkeypatch, key, pem=None)
        reader, reason = cli_mod.build_clear_external_reader("demo", conn, str(row["account_fp"]))
        try:
            assert reason is None and reader is not None
            assert reader._transport._client is opened["client"]
            assert reader._transport._client.follow_redirects is False
            reader.close()
            assert reader._transport._client.is_closed is True
        finally:
            client = opened.get("client")
            if isinstance(client, httpx.Client) and not client.is_closed:
                client.close()
    finally:
        conn.close()
