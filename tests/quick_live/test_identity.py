"""PR-1 identity stamps, fingerprints, and pure rotation policy."""

from __future__ import annotations

import hashlib
import inspect
import logging
import sqlite3
from pathlib import Path

import pytest

import jarvise_assist.quick_live.identity as identity_mod
import jarvise_ingest.db as ingest_db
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


def _assert_no_secret(text: str, secrets: tuple[str, ...]) -> None:
    """Raise if ``text`` contains any secret. The positive control calls this on a known leak."""
    for secret in secrets:
        if secret and secret in text:
            raise AssertionError(f"secret leaked ({len(secret)} chars) in {text!r}")


def _log_blob(records: list[logging.LogRecord]) -> str:
    parts: list[str] = []
    for record in records:
        try:
            parts.append(record.getMessage())
        except Exception:
            parts.append(str(record.msg))
        parts.append(str(record.msg))
        if record.args:
            parts.append(repr(record.args))
    return "\n".join(parts)


def test_secrets_absent_from_rows_logs_and_repr(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # 64-char alphanumeric, Binance-style. The 32-char key contains 'Z', so a hex
    # fingerprint cannot hide it: if key_fingerprint returned the input, repr would.
    raw_key = "BinanceStyleApiKey" + ("A9f3" * 11) + "Zz"
    fp_len_key = "OwnerFpLenKey" + ("Z" * 19)
    label = "OwnerDeskLabel9"
    assert len(raw_key) == 64 and raw_key.isalnum()
    assert len(fp_len_key) == FP_HEX_LEN and any(ch not in "0123456789abcdef" for ch in fp_len_key)
    inner_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    inner_fp_len = hashlib.sha256(fp_len_key.encode("utf-8")).hexdigest()
    secrets = (raw_key, fp_len_key, label, inner_key, inner_fp_len)
    with pytest.raises(AssertionError, match="secret leaked"):
        _assert_no_secret(f"prefix {raw_key} suffix", secrets)

    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="jarvise_assist.quick_live")
    caplog.clear()

    trade_fp = key_fingerprint("live", raw_key)
    read_fp = key_fingerprint("demo", fp_len_key)
    account_fp = account_fingerprint("live", "label", label)
    assert normalise_account_label(f"  {label}  ") == label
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
    round_tripped = ExecIdentity.from_dict(ident.to_dict())
    assert rotation_policy(0, "protective", None, 0) == "allow"
    assert keys_accepted(trade_fp, read_fp, trade_fp, read_fp, 0) is True

    cf_label = f"\u200b{label}"
    empty_labelled = f"   {label}   "
    refusal_messages: list[str] = []
    for bad in (cf_label, f"{label}\u200b", f"  \u200b{label}  "):
        with pytest.raises(ValueError, match="format character") as raised:
            normalise_account_label(bad)
        refusal_messages.append(str(raised.value))
        with pytest.raises(ValueError, match="format character") as raised_fp:
            account_fingerprint("live", "label", bad)
        refusal_messages.append(str(raised_fp.value))
    for bad in ("", "   ", "\t\n", empty_labelled.replace(label, "")):
        with pytest.raises(ValueError, match="empty") as raised_empty:
            normalise_account_label(bad)
        refusal_messages.append(str(raised_empty.value))
        with pytest.raises(ValueError, match="empty") as raised_empty_fp:
            account_fingerprint("live", "label", bad)
        refusal_messages.append(str(raised_empty_fp.value))

    visible = "\n".join(
        [
            repr(ident),
            str(ident),
            repr(round_tripped),
            str(round_tripped),
            _log_blob(list(caplog.records)),
            *refusal_messages,
        ]
    )
    _assert_no_secret(visible, secrets)
    _assert_no_secret(account_fp, secrets)
    _assert_no_secret(trade_fp, secrets)
    _assert_no_secret(read_fp, secrets)

    before = key_fingerprint("live", raw_key)
    after = key_fingerprint("live", fp_len_key)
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
        stored: list[str] = []
        for table in ("assist_quick_account", "assist_quick_identity"):
            for row in conn.execute(f'SELECT * FROM "{table}"'):
                stored.extend("" if value is None else str(value) for value in tuple(row))
        blob = " ".join(stored)
        _assert_no_secret(blob, secrets)
        assert account_fp in blob
    finally:
        conn.close()


@pytest.mark.parametrize("action", ("Entry", "bogus", "trim", "", None))
@pytest.mark.parametrize("pending", (False, True, 0, 1))
@pytest.mark.parametrize("token", (None, 3, 4, 5))
def test_rotation_policy_unknown_action_class_refuses(
    action: str | None,
    pending: bool | int,
    token: int | None,
) -> None:
    # Equal era (4) and a missing token would allow a real class. Unknown still refuses.
    assert rotation_policy(pending, action, token, 4) == "refuse"  # type: ignore[arg-type]
    assert rotation_policy(True, "Entry", None, 1) == "refuse"
    assert rotation_policy(True, "bogus", None, 1) == "refuse"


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


def test_keys_accepted_ignores_stamp_fingerprints(monkeypatch: pytest.MonkeyPatch) -> None:
    params = tuple(inspect.signature(keys_accepted).parameters)
    assert params == (
        "current_trade_key_fp",
        "current_read_key_fp",
        "accepted_trade_key_fp",
        "accepted_read_key_fp",
        "rotation_pending",
    )
    pairs = (
        ("cur-trade", "cur-read", "cur-trade", "cur-read", 0, True),
        ("cur-trade", "cur-read", "acc-trade", "cur-read", 0, False),
        ("cur-trade", "cur-read", "cur-trade", "acc-read", 0, False),
        ("acc-trade", "acc-read", "acc-trade", "acc-read", 0, True),
        ("cur-trade", "cur-read", "acc-trade", "acc-read", 0, False),
        ("cur-trade", "cur-read", "cur-trade", "cur-read", 1, False),
        ("cur-trade", "cur-read", "acc-trade", "acc-read", 1, False),
        ("cur-trade", "cur-read", "cur-trade", "cur-read", False, True),
        ("cur-trade", "cur-read", "cur-trade", "cur-read", True, False),
    )
    for cur_t, cur_r, acc_t, acc_r, pending, expected in pairs:
        assert keys_accepted(cur_t, cur_r, acc_t, acc_r, pending) is expected
    with pytest.raises(TypeError):
        keys_accepted(  # type: ignore[call-arg]
            "cur-trade",
            "cur-read",
            "cur-trade",
            "cur-read",
            0,
            stamp_trade_key_fp="stamp-trade",
        )

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("keys_accepted touched the database")

    monkeypatch.setattr(sqlite3, "connect", _forbidden)
    monkeypatch.setattr(ingest_db, "open_db", _forbidden)
    monkeypatch.setattr(ingest_db, "connect", _forbidden)
    if hasattr(identity_mod, "sqlite3"):
        monkeypatch.setattr(identity_mod.sqlite3, "connect", _forbidden)
    if hasattr(identity_mod, "connect"):
        monkeypatch.setattr(identity_mod, "connect", _forbidden)
    if hasattr(identity_mod, "open_db"):
        monkeypatch.setattr(identity_mod, "open_db", _forbidden)
    assert keys_accepted("cur-trade", "cur-read", "cur-trade", "cur-read", 0) is True

    code = keys_accepted.__code__
    names = set(code.co_names) | set(code.co_varnames)
    assert not any("stamp" in name.lower() for name in names)
    assert names.isdisjoint({"open_db", "connect", "execute", "sqlite3", "cursor"})
    consts = " ".join(str(item) for item in code.co_consts).lower()
    assert "assist_quick_identity" not in consts
    assert "sqlite" not in consts
