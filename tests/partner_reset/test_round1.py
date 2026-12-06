"""Round-1 review fixes: lock scope, refusals, floor id, and the apply clock."""

from __future__ import annotations

import logging
import sqlite3
import time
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
    prod_shaped,
    run_apply,
)
from tests.partner_reset.test_apply import _insert_web

from jarvise_assist import partner_store as ps
from jarvise_assist.partner_epoch import event_floor_rowid, join_event_floor, retire_event_ids
from jarvise_assist.partner_reset import (
    _LEDGER_COUNT_TABLES,
    apply_reset,
    create_backup,
    preview_reset,
)

HOUR = 3_600_000


def _client(value: str = "1000") -> FakeFutures:
    client = FakeFutures(value)
    client.transfers = four_transfers()
    return client


def _funded(conn: sqlite3.Connection) -> str:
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
    conn.commit()
    return admin


def _epoch(
    conn: sqlite3.Connection,
    *,
    reset_id: str,
    stored_rowid: int,
    event_id: str | None,
    restart: int,
    log_id: int,
) -> None:
    conn.execute(
        """
        INSERT INTO partner_epoch (
            reset_id, cutover_event_rowid, cutover_event_id, cutover_at_ms, applied_at_ms,
            nav_seed, account_value_micro, seed_total_units_e8, restart_join_clock,
            inputs_digest, settings_json, backup_path, backup_sha256, decision_log_id, note
        ) VALUES (?, ?, ?, 1, 1, '1', 1, 0, ?, 'digest', '{}', 'b', 's', ?, 'note')
        """,
        (reset_id, stored_rowid, event_id, restart, log_id),
    )


class _TracingFutures(FakeFutures):
    def __init__(self) -> None:
        super().__init__("1000")
        self.transfers = four_transfers()
        self.locked = False
        self.saw_lock = False
        self.events: list[tuple[str, bool]] = []

    def _note(self, name: str) -> None:
        self.events.append((name, self.locked))

    def balance_rows(self) -> list[dict[str, str]]:
        self._note("balance")
        return super().balance_rows()

    def position_rows(self) -> list[dict[str, object]]:
        self._note("positions")
        return super().position_rows()

    def all_open_orders(self) -> list[dict[str, object]]:
        self._note("orders")
        return super().all_open_orders()

    def income_rows(self, **kwargs: object) -> list[dict[str, object]]:
        self._note("income")
        return super().income_rows(**kwargs)  # type: ignore[arg-type]


def test_apply_does_not_call_the_venue_inside_the_lock(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        client = _TracingFutures()

        def trace(sql: str) -> None:
            head = sql.strip().upper()
            if head.startswith("BEGIN"):
                client.locked = True
                client.saw_lock = True
            elif head.startswith("COMMIT") or head.startswith("ROLLBACK"):
                client.locked = False

        conn.set_trace_callback(trace)
        preview = preview_reset(
            conn,
            reset_id="lockread",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            now_ms=NOW,
            client=client,
            cutover_at_ms=CUTOVER,
        )
        assert preview["ok"], preview
        income_after_preview = sum(1 for name, _locked in client.events if name == "income")
        assert income_after_preview > 0
        made = create_backup(path, path.parent / "backups", "lockread", now_ms=NOW)
        assert made["ok"], made
        result = apply_reset(
            conn,
            reset_id="lockread",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm=str(preview["confirm_phrase"]),
            now_ms=NOW,
            client=client,
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
        assert client.saw_lock
        assert not any(locked for _name, locked in client.events)
        assert sum(1 for name, _locked in client.events if name == "income") == income_after_preview
        assert any(name == "balance" for name, _locked in client.events)
        assert any(name == "orders" for name, _locked in client.events)
    finally:
        conn.close()


def test_backup_markers_ignore_web_and_kyc(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        made = create_backup(path, path.parent / "backups", "marks", now_ms=NOW)
        assert made["ok"], made
        counts = made["row_counts"]
        assert "partner" in counts
        assert len(str(counts["partner"])) == 64
        assert "owner_decision_log" not in counts
        assert "partner_web_session" not in counts
        assert "partner_web_challenge" not in counts
        assert "partner_web_commands" not in counts
        assert not any("kyc" in key for key in counts)
        assert not any("kyc" in name for name in _LEDGER_COUNT_TABLES)
        conn.execute(
            """
            INSERT INTO partner_web_session (
                id, partner_id, token_hash, expires_at_ms, created_at_ms
            ) VALUES ('sess', ?, 'hash', ?, ?)
            """,
            (ids["admin"], NOW + HOUR, NOW),
        )
        conn.commit()
        result = apply_reset(
            conn,
            reset_id="marks",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER marks 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
    finally:
        conn.close()


def test_backup_mismatch_and_corrupt(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        made = create_backup(path, path.parent / "backups", "drift", now_ms=NOW)
        assert made["ok"], made
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state,
                created_at_ms, expires_at_ms, source
            ) VALUES ('pr_after_backup', ?, 'close', 'pending', 'none', ?, ?, 'portal')
            """,
            (ids["zeros"][1], 1, 2),
        )
        conn.commit()
        drifted = apply_reset(
            conn,
            reset_id="drift",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER drift 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=Path(str(made["path"])),
            cutover_at_ms=CUTOVER,
        )
        assert drifted["reason"] == "backup_mismatch"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
        junk = path.parent / "junk.db"
        junk.write_bytes(b"this is not a sqlite database")
        corrupt = apply_reset(
            conn,
            reset_id="badfile",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            reason=REASON,
            confirm="RESET PARTNER LEDGER badfile 1000 RETIRE 1",
            now_ms=NOW,
            client=_client(),
            backup_path=junk,
            cutover_at_ms=CUTOVER,
        )
        assert corrupt["reason"] == "backup_corrupt"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_seed_resolution_refusals(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = _funded(conn)
        conn.execute(
            """
            INSERT INTO partner (
                id, name, is_admin, fee_rate_bps, units_e8, cost_micro, status,
                created_at_ms, updated_at_ms
            ) VALUES
                ('pt_annupper', 'Ann', 0, 0, 0, 0, 'active', 2, 2),
                ('pt_annlower', 'ann', 0, 0, 0, 0, 'active', 3, 3)
            """
        )
        conn.commit()
        client = _client()
        unknown = run_apply(conn, path, client, reset_id="miss", seeds=[f"{admin}=1000", "nobody=0"])
        assert unknown["reason"] == "unknown_partner"
        ambiguous = run_apply(conn, path, client, reset_id="amb", seeds=[f"{admin}=1000", "ANN=0"])
        assert ambiguous["reason"] == "ambiguous_partner"
        duplicate = run_apply(conn, path, client, reset_id="dup", seeds=[f"{admin}=400", f"{admin}=600"])
        assert duplicate["reason"] == "duplicate_seed"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_not_approved(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = _funded(conn)
        pending = add_partner(conn, "Pending")
        _insert_web(conn, pending)
        conn.execute(
            "UPDATE partner_web_account SET approval_status = 'pending' WHERE partner_id = ?",
            (pending,),
        )
        conn.commit()
        refused = run_apply(
            conn,
            path,
            _client(),
            reset_id="approve",
            seeds=[f"{admin}=900", f"{pending}=100"],
        )
        assert refused["reason"] == "not_approved"
        assert refused["partner_id"] == pending
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_carry_outstanding(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = _funded(conn)
        holder = add_partner(conn, "Holder")
        conn.execute(
            """
            INSERT INTO partner_request (
                id, partner_id, kind, status, payout_state, payout_micro,
                created_at_ms, expires_at_ms, decided_at_ms, paid_at_ms, source
            ) VALUES (
                'pr_paid_fx', ?, 'withdraw_profit', 'confirmed', 'paid', 1000000,
                1, 2, 2, 2, 'admin'
            )
            """,
            (holder,),
        )
        conn.execute(
            """
            INSERT INTO partner_payout_fx (
                id, request_id, partner_id, version, usdt_payout_micro, carry_in_micro,
                chain_fee_micro, usdt_sold_micro, usdt_leftover_micro, rate_e4, gross_satang,
                trade_fee_satang, thb_wd_fee_satang, bank_fee_satang, residual_satang,
                residual_tol_satang, net_satang, ref_status, threshold_bps, entered_by, entered_at_ms
            ) VALUES (
                'px_carry', 'pr_paid_fx', ?, 1, 1000000, 0,
                0, 1000000, 0, 100000, 1000,
                0, 0, 0, 0,
                1, 1000, 'off', 100, 'owner', 2
            )
            """,
            (holder,),
        )
        conn.execute(
            """
            INSERT INTO partner_usdt_carry (
                id, partner_id, seq, kind, amount_micro, balance_after_micro,
                fx_id, reverses_id, reason, entered_by, created_at_ms
            ) VALUES ('pc_carry', ?, 1, 'leftover', 1000, 1000, 'px_carry', NULL, NULL, 'owner', 3)
            """,
            (holder,),
        )
        conn.commit()
        carried = run_apply(
            conn,
            path,
            _client(),
            reset_id="carry",
            seeds=[f"{admin}=1000"],
        )
        assert carried["reason"] == "carry_outstanding"
        assert carried["partner_id"] == holder
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_nav_seed_refusal_exits_before_a_write(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    try:
        admin = _funded(conn)
        monkeypatch.setenv("JARVISE_PARTNER_RESET_NAV_SEED", "0.001")
        refused = preview_reset(
            conn,
            reset_id="navbad",
            seeds=[f"{admin}=1000"],
            now_ms=NOW,
            client=_client(),
        )
        assert refused["reason"] == "bad_nav_seed"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_cutover_in_future_and_before_previous_epoch(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        future = run_apply(
            conn,
            path,
            _client(),
            reset_id="future",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            now_ms=NOW,
            cutover_at_ms=NOW + HOUR,
        )
        assert future["reason"] == "cutover_in_future"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
        first = run_apply(
            conn,
            path,
            _client(),
            reset_id="first",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            now_ms=NOW,
            cutover_at_ms=CUTOVER,
        )
        assert first["ok"], first
        earlier = run_apply(
            conn,
            path,
            _client(),
            reset_id="early",
            seeds=[f"{ids['admin']}=1000"],
            now_ms=NOW + 25 * HOUR,
            cutover_at_ms=CUTOVER - 1,
        )
        assert earlier["reason"] == "cutover_before_epoch"
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 1
    finally:
        conn.close()


def test_restart_join_clock_off_keeps_the_old_join(tmp_path: Path, monkeypatch) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        monkeypatch.setenv("JARVISE_PARTNER_RESET_RESTART_JOIN_CLOCK", "false")
        result = run_apply(
            conn,
            path,
            _client(),
            reset_id="clockoff",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert result["ok"], result
        stored = conn.execute(
            "SELECT restart_join_clock FROM partner_epoch WHERE reset_id = 'clockoff'"
        ).fetchone()
        assert stored is not None and int(stored[0]) == 0
        assert join_event_floor(conn) is None
        summary = ps.close_summary(conn, ids["admin"])
        assert summary["joined_at_ms"] == int(
            conn.execute(
                """
                SELECT MIN(created_at_ms) FROM partner_event
                WHERE partner_id = ? AND kind = 'deposit'
                """,
                (ids["admin"],),
            ).fetchone()[0]
        )
    finally:
        conn.close()


def test_close_summary_join_is_floored_and_a_second_epoch_keeps_the_retire(
    tmp_path: Path,
) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        first = run_apply(
            conn,
            path,
            _client(),
            reset_id="one",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert first["ok"], first
        floor_one = event_floor_rowid(conn)
        assert floor_one > 0
        admin_summary = ps.close_summary(conn, ids["admin"])
        assert admin_summary["joined_at_ms"] == NOW
        toto_summary = ps.close_summary(conn, ids["toto"])
        assert toto_summary["status"] == "closed"
        assert toto_summary["closed_at_ms"] == NOW
        assert toto_summary["joined_at_ms"] is None
        retire_ids = retire_event_ids(conn)
        assert retire_ids
        later = NOW + 25 * HOUR
        second = run_apply(
            conn,
            path,
            _client(),
            reset_id="two",
            seeds=[f"{ids['admin']}=1000"],
            now_ms=later,
            cutover_at_ms=CUTOVER,
        )
        assert second["ok"], second
        floor_two = event_floor_rowid(conn)
        assert floor_two > floor_one
        again = ps.close_summary(conn, ids["toto"])
        assert again["closed_at_ms"] == NOW
        assert again["status"] == "closed"
        assert retire_ids <= retire_event_ids(conn)
        assert ps.verify_ledger(conn)["ok"]
    finally:
        conn.close()


def test_floor_uses_event_id_and_falls_back_to_rowid(tmp_path: Path) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        applied = run_apply(
            conn,
            path,
            _client(),
            reset_id="floor",
            seeds=[f"{ids['admin']}=1000"],
            retires=[ids["toto"]],
            cutover_at_ms=CUTOVER,
        )
        assert applied["ok"], applied
        event_id = str(applied["cutover_event_id"])
        real = int(conn.execute("SELECT rowid FROM partner_event WHERE id = ?", (event_id,)).fetchone()[0])
        assert event_floor_rowid(conn) == real
        assert real != 1
        log_id = int(conn.execute("SELECT MAX(id) FROM owner_decision_log").fetchone()[0])
        _epoch(conn, reset_id="stale", stored_rowid=1, event_id=event_id, restart=1, log_id=log_id)
        assert event_floor_rowid(conn) == real
        assert join_event_floor(conn) == real
        _epoch(conn, reset_id="null-id", stored_rowid=4, event_id=None, restart=1, log_id=log_id)
        assert event_floor_rowid(conn) == 4
        assert join_event_floor(conn) == 4
        _epoch(
            conn,
            reset_id="missing-id",
            stored_rowid=6,
            event_id="evt_missing",
            restart=0,
            log_id=log_id,
        )
        assert event_floor_rowid(conn) == 6
        assert join_event_floor(conn) is None
    finally:
        conn.close()


def test_floor_without_the_event_id_column_uses_the_stored_rowid() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            """
            CREATE TABLE partner_epoch (
                epoch_id INTEGER PRIMARY KEY,
                cutover_event_rowid INTEGER NOT NULL,
                restart_join_clock INTEGER NOT NULL
            )
            """
        )
        conn.execute("INSERT INTO partner_epoch VALUES (1, 9, 1)")
        assert event_floor_rowid(conn) == 9
        assert join_event_floor(conn) == 9
        conn.execute("INSERT INTO partner_epoch VALUES (2, 4, 0)")
        assert event_floor_rowid(conn) == 4
        assert join_event_floor(conn) is None
    finally:
        conn.close()


def test_aborted_log_names_the_exception_class_only(tmp_path: Path, monkeypatch, caplog) -> None:
    conn, path = fresh(tmp_path)
    try:
        ids = prod_shaped(conn)
        conn.commit()
        made = create_backup(path, path.parent / "backups", "boom", now_ms=NOW)
        assert made["ok"], made

        def boom(*_args: object, **_kwargs: object) -> dict[str, object]:
            raise RuntimeError("super-secret-token")

        monkeypatch.setattr("jarvise_assist.partner_reset._write_reset", boom)
        with caplog.at_level(logging.WARNING):
            result = apply_reset(
                conn,
                reset_id="boom",
                seeds=[f"{ids['admin']}=1000"],
                retires=[ids["toto"]],
                reason=REASON,
                confirm="RESET PARTNER LEDGER boom 1000 RETIRE 1",
                now_ms=NOW,
                client=_client(),
                backup_path=Path(str(made["path"])),
                cutover_at_ms=CUTOVER,
            )
        assert result["reason"] == "aborted"
        assert "RuntimeError" in caplog.text
        assert "super-secret-token" not in caplog.text
        assert int(conn.execute("SELECT COUNT(*) FROM partner_epoch").fetchone()[0]) == 0
    finally:
        conn.close()


def test_cli_prints_nav_and_stamps_apply_after_the_backup(tmp_path: Path, monkeypatch) -> None:
    import json

    from typer.testing import CliRunner

    from jarvise.cli import app

    conn, path = fresh(tmp_path)
    ids = prod_shaped(conn)
    conn.close()
    client = _client()
    monkeypatch.setattr("jarvise_assist.futures.build_futures_client", lambda **_kwargs: client)
    start = time.time()
    ticks: list[float] = []

    def clock() -> float:
        value = start + 5 * len(ticks)
        ticks.append(value)
        return value

    monkeypatch.setattr(time, "time", clock)
    runner = CliRunner()
    args = [
        "assist",
        "partner-reset",
        "--db",
        str(path),
        "--reset-id",
        "clock",
        "--seed",
        f"{ids['admin']}=1000",
        "--retire",
        ids["toto"],
    ]
    text = runner.invoke(app, args)
    assert text.exit_code == 0, text.output
    lines = text.stdout.splitlines()
    assert lines[0] == "RESET PARTNER LEDGER clock 1000 RETIRE 1"
    assert lines[1] == "nav_seed=1.00"
    assert lines[2] == f"retire {ids['toto']} ToTo ToTo-closed"
    monkeypatch.setenv("JARVISE_PARTNER_RESET_NAV_SEED", "999")
    bad = runner.invoke(app, [*args, "--json"])
    assert bad.exit_code == 2, bad.output
    assert json.loads(bad.stdout)["reason"] == "bad_nav_seed"
    monkeypatch.delenv("JARVISE_PARTNER_RESET_NAV_SEED", raising=False)
    applied = runner.invoke(
        app,
        [
            *args,
            "--apply",
            "--confirm",
            lines[0],
            "--reason",
            REASON,
            "--json",
        ],
    )
    assert applied.exit_code == 0, applied.output
    payload = json.loads(applied.stdout)
    stamp = int(Path(str(payload["backup_path"])).stem.rsplit("-", 1)[-1])
    opened = sqlite3.connect(path)
    try:
        row = opened.execute("SELECT applied_at_ms FROM partner_epoch WHERE reset_id = 'clock'").fetchone()
    finally:
        opened.close()
    assert row is not None
    assert int(row[0]) > stamp
