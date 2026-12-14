"""N2: a ticket is bound to signal_id, attempt_id, and the bundle hash, and starts one run."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest
from tests.review.support import NOW_MS, Sink, cards_by_id, enabled_settings, insert_signal, open_review_db
from tests.review.test_hermes_ingest_review import TICKET_KEY, _opener, _settings, _ticket

from jarvise_intel.review import handle_review
from jarvise_intel.review_admission import release_review, reset_review_admission, try_acquire_review
from jarvise_intel.ticket import attempt_id_for, bundle_digest, verify_ticket
from jarvise_review.job import prepare_review

CARDS = cards_by_id("cards.json")
CLOCK = 1_700_000_000_000
BUNDLE = {"a": 1}


def _runs(calls: list[Any]) -> int:
    return sum(1 for call in calls if call.get_method() == "POST")


def _call(
    settings: Any, body: dict[str, Any], calls: list[Any], now_ms: int = CLOCK
) -> tuple[int, dict[str, Any]]:
    return handle_review(settings, body, open_url=_opener("gpt-6.2-sol", calls), now_ms=now_ms)


def _sign(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(TICKET_KEY.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") + "." + signature


def test_n2_replay_is_409_and_hermes_runs_once() -> None:
    settings = _settings()
    calls: list[Any] = []
    ticket = _ticket(bundle=BUNDLE)
    code, body = _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)
    assert code == 200 and body["ok"] is True
    code, body = _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)
    assert code == 409
    assert body["error"] == "ticket_used"
    assert _runs(calls) == 1


def test_n2_replay_after_a_restart_is_still_409() -> None:
    settings = _settings()
    calls: list[Any] = []
    ticket = _ticket(bundle=BUNDLE)
    assert _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)[0] == 200
    restarted = _settings(JARVISE_HERMES_REVIEW_TICKET_DIR=settings.ticket_store_dir)
    code, body = _call(restarted, {"bundle": BUNDLE, "ticket": ticket}, calls)
    assert code == 409
    assert _runs(calls) == 1


def test_n2_other_bundle_or_no_bundle_is_401_with_no_run() -> None:
    settings = _settings()
    calls: list[Any] = []
    ticket = _ticket(bundle=BUNDLE)
    for body in (
        {"bundle": {"a": 2}, "ticket": ticket},
        {"bundle": {"a": 1, "extra": True}, "ticket": ticket},
        {"a": 1, "ticket": ticket},
        {"bundle": [1], "ticket": ticket},
    ):
        code, reply = _call(settings, body, calls)
        assert code == 401
        assert reply["error"] == "ticket_bundle"
    assert _runs(calls) == 0
    # The rejected tries did not spend the ticket. The bound bundle still runs once.
    assert _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)[0] == 200
    assert _runs(calls) == 1


def test_n2_other_attempt_is_refused() -> None:
    settings = _settings()
    calls: list[Any] = []
    primary = _ticket(bundle=BUNDLE, claim_id="claim-x")
    assert _call(settings, {"bundle": BUNDLE, "ticket": primary}, calls)[0] == 200
    # A primary ticket sent again in the fallback slot is the same attempt_id.
    code, body = _call(settings, {"bundle": BUNDLE, "fallback": True, "ticket": primary}, calls)
    assert code == 409
    # A ticket whose attempt_id names another attempt fails verification.
    forged = _sign(
        {
            "attempt": "fallback",
            "attempt_id": attempt_id_for("claim-x", "primary"),
            "bundle_sha256": bundle_digest(BUNDLE),
            "claim_id": "claim-x",
            "exp_ms": CLOCK + 600_000,
            "max_tokens": 66_666,
            "model": "gpt-6.1-sol",
            "signal_id": "sig",
        }
    )
    assert verify_ticket(forged, TICKET_KEY, now_ms=CLOCK) is None
    code, body = _call(settings, {"bundle": BUNDLE, "ticket": forged}, calls)
    assert code == 401
    assert body["error"] == "ticket"
    assert _runs(calls) == 1


def test_n2_an_unbound_ticket_is_refused() -> None:
    old_shape = _sign(
        {
            "attempt": "primary",
            "claim_id": "claim-old",
            "exp_ms": CLOCK + 600_000,
            "model": "gpt-6.2-sol",
            "signal_id": "sig",
        }
    )
    assert verify_ticket(old_shape, TICKET_KEY, now_ms=CLOCK) is None
    calls: list[Any] = []
    code, body = _call(_settings(), {"bundle": BUNDLE, "ticket": old_shape}, calls)
    assert code == 401
    assert _runs(calls) == 0


def test_n2_busy_spends_the_ticket_so_a_released_claim_cannot_run() -> None:
    reset_review_admission()
    settings = _settings()
    calls: list[Any] = []
    ticket = _ticket(bundle=BUNDLE)
    held = try_acquire_review(settings.max_concurrency)
    assert held is not None
    try:
        code, body = _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)
    finally:
        release_review(held)
    assert code == 429
    assert body["error"] == "busy"
    # Jobs refunds a 429 and the claim is released. The same ticket never runs.
    code, body = _call(settings, {"bundle": BUNDLE, "ticket": ticket}, calls)
    assert code == 409
    assert _runs(calls) == 0


def test_n2_store_unavailable_fails_closed() -> None:
    calls: list[Any] = []
    settings = _settings(JARVISE_HERMES_REVIEW_TICKET_DIR="")
    assert settings.ticket_store_dir == ""
    code, body = _call(settings, {"bundle": BUNDLE, "ticket": _ticket(bundle=BUNDLE)}, calls)
    assert body["error"] == "ticket_store"
    assert _runs(calls) == 0


def test_n2_digest_survives_the_n8n_json_round_trip() -> None:
    assert bundle_digest({"x": 1.0, "y": [2, 3.5]}) == bundle_digest({"x": 1, "y": [2.0, 3.5]})
    assert bundle_digest({"x": 1}) != bundle_digest({"x": "1"})
    assert bundle_digest({"x": True}) != bundle_digest({"x": 1})


def test_n2_negative_zero_hashes_like_zero() -> None:
    # JavaScript prints -0 as 0, so n8n relays {"x":-0.0} as {"x":0}.
    assert bundle_digest({"x": -0.0, "y": [-0.0]}) == bundle_digest({"x": 0, "y": [0]})


def test_n2_an_integer_past_two_to_the_53_is_refused() -> None:
    # As floats these two collide, and JSON.parse cannot carry either intact.
    with pytest.raises(ValueError):
        bundle_digest({"x": 2**53 + 1})
    with pytest.raises(ValueError):
        bundle_digest({"x": [10**400]})
    assert bundle_digest({"x": 2**53}) == bundle_digest({"x": float(2**53)})


def test_n2_an_oversized_integer_in_the_relayed_bundle_is_401() -> None:
    settings = _settings()
    calls: list[Any] = []
    ticket = _ticket(bundle=BUNDLE)
    code, body = _call(settings, {"bundle": {"a": 10**400}, "ticket": ticket}, calls)
    assert code == 401
    assert body["error"] == "ticket_bundle"
    assert _runs(calls) == 0


def test_n2_jobs_ticket_verifies_at_ingest_after_a_round_trip(tmp_path: Path) -> None:
    conn = open_review_db(tmp_path / "review.db")
    try:
        insert_signal(conn, "p1", sent_at_ms=NOW_MS)
        prepared = prepare_review(
            conn, now_ms=NOW_MS, settings=enabled_settings(), cards={"p1": CARDS["P1"]}, send=Sink()
        )
    finally:
        conn.close()
    assert prepared is not None
    relayed = json.loads(json.dumps({"bundle": prepared["bundle"], "ticket": prepared["ticket"]}))
    payload = verify_ticket(relayed["ticket"], TICKET_KEY, now_ms=NOW_MS)
    assert payload is not None
    assert payload["signal_id"] == "p1"
    assert payload["attempt_id"] == attempt_id_for(prepared["claim_id"], "primary")
    assert payload["bundle_sha256"] == bundle_digest(relayed["bundle"])
    calls: list[Any] = []
    code, body = _call(_settings(), relayed, calls, now_ms=NOW_MS)
    assert code == 200 and body["ok"] is True
    tampered = json.loads(json.dumps(relayed))
    tampered["bundle"]["symbol"] = "BTCUSDT"
    code, body = _call(_settings(), tampered, calls, now_ms=NOW_MS)
    assert code == 401


@pytest.fixture(autouse=True)
def _clean_admission() -> Any:
    reset_review_admission()
    yield
    reset_review_admission()
