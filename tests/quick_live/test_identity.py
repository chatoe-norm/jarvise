"""PR-1 identity stamps, fingerprints, and pure rotation policy."""

from __future__ import annotations

import hashlib
import inspect
import logging
from pathlib import Path

import pytest

from jarvise_assist.quick_live.identity import (
    FP_HEX_LEN,
    ExecIdentity,
    account_fingerprint,
    key_fingerprint,
    keys_accepted,
    normalise_account_label,
    rotation_policy,
)
from jarvise_ingest.db import open_db

_LIVE_KEY = "6f9a0b10275f4e7e1d9ba6385a734978"
_DEMO_KEY = "43cf4aea3bcb70b68e827467886886f2"
_LIVE_LABEL = "6676042254d670a4faeb8ea8c89fc384"
_DEMO_LABEL = "9d90c81999cd723dd0f143c2df8fafa0"
_MAIN = "8bfe55a949bb1441a7e09959505abbbc"
_MAIN_LOWER = "6f7969f1bacbbf4378c36781e9501616"
_LIVE_UID = "161c61d658b8301820f7024eed2d3448"
_DEMO_UID = "7c98d65fcbf97acbbdd86eaa55568844"

# era relation is none / equal / older / newer against current era 4.
_ROTATION = (
    (0, "entry", None, 4, "allow"),
    (0, "increase", None, 4, "allow"),
    (0, "protective", None, 4, "allow"),
    (0, "entry", 4, 4, "allow"),
    (0, "increase", 4, 4, "allow"),
    (0, "protective", 4, 4, "allow"),
    (0, "entry", 3, 4, "refuse"),
    (0, "increase", 3, 4, "refuse"),
    (0, "protective", 3, 4, "refuse"),
    (0, "entry", 5, 4, "refuse"),
    (0, "increase", 5, 4, "refuse"),
    (0, "protective", 5, 4, "refuse"),
    (1, "protective", None, 4, "allow"),
    (1, "protective", 4, 4, "allow"),
    (1, "entry", None, 4, "refuse"),
    (1, "increase", None, 4, "refuse"),
    (1, "entry", 4, 4, "refuse"),
    (1, "increase", 4, 4, "refuse"),
    (1, "entry", 3, 4, "refuse"),
    (1, "increase", 5, 4, "refuse"),
    (1, "protective", 3, 4, "refuse"),
    (1, "protective", 5, 4, "refuse"),
    (False, "protective", None, 4, "allow"),
    (True, "entry", None, 4, "refuse"),
    (0, "entry", 0, 0, "allow"),
    (0, "protective", 0, 1, "refuse"),
)


def _identity() -> ExecIdentity:
    return ExecIdentity(
        venue="live",
        account_fp=_LIVE_LABEL,
        trade_key_fp=_LIVE_KEY,
        read_key_fp=_DEMO_KEY,
        trade_key_id="trade-a",
        read_key_id="read-a",
        credential_era=2,
        origin="quick",
        cfg_version=7,
        position_gen=1,
        audit_degraded=0,
        symbol="BTCUSDT",
        intent_id="intent-1",
    )


def test_exec_identity_round_trip() -> None:
    ident = _identity()
    assert ExecIdentity.from_dict(ident.to_dict()) == ident
    names = list(inspect.signature(ExecIdentity).parameters)
    assert names == [
        "venue",
        "account_fp",
        "trade_key_fp",
        "read_key_fp",
        "trade_key_id",
        "read_key_id",
        "credential_era",
        "origin",
        "cfg_version",
        "position_gen",
        "audit_degraded",
        "symbol",
        "intent_id",
    ]
    with pytest.raises(AttributeError):
        ident.symbol = "ETHUSDT"  # type: ignore[misc]
    with pytest.raises(ValueError, match="field mismatch"):
        ExecIdentity.from_dict({**ident.to_dict(), "extra": 1})
    with pytest.raises(TypeError):
        ExecIdentity.from_dict({**ident.to_dict(), "credential_era": True})


def test_fingerprint_vectors() -> None:
    source = (
        Path(__file__)
        .resolve()
        .parents[2]
        .joinpath("src/jarvise_assist/quick_live/identity.py")
        .read_text(encoding="utf-8")
    )
    assert "FP_HEX_LEN = 32" in source
    assert "[:32]" not in source
    assert "os.environ" not in source
    assert FP_HEX_LEN == 32

    assert key_fingerprint("live", "test-api-key") == _LIVE_KEY
    assert key_fingerprint("demo", "test-api-key") == _DEMO_KEY
    assert _LIVE_KEY != _DEMO_KEY
    assert len(_LIVE_KEY) == FP_HEX_LEN

    assert account_fingerprint("live", "label", "123456") == _LIVE_LABEL
    assert account_fingerprint("demo", "label", "123456") == _DEMO_LABEL
    assert _LIVE_LABEL != _DEMO_LABEL
    assert account_fingerprint("live", "label", "  123456  ") == _LIVE_LABEL
    assert normalise_account_label("  123456  ") == "123456"
    assert account_fingerprint("live", "label", "Main") == _MAIN
    assert account_fingerprint("live", "label", "main") == _MAIN_LOWER
    assert normalise_account_label("Main") == "Main"
    assert normalise_account_label("main") == "main"
    assert _MAIN != _MAIN_LOWER
    assert account_fingerprint("live", "uid", "123456") == _LIVE_UID
    assert account_fingerprint("demo", "uid", "123456") == _DEMO_UID
    assert account_fingerprint("live", "uid", "  123456  ") != _LIVE_UID
    composed = "Caf\u00e9"
    decomposed = "Cafe\u0301"
    assert normalise_account_label(f"  {decomposed}  ") == composed
    assert account_fingerprint("live", "label", decomposed) == account_fingerprint("live", "label", composed)

    for bad in ("", "   ", "\t\n", "\u00a0", "\u3000", " \u3000 "):
        with pytest.raises(ValueError, match="empty"):
            normalise_account_label(bad)
        with pytest.raises(ValueError, match="empty"):
            account_fingerprint("live", "label", bad)
    for bad in ("\u200bMain", "Main\u200c", "\ufeffMain", "Ma\u200din"):
        with pytest.raises(ValueError, match="format character"):
            normalise_account_label(bad)
        with pytest.raises(ValueError, match="format character"):
            account_fingerprint("live", "label", bad)
    with pytest.raises(ValueError, match="fp_source"):
        account_fingerprint("live", "email", "123456")


def test_secrets_absent_from_rows_logs_and_repr(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    raw_key = "test-api-key"
    label = "Main"
    trade_fp = key_fingerprint("live", raw_key)
    read_fp = key_fingerprint("demo", raw_key)
    account_fp = account_fingerprint("live", "label", label)
    inner = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    ident = ExecIdentity(
        venue="live",
        account_fp=account_fp,
        trade_key_fp=trade_fp,
        read_key_fp=read_fp,
        trade_key_id="trade-a",
        read_key_id="read-a",
        credential_era=0,
        origin="quick",
        cfg_version=1,
        position_gen=0,
        audit_degraded=0,
        symbol="BTCUSDT",
        intent_id="intent-1",
    )
    logged = " ".join(record.getMessage() for record in caplog.records)
    visible = repr(ident) + logged
    assert raw_key not in visible
    assert inner not in visible
    assert label not in account_fp
    assert label not in repr(ident)

    before = key_fingerprint("live", raw_key)
    after = key_fingerprint("live", "rotated-api-key")
    assert before != after
    assert account_fingerprint("live", "label", "123456") == _LIVE_LABEL
    assert "api_key" not in inspect.signature(account_fingerprint).parameters

    conn = open_db(tmp_path / "fp.db")
    try:
        conn.execute(
            """
            INSERT INTO assist_quick_account (
                venue, account_fp, fp_source, fp_scheme, trade_key_fp, read_key_fp, updated_at_ms
            ) VALUES ('live', ?, 'label', 'jvq-acctfp-v1', ?, ?, 1)
            """,
            (account_fp, trade_fp, read_fp),
        )
        conn.execute(
            """
            INSERT INTO assist_quick_identity (
                intent_id, venue, account_fp, trade_key_fp, read_key_fp, trade_key_id, read_key_id,
                credential_era, origin, cfg_version, symbol, stamped_at_ms
            ) VALUES ('intent-1', 'live', ?, ?, ?, 'trade-a', 'read-a', 0, 'quick', 1, 'BTCUSDT', 1)
            """,
            (account_fp, trade_fp, read_fp),
        )
        stored = []
        for table in ("assist_quick_account", "assist_quick_identity"):
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                stored.extend("" if value is None else str(value) for value in tuple(row))
        blob = " ".join(stored)
        assert raw_key not in blob
        assert inner not in blob
        assert label not in blob
        assert account_fp in blob
    finally:
        conn.close()


@pytest.mark.parametrize(("pending", "action", "token", "current", "expected"), _ROTATION)
def test_rotation_policy(
    pending: bool | int,
    action: str,
    token: int | None,
    current: int,
    expected: str,
) -> None:
    assert rotation_policy(pending, action, token, current) == expected


def test_rotation_policy_signature_has_no_io() -> None:
    assert tuple(inspect.signature(rotation_policy).parameters) == (
        "rotation_pending",
        "action_class",
        "token_era",
        "current_era",
    )
    source = inspect.getsource(rotation_policy)
    assert "sqlite" not in source
    assert "os.environ" not in source


@pytest.mark.parametrize(
    ("cur_t", "cur_r", "acc_t", "acc_r", "pending", "expected"),
    [
        ("t", "r", "t", "r", 0, True),
        ("t", "r", "t", "r", False, True),
        ("other", "r", "t", "r", 0, False),
        ("t", "other", "t", "r", 0, False),
        ("other", "other", "t", "r", 0, False),
        ("t", "r", "t", "r", 1, False),
        ("t", "r", "t", "r", True, False),
        ("other", "r", "t", "r", 1, False),
    ],
)
def test_keys_accepted(
    cur_t: str,
    cur_r: str,
    acc_t: str,
    acc_r: str,
    pending: bool | int,
    expected: bool,
) -> None:
    assert keys_accepted(cur_t, cur_r, acc_t, acc_r, pending) is expected


def test_keys_accepted_ignores_stamp_fingerprints() -> None:
    params = tuple(inspect.signature(keys_accepted).parameters)
    assert params == (
        "current_trade_key_fp",
        "current_read_key_fp",
        "accepted_trade_key_fp",
        "accepted_read_key_fp",
        "rotation_pending",
    )
    assert "stamp" not in params
    # Equal accepted keys stay accepted or not only from those inputs.
    assert keys_accepted("new", "new", "new", "new", 0) is True
    assert keys_accepted("new", "new", "new", "new", 1) is False
