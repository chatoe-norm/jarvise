"""B2: block cv/wd/close and portal while transfers are unrecorded."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist import partner_admin as pa
from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_store as ps
from jarvise_assist import partner_unrecorded as pu
from jarvise_assist.partner_audit import (
    Finding,
    GuardResult,
    Transfer,
    load_state,
    run_partner_audit_job,
    save_state,
)
from jarvise_assist.partner_value import AccountValue
from jarvise_ingest.db import open_db

D = Decimal
NOW = 1_700_000_000_000
ADMIN = "42"
HOUR = 3_600_000


class FakeClient:
    def __init__(self, transfers: list[Transfer] | None = None, *, wallet: str = "1000") -> None:
        self.transfers = list(transfers or [])
        self.wallet = wallet
        self.fail = False

    def income_rows(self, **kwargs: Any) -> list[dict[str, Any]]:
        if self.fail:
            raise ConnectionError("boom")
        out: list[dict[str, Any]] = []
        for t in self.transfers:
            if t.income_type != kwargs["income_type"]:
                continue
            if not (kwargs["start_ms"] <= t.time_ms <= kwargs["end_ms"]):
                continue
            out.append(
                {
                    "time": t.time_ms,
                    "income": str(t.amount),
                    "asset": t.asset,
                    "incomeType": t.income_type,
                    "tranId": t.tran_id,
                }
            )
        return out

    def balance_rows(self) -> list[dict[str, Any]]:
        return [{"asset": "USDT", "balance": self.wallet}]

    def position_rows(self) -> list[dict[str, Any]]:
        return []

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected method {name}")


def _xfer(*, time_ms: int, amount: str, tran_id: str) -> Transfer:
    return Transfer(
        time_ms=time_ms,
        amount=D(amount),
        asset="USDT",
        income_type="TRANSFER",
        tran_id=tran_id,
    )


@pytest.fixture
def env_chat(monkeypatch: Any) -> None:
    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)


@pytest.fixture(autouse=True)
def _reset_portal_caches() -> None:
    portal.reset_value_cache()
    portal.reset_guard_cache()


def _seed(conn: Any, *, now_ms: int = NOW - 10 * HOUR) -> tuple[str, str]:
    admin = ps.create_partner(conn, name="admin", is_admin=True, now_ms=now_ms)["partner_id"]
    bob = ps.create_partner(conn, name="Bob", now_ms=now_ms + 1)["partner_id"]
    assert ps.apply_deposit(conn, admin, D("800"), D("800"), now_ms)["ok"]
    assert ps.apply_deposit(conn, bob, D("200"), D("1000"), now_ms + 2)["ok"]
    return str(admin), str(bob)


def _owner_cb(data: str, mid: int = 1) -> dict[str, Any]:
    return {
        "id": "cb1",
        "from": {"id": ADMIN},
        "message": {
            "message_id": mid,
            "chat": {"id": ADMIN, "type": "private"},
            "text": "คำขอ",
        },
        "data": data,
    }


def test_load_state_accepts_old_without_open_unrecorded(tmp_path: Path) -> None:
    path = tmp_path / "partner_audit_state.json"
    path.write_text(json.dumps({"v": 1, "alerted": {"x": 1}, "fail_alerted": False}), encoding="utf-8")
    state = load_state(path)
    assert state["open_unrecorded"] == []
    assert state["alerted"] == {"x": 1}


def test_audit_job_writes_and_clears_open_unrecorded(tmp_path: Path) -> None:
    db = tmp_path / "job.db"
    conn = open_db(db)
    _seed(conn)
    state_path = tmp_path / "partner_audit_state.json"
    t0 = NOW - HOUR  # after ledger start; within report window
    client = FakeClient([_xfer(time_ms=t0, amount="50", tran_id="u1")], wallet="1050")
    sent: list[str] = []

    def send(text: str, **_k: Any) -> int:
        sent.append(text)
        return 1

    out = run_partner_audit_job(conn, client=client, now_ms=NOW, send=send, state_path=state_path)
    assert out["ok"] is True
    state = load_state(state_path)
    assert "bx:TRANSFER:u1" in state["open_unrecorded"]

    # Cleared when resolved (no unmatched transfer)
    client2 = FakeClient(wallet="1000")
    out2 = run_partner_audit_job(conn, client=client2, now_ms=NOW + 1, send=send, state_path=state_path)
    assert out2["ok"] is True
    state2 = load_state(state_path)
    assert state2["open_unrecorded"] == []
    conn.close()


def test_cv_wd_close_blocked_no_force(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    conn = open_db(tmp_path / "block.db")
    _admin, bob = _seed(conn)

    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:z1",
        time_ms=NOW - HOUR,
        amount=D("10"),
        partner_name=None,
        detail="",
        alertable=True,
    )

    def _fake_guard(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[finding],
                warn=True,
                error=None,
            ),
            "guard text",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_guard)
    monkeypatch.setattr(
        pa,
        "_read_v",
        lambda *_a, **_k: AccountValue(
            value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW
        ),
    )

    answers: list[str | None] = []
    sent: list[dict[str, Any]] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(text: str, **kwargs: Any) -> None:
        sent.append({"text": text, **kwargs})

    def edit(_mid: int, text: str, **kwargs: Any) -> bool:
        sent.append({"text": text, **kwargs})
        return True

    for kind in ("convert", "withdraw_profit", "close"):
        created = ps.create_request(conn, bob, kind, NOW, source="admin")
        assert created["ok"], (kind, created)
        rid = str(created["request_id"])
        out = pa.handle_partner_callback(
            conn,
            f"pa:ry:{rid}",
            callback=_owner_cb(f"pa:ry:{rid}"),
            send=send,
            answer=answer,
            edit=edit,
            now_ms=NOW,
        )
        assert out["reason"] == "unrecorded_transfer", kind
        assert answers and "p owner" in (answers[-1] or "")
        markup = sent[-1].get("reply_markup") or {}
        flat = [b.get("callback_data") for row in markup.get("inline_keyboard") or [] for b in row]
        assert not any(str(c).startswith("pa:rf:") for c in flat), kind
        # forged force still refused
        out2 = pa.handle_partner_callback(
            conn,
            f"pa:rf:{rid}:{NOW // 1000}",
            callback=_owner_cb(f"pa:rf:{rid}:{NOW // 1000}"),
            send=send,
            answer=answer,
            edit=edit,
            now_ms=NOW,
        )
        assert out2["reason"] == "unrecorded_transfer", kind
        assert (
            conn.execute("SELECT status FROM partner_request WHERE id = ?", (rid,)).fetchone()["status"]
            == "pending"
        )
        assert ps.reject_request(conn, rid, NOW + 1)["ok"]

    # out direction (pending=false alertable)
    finding_out = Finding(
        code="transfer_out_unrecorded",
        fingerprint="bx:TRANSFER:z2",
        time_ms=NOW - HOUR,
        amount=D("10"),
        partner_name=None,
        detail="",
        alertable=False,
    )

    def _fake_out(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[finding_out], warn=True),
            "out",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_out)
    wd = ps.create_request(conn, bob, "convert", NOW + 2, source="admin")
    assert wd["ok"], wd
    out3 = pa.handle_partner_callback(
        conn,
        f"pa:ry:{wd['request_id']}",
        callback=_owner_cb(f"pa:ry:{wd['request_id']}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW + 2,
    )
    assert out3["reason"] == "unrecorded_transfer"

    # fetch failure
    def _fake_fail(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(status="read_failed", checked_at_ms=int(now_ms), findings=[], warn=True, error="x"),
            "fail",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_fail)
    assert ps.reject_request(conn, str(wd["request_id"]), NOW + 3)["ok"]
    cl = ps.create_request(conn, bob, "close", NOW + 4, source="admin")
    assert cl["ok"], cl
    out4 = pa.handle_partner_callback(
        conn,
        f"pa:ry:{cl['request_id']}",
        callback=_owner_cb(f"pa:ry:{cl['request_id']}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW + 4,
    )
    assert out4["reason"] == "unrecorded_transfer"
    conn.close()


def test_cv_near_amount_warn_force_no_guard_text_to_partner(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    """Non-unrecorded warn+force on convert must remain; partner notify has no guard text."""
    conn = open_db(tmp_path / "force_ok.db")
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("501", bob))
    conn.commit()
    # Bob 200/1000 units at V=1200 → profit; convert should succeed after force.
    created = ps.create_request(conn, bob, "convert", NOW, source="admin")
    assert created["ok"]
    rid = str(created["request_id"])

    finding = Finding(
        code="near_amount",
        fingerprint=f"near:x:rq:{rid}",
        time_ms=NOW - HOUR,
        amount=D("1"),
        partner_name=None,
        detail="",
        alertable=False,
    )

    def _fake_guard(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[finding], warn=True),
            "⚠️ ตรวจยอดโอนก่อนยืนยัน\nnear",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_guard)
    monkeypatch.setattr(
        pa,
        "_read_v",
        lambda *_a, **_k: AccountValue(
            value=D("1200"), wallet=D("1200"), unrealized=D("0"), open_positions=0, read_at_ms=NOW
        ),
    )

    answers: list[str | None] = []
    sent: list[dict[str, Any]] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(text: str, **kwargs: Any) -> None:
        sent.append({"text": text, **kwargs})

    def edit(_mid: int, text: str, **kwargs: Any) -> bool:
        sent.append({"text": text, **kwargs})
        return True

    out = pa.handle_partner_callback(
        conn,
        f"pa:ry:{rid}",
        callback=_owner_cb(f"pa:ry:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW,
    )
    assert out["reason"] == "guard_warn"
    markup = sent[-1].get("reply_markup") or {}
    flat = [b.get("callback_data") for row in markup.get("inline_keyboard") or [] for b in row]
    force_cbs = [c for c in flat if str(c).startswith("pa:rf:")]
    assert force_cbs
    stamp = str(force_cbs[0]).rsplit(":", 1)[-1]
    sent.clear()
    out2 = pa.handle_partner_callback(
        conn,
        f"pa:rf:{rid}:{stamp}",
        callback=_owner_cb(f"pa:rf:{rid}:{stamp}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW + 1000,
    )
    assert out2.get("ok") is True
    partner_msgs = [s["text"] for s in sent if s.get("chat_id") == "501"]
    assert partner_msgs
    assert all("ตรวจยอดโอน" not in t for t in partner_msgs)
    conn.close()


def _dep_cb_helpers() -> tuple[list[str | None], list[dict[str, Any]], Any, Any, Any]:
    answers: list[str | None] = []
    sent: list[dict[str, Any]] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(text: str, **kwargs: Any) -> None:
        sent.append({"text": text, **kwargs})

    def edit(_mid: int, text: str, **kwargs: Any) -> bool:
        sent.append({"text": text, **kwargs})
        return True

    return answers, sent, answer, send, edit


def _assert_no_force_button(sent: list[dict[str, Any]]) -> None:
    for entry in sent:
        markup = entry.get("reply_markup") or {}
        flat = [b.get("callback_data") for row in markup.get("inline_keyboard") or [] for b in row]
        assert not any(str(c).startswith("pa:df:") for c in flat)


def test_deposit_confirm_matching_inflow_books(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    """Happy path: only this partner's matching inbound → pa:dy: confirms, no force."""
    db = tmp_path / "dep_ok.db"
    conn = open_db(db)
    # Init-only ledger (skip historical partner deposits) so the only cash flow
    # under guard is this pending request — mirrors test_cb_pa_dy_matching_inflow.
    admin = ps.create_partner(conn, name="admin", is_admin=True, now_ms=NOW)
    assert ps.apply_deposit(conn, admin["partner_id"], D("1000"), D("1000"), NOW)["ok"]
    bob = ps.create_partner(conn, name="Bob", now_ms=NOW + 1)
    created = ps.create_request(conn, bob["partner_id"], "deposit", NOW + 2, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])
    t_xfer = NOW + 3
    client = FakeClient([_xfer(time_ms=t_xfer, amount="100", tran_id="dep_match")], wallet="1100")
    monkeypatch.setattr(
        pa,
        "_read_v",
        lambda *_a, **_k: AccountValue(
            value=D("1100"),
            wallet=D("1100"),
            unrealized=D("0"),
            open_positions=0,
            read_at_ms=t_xfer + 30_000,
        ),
    )
    _answers, sent, answer, send, edit = _dep_cb_helpers()
    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        futures=client,
        now_ms=t_xfer + 30_000,
    )
    assert out.get("ok") is True
    assert out.get("cmd") == "dep_confirm"
    assert str(ps.get_request(conn, rid)["status"]) == "confirmed"
    _assert_no_force_button(sent)
    conn.close()


def test_deposit_confirm_other_unrecorded_blocks_force(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    """Partner 100 pairs; leftover owner 588 blocks pa:dy: and forged pa:df:."""
    conn = open_db(tmp_path / "dep_other.db")
    _admin, bob = _seed(conn)
    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])
    t_xfer = NOW - 60_000
    client = FakeClient(
        [
            _xfer(time_ms=t_xfer, amount="100", tran_id="partner100"),
            _xfer(time_ms=t_xfer - 1000, amount="588", tran_id="owner588"),
        ],
        wallet="1688",
    )
    _answers, sent, answer, send, edit = _dep_cb_helpers()
    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        futures=client,
        now_ms=NOW,
    )
    assert out == {"ok": False, "reason": "unrecorded_transfer"}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    _assert_no_force_button(sent)
    assert any(pa._UNRECORDED_MSG in (a or "") for a in _answers)

    sent.clear()
    _answers.clear()
    stamp = NOW // 1000
    out_f = pa.handle_partner_callback(
        conn,
        f"pa:df:{rid}:{stamp}",
        callback=_owner_cb(f"pa:df:{rid}:{stamp}"),
        send=send,
        answer=answer,
        edit=edit,
        futures=client,
        now_ms=NOW + 1000,
    )
    assert out_f == {"ok": False, "reason": "unrecorded_transfer"}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    _assert_no_force_button(sent)
    conn.close()


def test_deposit_confirm_two_same_amount_blocks(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    """Two same-amount unrecorded inbounds: leftover stays unrecorded → block."""
    conn = open_db(tmp_path / "dep_dup.db")
    _admin, bob = _seed(conn)
    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])
    t_xfer = NOW - 60_000
    client = FakeClient(
        [
            _xfer(time_ms=t_xfer, amount="100", tran_id="a100"),
            _xfer(time_ms=t_xfer - 5000, amount="100", tran_id="b100"),
        ],
        wallet="1200",
    )
    _answers, sent, answer, send, edit = _dep_cb_helpers()
    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        futures=client,
        now_ms=NOW,
    )
    assert out == {"ok": False, "reason": "unrecorded_transfer"}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    _assert_no_force_button(sent)
    conn.close()


@pytest.mark.parametrize(
    ("code", "reason"),
    (
        ("this_deposit_not_seen", "deposit_not_matched"),
        ("this_deposit_amount_diff", "deposit_not_matched"),
    ),
)
def test_deposit_confirm_this_deposit_hard_block(
    tmp_path: Path, env_chat: None, monkeypatch: Any, code: str, reason: str
) -> None:
    conn = open_db(tmp_path / f"dep_{code}.db")
    _admin, bob = _seed(conn)
    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])
    finding = Finding(
        code=code,
        fingerprint=f"dep:{rid}",
        time_ms=NOW - HOUR,
        amount=D("100"),
        partner_name="Bob",
        detail="",
        alertable=True,
    )

    def _fake_guard(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[finding], warn=True),
            "dep guard",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_guard)
    _answers, sent, answer, send, edit = _dep_cb_helpers()
    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW,
    )
    assert out == {"ok": False, "reason": reason}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    _assert_no_force_button(sent)
    assert any(pa._DEPOSIT_BLOCK_MSG in (a or "") for a in _answers)

    sent.clear()
    stamp = NOW // 1000
    out_f = pa.handle_partner_callback(
        conn,
        f"pa:df:{rid}:{stamp}",
        callback=_owner_cb(f"pa:df:{rid}:{stamp}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW + 1000,
    )
    assert out_f == {"ok": False, "reason": reason}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    conn.close()


def test_deposit_confirm_guard_status_not_ok_blocks(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    conn = open_db(tmp_path / "dep_fail.db")
    _admin, bob = _seed(conn)
    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])

    def _fake_guard(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(
                status="read_failed",
                checked_at_ms=int(now_ms),
                findings=[],
                warn=True,
                error="xfer",
            ),
            "fetch failed",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake_guard)
    _answers, sent, answer, send, edit = _dep_cb_helpers()
    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW,
    )
    assert out == {"ok": False, "reason": "unrecorded_transfer"}
    assert str(ps.get_request(conn, rid)["status"]) == "pending"
    _assert_no_force_button(sent)
    assert any(pa._UNRECORDED_MSG in (a or "") for a in _answers)
    conn.close()


def test_portal_deposit_still_works_while_unrecorded(
    tmp_path: Path, monkeypatch: Any, env_chat: None
) -> None:
    """While unrecorded: partner can still open แจ้งฝาก / ฝาก N; cv stays locked."""
    db = tmp_path / "portal_dep.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    save_state(
        Path(str(db)).with_name("partner_audit_state.json"),
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": ["bx:TRANSFER:open1"],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    text, markup = portal._build_card(conn, row, av, now_ms=NOW, futures=None)
    flat_text = [b.get("text") for row_b in (markup or {}).get("inline_keyboard") or [] for b in row_b]
    assert any("แจ้งฝาก" in str(t) for t in flat_text)

    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(*_a: Any, **_k: Any) -> None:
        return None

    def edit(*_a: Any, **_k: Any) -> bool:
        return True

    out_cv = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=edit,
        send=send,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=None,
        now_ms=NOW,
    )
    assert out_cv["reason"] == "unrecorded_transfer"

    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="portal")
    assert created["ok"] is True
    assert str(created.get("request_id") or "").startswith("pr_")
    # Portal tip path still opens while locked.
    tip = portal.handle_portal_callback(
        conn,
        "pp:dep",
        callback={
            "id": "cdep",
            "data": "pp:dep",
            "from": {"id": 99},
            "message": {"message_id": 2, "chat": {"id": 99, "type": "private"}, "text": "x"},
        },
        send=send,
        answer=answer,
        edit=edit,
        futures=None,
        now_ms=NOW + 1,
    )
    assert tip.get("ok") is True
    assert tip.get("cmd") == "dep_help"
    conn.close()


def test_portal_card_and_create_request_blocked(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "portal.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    state_path = Path(str(db)).with_name("partner_audit_state.json")
    save_state(
        state_path,
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": ["bx:TRANSFER:open1"],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )

    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    text, markup = portal._build_card(conn, row, av, now_ms=NOW, futures=None)
    assert "กำลังตรวจยอด" in text
    assert "ยอดสุทธิ" not in text
    # net / % must be hidden (no tautology)
    assert "%" not in text
    assert "207.50" not in text
    assert "+108" not in text
    flat = [b.get("text") for row_b in (markup or {}).get("inline_keyboard") or [] for b in row_b]
    assert any("กำลังตรวจยอด" in str(t) for t in flat)

    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(*_a: Any, **_k: Any) -> None:
        return None

    def edit(*_a: Any, **_k: Any) -> bool:
        return True

    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=edit,
        send=send,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=None,
        now_ms=NOW,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute(
            "SELECT COUNT(*) AS n FROM partner_request WHERE kind = 'convert' AND status = 'pending'"
        ).fetchone()["n"]
        == 0
    )

    # Guard fetch error / read_failed must fail closed — never show net/%
    portal.reset_guard_cache()
    save_state(
        state_path,
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": [],
            "last_ok_ms": None,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )

    def boom(*_a: Any, **_k: Any) -> GuardResult:
        raise RuntimeError("nope")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", boom)
    text2, markup2 = portal._build_card(conn, row, av, now_ms=NOW + 1, futures=FakeClient())
    assert "กำลังตรวจยอด" in text2
    assert "ยอดสุทธิ" not in text2
    assert "207.50" not in text2
    assert "%" not in text2
    flat2 = [b.get("text") for row_b in (markup2 or {}).get("inline_keyboard") or [] for b in row_b]
    assert any("กำลังตรวจยอด" in str(t) for t in flat2)

    out_fail = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=edit,
        send=send,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    assert out_fail["reason"] == "unrecorded_transfer"
    conn.close()


def test_portal_read_failed_hides_net_and_refuses_convert(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex repro: read_failed must not show 207.50 / +108.02% and must refuse convert."""
    db = tmp_path / "rf.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    # Mimic ToTo-like cost so a buggy clear path would show net
    conn.execute(
        "UPDATE partner SET units_e8 = ?, cost_micro = ?, telegram_user_id = ? WHERE id = ?",
        (9_837_165_076, 99_750_000, "99", bob),
    )
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("897.03482611"),
        wallet=D("897.03482611"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )

    def _failed(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="read_failed", checked_at_ms=NOW, findings=[], warn=True, error="x")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _failed)
    text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" in text
    assert "207.50" not in text
    assert "ยอดสุทธิ" not in text
    assert "+108" not in text

    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW,
    )
    assert out["reason"] == "unrecorded_transfer"
    conn.close()


def test_portal_fresh_guard_on_request_after_cached_clear(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "cache.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    clean = FakeClient(wallet="1000")
    calls = {"n": 0}

    def _guard(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        calls["n"] += 1
        if calls["n"] == 1:
            # card display: clean
            return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)
        # create_request fresh check: new transfer appeared
        return GuardResult(
            status="ok",
            checked_at_ms=int(now_ms),
            findings=[
                Finding(
                    code="transfer_in_unrecorded",
                    fingerprint="bx:TRANSFER:new1",
                    time_ms=int(now_ms) - 1000,
                    amount=D("10"),
                    partner_name=None,
                    detail="",
                    alertable=True,
                )
            ],
            warn=True,
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)
    text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=clean)
    assert "กำลังตรวจยอด" not in text
    assert "ยอดสุทธิ" in text

    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    # Even with a cached clear display, create_request must re-check and refuse
    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=clean,
        now_ms=NOW + 1,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert calls["n"] >= 2
    conn.close()


def _assert_displays_locked_after_refuse(
    conn: Any,
    row: Any,
    *,
    monkeypatch: Any,
    av: AccountValue,
    futures: Any,
    now_ms: int,
) -> None:
    """Card, Profile, and convert preview must stay locked with no net/profit/%/fee."""
    card_text, card_markup = portal._build_card(conn, row, av, now_ms=now_ms, futures=futures)
    assert "กำลังตรวจยอด" in card_text
    assert "ยอดสุทธิ" not in card_text
    assert "206.15" not in card_text
    assert "+6.15" not in card_text
    assert "3.07" not in card_text
    assert "%" not in card_text
    flat = [b.get("text") for r in (card_markup or {}).get("inline_keyboard") or [] for b in r]
    assert any("กำลังตรวจยอด" in str(t) for t in flat)

    profile_text = _open_profile(conn, monkeypatch=monkeypatch, futures=futures, now_ms=now_ms)
    assert "กำลังตรวจยอด" in profile_text
    assert "ยอดสุทธิ" not in profile_text
    assert "กำไร" not in profile_text
    assert "206.15" not in profile_text
    assert "+6.15" not in profile_text
    assert "ทุน" in profile_text

    answers: list[str | None] = []
    edited: list[str] = []

    def answer(text: str | None = None) -> None:
        answers.append(text)

    def edit(_mid: int, text: str, **_k: Any) -> bool:
        edited.append(text)
        return True

    preview = portal._preview_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=edit,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=futures,
        now_ms=now_ms,
    )
    assert preview["reason"] == "unrecorded_transfer"
    body = " ".join(str(x) for x in answers + edited if x)
    assert "ค่าธรรมเนียม" not in body
    assert "ทุนใหม่" not in body
    assert "6.15" not in body
    assert "206.15" not in body
    assert answers and "รอแอดมิน" in (answers[0] or "")


@pytest.mark.parametrize(
    "after_mode",
    ("unrecorded", "read_failed", "exception"),
)
def test_portal_request_gate_clears_stale_clear_cache(
    tmp_path: Path, monkeypatch: Any, after_mode: str
) -> None:
    """Codex r4: convert refuse must invalidate a cached clear for card/Profile/preview.

    Cache clear → introduce unrecorded / transfer-read failure / raise → submit
    refused → immediately open card, Profile, preview: all locked, no net/profit/%/fee.
    """
    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / f"stale_clear_{after_mode}.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    # V=1061.5 → Bob net 206.15 / +6.15 / +3.07% (after fee) if a stale clear leaked
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    mode = {"v": "clear"}
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r4stale",
        time_ms=NOW - 1000,
        amount=D("123"),
        partner_name=None,
        detail="",
        alertable=True,
    )

    def _guard(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        if mode["v"] == "clear":
            return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)
        if mode["v"] == "unrecorded":
            return GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[finding],
                warn=True,
            )
        return GuardResult(
            status="read_failed",
            checked_at_ms=int(now_ms),
            findings=[],
            warn=True,
            error="xfer",
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)

    # Warm display cache to clear
    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" not in clear_text
    assert "ยอดสุทธิ" in clear_text
    assert "206.15" in clear_text
    assert "+6.15" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    # Switch to unsafe evidence, then refuse convert (fresh request gate)
    if after_mode == "exception":

        def boom_status(*_a: Any, **_k: Any) -> str:
            raise RuntimeError("fresh gate boom")

        monkeypatch.setattr(
            "jarvise_assist.partner_unrecorded.guard_unrecorded_status",
            boom_status,
        )
    else:
        mode["v"] = after_mode

    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute(
            "SELECT COUNT(*) AS n FROM partner_request WHERE kind = 'convert' AND status = 'pending'"
        ).fetchone()["n"]
        == 0
    )
    # Stale clear must be gone (None for unknown/raise; "unrecorded" when stored)
    if after_mode == "unrecorded":
        assert pu._display_cache is not None
        assert pu._display_cache[1] == "unrecorded"
    else:
        assert pu._display_cache is None

    # Exception variant keeps boom_status so card/Profile/preview also fail closed.
    _assert_displays_locked_after_refuse(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    conn.close()


@pytest.mark.parametrize("after_mode", ("unrecorded", "unknown"))
def test_portal_request_gate_key_raise_clears_stale_clear(
    tmp_path: Path, monkeypatch: Any, after_mode: str
) -> None:
    """Codex r5: key lookup raise after fresh unrecorded/unknown must not leave clear.

    Warm cached clear → fresh guard returns unrecorded|unknown → ledger_cache_key
    raises once → submit refuses → after key recovers, card/Profile/preview stay
    locked (no net/%/fee) or re-run the guard.
    """
    import sqlite3

    from jarvise_assist import partner_unrecorded as pu

    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / f"key_raise_{after_mode}.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r5key",
        time_ms=NOW - 1000,
        amount=D("123"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    mode = {"v": "clear"}

    def _guard(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        if mode["v"] == "clear":
            return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)
        if mode["v"] == "unrecorded":
            return GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[finding],
                warn=True,
            )
        return GuardResult(
            status="read_failed",
            checked_at_ms=int(now_ms),
            findings=[],
            warn=True,
            error="xfer",
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)

    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in clear_text
    assert "206.15" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    mode["v"] = after_mode
    real_key = pu.ledger_cache_key
    calls = {"n": 0}

    def flaky_key(c: Any) -> tuple[str, int, int, int]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("ledger key boom")
        return real_key(c)

    monkeypatch.setattr(
        "jarvise_assist.partner_unrecorded.ledger_cache_key",
        flaky_key,
    )

    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute(
            "SELECT COUNT(*) AS n FROM partner_request WHERE kind = 'convert' AND status = 'pending'"
        ).fetchone()["n"]
        == 0
    )
    # Mid-check key raise must have dropped the prior clear (not left it intact).
    # Portal may store "unrecorded" after the flaky first key; unknown/raise leave
    # None. Never clear.
    assert pu._display_cache is None or pu._display_cache[1] != "clear"
    assert calls["n"] >= 1

    # Key recovers; display must stay locked / re-run guard (no stale clear).
    _assert_displays_locked_after_refuse(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    conn.close()


def test_portal_display_key_raise_clears_cache(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex r5: display helper key lookup raise must clear a prior cached clear."""
    import sqlite3

    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "display_key_raise.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )

    def _clear(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear)
    text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    def boom_key(_c: Any) -> tuple[str, int, int, int]:
        raise sqlite3.OperationalError("display key boom")

    monkeypatch.setattr(
        "jarvise_assist.partner_unrecorded.ledger_cache_key",
        boom_key,
    )
    with pytest.raises(sqlite3.OperationalError, match="display key boom"):
        portal._unrecorded_status_for_card(conn, FakeClient(), now_ms=NOW + 1)
    assert pu._display_cache is None
    conn.close()


def test_live_clear_overrides_stale_state_hint(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "hint.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    save_state(
        Path(str(db)).with_name("partner_audit_state.json"),
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": ["bx:TRANSFER:stale"],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)

    def _clear(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear)
    text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" not in text
    assert "ยอดสุทธิ" in text

    # Overview also clears the warn
    ov = pa._overview_text(conn, av, now_ms=NOW, futures=FakeClient())
    assert "ยังไม่บันทึก" not in ov
    conn.close()


def test_overview_warns_unrecorded_uses_live_count(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    """4.1: overview count comes from live findings, not the state-file hint."""
    db = tmp_path / "ov.db"
    conn = open_db(db)
    _seed(conn)
    save_state(
        Path(str(db)).with_name("partner_audit_state.json"),
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": ["bx:TRANSFER:a", "bx:TRANSFER:b"],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:live1",
        time_ms=NOW - HOUR,
        amount=D("50"),
        partner_name=None,
        detail="",
        alertable=True,
    )

    def _one_live(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[finding], warn=True)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _one_live)
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    text = pa._overview_text(conn, av, now_ms=NOW, futures=FakeClient())
    assert "มีเงินโอนที่ยังไม่บันทึก 1 รายการ" in text
    assert "มีเงินโอนที่ยังไม่บันทึก 2 รายการ" not in text
    assert "ตัวเลข partner ยังไม่ถูกต้อง" in text
    assert "+10.00%" not in text
    assert "220.00" not in text

    # Stale empty hint + 1 live finding → still shows 1 (not max(0,1) from hint).
    save_state(
        Path(str(db)).with_name("partner_audit_state.json"),
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": [],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )
    text2 = pa._overview_text(conn, av, now_ms=NOW + 1, futures=FakeClient())
    assert "มีเงินโอนที่ยังไม่บันทึก 1 รายการ" in text2
    conn.close()


def test_overview_fetch_failure_unknown_not_stale_hint_count(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    """4.1: fetch failure stays unknown with count 0 — do not advertise hint."""
    db = tmp_path / "ov_hint.db"
    conn = open_db(db)
    _seed(conn)
    save_state(
        Path(str(db)).with_name("partner_audit_state.json"),
        {
            "v": 1,
            "alerted": {},
            "open_unrecorded": ["bx:TRANSFER:a", "bx:TRANSFER:b"],
            "last_ok_ms": NOW,
            "fail_since_ms": None,
            "fail_alerted": False,
        },
    )

    def _unknown(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="read_failed", checked_at_ms=NOW, findings=[], warn=True, error="x")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _unknown)
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    text = pa._overview_text(conn, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอดโอน" in text
    assert "มีเงินโอนที่ยังไม่บันทึก" not in text
    assert "+10.00%" not in text
    conn.close()


def test_overview_read_failed_hides_net_and_unknown_line(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    db = tmp_path / "ov_rf.db"
    conn = open_db(db)
    _seed(conn)
    # No state hint → live read_failed → unknown

    def _failed(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="read_failed", checked_at_ms=NOW, findings=[], warn=True, error="x")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _failed)
    av = AccountValue(value=D("1100"), wallet=D("1100"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    text = pa._overview_text(conn, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอดโอน" in text
    assert "อาจยังไม่ถูกต้อง" in text
    assert "+10.00%" not in text
    assert "220.00" not in text
    # Clear path still shows valuation
    portal.reset_guard_cache()

    def _ok(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _ok)
    clear = pa._overview_text(conn, av, now_ms=NOW + 1, futures=FakeClient())
    assert "กำลังตรวจยอดโอน" not in clear
    assert "+10.00%" in clear or "สุทธิ" in clear or "มูลค่า" in clear
    conn.close()


def test_admin_force_unknown_status_refused(tmp_path: Path, env_chat: None, monkeypatch: Any) -> None:
    """GuardResult(status=unknown, warn=True) + pa:rf: must refuse; no confirm."""
    conn = open_db(tmp_path / "force_unk.db")
    _admin, bob = _seed(conn)
    created = ps.create_request(conn, bob, "convert", NOW, source="admin")
    assert created["ok"]
    rid = str(created["request_id"])

    def _fake(conn: Any, client: Any, *, now_ms: int, req: Any) -> tuple[GuardResult, str]:
        return (
            GuardResult(status="unknown", checked_at_ms=int(now_ms), findings=[], warn=True),
            "unk",
        )

    monkeypatch.setattr(pa, "_transfer_guard", _fake)
    answers: list[str | None] = []
    sent: list[dict[str, Any]] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(text: str, **kwargs: Any) -> None:
        sent.append({"text": text, **kwargs})

    def edit(_mid: int, text: str, **kwargs: Any) -> bool:
        sent.append({"text": text, **kwargs})
        return True

    out = pa.handle_partner_callback(
        conn,
        f"pa:rf:{rid}:{NOW // 1000}",
        callback=_owner_cb(f"pa:rf:{rid}:{NOW // 1000}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute("SELECT status FROM partner_request WHERE id = ?", (rid,)).fetchone()["status"]
        == "pending"
    )
    conn.close()


def test_portal_preview_locked_shows_no_numbers(tmp_path: Path, monkeypatch: Any) -> None:
    """read_failed → convert/withdraw/close preview must not show fee/cost estimates."""
    db = tmp_path / "prev.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None

    def _failed(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="read_failed", checked_at_ms=NOW, findings=[], warn=True, error="x")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _failed)
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    _text, markup = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    flat = [b.get("callback_data") for row_b in (markup or {}).get("inline_keyboard") or [] for b in row_b]
    assert "pp:lk" in flat
    assert "pp:rq:cv" not in flat

    answers: list[str | None] = []
    edited: list[str] = []

    def answer(text: str | None = None) -> None:
        answers.append(text)

    def edit(_mid: int, text: str, **_k: Any) -> bool:
        edited.append(text)
        return True

    # cv/wd (cl may hit close_too_soon first when join is recent)
    for code in ("cv", "wd"):
        answers.clear()
        edited.clear()
        out = portal._preview_request(
            conn,
            row,
            code,
            answer=answer,
            edit=edit,
            send=lambda *_a, **_k: None,
            msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
            futures=FakeClient(),
            now_ms=NOW,
        )
        assert out["reason"] == "unrecorded_transfer", code
        body = " ".join(str(x) for x in answers + edited if x)
        assert "20.00" not in body
        assert "220.00" not in body
        assert "ค่าธรรมเนียม" not in body
        assert "ทุนใหม่" not in body
        assert answers and "รอแอดมิน" in (answers[0] or "")
    conn.close()


def _profile_callback(tg: str = "99", mid: int = 1) -> dict[str, Any]:
    return {
        "id": "cb_pf",
        "from": {"id": int(tg)},
        "message": {
            "message_id": mid,
            "chat": {"id": int(tg), "type": "private"},
            "text": "card",
        },
        "data": "pp:pf",
    }


def _open_profile(
    conn: Any,
    *,
    monkeypatch: Any,
    futures: Any = None,
    now_ms: int = NOW,
) -> str:
    edited: list[str] = []

    def edit(_mid: int, text: str, **_k: Any) -> bool:
        edited.append(text)
        return True

    monkeypatch.setattr(
        portal,
        "_read_v_cached",
        lambda *_a, **_k: AccountValue(
            value=D("1100"), wallet=D("1100"), unrealized=D("0"), open_positions=0, read_at_ms=now_ms
        ),
    )
    out = portal.handle_portal_callback(
        conn,
        "pp:pf",
        callback=_profile_callback(),
        send=lambda *_a, **_k: None,
        answer=lambda *_a, **_k: True,
        edit=edit,
        futures=futures if futures is not None else FakeClient(),
        now_ms=now_ms,
    )
    assert out.get("ok") is True
    assert out.get("cmd") == "profile"
    assert edited
    return edited[-1]


def test_portal_profile_hides_net_when_not_clear(tmp_path: Path, monkeypatch: Any) -> None:
    """pp:pf must apply the same fail-closed unrecorded gate before valuation."""
    from jarvise_assist import partner_unrecorded as pu

    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "pf_gate.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()

    def _live_status(c: Any, f: Any, *, now_ms: int) -> str:
        return pu.resolve_unrecorded_status(c, portal._resolve_client(f), now_ms=int(now_ms))

    # clear → net/profit present (baseline; V=1100 → Bob net 210 / +10)
    monkeypatch.setattr(portal, "_unrecorded_status_for_card", lambda *_a, **_k: "clear")
    clear_text = _open_profile(conn, monkeypatch=monkeypatch, now_ms=NOW)
    assert "ยอดสุทธิ" in clear_text
    assert "กำไร" in clear_text
    assert "210.00" in clear_text
    assert "+10.00" in clear_text
    assert "กำลังตรวจยอด" not in clear_text
    assert "ทุน" in clear_text

    # read_failed → unknown → no net/profit numbers
    def _failed(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="read_failed", checked_at_ms=NOW + 1, findings=[], warn=True, error="x")

    portal.reset_guard_cache()
    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _failed)
    monkeypatch.setattr(portal, "_unrecorded_status_for_card", _live_status)
    failed_text = _open_profile(conn, monkeypatch=monkeypatch, now_ms=NOW + 1)
    assert "กำลังตรวจยอด" in failed_text
    assert "ยอดสุทธิ" not in failed_text
    assert "กำไร" not in failed_text
    assert "ทุน" in failed_text
    assert "210.00" not in failed_text
    assert "+10.00" not in failed_text

    # real unrecorded finding
    portal.reset_guard_cache()
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:pf1",
        time_ms=NOW - HOUR,
        amount=D("50"),
        partner_name=None,
        detail="",
        alertable=True,
    )

    def _unrec_guard(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(
            status="ok",
            checked_at_ms=NOW + 2,
            findings=[finding],
            warn=True,
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _unrec_guard)
    monkeypatch.setattr(portal, "_unrecorded_status_for_card", _live_status)
    unrec_text = _open_profile(conn, monkeypatch=monkeypatch, now_ms=NOW + 2)
    assert "กำลังตรวจยอด" in unrec_text
    assert "ยอดสุทธิ" not in unrec_text
    assert "กำไร" not in unrec_text
    assert "ทุน" in unrec_text
    assert "210.00" not in unrec_text
    assert "+10.00" not in unrec_text

    # exception in status helper → same fail-closed
    portal.reset_guard_cache()

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("profile boom")

    monkeypatch.setattr(portal, "_unrecorded_status_for_card", boom)
    boom_text = _open_profile(conn, monkeypatch=monkeypatch, now_ms=NOW + 3)
    assert "กำลังตรวจยอด" in boom_text
    assert "ยอดสุทธิ" not in boom_text
    assert "กำไร" not in boom_text
    assert "ทุน" in boom_text
    conn.close()


def test_portal_preview_exception_refuses_no_numbers(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "preview_ex.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("preview boom")

    monkeypatch.setattr(portal, "_unrecorded_status_for_card", boom)
    answers: list[str | None] = []
    edited: list[str] = []

    def answer(text: str | None = None) -> None:
        answers.append(text)

    def edit(_mid: int, text: str, **_k: Any) -> bool:
        edited.append(text)
        return True

    out = portal._preview_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=edit,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW,
    )
    assert out["reason"] == "unrecorded_transfer"
    body = " ".join(str(x) for x in answers + edited if x)
    assert "20.00" not in body
    assert "220.00" not in body
    assert "ค่าธรรมเนียม" not in body
    assert "ทุนใหม่" not in body
    assert answers and "รอแอดมิน" in (answers[0] or "")
    conn.close()


def test_portal_card_exception_hides_net(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "card_ex.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1100"), wallet=D("1100"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)

    def boom(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("card boom")

    monkeypatch.setattr(portal, "_unrecorded_status_for_card", boom)
    text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" in text
    assert "ยอดสุทธิ" not in text
    assert "%" not in text
    conn.close()


def test_portal_request_gate_exception_refuses(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "gate_ex.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None

    def boom(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("gate boom")

    monkeypatch.setattr(portal, "_money_request_blocked", boom)
    answers: list[str | None] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=answer,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute(
            "SELECT COUNT(*) AS n FROM partner_request WHERE kind = 'convert' AND status = 'pending'"
        ).fetchone()["n"]
        == 0
    )
    conn.close()


def test_portal_cache_invalidates_on_ledger_write(tmp_path: Path, monkeypatch: Any) -> None:
    from jarvise_assist import partner_unrecorded as pu

    db = tmp_path / "cache_key.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    calls = {"n": 0}

    def _guard(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        calls["n"] += 1
        return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)
    portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert calls["n"] == 1
    # Same ledger key → cache hit
    portal._build_card(conn, row, av, now_ms=NOW + 1, futures=FakeClient())
    assert calls["n"] == 1
    # New event changes ledger key → re-query
    admin = ps.admin_partner(conn)
    assert admin is not None
    assert ps.apply_owner_deposit(
        conn,
        amount=D("10"),
        account_value=D("1010"),
        now_ms=NOW + 2,
        note="owner tx via p owner; Binance TRANSFER tranId cache1",
        event_id="pe_owner_trancache1",
    )["ok"]
    portal._build_card(conn, row, av, now_ms=NOW + 3, futures=FakeClient())
    assert calls["n"] == 2

    # Independent component: total units alone (no new event row / due change)
    key_before_units = pu.ledger_cache_key(conn)
    conn.execute(
        "UPDATE partner SET units_e8 = units_e8 + 1 WHERE id = ?",
        (bob,),
    )
    conn.commit()
    key_after_units = pu.ledger_cache_key(conn)
    assert key_after_units[0] == key_before_units[0]
    assert key_after_units[1] != key_before_units[1]  # units changed
    assert key_after_units[2] == key_before_units[2]  # due unchanged
    assert key_after_units[3] == key_before_units[3]  # latest event rowid unchanged
    portal._build_card(conn, row, av, now_ms=NOW + 4, futures=FakeClient())
    assert calls["n"] == 3

    # Independent component: payouts_due alone (no units / rowid change)
    key_before_due = pu.ledger_cache_key(conn)
    conn.execute(
        """
        INSERT INTO partner_request (
            id, partner_id, kind, status, created_at_ms, expires_at_ms,
            payout_micro, payout_state
        ) VALUES (?, ?, 'convert', 'confirmed', ?, ?, 5_000_000, 'due')
        """,
        ("pr_cache_due_only", bob, NOW + 5, NOW + 5 + HOUR),
    )
    conn.commit()
    key_after_due = pu.ledger_cache_key(conn)
    assert key_after_due[0] == key_before_due[0]
    assert key_after_due[1] == key_before_due[1]  # units unchanged
    assert key_after_due[3] == key_before_due[3]  # latest event rowid unchanged
    assert key_after_due[2] != key_before_due[2]  # due changed
    portal._build_card(conn, row, av, now_ms=NOW + 6, futures=FakeClient())
    assert calls["n"] == 4

    # Independent component: latest event rowid alone (zero unit/due change)
    key_before_ev = pu.ledger_cache_key(conn)
    admin_id = str(admin["id"])
    units_e8 = int(
        conn.execute("SELECT units_e8 FROM partner WHERE id = ?", (admin_id,)).fetchone()["units_e8"]
    )
    cost_micro = int(
        conn.execute("SELECT cost_micro FROM partner WHERE id = ?", (admin_id,)).fetchone()["cost_micro"]
    )
    total_e8 = int(conn.execute("SELECT COALESCE(SUM(units_e8), 0) AS s FROM partner").fetchone()["s"])
    due_micro = key_before_ev[2]
    conn.execute(
        """
        INSERT INTO partner_event (
            id, partner_id, kind, request_id, related_event_id,
            account_value_micro, total_units_before_e8, nav,
            units_delta_e8, cost_delta_micro, cash_micro, fee_micro,
            units_after_e8, cost_after_micro, actor, note, created_at_ms,
            effective_at_ms, origin, payouts_due_micro
        ) VALUES (
            'pe_cache_rowid_only', ?, 'owner_deposit', NULL, NULL,
            1010000000, ?, '1', 0, 0, 0, 0, ?, ?, 'admin',
            'cache rowid pin', ?, NULL, 'manual', ?
        )
        """,
        (admin_id, total_e8, units_e8, cost_micro, NOW + 7, due_micro),
    )
    conn.commit()
    key_after_ev = pu.ledger_cache_key(conn)
    assert key_after_ev[0] == key_before_ev[0]
    assert key_after_ev[1] == key_before_ev[1]
    assert key_after_ev[2] == key_before_ev[2]
    assert key_after_ev[3] != key_before_ev[3]
    portal._build_card(conn, row, av, now_ms=NOW + 8, futures=FakeClient())
    assert calls["n"] == 5

    # Independent component: db file path alone (fresh identical ledgers)
    db_x = tmp_path / "cache_key_x.db"
    db_y = tmp_path / "cache_key_y.db"
    conn_x = open_db(db_x)
    conn_y = open_db(db_y)
    _seed(conn_x)
    _seed(conn_y)
    key_x = pu.ledger_cache_key(conn_x)
    key_y = pu.ledger_cache_key(conn_y)
    assert key_x[0] != key_y[0]
    assert key_x[1:] == key_y[1:]
    conn_x.close()
    conn_y.close()
    conn.close()


def test_portal_cache_does_not_store_unknown(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "cache_unk.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(value=D("1000"), wallet=D("1000"), unrealized=D("0"), open_positions=0, read_at_ms=NOW)
    calls = {"n": 0}

    def _guard(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        calls["n"] += 1
        if calls["n"] == 1:
            return GuardResult(
                status="read_failed", checked_at_ms=int(now_ms), findings=[], warn=True, error="x"
            )
        return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)
    text1, _m1 = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" in text1
    assert calls["n"] == 1
    assert pu._display_cache is None  # unknown must not be stored
    text2, _m2 = portal._build_card(conn, row, av, now_ms=NOW + 1, futures=FakeClient())
    assert calls["n"] == 2
    assert "กำลังตรวจยอด" not in text2
    assert "ยอดสุทธิ" in text2

    # Even a poisoned unknown cache entry must not be returned (hit filter)
    key = pu.ledger_cache_key(conn)
    pu._display_cache = (key, "unknown", NOW + 2)
    calls["n"] = 0

    def _clear_only(conn: Any, client: Any, *, now_ms: int) -> GuardResult:
        calls["n"] += 1
        return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear_only)
    text3, _m3 = portal._build_card(conn, row, av, now_ms=NOW + 3, futures=FakeClient())
    assert calls["n"] == 1
    assert "กำลังตรวจยอด" not in text3
    assert "ยอดสุทธิ" in text3
    conn.close()


@pytest.mark.parametrize(
    "after_mode",
    ("unrecorded", "read_failed", "exception"),
)
def test_admin_overview_invalidates_portal_display_cache(
    tmp_path: Path, monkeypatch: Any, after_mode: str
) -> None:
    """Codex r6: admin overview fresh evidence must drop a portal cached clear.

    Warm portal clear → admin overview sees unrecorded / read_failed / raised
    guard → next portal card/Profile/preview re-runs the guard or stays locked
    (no net/%/fee).
    """
    from jarvise_assist import partner_unrecorded as pu

    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / f"r6_ov_{after_mode}.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r6ov",
        time_ms=NOW - 1000,
        amount=D("123"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    mode = {"v": "clear"}

    def _guard(conn: Any, client: Any, *, now_ms: int, **_k: Any) -> GuardResult:
        if mode["v"] == "clear":
            return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)
        if mode["v"] == "unrecorded":
            return GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[finding],
                warn=True,
            )
        return GuardResult(
            status="read_failed",
            checked_at_ms=int(now_ms),
            findings=[],
            warn=True,
            error="xfer",
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)

    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in clear_text
    assert "206.15" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    if after_mode == "exception":

        def boom_check(*_a: Any, **_k: Any) -> GuardResult:
            raise RuntimeError("overview guard boom")

        monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", boom_check)
    else:
        mode["v"] = after_mode

    # Admin overview must see the fresh evidence (and invalidate portal cache).
    if after_mode == "exception":
        with pytest.raises(RuntimeError, match="overview guard boom"):
            pa._open_unrecorded_overview(conn, FakeClient(), now_ms=NOW + 1)
    else:
        status, _n = pa._open_unrecorded_overview(conn, FakeClient(), now_ms=NOW + 1)
        if after_mode == "unrecorded":
            assert status == "unrecorded"
        else:
            assert status == "unknown"

    # Stale clear must be gone so portal display re-queries / stays locked.
    assert pu._display_cache is None or pu._display_cache[1] != "clear"
    _assert_displays_locked_after_refuse(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    conn.close()


@pytest.mark.parametrize(
    "after_mode",
    ("unrecorded", "read_failed", "exception"),
)
def test_admin_confirm_invalidates_portal_display_cache(
    tmp_path: Path, env_chat: None, monkeypatch: Any, after_mode: str
) -> None:
    """Codex r6: admin cv/wd/close refuse on unrecorded/unknown must drop portal clear."""
    from jarvise_assist import partner_unrecorded as pu

    db = tmp_path / f"r6_cf_{after_mode}.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r6cf",
        time_ms=NOW - 1000,
        amount=D("50"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    mode = {"v": "clear"}

    def _guard(conn: Any, client: Any, *, now_ms: int, **_k: Any) -> GuardResult:
        if mode["v"] == "clear":
            return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)
        if mode["v"] == "unrecorded":
            return GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[finding],
                warn=True,
            )
        return GuardResult(
            status="read_failed",
            checked_at_ms=int(now_ms),
            findings=[],
            warn=True,
            error="xfer",
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)

    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    created = ps.create_request(conn, bob, "convert", NOW, source="admin")
    assert created["ok"]
    rid = str(created["request_id"])

    if after_mode == "exception":

        def boom_guard(*_a: Any, **_k: Any) -> tuple[Any, str]:
            # Call through real path's exception handling by raising inside guard_check.
            raise RuntimeError("should use guard_check boom")

        def boom_check(*_a: Any, **_k: Any) -> GuardResult:
            raise RuntimeError("confirm guard boom")

        monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", boom_check)
    else:
        mode["v"] = after_mode

    answers: list[str | None] = []
    sent: list[dict[str, Any]] = []

    def answer(_id: str, text: str | None = None) -> None:
        answers.append(text)

    def send(text: str, **kwargs: Any) -> None:
        sent.append({"text": text, **kwargs})

    def edit(_mid: int, text: str, **kwargs: Any) -> bool:
        sent.append({"text": text, **kwargs})
        return True

    out = pa.handle_partner_callback(
        conn,
        f"pa:ry:{rid}",
        callback=_owner_cb(f"pa:ry:{rid}"),
        send=send,
        answer=answer,
        edit=edit,
        now_ms=NOW + 1,
        futures=FakeClient(),
    )
    assert out["reason"] == "unrecorded_transfer"
    assert (
        conn.execute("SELECT status FROM partner_request WHERE id = ?", (rid,)).fetchone()["status"]
        == "pending"
    )
    assert pu._display_cache is None or pu._display_cache[1] != "clear"

    # Drop the pending admin request so portal preview is not blocked as "pending".
    assert ps.reject_request(conn, rid, NOW + 1)["ok"]

    # Keep unsafe evidence for the portal follow-up (exception path already boom_check).
    if after_mode != "exception":
        mode["v"] = after_mode
    _assert_displays_locked_after_refuse(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    conn.close()


def test_portal_request_gate_raise_requires_preclear(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex r6: when guard_unrecorded_status itself raises, portal layered clears matter.

    Warm clear → gate raises → cache must be None and the next card re-queries.
    Removing the pre-clear plus except/unknown clears in ``_money_request_blocked``
    would leave a stale clear (the pure guard never touches the cache on raise).
    """
    from jarvise_assist import partner_unrecorded as pu

    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "r6_preclear.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )

    def _clear(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear)
    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    def boom_status(*_a: Any, **_k: Any) -> str:
        raise RuntimeError("gate boom before note")

    monkeypatch.setattr(
        "jarvise_assist.partner_unrecorded.guard_unrecorded_status",
        boom_status,
    )
    out = portal._submit_request(
        conn,
        row,
        "cv",
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: True,
        send=lambda *_a, **_k: None,
        msg={"message_id": 1, "chat": {"id": "99", "type": "private"}},
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "unrecorded_transfer"
    assert pu._display_cache is None

    # Card must re-query (boom still installed → fail closed / locked).
    guard_calls = {"n": 0}
    real_resolve = pu.resolve_unrecorded_status

    def counting_resolve(*a: Any, **k: Any) -> str:
        guard_calls["n"] += 1
        # Still boom via guard_unrecorded_status inside resolve — use locked path.
        try:
            return real_resolve(*a, **k)
        except RuntimeError:
            return "unknown"

    monkeypatch.setattr(
        "jarvise_assist.partner_unrecorded.resolve_unrecorded_status",
        counting_resolve,
    )
    # Drop the boom so resolve can run, but prove cache was empty so it re-queries.
    monkeypatch.setattr(
        "jarvise_assist.partner_unrecorded.guard_unrecorded_status",
        lambda *_a, **_k: "unknown",
    )
    card_text, _cm = portal._build_card(conn, row, av, now_ms=NOW + 2, futures=FakeClient())
    assert guard_calls["n"] >= 1
    assert "กำลังตรวจยอด" in card_text
    assert "206.15" not in card_text
    conn.close()


def _warm_portal_clear(
    conn: Any,
    row: Any,
    *,
    monkeypatch: Any,
    av: AccountValue,
) -> None:
    """Warm the shared display cache to clear via the portal card path."""

    def _clear(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(status="ok", checked_at_ms=NOW, findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear)
    clear_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in clear_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"


def _assert_portal_requeries_locked(
    conn: Any,
    row: Any,
    *,
    monkeypatch: Any,
    av: AccountValue,
    now_ms: int,
    guard_impl: Any,
) -> int:
    """Next card must re-query the guard and stay locked. Returns guard call count."""
    calls = {"n": 0}

    def counting_guard(*a: Any, **k: Any) -> GuardResult:
        calls["n"] += 1
        return guard_impl(*a, **k)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", counting_guard)
    # Drop any residual cache so we measure a real re-query; callers already
    # asserted admin invalidated (or TTL expired) before calling this helper.
    text, _m = portal._build_card(conn, row, av, now_ms=now_ms, futures=FakeClient())
    assert calls["n"] >= 1
    assert "กำลังตรวจยอด" in text
    assert "206.15" not in text
    return calls["n"]


def test_b1_owner_preview_invalidates_portal_clear(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex r7: B1 owner preview that finds unrecorded must drop a portal clear.

    Warm clear → preview discovers unrecorded (no ledger write) → next portal
    card re-queries and stays locked.
    """
    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "r7_b1_preview.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    finding = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r7prev",
        time_ms=NOW - 1000,
        amount=D("100"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    _warm_portal_clear(conn, row, monkeypatch=monkeypatch, av=av)

    def _unrecorded(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(
            status="ok",
            checked_at_ms=NOW + 1,
            findings=[finding],
            warn=True,
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _unrecorded)
    monkeypatch.setattr(
        pa,
        "_read_v",
        lambda *_a, **_k: AccountValue(
            value=D("1061.5"),
            wallet=D("1061.5"),
            unrealized=D("0"),
            open_positions=0,
            read_at_ms=NOW + 1,
        ),
    )
    # Focus this test on guard→cache; skip post-guard safety/history checks.
    monkeypatch.setattr(pa, "_owner_safety_refuse", lambda *_a, **_k: None)
    sent: list[dict[str, Any]] = []

    out = pa.handle_partner_text(
        conn,
        "p owner dep 100",
        message={"chat": {"id": ADMIN, "type": "private"}, "from": {"id": ADMIN}},
        send=lambda text, **kw: sent.append({"text": text, **kw}),
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out.get("ok") is True
    assert out.get("tran_id") == "r7prev"
    assert pu._display_cache is None or pu._display_cache[1] != "clear"

    n = _assert_portal_requeries_locked(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        now_ms=NOW + 2,
        guard_impl=_unrecorded,
    )
    assert n >= 1
    _assert_displays_locked_after_refuse(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        futures=FakeClient(),
        now_ms=NOW + 3,
    )
    conn.close()


def test_b1_owner_confirm_refuse_invalidates_portal_clear(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    """Codex r7: B1 confirm refused (no matching transfer) must drop a portal clear."""
    db = tmp_path / "r7_b1_confirm.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    match = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:mine",
        time_ms=NOW - 1000,
        amount=D("100"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    other = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:other",
        time_ms=NOW - 1000,
        amount=D("100"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    _warm_portal_clear(conn, row, monkeypatch=monkeypatch, av=av)

    mode = {"v": "match"}

    def _guard(*_a: Any, **_k: Any) -> GuardResult:
        findings = [match] if mode["v"] == "match" else [other]
        return GuardResult(status="ok", checked_at_ms=NOW + 1, findings=findings, warn=True)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)
    monkeypatch.setattr(
        pa,
        "_read_v",
        lambda *_a, **_k: AccountValue(
            value=D("1061.5"),
            wallet=D("1061.5"),
            unrealized=D("0"),
            open_positions=0,
            read_at_ms=NOW + 1,
        ),
    )
    monkeypatch.setattr(pa, "_owner_safety_refuse", lambda *_a, **_k: None)
    sent: list[dict[str, Any]] = []
    preview = pa.handle_partner_text(
        conn,
        "p owner dep 100",
        message={"chat": {"id": ADMIN, "type": "private"}, "from": {"id": ADMIN}},
        send=lambda text, **kw: sent.append({"text": text, **kw}),
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert preview.get("ok") is True
    cb = sent[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    # Warm clear again; confirm then sees a different tran → no_match + invalidate.
    _warm_portal_clear(conn, row, monkeypatch=monkeypatch, av=av)
    mode["v"] = "other"
    out = pa.handle_partner_callback(
        conn,
        cb,
        callback=_owner_cb(cb),
        send=lambda *_a, **_k: None,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: True,
        futures=FakeClient(),
        now_ms=NOW + 2,
    )
    assert out["reason"] == "no_match"
    assert pu._display_cache is None or pu._display_cache[1] != "clear"

    n = _assert_portal_requeries_locked(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        now_ms=NOW + 3,
        guard_impl=_guard,
    )
    assert n >= 1
    conn.close()


def test_b1_owner_preview_guard_raise_invalidates_portal_clear(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex r7: B1 preview where guard_check raises must drop a portal clear."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "r7_b1_raise.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    _warm_portal_clear(conn, row, monkeypatch=monkeypatch, av=av)

    def boom(*_a: Any, **_k: Any) -> GuardResult:
        raise RuntimeError("b1 preview guard boom")

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", boom)
    out = pa.handle_partner_text(
        conn,
        "p owner dep 100",
        message={"chat": {"id": ADMIN, "type": "private"}, "from": {"id": ADMIN}},
        send=lambda *_a, **_k: None,
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "exception"
    assert pu._display_cache is None

    def _unknown(*_a: Any, **_k: Any) -> GuardResult:
        return GuardResult(
            status="read_failed",
            checked_at_ms=NOW + 2,
            findings=[],
            warn=True,
            error="xfer",
        )

    n = _assert_portal_requeries_locked(
        conn,
        row,
        monkeypatch=monkeypatch,
        av=av,
        now_ms=NOW + 2,
        guard_impl=_unknown,
    )
    assert n >= 1
    conn.close()


def test_deposit_amount_diff_does_not_store_clear_over_unrecorded(
    tmp_path: Path, env_chat: None, monkeypatch: Any
) -> None:
    """Codex r7: deposit-context this_deposit_amount_diff must not unlock display.

    Warm a portal unrecorded lock → admin deposit confirm whose guard yields
    this_deposit_amount_diff (looks clear under old coercion) → display cache
    must not become clear; next card re-queries and stays locked.
    """
    db = tmp_path / "r7_dep_diff.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    unrecorded = Finding(
        code="transfer_in_unrecorded",
        fingerprint="bx:TRANSFER:r7orph",
        time_ms=NOW - 2000,
        amount=D("50"),
        partner_name=None,
        detail="",
        alertable=True,
    )
    amount_diff = Finding(
        code="this_deposit_amount_diff",
        fingerprint="dep:pending",
        time_ms=NOW - 1000,
        amount=D("99.50"),
        partner_name="Bob",
        detail="100 vs 99.50",
        alertable=True,
    )
    mode = {"v": "unrecorded"}

    def _guard(conn: Any, client: Any, *, now_ms: int, **_k: Any) -> GuardResult:
        if mode["v"] == "unrecorded":
            return GuardResult(
                status="ok",
                checked_at_ms=int(now_ms),
                findings=[unrecorded],
                warn=True,
            )
        # Deposit-context: amount_diff consumes the transfer; no unrecorded codes.
        # Old note_fresh_guard coercion treated this as clear and would unlock.
        return GuardResult(
            status="ok",
            checked_at_ms=int(now_ms),
            findings=[amount_diff],
            warn=True,
        )

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _guard)
    lock_text, _m = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "กำลังตรวจยอด" in lock_text
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "unrecorded"

    created = ps.create_request(conn, bob, "deposit", NOW, amount=D("100"), source="admin")
    assert created["ok"]
    rid = str(created["request_id"])
    mode["v"] = "amount_diff"

    out = pa.handle_partner_callback(
        conn,
        f"pa:dy:{rid}",
        callback=_owner_cb(f"pa:dy:{rid}"),
        send=lambda *_a, **_k: None,
        answer=lambda *_a, **_k: None,
        edit=lambda *_a, **_k: True,
        futures=FakeClient(),
        now_ms=NOW + 1,
    )
    assert out["reason"] == "deposit_not_matched"
    # Must not promote to clear (the class of bug under test).
    assert pu._display_cache is None or pu._display_cache[1] != "clear"

    mode["v"] = "unrecorded"
    calls = {"n": 0}

    def counting_guard(*a: Any, **k: Any) -> GuardResult:
        calls["n"] += 1
        return _guard(*a, **k)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", counting_guard)
    card_text, _cm = portal._build_card(conn, row, av, now_ms=NOW + 2, futures=FakeClient())
    assert calls["n"] >= 1
    assert "กำลังตรวจยอด" in card_text
    assert "206.15" not in card_text
    conn.close()


def test_display_cache_ttl_forces_requery(tmp_path: Path, monkeypatch: Any) -> None:
    """Codex r7: a cached clear older than DISPLAY_CACHE_TTL_MS must re-query."""
    monkeypatch.setenv("TELEGRAM_CHAT_ID", ADMIN)
    db = tmp_path / "r7_ttl.db"
    conn = open_db(db)
    _admin, bob = _seed(conn)
    conn.execute("UPDATE partner SET telegram_user_id = ? WHERE id = ?", ("99", bob))
    conn.commit()
    row = ps.get_partner(conn, bob)
    assert row is not None
    av = AccountValue(
        value=D("1061.5"),
        wallet=D("1061.5"),
        unrealized=D("0"),
        open_positions=0,
        read_at_ms=NOW,
    )
    calls = {"n": 0}

    def _clear(conn: Any, client: Any, *, now_ms: int, **_k: Any) -> GuardResult:
        calls["n"] += 1
        return GuardResult(status="ok", checked_at_ms=int(now_ms), findings=[], warn=False)

    monkeypatch.setattr("jarvise_assist.partner_audit.guard_check", _clear)
    text1, _m1 = portal._build_card(conn, row, av, now_ms=NOW, futures=FakeClient())
    assert "ยอดสุทธิ" in text1
    assert calls["n"] == 1
    assert pu._display_cache is not None
    assert pu._display_cache[1] == "clear"

    # Within TTL — cache hit, no re-query.
    text2, _m2 = portal._build_card(
        conn, row, av, now_ms=NOW + pu.DISPLAY_CACHE_TTL_MS - 1, futures=FakeClient()
    )
    assert "ยอดสุทธิ" in text2
    assert calls["n"] == 1

    # At/after TTL — must re-query (removing the age check leaves calls at 1).
    text3, _m3 = portal._build_card(conn, row, av, now_ms=NOW + pu.DISPLAY_CACHE_TTL_MS, futures=FakeClient())
    assert "ยอดสุทธิ" in text3
    assert calls["n"] == 2
    conn.close()
