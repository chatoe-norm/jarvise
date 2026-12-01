"""Public-cycle regressions for the S4w PR-3 hard gates."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.jarvise_trader_s4w.test_pr2_fix1 import _PERMISSIONS, _perm
from tests.jarvise_trader_s4w.test_pr2_writer import (
    Router,
    Scripted,
    _service,
    _status,
)

from jarvise_trader.account_snapshot import MARKER_NAME

_RESTRICTIONS = "/sapi/v1/account/apiRestrictions"
_ACCOUNT = "/fapi/v3/account"


def _no_futures(router: Router) -> None:
    assert not any(path.startswith("/fapi/") for path in router.calls)


def _marker_reason(folder: Path) -> str:
    payload = json.loads((folder / MARKER_NAME).read_text(encoding="utf-8"))
    reason = payload["reason"]
    assert isinstance(reason, str)
    return reason


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("enableFooTrading", True),
        ("permitsUniversalTransfer", True),
        ("enableFooTrading", "false"),
    ],
)
def test_unknown_enable_or_permits_value_is_key_unsafe(
    tmp_path: Path,
    flag: str,
    value: object,
) -> None:
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm({**_PERMISSIONS, flag: value}))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["key_unsafe"]
    _no_futures(router)
    assert _marker_reason(tmp_path) == "key_unsafe"
    assert _status(tmp_path)["last_reason"] == "key_unsafe"


def test_false_invented_flag_and_unknown_metadata_still_publish(tmp_path: Path) -> None:
    body = {
        **_PERMISSIONS,
        "enableFooTrading": False,
        "vendorExtension": 1,
        "tradingAuthorityExpirationTime": None,
    }
    router = Router()
    router.queue[_RESTRICTIONS] = [Scripted(body=_perm(body))]
    service, logs, _sleeps, _clock = _service(tmp_path, router)
    service.cycle()
    assert logs == ["ok"]
    assert not (tmp_path / MARKER_NAME).exists()
    assert _ACCOUNT in router.calls
