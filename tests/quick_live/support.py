"""Shared fixtures for Quick ownership tests. No network."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from jarvise_assist.quick_live.identity import ExecIdentity
from jarvise_assist.quick_live.repo import AccountResult, AttemptSpec, set_account_label
from jarvise_ingest.db import open_db

TRADE_FP = "6f9a0b10275f4e7e1d9ba6385a734978"
READ_FP = "43cf4aea3bcb70b68e827467886886f2"
NEW_TRADE_FP = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
NEW_READ_FP = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
LIVE_MAIN_FP = "8bfe55a949bb1441a7e09959505abbbc"


class Clock:
    def __init__(self, wall: int, mono: int) -> None:
        self.wall = wall
        self.mono = mono

    def wall_ms(self) -> int:
        return self.wall

    def mono_ms(self) -> int:
        return self.mono


def connect(tmp_path: Path, name: str = "quick.db") -> sqlite3.Connection:
    return open_db(tmp_path / name)


def write_guard_heartbeat(conn: sqlite3.Connection, now_ms: int) -> None:
    """Fresh ``on`` heartbeat so a paper fill can pass the in-transaction recheck."""
    conn.execute(
        """
        INSERT INTO assist_quick_heartbeat (worker, last_ok_ms, quick_mode, guard_mode, updated_at_ms)
        VALUES ('guard', ?, 'dryrun', 'on', ?)
        ON CONFLICT(worker) DO UPDATE SET
            last_ok_ms=excluded.last_ok_ms,
            quick_mode=excluded.quick_mode,
            guard_mode=excluded.guard_mode,
            updated_at_ms=excluded.updated_at_ms
        """,
        (now_ms, now_ms),
    )
    conn.commit()


def arm(
    conn: sqlite3.Connection,
    *,
    venue: str = "live",
    label: str = "123456",
    trade_key_fp: str = TRADE_FP,
    read_key_fp: str = READ_FP,
    now_ms: int = 1_000_000,
) -> AccountResult:
    return set_account_label(
        conn,
        venue=venue,
        label=label,
        trade_key_fp=trade_key_fp,
        read_key_fp=read_key_fp,
        now_ms=now_ms,
    )


def attempt(
    *,
    attempt_id: str = "attempt-1",
    intent_id: str = "intent-1",
    leg: str = "entry",
    client_order_id: str = "cid-1",
    holder: str = "entry-1",
    epoch: int = 1,
    symbol: str = "BTCUSDT",
    venue: str = "live",
    account_fp: str,
) -> AttemptSpec:
    return AttemptSpec(
        attempt_id=attempt_id,
        intent_id=intent_id,
        venue=venue,
        account_fp=account_fp,
        symbol=symbol,
        leg=leg,
        leg_gen=0,
        position_gen=0,
        client_order_id=client_order_id,
        holder=holder,
        epoch=epoch,
    )


def identity(
    account_fp: str,
    *,
    intent_id: str = "intent-1",
    era: int = 0,
    trade_key_fp: str = TRADE_FP,
    read_key_fp: str = READ_FP,
    symbol: str = "BTCUSDT",
) -> ExecIdentity:
    return ExecIdentity(
        venue="live",
        account_fp=account_fp,
        trade_key_fp=trade_key_fp,
        read_key_fp=read_key_fp,
        trade_key_id="trade-a",
        read_key_id="read-a",
        credential_era=era,
        origin="quick",
        cfg_version=3,
        position_gen=0,
        audit_degraded=0,
        symbol=symbol,
        intent_id=intent_id,
    )
