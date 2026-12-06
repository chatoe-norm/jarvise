"""Manual kill-switch confirm token. Automatic engage is not on this path."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.web_csrf import ops_csrf_headers

from jarvise_ingest.db import open_db
from jarvise_paper.feedback import list_owner_decisions
from jarvise_risk import engage_kill_switch
from jarvise_web import kill_confirm
from jarvise_web.app import KILL_SWITCH_KEY, KILL_SWITCH_REASON_KEY, app

SWITCH = KILL_SWITCH_KEY


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.deadline: dict[str, float] = {}
        self.switch_writes = 0
        self.fail_take = False
        self._lock = threading.Lock()

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        with self._lock:
            if key == SWITCH:
                self.switch_writes += 1
            self.data[key] = value
            if ex is None:
                self.deadline.pop(key, None)
            else:
                self.deadline[key] = time.monotonic() + float(ex)

    def get(self, key: str) -> str | None:
        with self._lock:
            self._expire(key)
            return self.data.get(key)

    def getdel(self, key: str) -> str | None:
        with self._lock:
            if self.fail_take:
                raise ConnectionError("redis down")
            self._expire(key)
            return self.data.pop(key, None)

    def _expire(self, key: str) -> None:
        deadline = self.deadline.get(key)
        if deadline is not None and time.monotonic() >= deadline:
            self.data.pop(key, None)
            self.deadline.pop(key, None)


def _client(monkeypatch: pytest.MonkeyPatch, db: Path) -> tuple[TestClient, _Redis]:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    monkeypatch.delenv("JARVISE_KILL_CONFIRM_TTL_SEC", raising=False)
    monkeypatch.delenv("JARVISE_KILL_CONFIRM_WORD", raising=False)
    open_db(db).close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    store = _Redis()
    monkeypatch.setattr("jarvise_web.app._redis", lambda: store)
    return TestClient(app), store


def _headers() -> dict[str, str]:
    return ops_csrf_headers({"Accept": "application/json"})


def _prepare(client: TestClient, state: str = "on") -> dict[str, object]:
    resp = client.post("/kill-switch/prepare", json={"state": state}, headers=_headers())
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert isinstance(body["token"], str) and body["token"]
    return body


def _post_confirm(
    client: TestClient,
    state: str,
    token: str,
    *,
    reason: str | None = None,
) -> object:
    payload: dict[str, str] = {"state": state, "confirm_token": token}
    if reason is not None:
        payload["reason"] = reason
    return client.post("/kill-switch", json=payload, headers=_headers())


def _payloads(db: Path) -> list[tuple[str, str]]:
    conn = open_db(db)
    try:
        rows = conn.execute("SELECT kind, payload_json FROM owner_decision_log ORDER BY id").fetchall()
    finally:
        conn.close()
    return [(str(row[0]), str(row[1])) for row in rows]


def _successes(db: Path) -> list[tuple[str, str]]:
    return [row for row in _payloads(db) if '"ok":true' in row[1]]


def _no_retry(resp: object) -> None:
    text = resp.text  # type: ignore[attr-defined]
    assert "ลองใหม่" not in text
    assert "retry" not in text.lower()


def _assert_token_hashed(store: _Redis, token: str) -> None:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    key = kill_confirm.CONFIRM_KEY_PREFIX + digest
    assert key == kill_confirm.confirm_key(token)
    assert key in store.data
    for redis_key, redis_value in store.data.items():
        assert token not in redis_key
        assert token not in redis_value
    payload = json.loads(store.data[key])
    assert "token" not in payload
    assert payload["actor"] == "dev-open"


def test_prepare_then_confirm_engages(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "on.db"
    client, store = _client(monkeypatch, db)
    prepared = _prepare(client, "on")
    token = str(prepared["token"])
    _assert_token_hashed(store, token)
    assert prepared["current"] == {"engaged": False, "known": True, "reason": None}
    assert prepared["action"] == "on"
    assert prepared["confirm_word"] == "KILL"
    assert prepared["ttl_sec"] == 60
    assert store.switch_writes == 0
    assert _payloads(db) == []
    resp = _post_confirm(client, "on", token)
    assert resp.status_code == 200
    assert resp.json() == {"ok": True, "kill_switch": True}
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 1
    assert kill_confirm.confirm_key(token) not in store.data
    assert _successes(db) == [("kill_switch_on", '{"ok":true}')]
    _no_retry(resp)


def test_prepare_then_confirm_clears_with_a_reason(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "off.db"
    client, store = _client(monkeypatch, db)
    on = _prepare(client, "on")
    assert _post_confirm(client, "on", str(on["token"])).status_code == 200
    off = _prepare(client, "off")
    assert off["current"]["engaged"] is True  # type: ignore[index]
    resp = _post_confirm(client, "off", str(off["token"]), reason="reviewed the halt cause")
    assert resp.status_code == 200
    assert resp.json()["kill_switch"] is False
    assert store.data[SWITCH] == "0"
    assert [kind for kind, _payload in _successes(db)] == ["kill_switch_on", "kill_switch_off"]
    conn = open_db(db)
    try:
        newest = list_owner_decisions(conn, limit=1)[0]
    finally:
        conn.close()
    assert newest["kind"] == "kill_switch_off"
    assert newest["reason"] == "reviewed the halt cause"
    _no_retry(resp)


def test_missing_and_garbage_tokens_do_not_change_the_switch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "bad.db"
    client, store = _client(monkeypatch, db)
    missing = client.post("/kill-switch", json={"state": "on"}, headers=_headers())
    assert missing.status_code == 400
    assert missing.json()["error"] == "confirm_token_required"
    _no_retry(missing)
    garbage = client.post(
        "/kill-switch",
        json={"state": "on", "confirm_token": "not-a-real-token"},
        headers=_headers(),
    )
    assert garbage.status_code == 400
    assert garbage.json()["error"] == "confirm_token_invalid_or_expired"
    _no_retry(garbage)
    assert SWITCH not in store.data
    assert store.switch_writes == 0
    assert _successes(db) == []


def test_replayed_token_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "replay.db"
    client, store = _client(monkeypatch, db)
    token = str(_prepare(client, "on")["token"])
    assert _post_confirm(client, "on", token).status_code == 200
    again = _post_confirm(client, "on", token)
    assert again.status_code == 400
    # The key is gone, so a second use looks the same as a token that never existed.
    assert again.json()["error"] == "confirm_token_invalid_or_expired"
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 1
    assert _successes(db) == [("kill_switch_on", '{"ok":true}')]
    _no_retry(again)


def test_expired_payload_and_redis_ttl(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "exp.db"
    client, store = _client(monkeypatch, db)
    prepared = _prepare(client, "on")
    token = str(prepared["token"])
    later = int(prepared["expires_at_ms"]) + 1  # type: ignore[arg-type]
    monkeypatch.setattr(kill_confirm, "now_ms", lambda: later)
    expired = _post_confirm(client, "on", token)
    assert expired.status_code == 400
    assert expired.json()["error"] == "confirm_token_expired"
    assert SWITCH not in store.data
    assert store.switch_writes == 0
    _no_retry(expired)

    minted = _prepare(client, "on")
    for key in list(store.deadline):
        store.deadline[key] = 0
    gone = _post_confirm(client, "on", str(minted["token"]))
    assert gone.status_code == 400
    assert gone.json()["error"] == "confirm_token_invalid_or_expired"
    assert store.switch_writes == 0
    assert _successes(db) == []


def test_wrong_action_burns_the_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "action.db"
    client, store = _client(monkeypatch, db)
    on_token = str(_prepare(client, "on")["token"])
    wrong = _post_confirm(client, "off", on_token, reason="reviewed the halt cause")
    assert wrong.status_code == 400
    assert wrong.json()["error"] == "confirm_token_wrong_action"
    assert SWITCH not in store.data
    replay = _post_confirm(client, "on", on_token)
    assert replay.json()["error"] == "confirm_token_invalid_or_expired"

    off_token = str(_prepare(client, "off")["token"])
    other = _post_confirm(client, "on", off_token)
    assert other.status_code == 400
    assert other.json()["error"] == "confirm_token_wrong_action"
    assert store.switch_writes == 0
    assert _successes(db) == []
    _no_retry(wrong)


def test_wrong_user_burns_the_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "user.db"
    client, store = _client(monkeypatch, db)
    token = str(_prepare(client, "on")["token"])
    key = kill_confirm.confirm_key(token)
    stored = json.loads(store.data[key])
    stored["actor"] = "other"
    store.data[key] = json.dumps(stored)
    resp = _post_confirm(client, "on", token)
    assert resp.status_code == 400
    assert resp.json()["error"] == "confirm_token_wrong_user"
    assert key not in store.data
    assert SWITCH not in store.data
    assert _post_confirm(client, "on", token).json()["error"] == "confirm_token_invalid_or_expired"
    assert _successes(db) == []
    _no_retry(resp)


def test_stale_state_refuses_and_does_not_write(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "stale.db"
    client, store = _client(monkeypatch, db)
    token = str(_prepare(client, "on")["token"])
    store.data[SWITCH] = "1"
    resp = _post_confirm(client, "on", token)
    assert resp.status_code == 409
    assert resp.json()["error"] == "confirm_state_changed"
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 0
    assert _successes(db) == []
    _no_retry(resp)

    store.data[SWITCH] = "1"
    store.data[KILL_SWITCH_REASON_KEY] = "drawdown"
    off = _prepare(client, "off")
    assert off["current"]["reason"] == "drawdown"  # type: ignore[index]
    store.data[KILL_SWITCH_REASON_KEY] = "macro"
    changed = _post_confirm(client, "off", str(off["token"]), reason="reviewed the halt cause")
    assert changed.status_code == 409
    assert changed.json()["error"] == "confirm_state_changed"
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 0


def test_off_without_reason_is_422_after_the_token_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "reason.db"
    client, store = _client(monkeypatch, db)
    assert _post_confirm(client, "on", str(_prepare(client, "on")["token"])).status_code == 200
    skipped = client.post(
        "/kill-switch",
        json={"state": "off", "reason": "no"},
        headers=_headers(),
    )
    assert skipped.status_code == 400
    assert skipped.json()["error"] == "confirm_token_required"
    token = str(_prepare(client, "off")["token"])
    short = _post_confirm(client, "off", token, reason="no")
    assert short.status_code == 422
    assert store.data[SWITCH] == "1"
    empty = _post_confirm(client, "off", str(_prepare(client, "off")["token"]))
    assert empty.status_code == 422
    assert store.data[SWITCH] == "1"
    burned = _post_confirm(client, "off", token, reason="reviewed the halt cause")
    assert burned.status_code == 400
    assert burned.json()["error"] == "confirm_token_invalid_or_expired"
    assert store.data[SWITCH] == "1"
    assert [kind for kind, _payload in _successes(db)] == ["kill_switch_on"]


def test_second_valid_token_is_idempotent_when_already_on(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = tmp_path / "same.db"
    client, store = _client(monkeypatch, db)
    assert _post_confirm(client, "on", str(_prepare(client, "on")["token"])).status_code == 200
    assert store.switch_writes == 1
    again = _post_confirm(client, "on", str(_prepare(client, "on")["token"]))
    assert again.status_code == 200
    assert again.json()["kill_switch"] is True
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 1
    assert len(_successes(db)) == 2


def test_prepare_requires_auth_and_csrf(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "auth.db"
    monkeypatch.setenv("WEB_BASIC_AUTH_USER", "owner")
    monkeypatch.setenv("WEB_BASIC_AUTH_PASSWORD", "pw")
    monkeypatch.delenv("WEB_BASIC_AUTH_DEV_OPEN", raising=False)
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    open_db(db).close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    store = _Redis()
    monkeypatch.setattr("jarvise_web.app._redis", lambda: store)
    client = TestClient(app)
    anon = client.post("/kill-switch/prepare", json={"state": "on"})
    assert anon.status_code == 401
    token = base64.b64encode(b"owner:pw").decode()
    authed = {"Authorization": f"Basic {token}", "Accept": "application/json"}
    no_csrf = client.post("/kill-switch/prepare", json={"state": "on"}, headers=authed)
    assert no_csrf.status_code == 403
    assert no_csrf.json()["detail"] == "csrf"
    ok = client.post("/kill-switch/prepare", json={"state": "on"}, headers=_headers() | authed)
    assert ok.status_code == 200, ok.text
    body = ok.json()
    stored = json.loads(store.data[kill_confirm.confirm_key(body["token"])])
    assert stored["actor"] == "owner"
    assert SWITCH not in store.data
    assert store.switch_writes == 0
    assert _successes(db) == []


def test_live_auth_gap_blocks_before_the_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, store = _client(monkeypatch, tmp_path / "gap.db")
    monkeypatch.setenv("JARVISE_LIVE_TRADING", "1")
    prepared = client.post("/kill-switch/prepare", json={"state": "on"}, headers=_headers())
    assert prepared.status_code == 403
    confirm = client.post(
        "/kill-switch",
        json={"state": "on", "confirm_token": "x"},
        headers=_headers(),
    )
    assert confirm.status_code == 403
    assert SWITCH not in store.data
    assert not any(key.startswith(kill_confirm.CONFIRM_KEY_PREFIX) for key in store.data)


def test_prepare_is_503_when_redis_cannot_be_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, _store = _client(monkeypatch, tmp_path / "down.db")

    class _Down:
        def get(self, key: str) -> str | None:
            del key
            raise ConnectionError("redis down")

        def set(self, *args: object, **kwargs: object) -> None:
            del args, kwargs
            raise AssertionError("prepare must not write")

    monkeypatch.setattr("jarvise_web.app._redis", lambda: _Down())
    resp = client.post("/kill-switch/prepare", json={"state": "on"}, headers=_headers())
    assert resp.status_code == 503
    assert resp.json()["error"] == "kill_confirm_unavailable"
    assert "token" not in resp.json()
    _no_retry(resp)


def test_confirm_is_503_when_the_take_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db = tmp_path / "take.db"
    client, store = _client(monkeypatch, db)
    token = str(_prepare(client, "on")["token"])
    store.fail_take = True
    resp = _post_confirm(client, "on", token)
    assert resp.status_code == 503
    assert resp.json()["error"] == "kill_confirm_unavailable"
    assert store.switch_writes == 0
    assert SWITCH not in store.data
    assert kill_confirm.confirm_key(token) in store.data
    assert _successes(db) == []
    _no_retry(resp)


def test_concurrent_redeem_applies_the_switch_once() -> None:
    store = _Redis()
    issued = kill_confirm.issue_confirm(
        store,
        actor="dev-open",
        action="on",
        current={"engaged": False, "known": True, "reason": None},
        ttl_sec=60,
        word="KILL",
        now_ms=kill_confirm.now_ms(),
    )
    token = str(issued["token"])
    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait(timeout=5)
        try:
            kill_confirm.redeem_confirm(
                store,
                raw_token=token,
                actor="dev-open",
                action="on",
                current={"engaged": False, "known": True, "reason": None},
                now_ms=kill_confirm.now_ms(),
            )
        except kill_confirm.KillConfirmError as exc:
            with lock:
                results.append(exc.code)
            return
        kill_confirm.commit_confirmed_switch(
            store,
            key=SWITCH,
            action="on",
            engaged=False,
        )
        with lock:
            results.append("ok")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert results.count("ok") == 1
    assert store.data[SWITCH] == "1"
    assert store.switch_writes == 1


def test_eval_and_watch_fallbacks_consume_once() -> None:
    class _EvalRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            del ex
            self.data[key] = value

        def getdel(self, key: str) -> str | None:
            del key
            raise RuntimeError("unknown command 'GETDEL'")

        def eval(self, script: str, numkeys: int, key: str) -> str | None:
            assert numkeys == 1
            assert "GET" in script and "DEL" in script
            return self.data.pop(key, None)

    class _WatchRedis:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            del ex
            self.data[key] = value

        def pipeline(self) -> _WatchPipe:
            return _WatchPipe(self)

    class _WatchPipe:
        def __init__(self, parent: _WatchRedis) -> None:
            self.parent = parent
            self.watched = False
            self.queued: list[str] | None = None

        def __enter__(self) -> _WatchPipe:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def watch(self, key: str) -> None:
            del key
            self.watched = True

        def get(self, key: str) -> str | None:
            assert self.watched
            return self.parent.data.get(key)

        def multi(self) -> None:
            self.queued = []

        def delete(self, key: str) -> None:
            assert self.queued is not None
            self.queued.append(key)

        def execute(self) -> list[int]:
            assert self.queued is not None
            for key in self.queued:
                self.parent.data.pop(key, None)
            return [1]

    current = {"engaged": False, "known": True, "reason": None}
    for store in (_EvalRedis(), _WatchRedis()):
        issued = kill_confirm.issue_confirm(
            store,
            actor="dev-open",
            action="on",
            current=current,
            ttl_sec=60,
            word="KILL",
            now_ms=1_000,
        )
        token = str(issued["token"])
        kill_confirm.redeem_confirm(
            store,
            raw_token=token,
            actor="dev-open",
            action="on",
            current=current,
            now_ms=1_000,
        )
        with pytest.raises(kill_confirm.KillConfirmError) as caught:
            kill_confirm.redeem_confirm(
                store,
                raw_token=token,
                actor="dev-open",
                action="on",
                current=current,
                now_ms=1_000,
            )
        assert caught.value.code == "confirm_token_invalid_or_expired"


def test_getdel_failure_does_not_fall_through_to_eval() -> None:
    class _Boom:
        def __init__(self) -> None:
            self.data: dict[str, str] = {}
            self.eval_calls = 0

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            del ex
            self.data[key] = value

        def getdel(self, key: str) -> str | None:
            del key
            raise ConnectionError("redis down")

        def eval(self, script: str, numkeys: int, key: str) -> str | None:
            del script, numkeys, key
            self.eval_calls += 1
            return None

    store = _Boom()
    issued = kill_confirm.issue_confirm(
        store,
        actor="dev-open",
        action="on",
        current={"engaged": False, "known": True, "reason": None},
        ttl_sec=60,
        word="KILL",
        now_ms=1_000,
    )
    with pytest.raises(kill_confirm.KillConfirmUnavailable):
        kill_confirm.redeem_confirm(
            store,
            raw_token=str(issued["token"]),
            actor="dev-open",
            action="on",
            current={"engaged": False, "known": True, "reason": None},
            now_ms=1_000,
        )
    assert store.eval_calls == 0
    assert kill_confirm.confirm_key(str(issued["token"])) in store.data


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 60),
        ("", 60),
        ("nope", 60),
        ("9", 60),
        ("601", 60),
        ("10", 10),
        ("60", 60),
        ("600", 600),
        (" 15 ", 15),
        ("10.5", 60),
    ],
)
def test_ttl_parsing(raw: str | None, expected: int) -> None:
    env: dict[str, str] = {} if raw is None else {kill_confirm.TTL_ENV: raw}
    assert kill_confirm.kill_confirm_ttl_sec(env) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "KILL"),
        ("", "KILL"),
        ("kill", "KILL"),
        ("K", "KILL"),
        ("K" * 17, "KILL"),
        ("HI THERE", "KILL"),
        ("KILL!", "KILL"),
        ("AB", "AB"),
        ("K" * 16, "K" * 16),
        ("STOP", "STOP"),
        (" KILL ", "KILL"),
    ],
)
def test_word_parsing(raw: str | None, expected: str) -> None:
    env: dict[str, str] = {} if raw is None else {kill_confirm.WORD_ENV: raw}
    assert kill_confirm.kill_confirm_word(env) == expected


def test_prepare_returns_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, _store = _client(monkeypatch, tmp_path / "env.db")
    monkeypatch.setenv("JARVISE_KILL_CONFIRM_TTL_SEC", "15")
    monkeypatch.setenv("JARVISE_KILL_CONFIRM_WORD", "STOP")
    before = kill_confirm.now_ms()
    body = _prepare(client, "on")
    after = kill_confirm.now_ms()
    assert body["ttl_sec"] == 15
    assert body["confirm_word"] == "STOP"
    assert before + 15_000 <= int(body["expires_at_ms"]) <= after + 15_000  # type: ignore[arg-type]
    monkeypatch.setenv("JARVISE_KILL_CONFIRM_TTL_SEC", "nope")
    monkeypatch.setenv("JARVISE_KILL_CONFIRM_WORD", "no")
    fallback = _prepare(client, "off")
    assert fallback["ttl_sec"] == 60
    assert fallback["confirm_word"] == "KILL"


def test_automatic_engage_sets_the_key_without_a_confirm_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REDIS_URL", "redis://example.invalid/0")
    store: dict[str, str] = {}

    class _Fake:
        def get(self, key: str) -> str | None:
            return store.get(key)

        def set(self, key: str, value: str) -> None:
            store[key] = value

    monkeypatch.setattr("jarvise_risk.caps._redis_client", lambda url: _Fake())
    monkeypatch.setattr("jarvise_risk.caps.notify_kill_switch", lambda *_args, **_kwargs: True)
    assert engage_kill_switch(reason="risk_cap_breach") is True
    assert store["jarvise:kill_switch"] == "1"
    assert store["jarvise:kill_switch:reason"] == "risk_cap_breach"
    assert not any(key.startswith(kill_confirm.CONFIRM_KEY_PREFIX) for key in store)


def test_user_facing_copy_has_no_retry_word() -> None:
    root = Path(__file__).resolve().parents[1]
    ts = (root / "web/src/lib/killConfirm.ts").read_text(encoding="utf-8")
    py = (root / "src/jarvise_web/kill_confirm.py").read_text(encoding="utf-8")
    dialog = (root / "web/src/components/ui/confirm-dialog.tsx").read_text(encoding="utf-8")
    for message in kill_confirm.user_facing_messages():
        assert message in ts
        assert "ลองใหม่" not in message
        assert "retry" not in message.lower()
    for text in (ts, py, dialog):
        assert "ลองใหม่" not in text
        assert "retry" not in text.lower()
