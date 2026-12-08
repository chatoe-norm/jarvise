"""Pure Quick error table. No network."""

from __future__ import annotations

import pytest
from tests.quick_live.http_guard import install_socket_guard

from jarvise_assist.quick_live.errors import (
    BANNED,
    CANCEL_UNKNOWN,
    CATEGORIES,
    CLOCK,
    NOT_SENT,
    RATE_COOLDOWN,
    READ_FAIL_CLOSED,
    REDUCE_ONLY_REJECTED,
    STOP_WOULD_TRIGGER,
    TERMINAL_REJECT,
    UNKNOWN,
    ErrorDecision,
    binance_code,
    classify_exchange_error,
    is_success,
    reason_th,
)
from jarvise_assist.quick_live.settings_inert import DEFAULT_REJECT_CODES

pytestmark = pytest.mark.usefixtures("_no_socket")


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)


def test_every_category_has_thai_and_no_retry() -> None:
    for category in CATEGORIES:
        text = reason_th(category)
        assert text
        assert "ลองใหม่" not in text
        decision = classify_exchange_error(phase="write_after_send", code=-9999, reject_codes=())
        assert decision.offers_retry is False
    with pytest.raises(ValueError, match="offers_retry"):
        ErrorDecision(category=UNKNOWN, reason_th=reason_th(UNKNOWN), offers_retry=True)


def test_success_ignores_lateness() -> None:
    assert is_success(200, None) is True
    assert is_success(201, None) is True
    assert is_success(299, None) is True
    assert is_success(200, 0) is True
    assert is_success(200, 200) is True
    assert is_success(200, -1111) is False
    assert is_success(302, None) is False
    assert is_success(300, None) is False
    assert is_success(400, None) is False
    assert is_success(500, None) is False
    redirect = classify_exchange_error(
        phase="write_after_send", http_status=302, reject_codes=DEFAULT_REJECT_CODES
    )
    assert redirect.category == UNKNOWN
    assert redirect.query_after is True
    assert binance_code({"code": "200"}) == 200
    assert binance_code({"code": "-1111"}) == -1111
    assert binance_code({"code": True}) is None


@pytest.mark.parametrize("code", DEFAULT_REJECT_CODES)
def test_reject_codes_are_terminal_on_a_write(code: int) -> None:
    decision = classify_exchange_error(
        phase="write_after_send",
        http_status=400,
        code=code,
        reject_codes=DEFAULT_REJECT_CODES,
    )
    assert decision.category == TERMINAL_REJECT
    assert decision.offers_retry is False
    assert decision.refresh_filters is (code in {-1111, -4164})


@pytest.mark.parametrize(
    ("code", "category"),
    [
        (-2021, STOP_WOULD_TRIGGER),
        (-2022, REDUCE_ONLY_REJECTED),
        (-2011, CANCEL_UNKNOWN),
        (-2013, CANCEL_UNKNOWN),
        (-1021, CLOCK),
    ],
)
def test_special_rows(code: int, category: str) -> None:
    for phase in ("write_before_send", "write_after_send"):
        decision = classify_exchange_error(
            phase=phase,  # type: ignore[arg-type]
            http_status=400,
            code=code,
            reject_codes=DEFAULT_REJECT_CODES,
        )
        assert decision.category == category
        assert decision.offers_retry is False


@pytest.mark.parametrize(
    "kwargs",
    [
        {"http_status": 500},
        {"http_status": 503},
        {"transport": "timeout"},
        {"transport": "connect"},
        {"code": -1006},
        {"code": -1007},
        {"http_status": 404},
        {"not_found": True},
        {"http_status": 400, "code": -9999},
        {"http_status": 400},
    ],
)
def test_after_send_unknown_and_before_send_not_sent(kwargs: dict[str, object]) -> None:
    after = classify_exchange_error(phase="write_after_send", reject_codes=DEFAULT_REJECT_CODES, **kwargs)  # type: ignore[arg-type]
    before = classify_exchange_error(phase="write_before_send", reject_codes=DEFAULT_REJECT_CODES, **kwargs)  # type: ignore[arg-type]
    assert after.category == UNKNOWN
    assert after.query_after is True
    assert before.category == NOT_SENT
    assert before.offers_retry is False


def test_read_fails_closed_except_clock_rate_and_ban() -> None:
    closed = classify_exchange_error(
        phase="read",
        http_status=400,
        code=-1111,
        reject_codes=DEFAULT_REJECT_CODES,
    )
    assert closed.category == READ_FAIL_CLOSED
    crashed = classify_exchange_error(phase="read", http_status=500, reject_codes=DEFAULT_REJECT_CODES)
    assert crashed.category == READ_FAIL_CLOSED
    unlisted = classify_exchange_error(
        phase="read", http_status=400, code=-9999, reject_codes=DEFAULT_REJECT_CODES
    )
    assert unlisted.category == READ_FAIL_CLOSED
    assert classify_exchange_error(phase="read", code=-1021, http_status=400).category == CLOCK
    assert classify_exchange_error(phase="read", http_status=429).category == RATE_COOLDOWN
    assert classify_exchange_error(phase="read", http_status=400, code=-1003).category == RATE_COOLDOWN
    assert classify_exchange_error(phase="read", http_status=418).category == BANNED


def test_filter_code_outside_the_reject_list_still_refreshes() -> None:
    decision = classify_exchange_error(
        phase="write_after_send",
        http_status=400,
        code=-1013,
        reject_codes=DEFAULT_REJECT_CODES,
    )
    assert decision.category == UNKNOWN
    assert decision.refresh_filters is True
