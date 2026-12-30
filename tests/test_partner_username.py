"""Partner self-set username: rules, migration 51, partner API, admin override."""

from __future__ import annotations

import base64
import logging
import os
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_username as uname
from jarvise_assist import partner_web_auth as auth
from jarvise_assist.partner_admin import TELEGRAM_PARTNER_OFF_MSG, _find_partner_by_name
from jarvise_assist.partner_fx_th import SOURCE_ENV, FxQuote
from jarvise_assist.partner_owner_settings import DAY_MS, HOUR_MS
from jarvise_ingest.db import MIGRATIONS, SCHEMA_SQL, connect, migrate, open_db, schema_version
from jarvise_web.app import app
from jarvise_web.partner_portal_api import _username_hits

NOW = 1_700_000_000_000


def _offline_quote(**_kwargs: Any) -> FxQuote:
    return FxQuote(
        base_rate=Decimal("36"),
        source=SOURCE_ENV,
        spread_bps=0,
        rate=Decimal("36"),
    )


@pytest.fixture(autouse=True)
def _reset_username_env(monkeypatch: pytest.MonkeyPatch) -> None:
    uname._charset_warned = None
    _username_hits.clear()
    for key in list(os.environ):
        if key.startswith("JARVISE_PARTNER_USERNAME_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(uname.RETIRE_SUFFIX_ENV, raising=False)
    monkeypatch.setattr("jarvise_web.partner_portal_api.fx.resolve_quote", _offline_quote)


def _db(tmp_path: Path) -> sqlite3.Connection:
    return open_db(tmp_path / "username.db")


def _seed(
    conn: sqlite3.Connection,
    name: str,
    *,
    approval: str = "approved",
    status: str = "active",
    count: int = 0,
    set_at: int | None = None,
    now_ms: int = NOW,
) -> tuple[str, str]:
    made = ps.create_partner(conn, name=name, now_ms=now_ms)
    assert made["ok"] is True, made
    pid = str(made["partner_id"])
    if status != "active":
        conn.execute("UPDATE partner SET status = ? WHERE id = ?", (status, pid))
    conn.execute(
        """
        INSERT INTO partner_web_account (
            partner_id, email, display_name, approval_status,
            username_change_count, username_set_at_ms,
            created_at_ms, updated_at_ms
        ) VALUES (?, NULL, ?, ?, ?, ?, ?, ?)
        """,
        (pid, name, approval, count, set_at, now_ms, now_ms),
    )
    token = auth.create_session(conn, pid, now_ms=auth.now_ms())
    conn.commit()
    return pid, token


def _set(
    conn: sqlite3.Connection,
    pid: str,
    name: str,
    *,
    source: str = "partner",
    now_ms: int = NOW,
    actor: str | None = None,
) -> uname.UsernameSet:
    return uname.set_username(
        conn,
        pid,
        name,
        source=source,
        actor=actor if actor is not None else pid,
        now_ms=now_ms,
    )


def _raises(conn: sqlite3.Connection, pid: str, name: str, code: str, **kwargs: Any) -> uname.UsernameError:
    with pytest.raises(uname.UsernameError) as caught:
        _set(conn, pid, name, **kwargs)
    assert caught.value.code == code
    return caught.value


def _logs(conn: sqlite3.Connection, pid: str) -> list[sqlite3.Row]:
    return list(
        conn.execute(
            "SELECT * FROM partner_username_log WHERE partner_id = ? ORDER BY id",
            (pid,),
        )
    )


def test_validation_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    conn = _db(tmp_path)
    closed_id, _token = _seed(conn, "ToTo", status="closed", now_ms=NOW)
    pid, _token = _seed(conn, "line-aaaaaaaa", now_ms=NOW + 1)
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_CHARSET", "A-Z]")
    caplog.set_level(logging.WARNING)
    assert uname.charset_body() == uname.DEFAULT_CHARSET
    assert "not a usable character class" in caplog.text
    _raises(conn, pid, "ทดสอบ", "invalid_chars", now_ms=NOW + 2)
    assert _set(conn, pid, "Chana", now_ms=NOW + 2).new_name == "Chana"
    _raises(conn, pid, "chana", "unchanged", now_ms=NOW + 4)
    _raises(conn, pid, "  chana  ", "unchanged", now_ms=NOW + 4)

    other, _token = _seed(conn, "line-bbbbbbbb", now_ms=NOW + 3)
    fullwidth_admin = _fullwidth_ascii("admin")
    assert ps.name_key(fullwidth_admin) == "admin"
    cases = [
        ("ab", "invalid_length"),
        ("a" * 25, "invalid_length"),
        ("bad name", "invalid_chars"),
        ("a.b", "invalid_chars"),
        ("a_b", "invalid_chars"),
        ("a-b", "invalid_chars"),
        ("a b", "invalid_chars"),
        ("😀", "invalid_chars"),
        ("ทดสอบ", "invalid_chars"),
        ("ชนา", "invalid_chars"),
        ("่่่", "invalid_chars"),
        ("...", "invalid_chars"),
        ("_-_", "invalid_chars"),
        ("ก__", "invalid_chars"),
        ("ﬁle", "invalid_chars"),
        (fullwidth_admin, "invalid_chars"),
        ("Admin", "reserved"),
        ("default", "reserved"),
        ("Default", "reserved"),
        ("jarvise", "reserved"),
        ("line-hello", "reserved"),
        ("LINE-HELLO", "reserved"),
        ("pt_abc", "reserved"),
        ("PT_abc", "reserved"),
        ("toto", "taken"),
        ("ToTo", "taken"),
        ("TOTO", "taken"),
    ]
    for name, code in cases:
        _raises(conn, other, name, code, now_ms=NOW + 4)
    assert _set(conn, other, "toto99", now_ms=NOW + 5).new_name == "toto99"
    third, _token = _seed(conn, "line-ccccccc1", now_ms=NOW + 6)
    _raises(conn, third, "Toto99", "taken", now_ms=NOW + 7)
    assert _set(conn, third, "ABC123", now_ms=NOW + 8).new_name == "ABC123"
    fourth, _token = _seed(conn, "line-ccccccc2", now_ms=NOW + 9)
    assert _set(conn, fourth, "  Nicha  ", now_ms=NOW + 10).new_name == "Nicha"
    assert ps.get_partner(conn, other)["name"] == "toto99"
    assert ps.get_partner(conn, closed_id)["name"] == "ToTo"
    conn.close()


def _fullwidth_ascii(text: str) -> str:
    return "".join(chr(ord(ch) + 0xFEE0) if "!" <= ch <= "~" else ch for ch in text)


def test_retire_suffix_is_reserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default suffix is ``-closed``.

    A hyphen cannot pass the fixed ASCII rule, and the charset env cannot widen
    the rule to allow one, so those names are ``invalid_chars`` before the
    suffix check. An ASCII suffix still reserves names that end with it.
    """
    suffix_env = uname.RETIRE_SUFFIX_ENV
    monkeypatch.delenv(suffix_env, raising=False)
    conn = _db(tmp_path)
    partner, _token = _seed(conn, "line-retire0001")
    admin_row, _token = _seed(conn, "line-retire0002", now_ms=NOW + 1)
    # Retire itself renames outside set_username. A direct insert may still use the suffix.
    inserted = ps.create_partner(conn, name="Kept-closed", now_ms=NOW + 2)
    assert inserted["ok"] is True
    fullwidth = _fullwidth_ascii("ToTo-closed")
    assert ps.name_key(fullwidth) == "toto-closed"
    for name in ("ToTo-closed", "toto-CLOSED", fullwidth):
        _raises(conn, partner, name, "invalid_chars")
        _raises(conn, admin_row, name, "invalid_chars", source="admin", actor="owner")
    assert _set(conn, partner, "closedtoto").new_name == "closedtoto"
    assert _set(conn, admin_row, "closedtoto2", source="admin", actor="owner").new_name == "closedtoto2"

    monkeypatch.setenv(suffix_env, "zz")
    overridden, _token = _seed(conn, "line-retire0003", now_ms=NOW + 3)
    _raises(conn, overridden, "HelloZZ", "reserved")
    _raises(conn, overridden, "hellozz", "reserved", source="admin", actor="owner")
    contained, _token = _seed(conn, "line-retire0004", now_ms=NOW + 4)
    assert _set(conn, contained, "zzHello").new_name == "zzHello"
    assert _set(conn, overridden, "TotoClosed", source="admin", actor="owner").new_name == "TotoClosed"

    monkeypatch.setenv(suffix_env, "")
    assert uname.retire_name_suffix() == uname.RETIRE_SUFFIX_DEFAULT
    monkeypatch.setenv(suffix_env, "   ")
    assert uname.retire_name_suffix() == uname.RETIRE_SUFFIX_DEFAULT
    blank, _token = _seed(conn, "line-retire0005", now_ms=NOW + 5)
    _raises(conn, blank, "Nana-closed", "invalid_chars")
    _raises(conn, blank, "nana-CLOSED", "invalid_chars", source="admin", actor="owner")
    monkeypatch.setenv(uname.CHARSET_ENV, r"A-Za-z0-9\-")
    assert uname.charset_body() == "A-Za-z0-9"
    assert uname._charset_pattern().fullmatch("Nana-closed") is None
    _raises(conn, blank, "Nana-closed", "invalid_chars")
    conn.close()


def test_charset_can_only_narrow_the_ascii_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_CHARSET", r"A-Za-z0-9\s")
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-shape0001")
    assert uname.charset_body() == uname.DEFAULT_CHARSET
    assert uname._charset_pattern().fullmatch("a b") is None
    assert uname._charset_pattern().fullmatch("Chana")
    _raises(conn, pid, "a b", "invalid_chars")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_CHARSET", r"A-Za-z0-9_.\-")
    assert uname.charset_body() == "A-Za-z0-9"
    _raises(conn, pid, "a-b", "invalid_chars")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_CHARSET", "A-Z")
    assert uname.charset_body() == "A-Z"
    _raises(conn, pid, "abcde", "invalid_chars")
    assert _set(conn, pid, "ABCDE").new_name == "ABCDE"
    assert ps.get_partner(conn, pid)["name"] == "ABCDE"
    conn.close()


def test_length_follows_env_and_clamps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MIN_LEN", "5")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_LEN", "8")
    assert uname.min_len() == 5 and uname.max_len() == 8
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-cccccccc")
    _raises(conn, pid, "abcd", "invalid_length")
    _raises(conn, pid, "abcdefghi", "invalid_length")
    assert _set(conn, pid, "abcde").new_name == "abcde"
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_LEN", "100")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MIN_LEN", "0")
    assert uname.max_len() == 24
    assert uname.min_len() == 1
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_LEN", "2")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MIN_LEN", "10")
    assert uname.max_len() == 2 and uname.min_len() == 2
    conn.close()


def test_one_time_limit_and_same_name_does_not_spend_it(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-dddddddd")
    _raises(conn, pid, "line-dddddddd", "unchanged")
    assert _set(conn, pid, "Nicha").change_count == 1
    _raises(conn, pid, "Nicha", "unchanged", now_ms=NOW + 5)
    _raises(conn, pid, "Other", "limit_reached", now_ms=NOW + 5)
    row = conn.execute(
        "SELECT username_change_count, username_set_at_ms, display_name FROM partner_web_account WHERE partner_id = ?",
        (pid,),
    ).fetchone()
    assert row["username_change_count"] == 1
    assert row["username_set_at_ms"] == NOW
    assert row["display_name"] == "Nicha"
    assert ps.get_partner(conn, pid)["id"] == pid
    assert len(_logs(conn, pid)) == 1
    conn.close()


def test_cooldown_when_more_than_one_change_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_CHANGES", "3")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_COOLDOWN_HOURS", "10")
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-eeeeeeee")
    assert _set(conn, pid, "First", now_ms=NOW).change_count == 1
    early = _raises(conn, pid, "Second", "cooldown", now_ms=NOW + HOUR_MS)
    assert early.cooldown_until_ms == NOW + 10 * HOUR_MS
    assert _set(conn, pid, "Second", now_ms=NOW + 10 * HOUR_MS).change_count == 2
    assert _set(conn, pid, "Third", now_ms=NOW + 20 * HOUR_MS).change_count == 3
    _raises(conn, pid, "Fourth", "limit_reached", now_ms=NOW + 40 * HOUR_MS)
    conn.close()


def test_allow_pending_rejected_and_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _db(tmp_path)
    pending, _token = _seed(conn, "line-pending1", approval="pending")
    assert _set(conn, pending, "PendingOk").new_name == "PendingOk"
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_ALLOW_PENDING", "false")
    blocked, _token = _seed(conn, "line-pending2", approval="pending", now_ms=NOW + 1)
    _raises(conn, blocked, "Nope", "not_allowed")
    approved, _token = _seed(conn, "line-approved", approval="approved", now_ms=NOW + 2)
    assert _set(conn, approved, "ApprovedOk").new_name == "ApprovedOk"
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_ALLOW_PENDING", "maybe")
    fallback, _token = _seed(conn, "line-pending3", approval="pending", now_ms=NOW + 3)
    assert allow_name(conn, fallback, "FallbackOk")
    rejected, _token = _seed(conn, "line-rejected", approval="rejected", now_ms=NOW + 4)
    _raises(conn, rejected, "Nope2", "not_allowed")
    closed, _token = _seed(conn, "line-closed01", status="closed", now_ms=NOW + 5)
    _raises(conn, closed, "Nope3", "not_allowed")
    conn.close()


def allow_name(conn: sqlite3.Connection, pid: str, name: str) -> str:
    return _set(conn, pid, name).new_name


def test_admin_override_skips_budget_not_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_ALLOW_PENDING", "false")
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-ffffffff", count=1, set_at=NOW - 10)
    _raises(conn, pid, "Again", "limit_reached", now_ms=NOW)
    result = _set(conn, pid, "AdminPick", source="admin", actor="owner", now_ms=NOW + 50)
    assert result.change_count == 1
    assert result.set_at_ms == NOW - 10
    assert result.source == "admin"
    row = conn.execute(
        "SELECT display_name, username_change_count, username_set_at_ms FROM partner_web_account WHERE partner_id = ?",
        (pid,),
    ).fetchone()
    assert row["display_name"] == "AdminPick"
    assert row["username_change_count"] == 1
    assert row["username_set_at_ms"] == NOW - 10
    assert ps.get_partner(conn, pid)["id"] == pid
    _raises(conn, pid, "bad name", "invalid_chars", source="admin", actor="owner")
    _raises(conn, pid, "ทดสอบ", "invalid_chars", source="admin", actor="owner")
    _raises(conn, pid, "a-b", "invalid_chars", source="admin", actor="owner")
    _raises(conn, pid, _fullwidth_ascii("admin"), "invalid_chars", source="admin", actor="owner")
    _raises(conn, pid, "line-nope", "reserved", source="admin", actor="owner")
    _raises(conn, pid, "pt_nope", "reserved", source="admin", actor="owner")
    taken_id, _token = _seed(conn, "TakenName", now_ms=NOW + 2)
    _raises(conn, pid, "takenname", "taken", source="admin", actor="owner")
    closed, _token = _seed(conn, "line-closed99", status="closed", now_ms=NOW + 3)
    _raises(conn, closed, "StillNo", "not_allowed", source="admin", actor="owner")
    pending, _token = _seed(conn, "line-pendadm", approval="pending", now_ms=NOW + 4)
    _raises(conn, pending, "SelfNo", "not_allowed")
    assert _set(conn, pending, "AdminYes", source="admin", actor="owner", now_ms=NOW + 6).change_count == 0
    with pytest.raises(uname.UsernameError) as missing:
        uname.set_username(conn, "pt_missing", "Nope", source="admin", actor="owner", now_ms=NOW)
    assert missing.value.code == "not_found"
    logs = _logs(conn, pid)
    assert [row["source"] for row in logs] == ["admin"]
    assert logs[0]["actor"] == "owner"
    assert logs[0]["old_name"] == "line-ffffffff"
    assert logs[0]["new_name"] == "AdminPick"
    assert ps.get_partner(conn, taken_id)["name"] == "TakenName"
    conn.close()


def test_freed_name_is_held_for_partner_and_admin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_CHANGES", "5")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_COOLDOWN_HOURS", "0")
    assert uname.release_hold_days() == 14
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", "99999")
    assert uname.release_hold_days() == 3650
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", "nope")
    assert uname.release_hold_days() == 14
    monkeypatch.delenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", raising=False)

    conn = _db(tmp_path)
    alice, _token = _seed(conn, "line-hold0001")
    bob, _token = _seed(conn, "line-hold0002", now_ms=NOW + 1)
    freed_at = NOW + 10
    _set(conn, alice, "KeepA", now_ms=NOW + 2)
    _set(conn, alice, "NextA", now_ms=freed_at)
    _raises(conn, bob, "keepa", "taken", now_ms=freed_at + 1)
    _raises(conn, bob, "KeepA", "taken", source="admin", actor="owner", now_ms=freed_at + 2)
    assert _set(conn, alice, "KeepA", now_ms=freed_at + 3).new_name == "KeepA"
    ed, _token = _seed(conn, "line-hold0005", now_ms=NOW + 30)
    _set(conn, ed, "MineE", now_ms=NOW + 31)
    _set(conn, ed, "NextE", now_ms=NOW + 32)
    assert _set(conn, ed, "MineE", source="admin", actor="owner", now_ms=NOW + 33).new_name == "MineE"

    cara, _token = _seed(conn, "line-hold0003", now_ms=NOW + 20)
    release_at = NOW + 22
    _set(conn, cara, "OldFree", now_ms=NOW + 21)
    _set(conn, cara, "NewFree", now_ms=release_at)
    still_held = release_at + 14 * DAY_MS
    _raises(conn, bob, "OldFree", "taken", now_ms=still_held)
    free_at = release_at + 14 * DAY_MS + 1
    assert _set(conn, bob, "OldFree", now_ms=free_at).new_name == "OldFree"

    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", "0")
    assert uname.release_hold_days() == 0
    dave, _token = _seed(conn, "line-hold0004", now_ms=free_at + 1)
    _set(conn, dave, "GoneNow", now_ms=free_at + 2)
    _set(conn, dave, "StayDave", now_ms=free_at + 3)
    assert (
        _set(conn, cara, "GoneNow", source="admin", actor="owner", now_ms=free_at + 4).new_name == "GoneNow"
    )
    conn.close()


def test_log_is_append_only_and_lookup_follows_the_new_name(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-11111111")
    _set(conn, pid, "Mali")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE partner_username_log SET new_name = 'nope'")
    conn.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM partner_username_log")
    conn.rollback()
    found = _find_partner_by_name(conn, "mali")
    assert found is not None and str(found["id"]) == pid
    assert _find_partner_by_name(conn, "line-11111111") is None
    conn.close()


def test_unique_race_maps_to_taken(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    pid, _token = _seed(conn, "line-22222222")
    conn.execute(
        """
        CREATE TRIGGER partner_name_race BEFORE UPDATE OF name ON partner
        BEGIN
            SELECT RAISE(ABORT, 'UNIQUE constraint failed: partner.name');
        END
        """
    )
    conn.commit()
    _raises(conn, pid, "RaceName", "taken")
    assert ps.get_partner(conn, pid)["name"] == "line-22222222"
    assert _logs(conn, pid) == []
    conn.close()


def test_migration_51_upgrade_and_repair_write_nothing(tmp_path: Path) -> None:
    path = tmp_path / "up.db"
    conn = connect(path)
    conn.executescript(SCHEMA_SQL)
    for version, _name, fn, _repair in MIGRATIONS:
        if version >= 51:
            break
        fn(conn)
        conn.execute(f"PRAGMA user_version = {int(version)}")
    conn.commit()
    assert schema_version(conn) == 50
    made = ps.create_partner(conn, name="line-legacy01", now_ms=NOW)
    pid = str(made["partner_id"])
    conn.execute(
        """
        INSERT INTO partner_web_account (
            partner_id, display_name, approval_status, created_at_ms, updated_at_ms
        ) VALUES (?, 'line-legacy01', 'approved', ?, ?)
        """,
        (pid, NOW, NOW),
    )
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM partner ORDER BY id")]
    applied = migrate(conn)
    assert applied == [
        "51:partner_username",
        "52:assist_quick_live_ledger",
        "53:assist_venue_window",
        "54:assist_shared_reservation",
        "55:assist_quick_monitor",
        "56:assist_quick_policy",
        "57:hermes_review",
        "58:assist_quick_setup_legs",
    ]
    assert schema_version(conn) == 58
    cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(partner_web_account)")}
    assert {"username_change_count", "username_set_at_ms"} <= cols
    assert [tuple(row) for row in conn.execute("SELECT * FROM partner ORDER BY id")] == before
    added = conn.execute(
        """
        SELECT display_name, username_change_count, username_set_at_ms
        FROM partner_web_account WHERE partner_id = ?
        """,
        (pid,),
    ).fetchone()
    assert added["display_name"] == "line-legacy01"
    assert added["username_change_count"] == 0
    assert added["username_set_at_ms"] is None
    names = {str(row["name"]) for row in conn.execute("SELECT name FROM sqlite_master")}
    assert "partner_username_log_no_update" in names
    assert "partner_username_log_no_delete" in names
    start = conn.total_changes
    cookie = conn.execute("PRAGMA schema_version").fetchone()[0]
    assert migrate(conn) == []
    assert conn.total_changes == start
    assert conn.execute("PRAGMA schema_version").fetchone()[0] == cookie
    conn.close()

    fresh = open_db(tmp_path / "fresh.db")
    try:
        assert schema_version(fresh) == 58
        again = fresh.total_changes
        cookie2 = fresh.execute("PRAGMA schema_version").fetchone()[0]
        assert migrate(fresh) == []
        assert fresh.total_changes == again
        assert fresh.execute("PRAGMA schema_version").fetchone()[0] == cookie2
    finally:
        fresh.close()


def _session(token: str) -> dict[str, str]:
    return {"Cookie": f"{auth.SESSION_COOKIE}={token}"}


def _err(resp: Any) -> str:
    body = resp.json()
    if isinstance(body.get("error"), str):
        return str(body["error"])
    detail = body.get("detail")
    if isinstance(detail, dict):
        return str(detail.get("error"))
    return str(detail)


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("JARVISE_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("JARVISE_PARTNER_COOKIE_SECURE", "false")
    monkeypatch.setenv("JARVISE_PARTNER_WEB_ORIGIN", "https://normfintech.cloud")
    monkeypatch.setenv("JARVISE_PARTNER_THB_PER_USDT", "36")
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "secret")
    key = base64.b64encode(os.urandom(32)).decode()
    monkeypatch.setenv("JARVISE_PARTNER_WEB_KEY", key)
    open_db(tmp_path / "api.db").close()
    return TestClient(app)


def _auth_headers(*, origin: str | None = "http://testserver", host: str = "testserver") -> dict[str, str]:
    token = base64.b64encode(b"owner:secret").decode()
    headers = {
        "Authorization": f"Basic {token}",
        "Content-Type": "application/json",
        "Host": host,
    }
    if origin is not None:
        headers["Origin"] = origin
    return headers


def test_partner_api_requires_session_and_pending_can_set(client: TestClient, tmp_path: Path) -> None:
    conn = open_db(tmp_path / "api.db")
    pid, token = _seed(conn, "line-api00001", approval="pending")
    conn.close()
    naked = client.post("/api/partner/username", json={"username": "ApiName"})
    assert naked.status_code == 401
    me = client.get("/api/partner/me", headers=_session(token))
    assert me.status_code == 200
    status = me.json()["username"]
    assert status["can_set"] is True
    assert status["remaining"] == 1
    assert status["change_count"] == 0
    assert status["min_len"] == 3 and status["max_len"] == 24
    assert status["charset_hint"] == uname.DEFAULT_CHARSET
    positions = client.get("/api/partner/positions", headers=_session(token))
    assert positions.status_code == 403
    assert positions.json()["reason"] == "pending_approval"
    saved = client.post("/api/partner/username", json={"username": "ApiName"}, headers=_session(token))
    assert saved.status_code == 200
    assert saved.json()["username"] == "ApiName"
    assert saved.json()["change_count"] == 1
    again = client.get("/api/partner/me", headers=_session(token))
    assert again.json()["profile"]["name"] == "ApiName"
    assert again.json()["username"]["can_set"] is False
    assert again.json()["username"]["remaining"] == 0
    blocked = client.post("/api/partner/username", json={"username": "Other"}, headers=_session(token))
    assert blocked.status_code == 400
    assert _err(blocked) == "limit_reached"
    conn = open_db(tmp_path / "api.db")
    assert ps.get_partner(conn, pid)["id"] == pid
    assert ps.get_partner(conn, pid)["name"] == "ApiName"
    conn.close()


def test_partner_api_error_codes(client: TestClient, tmp_path: Path) -> None:
    conn = open_db(tmp_path / "api.db")
    _closed, _token = _seed(conn, "TakenApi", status="closed")
    _pid, token = _seed(conn, "line-api00002", now_ms=NOW + 1)
    conn.close()
    samples = [
        ("x", 400, "invalid_length"),
        ("has space", 400, "invalid_chars"),
        ("a-b", 400, "invalid_chars"),
        ("ทดสอบ", 400, "invalid_chars"),
        ("support", 400, "reserved"),
        ("line-zzzz", 400, "reserved"),
        ("pt_zzzz", 400, "reserved"),
        ("takenapi", 409, "taken"),
        ("line-api00002", 400, "unchanged"),
    ]
    for name, status, code in samples:
        resp = client.post("/api/partner/username", json={"username": name}, headers=_session(token))
        assert resp.status_code == status, name
        assert _err(resp) == code
        if code == "invalid_chars":
            assert resp.json()["message"] == uname.INVALID_CHARS_TH
    assert (
        client.post("/api/partner/username", json={"username": 1}, headers=_session(token)).status_code == 400
    )


def test_partner_username_rate_limit(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RATE_LIMIT", "2")
    conn = open_db(tmp_path / "api.db")
    _pid, token = _seed(conn, "line-api00003")
    _other, other_token = _seed(conn, "line-api00007", now_ms=NOW + 1)
    conn.close()
    headers = _session(token)
    assert client.post("/api/partner/username", json={"username": "ab"}, headers=headers).status_code == 400
    assert client.post("/api/partner/username", json={"username": "cd"}, headers=headers).status_code == 400
    limited = client.post("/api/partner/username", json={"username": "abcd"}, headers=headers)
    assert limited.status_code == 429
    assert _err(limited) == "rate_limited"
    # Same client address as the locked partner. The bucket is per partner, not per IP.
    other = client.post("/api/partner/username", json={"username": "OtherOk"}, headers=_session(other_token))
    assert other.status_code == 200
    assert other.json()["username"] == "OtherOk"


def test_partner_api_cooldown_and_fullwidth_chars(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_MAX_CHANGES", "3")
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_COOLDOWN_HOURS", "10")
    conn = open_db(tmp_path / "api.db")
    now = auth.now_ms()
    _pid, token = _seed(conn, "line-api00008", count=1, set_at=now)
    _pid2, token2 = _seed(conn, "line-api00009", now_ms=now + 1)
    conn.close()
    cooled = client.post("/api/partner/username", json={"username": "NextName"}, headers=_session(token))
    assert cooled.status_code == 400
    assert _err(cooled) == "cooldown"
    assert cooled.json()["cooldown_until_ms"] == now + 10 * HOUR_MS
    fullwidth_admin = "\uff41\uff44\uff4d\uff49\uff4e"
    assert ps.name_key(fullwidth_admin) == "admin"
    rejected = client.post(
        "/api/partner/username",
        json={"username": fullwidth_admin},
        headers=_session(token2),
    )
    assert rejected.status_code == 400
    assert _err(rejected) == "invalid_chars"
    assert rejected.json()["message"] == uname.INVALID_CHARS_TH


def test_admin_username_requires_basic_and_same_origin(client: TestClient, tmp_path: Path) -> None:
    conn = open_db(tmp_path / "api.db")
    pid, _token = _seed(conn, "line-api00004", count=1, set_at=NOW)
    conn.close()
    url = f"/api/owner/partner/web-accounts/{pid}/username"
    missing = client.post(url, json={"username": "FromAdmin"})
    assert missing.status_code == 401
    foreign = client.post(
        url, json={"username": "FromAdmin"}, headers=_auth_headers(origin="https://evil.example")
    )
    assert foreign.status_code == 403
    cross = client.post(
        url,
        json={"username": "FromAdmin"},
        headers={**_auth_headers(origin=None), "sec-fetch-site": "cross-site"},
    )
    assert cross.status_code == 403
    conn = open_db(tmp_path / "api.db")
    assert ps.get_partner(conn, pid)["name"] == "line-api00004"
    conn.close()
    ok = client.post(url, json={"username": "FromAdmin"}, headers=_auth_headers())
    assert ok.status_code == 200
    assert ok.json()["username"] == "FromAdmin"
    assert ok.json()["change_count"] == 1
    bad = client.post(url, json={"username": "pt_nope"}, headers=_auth_headers())
    assert bad.status_code == 400
    assert _err(bad) == "reserved"
    chars = client.post(url, json={"username": "a-b"}, headers=_auth_headers())
    assert chars.status_code == 400
    assert _err(chars) == "invalid_chars"
    assert chars.json()["detail"]["message"] == uname.INVALID_CHARS_TH
    missing_partner = client.post(
        "/api/owner/partner/web-accounts/pt_missing/username",
        json={"username": "Nope"},
        headers=_auth_headers(),
    )
    assert missing_partner.status_code == 404
    assert _err(missing_partner) == "not_found"
    overview = client.get("/api/owner/partner", headers=_auth_headers(origin=None))
    row = next(item for item in overview.json()["web_accounts"] if item["partner_id"] == pid)
    assert row["ledger_name"] == "FromAdmin"
    assert row["username_change_count"] == 1


def _signup(conn: sqlite3.Connection, email: str, now_ms: int) -> dict[str, Any]:
    return auth.signup_email(
        conn,
        email=email,
        password="password1234",
        terms_version=auth.TERMS_VERSION,
        privacy_version=auth.PRIVACY_VERSION,
        now_ms=now_ms,
    )


def _mark_started(conn: sqlite3.Connection, partner_id: str, now_ms: int) -> None:
    conn.execute(
        """
        INSERT INTO partner_event (
            id, partner_id, kind, account_value_micro, total_units_before_e8,
            nav, units_delta_e8, cost_delta_micro, units_after_e8, cost_after_micro,
            actor, created_at_ms
        ) VALUES (?, ?, 'deposit', 0, 0, '1', 0, 0, 0, 0, 'admin', ?)
        """,
        (f"pe-{partner_id}", partner_id, int(now_ms)),
    )
    conn.commit()


def _send() -> tuple[list[str], Any]:
    sent: list[str] = []

    def send(text: str, **_kwargs: Any) -> None:
        sent.append(str(text))

    return sent, send


def test_blank_username_env_keeps_code_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty compose value must not change a setting. Blank is the code default."""
    for key in (
        uname.MIN_LEN_ENV,
        uname.MAX_LEN_ENV,
        uname.CHARSET_ENV,
        uname.MAX_CHANGES_ENV,
        uname.COOLDOWN_HOURS_ENV,
        uname.ALLOW_PENDING_ENV,
        uname.RESERVED_ENV,
        uname.RELEASE_HOLD_DAYS_ENV,
        uname.RATE_LIMIT_ENV,
        uname.RATE_WINDOW_S_ENV,
    ):
        monkeypatch.setenv(key, "")
    assert uname.min_len() == uname.MIN_LEN_DEFAULT
    assert uname.max_len() == uname.MAX_LEN_DEFAULT
    assert uname.charset_body() == uname.DEFAULT_CHARSET
    assert uname.max_changes() == uname.MAX_CHANGES_DEFAULT
    assert uname.cooldown_hours() == uname.COOLDOWN_HOURS_DEFAULT
    assert uname.allow_pending() is True
    assert uname.release_hold_days() == uname.RELEASE_HOLD_DAYS_DEFAULT
    assert uname.rate_limit() == uname.RATE_LIMIT_DEFAULT
    assert uname.rate_window_s() == uname.RATE_WINDOW_S_DEFAULT
    assert uname.reserved_keys() == frozenset(
        ps.name_key(part) for part in uname.DEFAULT_RESERVED.split(",") if ps.name_key(part)
    )


def test_signup_collision_keeps_the_suffixed_system_label(tmp_path: Path) -> None:
    """Signup, ``create_partner``, and ``p add`` do not use the self-set ASCII rule."""
    conn = _db(tmp_path)
    live, _token = _seed(conn, "bob")
    out = _signup(conn, "bob@example.invalid", NOW + 1)
    assert out["ok"] is True
    newbie = ps.get_partner(conn, str(out["partner_id"]))
    assert newbie is not None
    assert str(newbie["name"]) == "bob-2"
    shown = conn.execute(
        "SELECT display_name FROM partner_web_account WHERE partner_id = ?",
        (out["partner_id"],),
    ).fetchone()
    assert str(shown["display_name"]) == "bob-2"
    _raises(conn, live, "bob-2", "invalid_chars")

    line = ps.create_partner(conn, name="line-abcd1234", now_ms=NOW + 2)
    assert line["ok"] is True
    retired = ps.create_partner(conn, name="Kept-closed", now_ms=NOW + 3)
    assert retired["ok"] is True
    _mark_started(conn, live, NOW + 3)
    sent, send = _send()
    added = pa.dispatch_admin_command(conn, "p add Mali-2", send=send, futures=object(), now_ms=NOW + 4)
    assert added["ok"] is True
    assert "เพิ่ม Mali-2 แล้ว" in sent[-1]
    assert "Mali-2" in {str(row["name"]) for row in ps.list_partners(conn)}
    conn.close()


def test_signup_during_hold_gets_a_different_name(tmp_path: Path) -> None:
    conn = _db(tmp_path)
    alice, _token = _seed(conn, "Bob")
    freed = NOW + 10
    _set(conn, alice, "Alice", now_ms=freed)
    assert uname.name_is_held(conn, "bob", freed + 1) is True
    assert uname.name_is_held(conn, "bob", freed + 1, partner_id=alice) is False

    out = _signup(conn, "bob@example.invalid", freed + 1)
    assert out["ok"] is True
    newbie = ps.get_partner(conn, str(out["partner_id"]))
    assert newbie is not None
    assert str(newbie["name"]) == "bob-2"
    shown = conn.execute(
        "SELECT display_name FROM partner_web_account WHERE partner_id = ?",
        (out["partner_id"],),
    ).fetchone()
    assert str(shown["display_name"]) == "bob-2"

    google = auth.signup_google(
        conn,
        claims={"sub": "gsub-bob", "email": "bob@other.invalid"},
        terms_version=auth.TERMS_VERSION,
        privacy_version=auth.PRIVACY_VERSION,
        now_ms=freed + 2,
    )
    assert google["ok"] is True
    assert str(ps.get_partner(conn, str(google["partner_id"]))["name"]) == "bob-3"

    _seed(conn, "Sam", now_ms=freed + 3)
    same = _signup(conn, "sam@example.invalid", freed + 4)
    assert same["ok"] is True
    assert str(ps.get_partner(conn, str(same["partner_id"]))["name"]) == "sam-2"

    label = auth.display_name_from_line_sub("Udeadbeefcafe12")
    conn.execute(
        """
        INSERT INTO partner_username_log (
            partner_id, old_name, new_name, source, actor, at_ms
        ) VALUES (?, ?, 'Keep', 'partner', NULL, ?)
        """,
        (alice, label, freed + 5),
    )
    conn.commit()
    line = auth.signup_line(
        conn,
        claims={"sub": "Udeadbeefcafe12"},
        terms_version=auth.TERMS_VERSION,
        privacy_version=auth.PRIVACY_VERSION,
        now_ms=freed + 6,
    )
    assert line["ok"] is True
    assert str(ps.get_partner(conn, str(line["partner_id"]))["name"]) == f"{label}-2"
    conn.close()


def test_p_add_refuses_a_held_name_until_hold_is_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _db(tmp_path)
    alice, _token = _seed(conn, "Bob")
    freed = NOW + 10
    _set(conn, alice, "Alice", now_ms=freed)
    _mark_started(conn, alice, freed)
    conn.execute(
        """
        INSERT INTO partner_settings (key, value, updated_ms, updated_by)
        VALUES (?, '0', 0, 'test')
        """,
        (ps.TELEGRAM_PARTNER_KEY,),
    )
    conn.commit()
    sent, send = _send()
    off = pa.dispatch_admin_command(conn, "p add Bob", send=send, futures=object(), now_ms=freed + 1)
    assert off == {"ok": False, "reason": "telegram_partner_off"}
    assert TELEGRAM_PARTNER_OFF_MSG in sent[-1]
    assert [str(row["name"]) for row in ps.list_partners(conn)] == ["Alice"]

    conn.execute("DELETE FROM partner_settings WHERE key = ?", (ps.TELEGRAM_PARTNER_KEY,))
    conn.commit()
    sent.clear()
    refused = pa.dispatch_admin_command(conn, "p add bob", send=send, futures=object(), now_ms=freed + 2)
    assert refused == {"ok": False, "reason": "duplicate_name"}
    assert "อยู่แล้ว" in sent[-1]
    assert [str(row["name"]) for row in ps.list_partners(conn)] == ["Alice"]

    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", "0")
    assert uname.release_hold_days() == 0
    assert uname.name_is_held(conn, "bob", freed + 3) is False
    sent.clear()
    allowed = pa.dispatch_admin_command(conn, "p add Bob", send=send, futures=object(), now_ms=freed + 3)
    assert allowed["ok"] is True
    assert "เพิ่ม Bob แล้ว" in sent[-1]
    names = {str(row["name"]) for row in ps.list_partners(conn)}
    assert names == {"Alice", "Bob"}
    conn.close()


def test_signup_hold_zero_keeps_the_derived_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JARVISE_PARTNER_USERNAME_RELEASE_HOLD_DAYS", "0")
    conn = _db(tmp_path)
    alice, _token = _seed(conn, "Bob")
    freed = NOW + 10
    _set(conn, alice, "Alice", now_ms=freed)
    out = _signup(conn, "bob@example.invalid", freed + 1)
    assert out["ok"] is True
    assert str(ps.get_partner(conn, str(out["partner_id"]))["name"]) == "bob"
    conn.close()
