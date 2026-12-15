"""Round-2 review fixes: web commands, cash floor, init exemption, fingerprints."""

from __future__ import annotations

import csv
import hashlib
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest
from tests.partner_reset.support import (
    CUTOVER,
    NOW,
    REASON,
    FakeFutures,
    add_partner,
    book_deposit,
    fresh,
    ms,
    prod_shaped,
    run_apply,
)
from tests.test_partner_admin import (
    FakeValueClient,
    _answer_capture,
    _edit_capture,
    _owner_cb,
    _owner_msg,
    _send_capture,
)

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_web_auth as auth
from jarvise_assist.partner_audit import GuardResult, audit_report, export_events_csv, ledger_cash
from jarvise_assist.partner_epoch import command_before_cutover, latest_epoch_id
from jarvise_assist.partner_reset import apply_reset, create_backup, preview_reset

HOUR = 3_600_000
TOKEN = "a" * 32
FEE_TOKEN = "b" * 32
BACKDATED = ms(2026, 12, 1)
ARCHIVED_DEP = ms(2026, 12, 5, 10)
ARCHIVED_OWNER = ms(2026, 12, 5, 11)
ARCHIVED_PAY = ms(2026, 12, 5, 12)
COST_TEXT = "p cost Admin 900 reason long enough"


@pytest.fixture
def env_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")


def _tap(
    conn: sqlite3.Connection,
    data: str,
    *,
    futures: object,
    now_ms: int,
) -> dict[str, object]:
    return pa.handle_partner_callback(
        conn,
        data,
        callback=_owner_cb(data=data),
        send=_send_capture()[1],
        answer=_answer_capture()[1],
        edit=_edit_capture()[1],
        futures=futures,
        now_ms=now_ms,
    )


def _record(
    conn: sqlite3.Connection,
    *,
    cmd: str,
    text: str,
    created_ms: int,
    token: str = TOKEN,
    status: str = "pending",
) -> int:
    return pa.record_web_command(
        conn,
        cmd_text=text,
        cmd=cmd,
        partner_name="Admin",
        status=status,
        reason=None,
        now_ms=created_ms,
        token=token,
        expires_ms=NOW + HOUR,
        decided_ms=None,
    )


def _cost(conn: sqlite3.Connection, partner_id: str) -> Decimal:
    row = ps.get_partner(conn, partner_id)
    assert row is not None
    return ps.usdt_from_micro(int(row["cost_micro"]))


def _adjust_n(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM partner_event WHERE kind = 'adjust_cost'").fetchone()
    return int(row["n"])


def test_live_web_command_refuses_until_cancel(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        pending_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW - 1000)
        expired_id = pa.record_web_command(
            conn,
            cmd_text="p cost Admin 1 reason long enough",
            cmd="cost",
            partner_name="Admin",
            status="pending",
            reason=None,
            now_ms=NOW - HOUR,
            token="c" * 32,
            expires_ms=NOW - 1,
            decided_ms=None,
        )
        conn.commit()
        client = FakeFutures("1000")
        refused = preview_reset(
            conn,
            reset_id="web1",
            seeds=["Admin=1000"],
            reason=REASON,
            now_ms=NOW,
            client=client,
            cutover_at_ms=CUTOVER,
        )
        assert refused["reason"] == "web_commands_pending"
        assert refused["command_id"] == pending_id
        assert refused["web_commands"] == [
            {"id": pending_id, "cmd": "cost", "status": "pending", "created_ms": NOW - 1000}
        ]
        applied = run_apply(
            conn,
            path,
            client,
            reset_id="web1",
            seeds=["Admin=1000"],
            cutover_at_ms=CUTOVER,
        )
        assert applied["reason"] == "web_commands_pending"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
        assert (
            conn.execute("SELECT status FROM partner_web_commands WHERE id = ?", (pending_id,)).fetchone()[
                "status"
            ]
            == "pending"
        )

        listed = preview_reset(
            conn,
            reset_id="web1",
            seeds=["Admin=1000"],
            reason=REASON,
            now_ms=NOW,
            client=client,
            cutover_at_ms=CUTOVER,
            cancel_pending=True,
        )
        assert listed["ok"] is True
        assert listed["cancel_web_commands"] == [
            {"id": pending_id, "cmd": "cost", "status": "pending", "created_ms": NOW - 1000}
        ]
        done = run_apply(
            conn,
            path,
            client,
            reset_id="web1",
            seeds=["Admin=1000"],
            cutover_at_ms=CUTOVER,
            cancel_pending=True,
        )
        assert done["ok"] is True, done
        row = conn.execute(
            "SELECT status, reason FROM partner_web_commands WHERE id = ?", (pending_id,)
        ).fetchone()
        assert row["status"] == "cancelled"
        assert row["reason"] == "epoch_reset:web1"
        expired = conn.execute(
            "SELECT status, reason FROM partner_web_commands WHERE id = ?", (expired_id,)
        ).fetchone()
        assert expired["status"] == "pending"
        assert expired["reason"] is None
        assert _cost(conn, admin) == Decimal("1000")
        assert _adjust_n(conn) == 0
    finally:
        conn.close()


def test_pre_cutover_command_is_refused_and_changes_nothing(tmp_path: Path, env_chat: None) -> None:
    del env_chat
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        done = run_apply(
            conn,
            path,
            FakeFutures("1000"),
            reset_id="oldcmd",
            seeds=["Admin=1000"],
            cutover_at_ms=CUTOVER,
        )
        assert done["ok"] is True, done
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=CUTOVER - 1)
        fee_id = _record(
            conn,
            cmd="fee",
            text="p fee default 1500",
            created_ms=CUTOVER - 2,
            token=FEE_TOKEN,
        )
        conn.commit()
        before = _adjust_n(conn)
        out = _tap(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
        )
        assert out["reason"] == "stale_epoch"
        assert out["ok"] is False
        assert (
            conn.execute("SELECT status FROM partner_web_commands WHERE id = ?", (cost_id,)).fetchone()[
                "status"
            ]
            == "pending"
        )
        assert _adjust_n(conn) == before
        assert _cost(conn, admin) == Decimal("1000")

        claimed = pa.dispatch_admin_command(
            conn,
            COST_TEXT,
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 1000,
            entered_by="web",
            command_created_ms=CUTOVER - 1,
        )
        assert claimed["reason"] == "stale_epoch"
        assert _adjust_n(conn) == before

        digest = hashlib.sha256(FEE_TOKEN.encode()).hexdigest()
        fee = ps.commit_fee_change(
            conn,
            row_id=fee_id,
            token_hash=digest,
            account_value=Decimal("1000"),
            now_ms=NOW + 1000,
            mode="default",
            partner_id=None,
            new_bps=1500,
            expected_epoch_id=latest_epoch_id(conn),
        )
        assert fee["reason"] == "stale_epoch"
        assert (
            conn.execute("SELECT status FROM partner_web_commands WHERE id = ?", (fee_id,)).fetchone()[
                "status"
            ]
            == "pending"
        )
        assert command_before_cutover(conn, CUTOVER) is False
        assert command_before_cutover(conn, CUTOVER - 1) is True
    finally:
        conn.close()


def test_post_cutover_admin_flows_still_work(
    tmp_path: Path, env_chat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del env_chat
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        done = run_apply(
            conn,
            path,
            FakeFutures("1000"),
            reset_id="after",
            seeds=["Admin=1000"],
            cutover_at_ms=CUTOVER,
        )
        assert done["ok"] is True, done
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW + 1000)
        conn.commit()
        confirmed = _tap(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 2000,
        )
        assert confirmed["ok"] is True, confirmed
        assert (
            conn.execute("SELECT status FROM partner_web_commands WHERE id = ?", (cost_id,)).fetchone()[
                "status"
            ]
            == "confirmed"
        )
        assert _cost(conn, admin) == Decimal("900")

        direct = pa.handle_partner_text(
            conn,
            "p cost Admin 800 reason long enough",
            message=_owner_msg(text="p cost Admin 800 reason long enough"),
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 3000,
        )
        assert direct["ok"] is True, direct
        assert _cost(conn, admin) == Decimal("800")

        dep = pa.dispatch_admin_command(
            conn,
            "p dep Admin 100",
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1100"),
            now_ms=NOW + 4000,
            entered_by="web",
            command_created_ms=NOW + 4000,
        )
        assert dep["ok"] is True, dep
        rid = str(dep["request_id"])
        monkeypatch.setattr(
            pa,
            "_transfer_guard",
            lambda *_a, **_k: (GuardResult(status="ok", checked_at_ms=0, findings=[], warn=False), ""),
        )
        booked = _tap(
            conn,
            f"pa:dy:{rid}",
            futures=FakeValueClient(wallet="1100"),
            now_ms=NOW + 5000,
        )
        assert booked["ok"] is True, booked
        assert booked["cmd"] == "dep_confirm"
        # cost was 800; deposit 100 books cost 900
        assert _cost(conn, admin) == Decimal("900")

        made = auth.signup_email(
            conn,
            email="after@example.com",
            password="password1234",
            terms_version=auth.TERMS_VERSION,
            privacy_version=auth.PRIVACY_VERSION,
            now_ms=NOW + 6000,
        )
        assert made["ok"] is True
        approved = _tap(
            conn,
            f"pa:wa:{made['partner_id']}",
            futures=FakeValueClient(wallet="1100"),
            now_ms=NOW + 7000,
        )
        assert approved["ok"] is True, approved
        assert approved.get("approval_status") == auth.APPROVAL_APPROVED

        seen: list[str] = []

        def _paid(*_a: object, **_k: object) -> dict[str, bool]:
            seen.append("paid")
            return {"ok": True}

        monkeypatch.setattr(pa.thb, "confirm_callback", _paid)
        paid = _tap(conn, "pa:fy:fx1", futures=FakeValueClient(wallet="1100"), now_ms=NOW + 8000)
        assert paid["ok"] is True
        assert seen == ["paid"]

        conn.execute(
            """
            INSERT INTO partner_settings (key, value, updated_ms, updated_by)
            VALUES ('telegram_partner_enabled', '0', ?, 'test')
            """,
            (NOW + 9000,),
        )
        conn.commit()
        names = int(conn.execute("SELECT COUNT(*) AS n FROM partner").fetchone()["n"])
        blocked = pa.handle_partner_text(
            conn,
            "p add Extra",
            message=_owner_msg(text="p add Extra"),
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1100"),
            now_ms=NOW + 9000,
        )
        assert blocked["reason"] == "telegram_partner_off"
        assert int(conn.execute("SELECT COUNT(*) AS n FROM partner").fetchone()["n"]) == names
    finally:
        conn.close()


def test_no_epoch_command_is_unchanged(tmp_path: Path, env_chat: None) -> None:
    del env_chat
    conn, _path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        ps.apply_deposit(conn, admin, Decimal("1000"), Decimal("1000"), NOW)
        cost_id = _record(conn, cmd="cost", text=COST_TEXT, created_ms=NOW + 1000)
        conn.commit()
        assert command_before_cutover(conn, 1) is False
        out = _tap(
            conn,
            f"pa:wy:{cost_id}:{TOKEN}",
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 2000,
        )
        assert out["ok"] is True, out
        assert _cost(conn, admin) == Decimal("900")
        assert _adjust_n(conn) == 1
        stale_looking = pa.dispatch_admin_command(
            conn,
            "p cost Admin 700 reason long enough",
            send=_send_capture()[1],
            futures=FakeValueClient(wallet="1000"),
            now_ms=NOW + 3000,
            entered_by="web",
            command_created_ms=1,
        )
        assert stale_looking["ok"] is True, stale_looking
        assert _cost(conn, admin) == Decimal("700")
    finally:
        conn.close()


def _cash_kinds(conn: sqlite3.Connection) -> list[tuple[str, Decimal]]:
    return sorted((item.kind, item.amount) for item in ledger_cash(conn, BACKDATED, NOW))


def test_cash_queries_drop_archived_activity(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        book_deposit(
            conn,
            admin,
            units=Decimal("100"),
            cost=Decimal("100"),
            cash=Decimal("100"),
            total_before=Decimal("0"),
            now_ms=ms(2026, 11, 15),
            account_value=Decimal("100"),
        )
        ps._insert_event(
            conn,
            event_id=ps._new_event_id(),
            partner_id=admin,
            kind="deposit",
            account_value=Decimal("140"),
            total_units_before=Decimal("100"),
            nav_value=Decimal("1"),
            units_delta=Decimal("40"),
            cost_delta=Decimal("40"),
            cash=Decimal("40"),
            fee=Decimal("0"),
            units_after=Decimal("140"),
            cost_after=Decimal("140"),
            now_ms=ARCHIVED_DEP,
            payouts_due=Decimal("0"),
            actor="admin",
            origin="manual",
        )
        ps._insert_event(
            conn,
            event_id=ps._new_event_id(),
            partner_id=admin,
            kind="owner_deposit",
            account_value=Decimal("155"),
            total_units_before=Decimal("140"),
            nav_value=Decimal("1"),
            units_delta=Decimal("0"),
            cost_delta=Decimal("0"),
            cash=Decimal("15"),
            fee=Decimal("0"),
            units_after=Decimal("140"),
            cost_after=Decimal("140"),
            now_ms=ARCHIVED_OWNER,
            payouts_due=Decimal("0"),
            actor="admin",
            origin="manual",
        )
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state, payout_micro,
                created_at_ms, expires_at_ms, decided_at_ms, paid_at_ms, source
            ) VALUES ('pr_paid', ?, 'withdraw_profit', 'confirmed', 'paid', ?, ?, ?, ?, ?, 'admin')
            """,
            (
                admin,
                ps.usdt_to_micro(Decimal("10")),
                ARCHIVED_PAY - 1000,
                ARCHIVED_PAY,
                ARCHIVED_PAY,
                ARCHIVED_PAY,
            ),
        )
        ps._insert_event(
            conn,
            event_id=ps._new_event_id(),
            partner_id=admin,
            kind="withdraw_profit",
            account_value=Decimal("145"),
            total_units_before=Decimal("140"),
            nav_value=Decimal("1"),
            units_delta=Decimal("0"),
            cost_delta=Decimal("0"),
            cash=Decimal("-10"),
            fee=Decimal("0"),
            units_after=Decimal("140"),
            cost_after=Decimal("140"),
            now_ms=ARCHIVED_PAY,
            payouts_due=Decimal("0"),
            request_id="pr_paid",
            actor="admin",
            origin="manual",
        )
        conn.commit()
        assert _cash_kinds(conn) == [
            ("deposit", Decimal("40")),
            ("owner_deposit", Decimal("15")),
            ("payout", Decimal("10")),
        ]
        bare_dir = tmp_path / "bare"
        bare_dir.mkdir()
        bare = fresh(bare_dir)[0]
        try:
            assert "epoch" not in _csv_header(bare, tmp_path / "empty.csv")
        finally:
            bare.close()
        header_before = _csv_header(conn, tmp_path / "before.csv")
        assert "epoch" not in header_before
        done = run_apply(
            conn,
            path,
            FakeFutures("1000"),
            reset_id="floor",
            seeds=["Admin=1000"],
            cutover_at_ms=BACKDATED,
        )
        assert done["ok"] is True, done
        assert _cash_kinds(conn) == []
        header, rows = _csv_rows(conn, tmp_path / "after.csv")
        assert header[-1] == "epoch"
        assert rows
        assert {row[-1] for row in rows} == {"0", "1"}
    finally:
        conn.close()


def test_reset_on_empty_deposit_reconciles(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        done = run_apply(
            conn,
            path,
            FakeFutures("1000"),
            reset_id="empty",
            seeds=["Admin=1000"],
            cutover_at_ms=CUTOVER,
        )
        assert done["ok"] is True, done
        from jarvise_assist.partner_audit import _init_event_id

        assert _init_event_id(conn) is None
        when = NOW + HOUR
        booked = ps.apply_deposit(conn, admin, Decimal("100"), Decimal("1100"), when)
        assert booked["ok"] is True, booked
        client = FakeFutures("1100")
        client.transfers = [
            {
                "time": when,
                "income": "100",
                "asset": "USDT",
                "incomeType": "TRANSFER",
                "tranId": "dep100",
            }
        ]
        report = audit_report(conn, client, now_ms=when + 1000, days=30)
        assert report.status == "ok", report
        assert report.matched_n >= 1
        codes = {item.code for item in report.findings}
        assert "deposit_no_transfer" not in codes
        assert "transfer_in_unrecorded" not in codes
        cash = ledger_cash(conn, CUTOVER, when + 1000)
        assert any(item.kind == "deposit" and item.amount == Decimal("100") for item in cash)
    finally:
        conn.close()


def test_backup_fingerprint_sees_an_update(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        made = create_backup(path, path.parent / "backups", "upd", now_ms=NOW)
        assert made["ok"], made
        before = made["row_counts"]["partner_request"]
        conn.execute("UPDATE partner_request SET status = 'cancelled' WHERE id = 'pr_expired_close'")
        conn.commit()
        after = create_backup(path, path.parent / "again", "upd2", now_ms=NOW)
        assert after["row_counts"]["partner_request"] != before
        drifted = apply_reset(
            conn,
            reset_id="upd",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER upd 1000 RETIRE 1",
            now_ms=NOW,
            client=FakeFutures("1000"),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert drifted["reason"] == "backup_mismatch"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def _csv_header(conn: sqlite3.Connection, path: Path) -> list[str]:
    export_events_csv(conn, path)
    with path.open(encoding="utf-8", newline="") as handle:
        return next(csv.reader(handle))


def _csv_rows(conn: sqlite3.Connection, path: Path) -> tuple[list[str], list[list[str]]]:
    export_events_csv(conn, path)
    with path.open(encoding="utf-8", newline="") as handle:
        parsed = list(csv.reader(handle))
    return parsed[0], parsed[1:]
