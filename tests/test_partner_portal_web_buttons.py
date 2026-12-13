"""Web card buttons keep Telegram text/action and add a stable NAV label plus lock fields."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from jarvise_assist import partner_portal as portal
from jarvise_assist import partner_rules
from jarvise_assist import partner_store as ps
from jarvise_assist.partner_value import AccountValue, AccountValueError
from jarvise_assist.pause import BANGKOK
from jarvise_ingest.db import open_db
from jarvise_web import partner_portal_api as api

D = Decimal
CV = "🔁 ทบกำไร"
WD = "💸 ถอนกำไร"
CL = "🚪 ปิดพอร์ต"
_PLAIN = {
    "🔄 ดูยอด": "pp:v",
    "💰 แจ้งฝาก": "pp:dep",
    "📊 ไม้ที่เปิดอยู่": "pp:pos",
    "👤 โปรไฟล์": "pp:pf",
    "ข้อมูลรับเงิน": "pp:kyc",
}


def _ms(y: int, m: int, d: int, hh: int = 12, mm: int = 0) -> int:
    return int(datetime(y, m, d, hh, mm, tzinfo=BANGKOK).timestamp() * 1000)


NOW = _ms(2026, 11, 17, 12, 0)
JOIN_OLD = _ms(2026, 9, 1, 12, 0)


def _av(value: str) -> AccountValue:
    amount = D(value)
    return AccountValue(
        wallet=amount,
        unrealized=D("0"),
        value=amount,
        open_positions=0,
        read_at_ms=NOW,
    )


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    portal.reset_value_cache()
    portal.reset_guard_cache()
    monkeypatch.setattr("jarvise_assist.futures.build_futures_client", lambda: None)

    def _no_fx() -> Decimal:
        raise RuntimeError("no network")

    monkeypatch.setattr("jarvise_assist.partner_fx_th._fetch_binance_th_ask", _no_fx)


def _patch_reads(monkeypatch: pytest.MonkeyPatch, av: AccountValue | AccountValueError, status: Any) -> None:
    def _cached(*_a: Any, **_k: Any) -> AccountValue | AccountValueError:
        return av

    def _unrecorded(*_a: Any, **_k: Any) -> str:
        if isinstance(status, BaseException):
            raise status
        return str(status)

    monkeypatch.setattr(portal, "_read_v_cached", _cached)
    monkeypatch.setattr(portal, "_unrecorded_status_for_card", _unrecorded)


def _flip_unrecorded(monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> dict[str, int]:
    """First call is the keyboard read inside ``_build_card``; later calls are the profile read."""
    seen = {"n": 0}

    def _status(*_a: Any, **_k: Any) -> str:
        seen["n"] += 1
        return first if seen["n"] == 1 else second

    monkeypatch.setattr(portal, "_unrecorded_status_for_card", _status)
    return seen


def _row(conn: Any, pid: str) -> Any:
    row = ps.get_partner(conn, pid)
    assert row is not None
    return row


def _approve(conn: Any, pid: str, status: str = "approved") -> None:
    conn.execute(
        """
        INSERT INTO partner_web_account (
            partner_id, display_name, approval_status, created_at_ms, updated_at_ms
        ) VALUES (?, 'Web', ?, ?, ?)
        """,
        (pid, status, NOW, NOW),
    )
    conn.commit()


def _setting(conn: Any, key: str, value: str) -> None:
    cur = conn.execute("UPDATE partner_settings SET value = ? WHERE key = ?", (value, key))
    assert cur.rowcount == 1
    conn.commit()


def _ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    *,
    wallet: str | None = "2000",
    status: Any = "clear",
    join_ms: int = JOIN_OLD,
    deposit: bool = True,
    approval: str = "approved",
) -> tuple[Any, str]:
    av: AccountValue | AccountValueError
    if wallet is None:
        av = AccountValueError("unread", "")
    else:
        av = _av(wallet)
    _patch_reads(monkeypatch, av, status)
    conn = open_db(tmp_path / f"{name}.db")
    made = ps.create_partner(conn, name=name, now_ms=join_ms)
    assert made["ok"] is True
    pid = str(made["partner_id"])
    _approve(conn, pid, approval)
    if deposit:
        booked = ps.apply_deposit(conn, pid, D("1000"), D("1000"), join_ms)
        assert booked["ok"] is True, booked
    return conn, pid


def _card(conn: Any, pid: str, *, now_ms: int = NOW) -> dict[str, Any]:
    before = conn.total_changes
    body = api._card_payload(conn, _row(conn, pid), now_ms=now_ms)
    assert conn.total_changes == before
    return body


def _nav(buttons: list[dict[str, Any]], code: str) -> dict[str, Any]:
    found = [btn for btn in buttons if btn.get("code") == code]
    assert len(found) == 1
    return found[0]


def _assert_plain(buttons: list[dict[str, Any]], *, kyc_saved: bool) -> None:
    plain = [btn for btn in buttons if "code" not in btn]
    tail = "👤 โปรไฟล์" if kyc_saved else "ข้อมูลรับเงิน"
    assert {btn["text"] for btn in plain} == {"🔄 ดูยอด", "💰 แจ้งฝาก", "📊 ไม้ที่เปิดอยู่", tail}
    for btn in plain:
        assert btn["action"] == _PLAIN[str(btn["text"])]
        assert btn["locked"] is False
        assert set(btn) == {"text", "action", "locked"}


def _assert_open(btn: dict[str, Any], code: str, display: str) -> None:
    assert btn["code"] == code
    assert btn["display_text"] == display
    assert btn["text"] == display
    assert btn["action"] == f"pp:rq:{code}"
    assert btn["locked"] is False
    assert btn["lock_code"] is None
    assert btn["lock_toast"] is None


def _assert_lock(
    btn: dict[str, Any],
    code: str,
    display: str,
    *,
    text: str,
    action: str,
    lock_code: str,
    toast: str,
) -> None:
    assert btn["code"] == code
    assert btn["display_text"] == display
    assert btn["text"] == text
    assert btn["action"] == action
    assert btn["locked"] is True
    assert btn["lock_code"] == lock_code
    assert btn["lock_toast"] == toast


def test_unlocked_active_partner_keeps_telegram_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Open")
    body = _card(conn, pid)
    buttons = body["buttons"]
    assert [btn.get("code") for btn in buttons if "code" in btn] == ["cv", "wd", "cl"]
    _assert_open(_nav(buttons, "cv"), "cv", CV)
    _assert_open(_nav(buttons, "wd"), "wd", WD)
    _assert_open(_nav(buttons, "cl"), "cl", CL)
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


@pytest.mark.parametrize(
    "status",
    ["unrecorded", "unknown", RuntimeError("down")],
    ids=["unrecorded", "unknown", "check_raises"],
)
def test_unrecorded_locks_all_three_nav_buttons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: Any
) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Lock", status=status)
    buttons = _card(conn, pid)["buttons"]
    for code, display in (("cv", CV), ("wd", WD), ("cl", CL)):
        _assert_lock(
            _nav(buttons, code),
            code,
            display,
            text="🔒 กำลังตรวจยอด",
            action="pp:lk",
            lock_code="unrecorded_transfer",
            toast="มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
        )
    assert len({_nav(buttons, code)["display_text"] for code in ("cv", "wd", "cl")}) == 3
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


def test_unknown_then_clear_keeps_rendered_unrecorded_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keyboard is built on the first read (unknown → pp:lk). The second read is
    # clear, so row locks would be no_profit/open. Button metadata must stay on pp:lk.
    conn, pid = _ready(tmp_path, monkeypatch, "FlipU", wallet="1000")
    seen = _flip_unrecorded(monkeypatch, "unknown", "clear")
    row = _row(conn, pid)
    body = _card(conn, pid)
    assert seen["n"] == 2
    assert body["profile"]["valuation_pending"] is False
    nav = portal._nav_for_rules(conn, _av("1000"))  # noqa: SLF001
    row_locks = portal._locks_for_row(conn, row, nav=nav, now_ms=NOW)  # noqa: SLF001
    assert row_locks["cv"].code == "no_profit"
    assert "cl" not in row_locks
    buttons = body["buttons"]
    for code, display in (("cv", CV), ("wd", WD), ("cl", CL)):
        _assert_lock(
            _nav(buttons, code),
            code,
            display,
            text="🔒 กำลังตรวจยอด",
            action="pp:lk",
            lock_code="unrecorded_transfer",
            toast="มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
        )
    conn.close()


def test_clear_then_unknown_uses_row_locks_for_pp_rq(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Keyboard is built while clear (pp:rq + row locks). The second read is unknown,
    # so the profile is pending, but button locks must not become unrecorded_transfer.
    conn, pid = _ready(tmp_path, monkeypatch, "FlipC", wallet="1000")
    seen = _flip_unrecorded(monkeypatch, "clear", "unknown")
    row = _row(conn, pid)
    body = _card(conn, pid)
    assert seen["n"] == 2
    assert body["profile"]["valuation_pending"] is True
    nav = portal._nav_for_rules(conn, _av("1000"))  # noqa: SLF001
    locks = portal._locks_for_row(conn, row, nav=nav, now_ms=NOW)  # noqa: SLF001
    buttons = body["buttons"]
    for code in ("cv", "wd", "cl"):
        btn = _nav(buttons, code)
        assert btn["action"] == f"pp:rq:{code}"
        lock = locks.get(code)
        if lock is None:
            assert btn["locked"] is False
            assert btn["lock_code"] is None
            assert btn["lock_toast"] is None
        else:
            assert btn["locked"] is True
            assert btn["lock_code"] == lock.code
            assert btn["lock_toast"] == lock.toast
            assert btn["lock_code"] != "unrecorded_transfer"
    assert locks["cv"].code == "no_profit"
    assert locks["wd"].code == "no_profit"
    assert "cl" not in locks
    conn.close()


def test_pending_locks_every_nav_button(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Pend")
    made = ps.create_request(conn, pid, "convert", NOW, source="portal")
    assert made["ok"] is True, made
    buttons = _card(conn, pid)["buttons"]
    for code, display, text in (
        ("cv", CV, "🔒 ทบกำไร"),
        ("wd", WD, "🔒 ถอนกำไร"),
        ("cl", CL, "🔒 ปิดพอร์ต"),
    ):
        _assert_lock(
            _nav(buttons, code),
            code,
            display,
            text=text,
            action=f"pp:rq:{code}",
            lock_code="pending",
            toast="มีคำขอค้างอยู่ รอแอดมิน",
        )
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


def test_no_profit_locks_convert_and_withdraw_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Flat", wallet="1000")
    buttons = _card(conn, pid)["buttons"]
    for code, display, text in (("cv", CV, "🔒 ทบกำไร"), ("wd", WD, "🔒 ถอนกำไร")):
        _assert_lock(
            _nav(buttons, code),
            code,
            display,
            text=text,
            action=f"pp:rq:{code}",
            lock_code="no_profit",
            toast="ยังไม่มีกำไร ทำรายการนี้ไม่ได้",
        )
    _assert_open(_nav(buttons, "cl"), "cl", CL)
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


def test_kyc_missing_locks_withdraw_and_close(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Legacy: a deposit exists and KYC was never saved. The first-deposit gate
    # refuses that today, so this test only skips the gate to build the row.
    monkeypatch.setenv("JARVISE_TEST_NO_KYC_SEED", "1")
    monkeypatch.setattr(ps, "deposit_kyc_required", lambda *_a, **_k: False)
    conn, pid = _ready(tmp_path, monkeypatch, "Kyc")
    buttons = _card(conn, pid)["buttons"]
    _assert_open(_nav(buttons, "cv"), "cv", CV)
    _assert_lock(
        _nav(buttons, "wd"),
        "wd",
        WD,
        text="🔒 ถอนกำไร",
        action="pp:rq:wd",
        lock_code="kyc_missing",
        toast="กรอกข้อมูลรับเงินก่อนถอน",
    )
    _assert_lock(
        _nav(buttons, "cl"),
        "cl",
        CL,
        text="🔒 ปิดพอร์ต",
        action="pp:rq:cl",
        lock_code="kyc_missing",
        toast="กรอกข้อมูลรับเงินก่อนปิดพอร์ต",
    )
    _assert_plain(buttons, kyc_saved=False)
    conn.close()


def test_no_deposit_locks_close_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # No wallet read → nav is None, so convert/withdraw skip the profit rules.
    conn, pid = _ready(tmp_path, monkeypatch, "Empty", wallet=None, deposit=False)
    buttons = _card(conn, pid)["buttons"]
    _assert_open(_nav(buttons, "cv"), "cv", CV)
    _assert_open(_nav(buttons, "wd"), "wd", WD)
    _assert_lock(
        _nav(buttons, "cl"),
        "cl",
        CL,
        text="🔒 ปิดพอร์ต",
        action="pp:rq:cl",
        lock_code="no_deposit",
        toast="ยังไม่มีเงินในพอร์ต",
    )
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


def test_readable_zero_balance_locks_match_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Readable AccountValue, never deposited: units and cost stay 0, which is the
    # card path that says "ยังไม่มีเงินในพอร์ต". Pool NAV is 1 when total units are 0,
    # so convert/withdraw are no_profit. Close has no join event, so the code is
    # no_deposit. An unread wallet skips the money rules; this case must not.
    conn, pid = _ready(tmp_path, monkeypatch, "ZeroB", wallet="2000", deposit=False)
    row = _row(conn, pid)
    assert int(row["units_e8"]) == 0
    assert int(row["cost_micro"]) == 0
    assert partner_rules.joined_at_ms(conn, pid) is None
    body = _card(conn, pid)
    assert "ยังไม่มีเงินในพอร์ต" in body["card_text"]
    nav = portal._nav_for_rules(conn, _av("2000"))  # noqa: SLF001
    assert nav == D("1")
    locks = portal._locks_for_row(conn, row, nav=nav, now_ms=NOW)  # noqa: SLF001
    assert [locks[code].code for code in ("cv", "wd", "cl")] == ["no_profit", "no_profit", "no_deposit"]
    buttons = body["buttons"]
    for code, display in (("cv", CV), ("wd", WD), ("cl", CL)):
        blocked = partner_rules.block(
            conn, row, {"cv": "convert", "wd": "withdraw_profit", "cl": "close"}[code], nav=nav, now_ms=NOW
        )
        assert blocked is not None
        assert blocked.code == locks[code].code
        _assert_lock(
            _nav(buttons, code),
            code,
            display,
            text=blocked.label,
            action=f"pp:rq:{code}",
            lock_code=blocked.code,
            toast=blocked.toast,
        )
    _assert_plain(buttons, kyc_saved=True)
    conn.close()


def test_close_too_soon_keeps_day_label_and_plain_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Soon", join_ms=NOW)
    blocked = partner_rules.block(conn, _row(conn, pid), "close", nav=D("1"), now_ms=NOW)
    assert blocked is not None and blocked.code == "close_too_soon"
    buttons = _card(conn, pid)["buttons"]
    _assert_open(_nav(buttons, "cv"), "cv", CV)
    _assert_open(_nav(buttons, "wd"), "wd", WD)
    close = _nav(buttons, "cl")
    _assert_lock(
        close,
        "cl",
        CL,
        text=blocked.label,
        action="pp:rq:cl",
        lock_code="close_too_soon",
        toast=blocked.toast,
    )
    assert "· อีก" in close["text"] and close["text"].endswith("วัน")
    assert close["display_text"] == CL
    assert "อีก" not in close["display_text"]
    assert "ตั้งแต่" in str(close["lock_toast"])
    conn.close()


def test_convert_min_locks_convert_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "CvMin", wallet="1100")
    _setting(conn, "min_convert_share_usdt", "80")
    _setting(conn, "min_withdraw_cash_usdt", "1")
    buttons = _card(conn, pid)["buttons"]
    share = ps.min_convert_share_usdt(conn)
    convert = _nav(buttons, "cv")
    _assert_lock(
        convert,
        "cv",
        CV,
        text="🔒 ทบกำไร",
        action="pp:rq:cv",
        lock_code="convert_min",
        toast=f"ทบกำไรได้เมื่อส่วนแบ่งหลังหักค่าธรรมเนียมถึง {share} USDT",
    )
    assert str(share) in str(convert["lock_toast"])
    _assert_open(_nav(buttons, "wd"), "wd", WD)
    _assert_open(_nav(buttons, "cl"), "cl", CL)
    conn.close()


def test_withdraw_min_locks_withdraw_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "WdMin", wallet="1100")
    _setting(conn, "min_convert_share_usdt", "1")
    _setting(conn, "min_withdraw_cash_usdt", "80")
    buttons = _card(conn, pid)["buttons"]
    cash = ps.min_withdraw_cash_usdt(conn)
    withdraw = _nav(buttons, "wd")
    _assert_open(_nav(buttons, "cv"), "cv", CV)
    _assert_lock(
        withdraw,
        "wd",
        WD,
        text="🔒 ถอนกำไร",
        action="pp:rq:wd",
        lock_code="withdraw_min",
        toast=f"ถอนกำไรได้เมื่อยอดถอนถึง {cash} USDT",
    )
    assert str(cash) in str(withdraw["lock_toast"])
    _assert_open(_nav(buttons, "cl"), "cl", CL)
    conn.close()


def test_bad_setting_is_not_returned_on_the_card(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Invalid fee override is the only production bad_setting trigger
    # (close_min_days swallows ValueError, and close returns before the fee read).
    # view_partner and profile_data call that same reader and raise, so
    # _card_payload never returns the lock. Cover the fields at the annotator.
    conn, pid = _ready(tmp_path, monkeypatch, "BadFee")
    conn.execute("UPDATE partner SET fee_rate_override_bps = 99999 WHERE id = ?", (pid,))
    conn.commit()
    row = _row(conn, pid)
    nav = portal._nav_for_rules(conn, _av("2000"))  # noqa: SLF001
    assert isinstance(nav, Decimal)
    locks = portal._locks_for_row(conn, row, nav=nav, now_ms=NOW)  # noqa: SLF001
    assert set(locks) == {"cv", "wd"}
    assert locks["cv"].toast == "ตั้งค่าพอร์ตใช้ไม่ได้"
    assert locks["wd"].code == "bad_setting"
    buttons = api._web_card_buttons(
        portal._card_buttons(locks, kyc_saved=True),  # noqa: SLF001
        partner_status="active",
        locks=locks,
    )
    _assert_lock(
        _nav(buttons, "cv"),
        "cv",
        CV,
        text="🔒 ทบกำไร",
        action="pp:rq:cv",
        lock_code="bad_setting",
        toast="ตั้งค่าพอร์ตใช้ไม่ได้",
    )
    _assert_lock(
        _nav(buttons, "wd"),
        "wd",
        WD,
        text="🔒 ถอนกำไร",
        action="pp:rq:wd",
        lock_code="bad_setting",
        toast="ตั้งค่าพอร์ตใช้ไม่ได้",
    )
    _assert_open(_nav(buttons, "cl"), "cl", CL)
    _assert_plain(buttons, kyc_saved=True)
    with pytest.raises(ValueError, match="fee_bps"):
        api._card_payload(conn, row, now_ms=NOW)
    conn.close()


def test_unapproved_web_partner_has_no_buttons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Wait", approval="pending", deposit=False)
    body = _card(conn, pid)
    assert body["buttons"] == []
    assert body["approval_status"] == "pending"
    conn.close()


def test_closed_partner_has_no_nav_buttons(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, pid = _ready(tmp_path, monkeypatch, "Shut", deposit=False)
    conn.execute("UPDATE partner SET status = 'closed' WHERE id = ?", (pid,))
    conn.commit()
    assert _card(conn, pid)["buttons"] == []

    conn.execute("UPDATE partner SET status = 'active' WHERE id = ?", (pid,))
    conn.commit()
    made = ps.create_request(conn, pid, "close", NOW - 1, source="admin")
    assert made["ok"] is True, made
    conn.execute(
        """
        UPDATE partner_request
        SET status = 'confirmed', payout_state = 'due', payout_micro = 1000000, decided_at_ms = ?
        WHERE id = ?
        """,
        (NOW, made["request_id"]),
    )
    conn.execute("UPDATE partner SET status = 'closed' WHERE id = ?", (pid,))
    conn.commit()
    buttons = _card(conn, pid)["buttons"]
    assert len(buttons) == 1
    assert buttons[0]["text"] == "👤 โปรไฟล์"
    assert buttons[0]["action"] == "pp:pf"
    assert buttons[0]["locked"] is False
    assert "code" not in buttons[0]
    conn.close()


def test_closed_status_does_not_tag_nav_slots() -> None:
    buttons = api._web_card_buttons(
        portal._card_buttons(),  # noqa: SLF001
        partner_status="closed",
        locks={},
    )
    assert all("code" not in btn for btn in buttons)
    assert all(btn["locked"] is False for btn in buttons)


def test_nav_code_follows_pp_rq_callback_and_pp_lk_uses_the_slot() -> None:
    # cv sits on the withdraw slot. The code follows pp:rq, not the position.
    # The identical pp:lk callback still uses the close slot.
    markup = {
        "inline_keyboard": [
            [{"text": "🔄 ดูยอด", "callback_data": "pp:v"}],
            [
                {"text": "🔒 ถอนกำไร", "callback_data": "pp:rq:wd"},
                {"text": "🔒 ทบกำไร", "callback_data": "pp:rq:cv"},
            ],
            [{"text": "🔒 ปิดพอร์ต", "callback_data": "pp:lk"}],
        ]
    }
    locks = {
        "cv": partner_rules.Block("no_profit", "ยังไม่มีกำไร ทำรายการนี้ไม่ได้", "🔒 ทบกำไร"),
        "wd": partner_rules.Block("no_profit", "ยังไม่มีกำไร ทำรายการนี้ไม่ได้", "🔒 ถอนกำไร"),
    }
    buttons = api._web_card_buttons(markup, partner_status="active", locks=locks)
    by_code = {btn["code"]: btn for btn in buttons if "code" in btn}
    assert set(by_code) == {"cv", "wd", "cl"}
    assert by_code["wd"]["action"] == "pp:rq:wd"
    assert by_code["wd"]["display_text"] == WD
    assert by_code["wd"]["lock_code"] == "no_profit"
    assert by_code["cv"]["action"] == "pp:rq:cv"
    assert by_code["cv"]["display_text"] == CV
    assert by_code["cl"]["action"] == "pp:lk"
    assert by_code["cl"]["display_text"] == CL
    assert by_code["cl"]["locked"] is True
    assert by_code["cl"]["lock_code"] == "unrecorded_transfer"
    plain = [btn for btn in buttons if "code" not in btn]
    assert len(plain) == 1
    assert plain[0]["action"] == "pp:v"


def test_telegram_keyboard_unchanged() -> None:
    markup = portal._card_buttons()
    rows = markup["inline_keyboard"]
    assert rows[0] == [
        {"text": "🔄 ดูยอด", "callback_data": "pp:v"},
        {"text": "💰 แจ้งฝาก", "callback_data": "pp:dep"},
    ]
    assert rows[1] == [
        {"text": "🔁 ทบกำไร", "callback_data": "pp:rq:cv"},
        {"text": "💸 ถอนกำไร", "callback_data": "pp:rq:wd"},
    ]
    assert rows[2] == [{"text": "🚪 ปิดพอร์ต", "callback_data": "pp:rq:cl"}]
    assert rows[3] == [{"text": "📊 ไม้ที่เปิดอยู่", "callback_data": "pp:pos"}]
    locks = {
        "cv": partner_rules.Block("convert_min", "x", "🔒 ทบกำไร"),
        "wd": partner_rules.Block("withdraw_min", "y", "🔒 ถอนกำไร"),
        "cl": partner_rules.Block("close_too_soon", "z", "🔒 ปิดพอร์ต · อีก 3 วัน"),
    }
    rows = portal._card_buttons(locks)["inline_keyboard"]
    assert rows[1][0] == {"text": "🔒 ทบกำไร", "callback_data": "pp:rq:cv"}
    assert rows[1][1] == {"text": "🔒 ถอนกำไร", "callback_data": "pp:rq:wd"}
    assert rows[2][0] == {"text": "🔒 ปิดพอร์ต · อีก 3 วัน", "callback_data": "pp:rq:cl"}
