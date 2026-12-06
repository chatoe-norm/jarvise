"""Apply, refuse, retire, and read-after-epoch behavior."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from decimal import Decimal
from pathlib import Path

from tests.partner_reset.support import (
    CUTOVER,
    NOW,
    REASON,
    FakeFutures,
    add_partner,
    book_deposit,
    four_transfers,
    fresh,
    logical_dump,
    prod_shaped,
    run_apply,
    table_digest,
)

from jarvise_assist import partner_audit, partner_rules
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_epoch import event_floor_rowid
from jarvise_assist.partner_owner_history import preview_owner_tx, validate_args
from jarvise_assist.partner_reset import apply_reset, create_backup

HOUR = 3_600_000


def _client(value: str = "1000") -> FakeFutures:
    client = FakeFutures(value)
    client.transfers = four_transfers()
    return client


def test_no_epoch_matches_pre_reset_guard(tmp_path: Path) -> None:
    conn, _path = fresh(tmp_path)
    try:
        prod_shaped(conn)
        assert event_floor_rowid(conn) == 0
        verified = ps.verify_ledger(conn)
        assert verified["ok"], verified["mismatches"]
        report = partner_audit.audit_report(conn, _client(), now_ms=NOW, days=30)
        assert report.status == "ok"
        assert len(report.findings) == 4
        assert report.pre_init_ignored_n == 0
        admin = ps.admin_partner(conn)
        assert admin is not None
        joined = partner_rules.joined_at_ms(conn, str(admin["id"]))
        assert joined == int(
            conn.execute(
                "SELECT MIN(created_at_ms) FROM partner_event WHERE partner_id = ?",
                (admin["id"],),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_seed_and_retire_clears_the_guard(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        # The suite fixture already saved KYC for non-admins. Reset must not touch those rows.
        kyc_before = table_digest(conn, "partner_kyc")
        draft_before = table_digest(conn, "partner_kyc_draft")
        web_before = _insert_web(conn, ids["zeros"][2])
        conn.commit()
        result = run_apply(
            conn,
            path,
            _client(),
            reset_id="fresh",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
        assert result["verify_ok"] is True
        toto = ps.get_partner(conn, ids["toto"])
        assert toto is not None
        assert str(toto["status"]) == "closed"
        assert int(toto["units_e8"]) == 0
        assert int(toto["cost_micro"]) == 0
        assert toto["telegram_user_id"] is None
        assert toto["invite_hash"] is None
        assert str(toto["name"]) == "ToTo-closed"
        admin = ps.get_partner(conn, ids["admin"])
        assert admin is not None and str(admin["status"]) == "active"
        assert ps.units_from_e8(int(admin["units_e8"])) == Decimal("1000")
        verified = ps.verify_ledger(conn)
        assert verified["ok"], verified["mismatches"]
        report = partner_audit.audit_report(conn, _client(), now_ms=NOW, days=30)
        assert report.findings == []
        assert report.pre_init_ignored_n == 4
        assert ps.payouts_due_total(conn) == 0
        expired = conn.execute("SELECT status FROM partner_request WHERE id = 'pr_expired_close'").fetchone()
        assert expired is not None and str(expired["status"]) == "cancelled"
        assert table_digest(conn, "partner_kyc") == kyc_before
        assert table_digest(conn, "partner_kyc_draft") == draft_before
        assert table_digest(conn, "partner_web_account") == web_before
        cash = partner_audit.ledger_cash(conn, CUTOVER, NOW)
        assert all("epoch_seed" not in item.ref for item in cash)
        retire_ids = {
            str(row["retire_event_id"])
            for row in conn.execute("SELECT retire_event_id FROM partner_epoch_partner WHERE retired = 1")
        }
        assert retire_ids
        assert all(not item.ref.endswith(tuple(retire_ids)) for item in cash)
        nav = conn.execute(
            "SELECT nav FROM partner_event WHERE rowid > ? ORDER BY rowid DESC LIMIT 1",
            (event_floor_rowid(conn) - 1,),
        ).fetchone()
        assert nav is not None and Decimal(str(nav["nav"])) == Decimal("1.00")
        log = conn.execute(
            "SELECT kind, reason FROM owner_decision_log WHERE kind = 'partner_ledger_reset'"
        ).fetchone()
        assert log is not None and len(str(log["reason"])) >= 10
    finally:
        conn.close()


def test_retire_name_collision_and_truncation(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    try:
        conn.execute(
            """
            INSERT INTO partner (
                id, name, is_admin, fee_rate_bps, units_e8, cost_micro, status,
                created_at_ms, updated_at_ms
            ) VALUES ('pt_9447212ea5a94fc1', 'ToTo', 0, 0, 100000000, 1000000, 'active', 1, 1)
            """
        )
        add_partner(conn, "ToTo-closed")
        admin = add_partner(conn, "Admin", admin=True)
        book_deposit(
            conn,
            "pt_9447212ea5a94fc1",
            units=Decimal("1"),
            cost=Decimal("1"),
            cash=Decimal("0"),
            total_before=Decimal("0"),
            now_ms=2,
            account_value=Decimal("1"),
        )
        conn.commit()
        result = run_apply(
            conn,
            path,
            _client(),
            reset_id="collide",
            seeds=[f"{admin}=1000"],
            retires=["ToTo"],
        )
        assert result["ok"], result
        renamed = ps.get_partner(conn, "pt_9447212ea5a94fc1")
        assert renamed is not None and str(renamed["name"]) == "ToTo-closed-944721"

        monkeypatch.setenv("JARVISE_PARTNER_RETIRE_NAME_MAX_LEN", "12")
        other = add_partner(conn, "LongNamePartner")
        conn.execute("UPDATE partner SET units_e8 = 100000000, cost_micro = 1000000 WHERE id = ?", (other,))
        book_deposit(
            conn,
            other,
            units=Decimal("1"),
            cost=Decimal("1"),
            cash=Decimal("0"),
            total_before=Decimal("1000"),
            now_ms=NOW + 1,
            account_value=Decimal("1001"),
        )
        conn.commit()
        later = NOW + 25 * HOUR
        truncated = run_apply(
            conn,
            path,
            _client(),
            reset_id="trunc",
            seeds=[f"{admin}=1000"],
            retires=[other],
            now_ms=later,
        )
        assert truncated["ok"], truncated
        row = ps.get_partner(conn, other)
        assert row is not None and str(row["name"]) == "LongN-closed"
        assert len(str(row["name"])) <= 12
    finally:
        conn.close()


def test_retire_refusals(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        book_deposit(
            conn,
            admin,
            units=Decimal("10"),
            cost=Decimal("10"),
            cash=Decimal("10"),
            total_before=Decimal("0"),
            now_ms=1,
            account_value=Decimal("10"),
        )
        web = add_partner(conn, "Webby")
        _insert_web(conn, web)
        closed = add_partner(conn, "Old")
        conn.execute(
            "UPDATE partner SET status = 'closed', units_e8 = 0, cost_micro = 0 WHERE id = ?", (closed,)
        )
        conn.commit()
        client = _client()
        assert (
            run_apply(conn, path, client, reset_id="a", seeds=["Admin=1000"], retires=["Admin"])["reason"]
            == "retire_admin"
        )
        assert (
            run_apply(conn, path, client, reset_id="b", seeds=["Admin=1000"], retires=[web])["reason"]
            == "retire_has_web"
        )
        plain = add_partner(conn, "Plain")
        conn.commit()
        both = run_apply(
            conn,
            path,
            client,
            reset_id="d",
            seeds=["Plain=0", "Admin=1000"],
            retires=[plain],
            allow_no_kyc=True,
        )
        assert both["reason"] == "retire_seeded"
        closed_try = run_apply(conn, path, client, reset_id="e", seeds=["Admin=1000"], retires=[closed])
        assert closed_try["reason"] == "retire_closed"
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state, payout_micro,
                created_at_ms, expires_at_ms, decided_at_ms, source
            ) VALUES ('pr_due', ?, 'close', 'confirmed', 'due', 1000000, 1, 2, 2, 'admin')
            """,
            (plain,),
        )
        conn.commit()
        assert (
            run_apply(conn, path, client, reset_id="f", seeds=["Admin=1000"], retires=[plain])["reason"]
            == "retire_payout_due"
        )
        assert run_apply(conn, path, client, reset_id="g", seeds=["Admin=1000"])["reason"] == "payouts_due"
    finally:
        conn.close()


def test_refusals_do_not_write(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        client = _client()
        assert run_apply(conn, path, client, reset_id="u", seeds=[])["reason"] == "unlisted_units"
        assert (
            run_apply(conn, path, client, reset_id="s", seeds=[f"{ids['admin']}=10"], retires=[ids["toto"]])[
                "reason"
            ]
            == "sum_mismatch"
        )
        flat = FakeFutures(
            "1000", positions=[{"positionAmt": "1", "marginAsset": "USDT", "unRealizedProfit": "0"}]
        )
        assert (
            run_apply(
                conn, path, flat, reset_id="flat", seeds=[f"{ids['admin']}=1000"], retires=[ids["toto"]]
            )["reason"]
            == "wallet_not_flat"
        )
        orders = _client()
        orders.orders = [{"orderId": 1}]
        assert (
            run_apply(
                conn, path, orders, reset_id="ord", seeds=[f"{ids['admin']}=1000"], retires=[ids["toto"]]
            )["reason"]
            == "orders_open"
        )
        blind = _client()
        blind.all_open_orders = None  # type: ignore[method-assign]
        assert (
            run_apply(
                conn, path, blind, reset_id="blind", seeds=[f"{ids['admin']}=1000"], retires=[ids["toto"]]
            )["reason"]
            == "orders_unreadable"
        )
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state,
                created_at_ms, expires_at_ms, source
            ) VALUES ('pr_live', ?, 'close', 'pending', 'none', ?, ?, 'portal')
            """,
            (ids["zeros"][3], NOW, NOW + HOUR),
        )
        conn.commit()
        assert (
            run_apply(
                conn, path, client, reset_id="pend", seeds=[f"{ids['admin']}=1000"], retires=[ids["toto"]]
            )["reason"]
            == "pending_request"
        )
        conn.execute("DELETE FROM partner_request WHERE id = 'pr_live'")
        monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")
        newbie = add_partner(conn, "Newbie")
        conn.commit()
        assert (
            run_apply(
                conn,
                path,
                client,
                reset_id="kyc",
                seeds=[f"{ids['admin']}=900", "Newbie=100"],
                retires=[ids["toto"]],
            )["reason"]
            == "kyc_required"
        )
        conn.execute("DELETE FROM partner WHERE id = ?", (newbie,))
        short = run_apply(
            conn,
            path,
            client,
            reset_id="short",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason="too short",
        )
        assert short["reason"] == "reason_too_short"
        bad_phrase = run_apply(
            conn,
            path,
            client,
            reset_id="phrase",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            confirm="RESET PARTNER LEDGER phrase 1000 RETIRE 9",
        )
        assert bad_phrase["reason"] == "bad_confirm"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
        monkeypatch.setenv("JARVISE_PARTNER_RESET_TOLERANCE_USDT", "0")
        edge = run_apply(
            conn,
            path,
            FakeFutures("1000.0000004"),
            reset_id="dust",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
        )
        assert edge["reason"] in {"value_precision", "value_mismatch", "sum_mismatch"}
    finally:
        conn.close()


def test_idempotent_rerun_leaves_logical_bytes(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        first = run_apply(
            conn,
            path,
            _client(),
            reset_id="same",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert first["ok"], first
        dumped = logical_dump(conn)
        again = run_apply(
            conn,
            path,
            _client(),
            reset_id="same",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
            backup=False,
        )
        assert again["reason"] == "already_applied"
        assert logical_dump(conn) == dumped
        conflict = run_apply(
            conn,
            path,
            _client(),
            reset_id="same",
            seeds=[f"{ids['admin']}=1000"],
            retires=["ToTo-closed"],
            cutover_at_ms=CUTOVER,
            backup=False,
        )
        assert conflict["reason"] == "reset_id_conflict"
        soon = run_apply(
            conn,
            path,
            _client(),
            reset_id="other",
            seeds=[f"{ids['admin']}=1000"],
            now_ms=NOW + HOUR,
            backup=False,
        )
        assert soon["reason"] == "reset_too_soon"
    finally:
        conn.close()


def test_failpoint_and_lock_roll_back(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        preview_units = int(ps.get_partner(conn, ids["admin"])["units_e8"])
        made = create_backup(path, path.parent / "backups", "fail", now_ms=NOW)
        assert made["ok"], made
        failed = apply_reset(
            conn,
            reset_id="fail",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER fail 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
            _fail_after="seed_events",
        )
        assert failed["reason"] == "aborted"
        assert conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0] == 0
        assert int(ps.get_partner(conn, ids["admin"])["units_e8"]) == preview_units
        holder = sqlite3.connect(path)
        holder.execute("BEGIN IMMEDIATE")
        try:
            locked = sqlite3.connect(path)
            locked.row_factory = sqlite3.Row
            locked.execute("PRAGMA busy_timeout = 200")
            outcome = apply_reset(
                locked,
                reset_id="lock",
                seeds=[f"{ids['admin']}=1000"],
                retires=[ids["toto"]],
                reason=REASON,
                confirm="RESET PARTNER LEDGER lock 1000 RETIRE 1",
                now_ms=NOW,
                client=_client(),
                backup_path=Path(str(made["path"])),
                cutover_at_ms=CUTOVER,
            )
            assert outcome["reason"] == "database_locked"
            locked.close()
        finally:
            holder.rollback()
            holder.close()
        assert conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0] == 0
    finally:
        conn.close()


def test_backup_restore_drill(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        before_units = int(ps.get_partner(conn, ids["toto"])["units_e8"])
        conn.commit()
        made = create_backup(path, path.parent / "backups", "drill", now_ms=NOW)
        assert made["ok"] and made["sha256"]
        digest = hashlib.sha256(Path(str(made["path"])).read_bytes()).hexdigest()
        assert digest == made["sha256"]
        result = apply_reset(
            conn,
            reset_id="drill",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER drill 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
        conn.close()
        os.replace(str(made["path"]), path)
        for suffix in ("-wal", "-shm"):
            extra = Path(str(path) + suffix)
            if extra.exists():
                extra.unlink()
        restored = sqlite3.connect(path)
        restored.row_factory = sqlite3.Row
        try:
            row = restored.execute(
                "SELECT units_e8, status, name FROM partner WHERE id = ?", (ids["toto"],)
            ).fetchone()
            assert row is not None
            assert int(row["units_e8"]) == before_units
            assert str(row["status"]) == "active"
            assert str(row["name"]) == "ToTo"
            assert restored.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0] == 0
        finally:
            restored.close()
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.ProgrammingError:
                pass


def test_stale_backup_and_schema(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        made = create_backup(path, path.parent / "backups", "stale", now_ms=NOW)
        assert made["ok"]
        os.utime(made["path"], (os.path.getmtime(made["path"]) - 3600, os.path.getmtime(made["path"]) - 3600))
        stale = apply_reset(
            conn,
            reset_id="stale",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER stale 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert stale["reason"] == "backup_stale"
        conn.execute(f"PRAGMA user_version = {int(conn.execute('PRAGMA user_version').fetchone()[0]) - 1}")
        mismatch = apply_reset(
            conn,
            reset_id="schema",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="x",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
        )
        assert mismatch["reason"] == "schema_mismatch"
    finally:
        conn.close()


def test_new_deposit_after_epoch_stays_reconcilable(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        result = run_apply(
            conn,
            path,
            _client(),
            reset_id="after",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
        params, err = validate_args(
            side="dep",
            tran_id="90001",
            amount="10",
            account_value="1010",
            effective_at_ms=CUTOVER - 1,
            now_ms=NOW,
        )
        assert err is None and params is not None
        old = preview_owner_tx(conn, params, now_ms=NOW)
        assert old["reason"] == "transfer_before_epoch"
        deposited = ps.apply_deposit(
            conn,
            ids["admin"],
            Decimal("10"),
            Decimal("1010"),
            NOW + 1000,
        )
        assert deposited["ok"], deposited
        client = _client("1010")
        client.transfers.append(
            {
                "time": NOW + 1000,
                "income": "10",
                "asset": "USDT",
                "incomeType": "TRANSFER",
                "tranId": "t-new",
            }
        )
        report = partner_audit.audit_report(conn, client, now_ms=NOW + 2000, days=30)
        assert report.pre_init_ignored_n == 4
        assert report.findings == []
        assert ps.verify_ledger(conn)["ok"]
    finally:
        conn.close()


def test_phrase_nav_remainder_and_cancel(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = add_partner(conn, "Admin", admin=True)
        other = add_partner(conn, "Other")
        book_deposit(
            conn,
            admin,
            units=Decimal("1"),
            cost=Decimal("1"),
            cash=Decimal("1"),
            total_before=Decimal("0"),
            now_ms=1,
            account_value=Decimal("1"),
        )
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state,
                created_at_ms, expires_at_ms, source
            ) VALUES ('pr_keep', ?, 'convert', 'pending', 'none', ?, ?, 'portal')
            """,
            (other, NOW, NOW + HOUR),
        )
        conn.commit()
        monkeypatch.setenv("JARVISE_PARTNER_RESET_NAV_SEED", "2")
        result = run_apply(
            conn,
            path,
            FakeFutures("150.5"),
            reset_id="nav",
            seeds=["Other=50.5"],
            admin_remainder=True,
            cancel_pending=True,
        )
        assert result["ok"], result
        assert result["confirm_phrase"] == "RESET PARTNER LEDGER nav 150.5 RETIRE 0"
        admin_row = ps.get_partner(conn, admin)
        other_row = ps.get_partner(conn, other)
        assert admin_row is not None and ps.units_from_e8(int(admin_row["units_e8"])) == Decimal("50")
        assert other_row is not None and ps.units_from_e8(int(other_row["units_e8"])) == Decimal("25.25")
        pending = conn.execute("SELECT status FROM partner_request WHERE id = 'pr_keep'").fetchone()
        assert pending is not None and str(pending["status"]) == "cancelled"
    finally:
        conn.close()


def _insert_web(conn, partner_id: str) -> tuple[int, str]:
    conn.execute(
        """
        INSERT INTO partner_web_account (
            partner_id, display_name, created_at_ms, updated_at_ms
        ) VALUES (?, 'Shown', 1, 1)
        """,
        (partner_id,),
    )
    conn.commit()
    return table_digest(conn, "partner_web_account")
