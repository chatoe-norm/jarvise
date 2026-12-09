"""Owner written review: EV-gate reset and kill-switch clear."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from tests.web_csrf import ops_csrf_headers

from jarvise_ingest.db import open_db
from jarvise_paper.cli import run
from jarvise_paper.feedback import (
    latch_ev_gate,
    list_owner_decisions,
    read_ev_gate_latch,
    reset_ev_gate_latch,
)
from jarvise_web import kill_confirm
from jarvise_web.app import app


def _eval_apply(store: object, script: str, numkeys: int, args: tuple[object, ...]) -> str:
    """Compare-and-apply for fakes that have no Lua. The write still goes through ``set``."""
    del script
    switch_key = str(args[0])
    reason_key = str(args[1])
    snap_on = str(args[numkeys])
    snap_reason = str(args[numkeys + 1])
    target = str(args[numkeys + 2])
    outcome, write = kill_confirm._plan_apply(
        store.get(switch_key),  # type: ignore[attr-defined]
        store.get(reason_key),  # type: ignore[attr-defined]
        snap_on=snap_on,
        snap_reason=snap_reason,
        target=target,
    )
    if write is not None:
        store.set(switch_key, write)  # type: ignore[attr-defined]
    return outcome


class _Redis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        del ex
        self.data[key] = value

    def get(self, key: str) -> str | None:
        return self.data.get(key)

    def getdel(self, key: str) -> str | None:
        return self.data.pop(key, None)

    def eval(self, script: str, numkeys: int, *args: object) -> str:
        return _eval_apply(self, script, numkeys, args)


def _prepare_token(client: TestClient, state: str, headers: dict[str, str]) -> str:
    prepared = client.post("/kill-switch/prepare", json={"state": state}, headers=headers)
    assert prepared.status_code == 200, prepared.text
    token = prepared.json()["token"]
    assert isinstance(token, str) and token
    return token


def _confirm(
    client: TestClient,
    state: str,
    headers: dict[str, str],
    *,
    reason: str | None = None,
) -> object:
    token = _prepare_token(client, state, headers)
    body: dict[str, str] = {"state": state, "confirm_token": token}
    if reason is not None:
        body["reason"] = reason
    return client.post("/kill-switch", json=body, headers=headers)


def test_reset_rejects_short_reason_and_logs_the_sample(tmp_path: Path) -> None:
    conn = open_db(tmp_path / "owner.db")
    latch_ev_gate(conn, at_ms=1_000, reason="auto_ev_gate", n=10, ev=-0.65)
    try:
        reset_ev_gate_latch(conn, reason="too short", at_ms=2_000)
    except ValueError as exc:
        assert "10" in str(exc)
    else:
        raise AssertionError("short reason must be refused")
    assert read_ev_gate_latch(conn) is not None
    reset_ev_gate_latch(conn, reason="owner reviewed the sample", at_ms=2_000)
    assert read_ev_gate_latch(conn) is None
    row = list_owner_decisions(conn, limit=1)[0]
    assert row["kind"] == "ev_gate_reset"
    assert row["reason"] == "owner reviewed the sample"
    payload = conn.execute("SELECT payload_json FROM owner_decision_log").fetchone()[0]
    assert '"sample_n":10' in payload
    assert "-0.65" in payload
    conn.close()


def test_cli_reset_requires_a_long_reason(tmp_path: Path) -> None:
    db = tmp_path / "cli.db"
    conn = open_db(db)
    latch_ev_gate(conn, at_ms=1_000, reason="auto_ev_gate", n=10, ev=-0.65)
    conn.close()
    assert run(["ev-gate", "reset", "--confirm", "--db", str(db)]) == 2
    assert run(["ev-gate", "reset", "--confirm", "--reason", "short", "--db", str(db)]) == 2
    assert run(["ev-gate", "reset", "--confirm", "--reason", "   ", "--db", str(db)]) == 2
    conn = open_db(db)
    assert read_ev_gate_latch(conn) is not None
    conn.close()
    assert (
        run(
            [
                "ev-gate",
                "reset",
                "--confirm",
                "--reason",
                "owner reviewed the sample",
                "--db",
                str(db),
                "--json",
            ]
        )
        == 0
    )
    conn = open_db(db)
    assert read_ev_gate_latch(conn) is None
    assert list_owner_decisions(conn)[0]["kind"] == "ev_gate_reset"
    conn.close()


def _client(monkeypatch, db: Path) -> tuple[TestClient, _Redis]:
    monkeypatch.delenv("WEB_BASIC_AUTH_USER", raising=False)
    monkeypatch.delenv("WEB_BASIC_AUTH_PASSWORD", raising=False)
    monkeypatch.setenv("WEB_BASIC_AUTH_DEV_OPEN", "1")
    monkeypatch.delenv("JARVISE_LIVE_TRADING", raising=False)
    open_db(db).close()
    monkeypatch.setenv("JARVISE_DB", str(db))
    store = _Redis()
    monkeypatch.setattr("jarvise_web.app._redis", lambda: store)
    return TestClient(app), store


def test_api_reset_returns_422_until_the_reason_is_long(monkeypatch, tmp_path: Path) -> None:
    db = tmp_path / "api.db"
    client, _store = _client(monkeypatch, db)
    conn = open_db(db)
    latch_ev_gate(conn, at_ms=1_000, reason="auto_ev_gate", n=10, ev=-0.65)
    conn.close()
    headers = ops_csrf_headers()
    missing = client.post("/api/paper/ev-gate/reset", json={"confirm": True}, headers=headers)
    assert missing.status_code == 422
    short = client.post(
        "/api/paper/ev-gate/reset", json={"confirm": True, "reason": "short"}, headers=headers
    )
    assert short.status_code == 422
    blank = client.post("/api/paper/ev-gate/reset", json={"confirm": True, "reason": "   "}, headers=headers)
    assert blank.status_code == 422
    conn = open_db(db)
    assert read_ev_gate_latch(conn) is not None
    conn.close()
    ok = client.post(
        "/api/paper/ev-gate/reset",
        json={"confirm": True, "reason": "owner reviewed the sample"},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.json()["latched"] is False


def test_kill_switch_engage_is_never_blocked_by_a_missing_reason(monkeypatch, tmp_path: Path) -> None:
    client, store = _client(monkeypatch, tmp_path / "ks.db")
    headers = ops_csrf_headers({"Accept": "application/json"})
    engaged = _confirm(client, "on", headers)
    assert engaged.status_code == 200
    assert engaged.json()["kill_switch"] is True
    assert store.data["jarvise:kill_switch"] == "1"
    refused = _confirm(client, "off", headers, reason="no")
    assert refused.status_code == 422
    assert store.data["jarvise:kill_switch"] == "1"
    empty = _confirm(client, "off", headers)
    assert empty.status_code == 422
    assert store.data["jarvise:kill_switch"] == "1"
    cleared = _confirm(client, "off", headers, reason="reviewed the halt cause")
    assert cleared.status_code == 200
    assert cleared.json()["kill_switch"] is False
    assert store.data["jarvise:kill_switch"] == "0"
    conn = open_db(tmp_path / "ks.db")
    rows = list_owner_decisions(conn, limit=10)
    assert rows[0]["kind"] == "kill_switch_off"
    assert rows[0]["reason"] == "reviewed the halt cause"
    payloads = {
        row[0]: row[1] for row in conn.execute("SELECT kind, payload_json FROM owner_decision_log").fetchall()
    }
    assert '"ok":true' in payloads["kill_switch_off"]
    assert '"ok":true' in payloads["kill_switch_on"]
    assert any(row["kind"] == "kill_switch_on" and not row["reason"] for row in rows)
    conn.close()


def test_kill_switch_engage_survives_a_log_failure(monkeypatch, tmp_path: Path) -> None:
    client, store = _client(monkeypatch, tmp_path / "ks-fail.db")

    def _boom(_path: Path):
        raise OSError("ledger busy")

    monkeypatch.setattr("jarvise_web.app.open_db", _boom)
    engaged = _confirm(client, "on", ops_csrf_headers({"Accept": "application/json"}))
    assert engaged.status_code == 200
    assert store.data["jarvise:kill_switch"] == "1"


def test_kill_switch_off_logs_failure_without_clearing(monkeypatch, tmp_path: Path) -> None:
    client, store = _client(monkeypatch, tmp_path / "ks-redis.db")
    headers = ops_csrf_headers({"Accept": "application/json"})
    assert _confirm(client, "on", headers).status_code == 200
    assert store.data["jarvise:kill_switch"] == "1"
    token = _prepare_token(client, "off", headers)

    class _Down:
        def __init__(self, data: dict[str, str]) -> None:
            self.data = data

        def get(self, key: str) -> str | None:
            return self.data.get(key)

        def getdel(self, key: str) -> str | None:
            return self.data.pop(key, None)

        def set(self, key: str, value: str, ex: int | None = None) -> None:
            del ex
            if key == "jarvise:kill_switch":
                raise ConnectionError("redis down")
            self.data[key] = value

        def eval(self, script: str, numkeys: int, *args: object) -> str:
            return _eval_apply(self, script, numkeys, args)

    monkeypatch.setattr("jarvise_web.app._redis", lambda: _Down(store.data))
    failed = client.post(
        "/kill-switch",
        json={"state": "off", "reason": "reviewed the halt cause", "confirm_token": token},
        headers=headers,
    )
    assert failed.status_code == 500
    assert store.data["jarvise:kill_switch"] == "1"
    conn = open_db(tmp_path / "ks-redis.db")
    kind, payload = conn.execute(
        "SELECT kind, payload_json FROM owner_decision_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert kind == "kill_switch_off"
    assert payload == '{"ok":false,"error":"ConnectionError"}'
    conn.close()
