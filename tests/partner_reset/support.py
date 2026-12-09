"""Fixtures for the partner-ledger epoch reset. No production KYC reads."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from jarvise_assist import partner_store as ps
from jarvise_assist.partner_reset import apply_reset, create_backup, preview_reset
from jarvise_ingest.db import open_db

REASON = "owner approved fresh start"
UNIT = Decimal("0.00000001")


def ms(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


NOW = ms(2026, 12, 6, 12, 0)
CUTOVER = ms(2026, 12, 6, 0, 0)
FIRST_EVENT = ms(2026, 11, 15, 8, 0)


class FakeFutures:
    """Local stand-in for the futures read client. No network."""

    def __init__(self, value: str = "1000", *, positions: list[dict[str, Any]] | None = None) -> None:
        self.value = value
        self.positions = positions or []
        self.orders: list[dict[str, Any]] = []
        self.transfers: list[dict[str, Any]] = []

    def balance_rows(self) -> list[dict[str, str]]:
        return [{"asset": "USDT", "balance": self.value}]

    def position_rows(self) -> list[dict[str, Any]]:
        return list(self.positions)

    def all_open_orders(self) -> list[dict[str, Any]]:
        return list(self.orders)

    def income_rows(
        self,
        *,
        start_ms: int,
        end_ms: int,
        income_type: str,
        limit: int,
    ) -> list[dict[str, Any]]:
        del limit
        if income_type != "TRANSFER":
            return []
        return [
            row
            for row in self.transfers
            if int(start_ms) <= int(row["time"]) <= int(end_ms) and str(row["incomeType"]) == "TRANSFER"
        ]


def fresh(tmp_path: Path) -> tuple[sqlite3.Connection, Path]:
    path = tmp_path / "ledger.db"
    return open_db(path), path


def add_partner(
    conn: sqlite3.Connection,
    name: str,
    *,
    admin: bool = False,
    now_ms: int = FIRST_EVENT,
) -> str:
    created = ps.create_partner(conn, name=name, is_admin=admin, now_ms=now_ms)
    assert created["ok"], created
    return str(created["partner_id"])


def book_deposit(
    conn: sqlite3.Connection,
    partner_id: str,
    *,
    units: Decimal,
    cost: Decimal,
    cash: Decimal,
    total_before: Decimal,
    now_ms: int,
    account_value: Decimal,
) -> None:
    ps._update_partner(conn, partner_id, units=units, cost=cost, now_ms=now_ms)
    ps._insert_event(
        conn,
        event_id=ps._new_event_id(),
        partner_id=partner_id,
        kind="deposit",
        account_value=account_value,
        total_units_before=total_before,
        nav_value=Decimal("1"),
        units_delta=units,
        cost_delta=cost,
        cash=cash,
        fee=Decimal("0"),
        units_after=units,
        cost_after=cost,
        now_ms=now_ms,
        payouts_due=Decimal("0"),
        actor="admin",
        origin="manual",
    )


def prod_shaped(conn: sqlite3.Connection) -> dict[str, Any]:
    """Admin and ToTo hold units. Five partners are at zero. One pending request is expired."""
    admin = add_partner(conn, "Admin", admin=True)
    toto = add_partner(conn, "ToTo", now_ms=FIRST_EVENT + 1)
    zeros = [
        add_partner(conn, name, now_ms=FIRST_EVENT + 2 + index)
        for index, name in enumerate(("LineA", "LineB", "Trisanu", "BaiToey", "Chanatest"))
    ]
    book_deposit(
        conn,
        admin,
        units=Decimal("657.79"),
        cost=Decimal("674.28"),
        cash=Decimal("674.28"),
        total_before=Decimal("0"),
        now_ms=FIRST_EVENT,
        account_value=Decimal("774.03"),
    )
    book_deposit(
        conn,
        toto,
        units=Decimal("98.37"),
        cost=Decimal("99.75"),
        cash=Decimal("0"),
        total_before=Decimal("657.79"),
        now_ms=FIRST_EVENT + 1,
        account_value=Decimal("774.03"),
    )
    conn.execute(
        "UPDATE partner SET telegram_user_id = ? WHERE id = ?",
        ("9001", toto),
    )
    conn.execute(
        """
        INSERT INTO partner_request (
            id, partner_id, kind, status, payout_state,
            created_at_ms, expires_at_ms, source
        ) VALUES (?, ?, 'close', 'pending', 'none', ?, ?, 'portal')
        """,
        ("pr_expired_close", zeros[0], FIRST_EVENT, FIRST_EVENT + 1),
    )
    conn.commit()
    return {"admin": admin, "toto": toto, "zeros": zeros}  # type: ignore[dict-item]


def four_transfers() -> list[dict[str, Any]]:
    return [
        _transfer(ms(2026, 11, 30, 4, 0), "-500", "t1"),
        _transfer(ms(2026, 11, 30, 5, 0), "87.9275", "t2"),
        _transfer(ms(2026, 11, 30, 6, 0), "175.67229178", "t3"),
        _transfer(ms(2026, 12, 5, 21, 20), "-400", "t4"),
    ]


def _transfer(when: int, income: str, tran_id: str) -> dict[str, Any]:
    return {
        "time": when,
        "income": income,
        "asset": "USDT",
        "incomeType": "TRANSFER",
        "tranId": tran_id,
    }


def run_apply(
    conn: sqlite3.Connection,
    db_path: Path,
    client: FakeFutures,
    *,
    reset_id: str,
    seeds: list[str],
    now_ms: int = NOW,
    retires: list[str] | None = None,
    reason: str = REASON,
    confirm: str | None = None,
    backup: bool = True,
    **kwargs: Any,
) -> dict[str, Any]:
    conn.commit()
    preview = preview_reset(
        conn,
        reset_id=reset_id,
        seeds=seeds,
        retires=retires,
        reason=reason,
        now_ms=now_ms,
        client=client,
        **kwargs,
    )
    if not preview.get("ok"):
        return preview
    backup_path: Path | None = None
    if backup:
        made = create_backup(db_path, db_path.parent / "backups", reset_id, now_ms=now_ms)
        if not made.get("ok"):
            return made
        backup_path = Path(str(made["path"]))
    phrase = confirm if confirm is not None else str(preview["confirm_phrase"])
    return apply_reset(
        conn,
        reset_id=reset_id,
        seeds=seeds,
        retires=retires,
        reason=reason,
        confirm=phrase,
        now_ms=now_ms,
        client=client,
        backup_path=backup_path,
        **kwargs,
    )


def table_digest(conn: sqlite3.Connection, table: str) -> tuple[int, str]:
    rows = conn.execute(f'SELECT * FROM "{table}" ORDER BY 1').fetchall()
    blob = repr([tuple(row) for row in rows]).encode()
    return len(rows), hashlib.sha256(blob).hexdigest()


def logical_dump(conn: sqlite3.Connection) -> str:
    return "\n".join(conn.iterdump())
