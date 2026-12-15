"""hermes-ingest POST /review: A7, F5, G1–G4. Gateway HTTP is mocked."""

from __future__ import annotations

import ast
import json
import tempfile
import threading
import time
import uuid
from datetime import datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
from tests.test_compose_env import _service_env

from jarvise_intel import digest as digest_mod
from jarvise_intel.app import MAX_BODY, AdapterConfig, handle_ingest, make_handler
from jarvise_intel.digest import BANGKOK, release_inflight
from jarvise_intel.gateway import RunResult
from jarvise_intel.review import handle_review
from jarvise_intel.review_admission import reset_review_admission, review_handles
from jarvise_intel.review_settings import load_review_settings
from jarvise_intel.ticket import bundle_digest, issue_ticket

TICKET_KEY = "review-ticket-key-test"

ROOT = Path(__file__).resolve().parents[2]
SOURCE_POLICY = ROOT / "config" / "hermes" / "source-policy.json"
REVIEW_KEY = "review-key-12345678"
INGEST_TOKEN = "ingest-token-12345678"
REVIEW_TOKEN = "review-token-12345678"
_FORBIDDEN = {
    "sqlite3",
    "redis",
    "telegram",
    "jarvise_notify",
    "jarvise_ingest",
    "jarvise_assist",
    "jarvise_paper",
    "jarvise_trade",
}
_STORE_ROOT = tempfile.TemporaryDirectory(prefix="review-tickets-")
_REVIEW_SOURCES = (
    ROOT / "src" / "jarvise_intel" / "review.py",
    ROOT / "src" / "jarvise_intel" / "review_settings.py",
    ROOT / "src" / "jarvise_intel" / "review_admission.py",
)


class _Resp:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self.status = 200

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _slot_now(label: str) -> datetime:
    day, hour_s = label.split("T", 1)
    hour = int(hour_s)
    mid = 12 if hour == 7 else 22
    return datetime.fromisoformat(f"{day}T{mid:02d}:00:00").replace(tzinfo=BANGKOK)


def _settings(**extra: str):
    env = {
        "JARVISE_HERMES_REVIEW_API_KEY": REVIEW_KEY,
        "HERMES_PROVIDER": "openrouter",
        "HERMES_REVIEWER_ENABLED": "1",
        "JARVISE_HERMES_REVIEW_TICKET_KEY": TICKET_KEY,
        "JARVISE_HERMES_REVIEW_TICKET_DIR": f"{_STORE_ROOT.name}/{uuid.uuid4().hex}",
        # Round 7 HIGH: the path Hermes serves. Tests that need an unsafe or
        # missing file override JARVISE_HERMES_REVIEW_PROFILE_CONFIG.
        "JARVISE_HERMES_REVIEW_PROFILE_CONFIG": str(
            ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"
        ),
    }
    env.update(extra)
    return load_review_settings(env)


def _ticket(
    *,
    bundle: Any = None,
    claim_id: str | None = None,
    attempt: str = "primary",
    model: str = "gpt-6.2-sol",
    now_ms: int = 1_700_000_000_000,
    ttl_s: int = 600,
    max_tokens: int = 66_666,
) -> str:
    """A signed ticket bound to *bundle* (default ``{"a": 1}``) and a fresh claim."""
    return issue_ticket(
        key=TICKET_KEY,
        signal_id="sig",
        claim_id=uuid.uuid4().hex if claim_id is None else claim_id,
        attempt=attempt,
        model=model,
        now_ms=now_ms,
        ttl_s=ttl_s,
        bundle_sha256=bundle_digest({"a": 1} if bundle is None else bundle),
        max_tokens=max_tokens,
    )


def _attach(settings: Any, body: dict[str, Any]) -> dict[str, Any]:
    if "ticket" in body:
        return body
    attempt = "fallback" if body.get("fallback") is True else "primary"
    model = settings.fallback_model if attempt == "fallback" else settings.model
    bundle = body.get("bundle")
    ticket = _ticket(bundle=bundle if isinstance(bundle, dict) else {}, attempt=attempt, model=model)
    merged = dict(body)
    merged["ticket"] = ticket
    return merged


def _review(settings: Any, body: dict[str, Any], **kwargs: Any) -> tuple[int, dict[str, Any]]:
    kwargs.setdefault("now_ms", 1_700_000_000_000)
    return handle_review(settings, _attach(settings, body), **kwargs)


def _opener(model: str, calls: list[Any]):
    def opener(request: Any, _timeout: float) -> _Resp:
        calls.append(request)
        if request.get_method() == "POST":
            return _Resp(b'{"run_id":"run-1"}')
        if request.get_method() == "GET":
            body = {
                "run_id": "run-1",
                "status": "completed",
                "output": '{"verdict":"pass"}',
                "usage": {"cost_usd": 0.01},
                "runtime": {"provider": "openrouter", "model": model},
            }
            return _Resp(json.dumps(body).encode("utf-8"))
        return _Resp(b'{"status":"completed","run_id":"run-1"}')

    return opener


def _post(port: int, path: str, body: bytes, token: str | None) -> tuple[int, dict[str, Any]]:
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8"))
    finally:
        conn.close()


def _serve(cfg: AdapterConfig) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server: ThreadingHTTPServer, thread: threading.Thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(2)


def _imported(source: str) -> set[str]:
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".", 1)[0])
    return names


def _called(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def _assert_review_imports(source: str) -> None:
    hit = _imported(source) & _FORBIDDEN
    if hit:
        raise AssertionError("forbidden:" + ",".join(sorted(hit)))
    shared = _called(source) & {"try_acquire_inflight", "release_inflight"}
    if shared:
        raise AssertionError("review path shares the ingest lock")


def test_a7_f5_url_uses_reviewer_profile_and_empty_profile_makes_no_call() -> None:
    calls: list[Any] = []
    code, body = _review(
        _settings(),
        {"bundle": {"symbol": "BTCUSDT"}},
        open_url=_opener("gpt-6.2-sol", calls),
    )
    assert code == 200
    assert body["ok"] is True
    assert body["raw"] == '{"verdict":"pass"}'
    assert body["run_id"] == "run-1"
    assert body["model"] == "gpt-6.2-sol"
    assert body["usage"]["cost_usd"] == 0.01
    path = urlparse(calls[0].full_url).path
    assert path.startswith("/p/reviewer/")
    assert path != "/v1/runs"
    posted = json.loads(calls[0].data)
    assert posted["model"] == "gpt-6.2-sol"

    calls.clear()
    code, body = _review(
        _settings(JARVISE_HERMES_REVIEW_PROFILE=""),
        {"bundle": {"symbol": "BTCUSDT"}},
        open_url=_opener("gpt-6.2-sol", calls),
    )
    assert code == 200
    assert body["verdict"] == "cannot_assess"
    assert body["error"] == "profile_or_key"
    assert calls == []

    calls.clear()
    empty_key = load_review_settings(
        {
            "HERMES_PROVIDER": "openrouter",
            "HERMES_REVIEWER_ENABLED": "1",
            "JARVISE_HERMES_REVIEW_TICKET_KEY": TICKET_KEY,
            "JARVISE_HERMES_REVIEW_TICKET_DIR": f"{_STORE_ROOT.name}/{uuid.uuid4().hex}",
        }
    )
    code, body = _review(empty_key, {"bundle": {}}, open_url=_opener("gpt-6.2-sol", calls))
    assert code == 200
    assert body["error"] == "profile_or_key"
    assert calls == []

    blocked = _settings(JARVISE_HERMES_GATEWAY_URL="http://hermes:8642/v1")
    assert blocked.runs_base() is None
    code, body = _review(blocked, {"bundle": {}}, open_url=_opener("gpt-6.2-sol", calls))
    assert code == 200
    assert body["error"] == "profile_or_key"
    assert calls == []


def test_g1_review_body_limit_and_ingest_stays_4096(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert load_review_settings({}).max_body_bytes == 65536
    assert MAX_BODY == 4096
    _arm_adapter(tmp_path, monkeypatch)
    monkeypatch.delenv("REVIEWER_MAX_BODY_BYTES", raising=False)
    calls: list[Any] = []
    cfg = AdapterConfig()
    cfg.review_open_url = _opener("gpt-6.2-sol", calls)
    assert cfg.review.max_body_bytes == 65536
    server, thread = _serve(cfg)
    port = server.server_address[1]
    try:
        now_ms = int(time.time() * 1000)
        ticket = _ticket(bundle={"note": "x" * 5000}, now_ms=now_ms)
        wide = json.dumps({"bundle": {"note": "x" * 5000}, "ticket": ticket}).encode("utf-8")
        assert 4096 < len(wide) <= 65536
        status, body = _post(port, "/v2/review", wide, REVIEW_TOKEN)
        assert status == 200
        assert body["ok"] is True
        assert urlparse(calls[0].full_url).path.startswith("/p/reviewer/")

        status, body = _post(port, "/v2/review", b"x" * 65537, REVIEW_TOKEN)
        assert status == 413
        assert body["verdict"] == "cannot_assess"
        assert body["error"] == "body_too_large"

        status, body = _post(port, "/ingest", b"x" * 4096, INGEST_TOKEN)
        assert status == 400
        assert body == {"ok": False, "error": "invalid_json"}
        assert "verdict" not in body

        status, body = _post(port, "/ingest", b"x" * 4097, INGEST_TOKEN)
        assert status == 413
        assert body == {"ok": False, "error": "body_too_large"}
        assert "verdict" not in body
    finally:
        _stop(server, thread)


def test_g2_review_and_ingest_run_together(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _arm_adapter(tmp_path, monkeypatch)
    reset_review_admission()
    release_inflight()
    arrived = threading.Event()
    release = threading.Event()
    state = {"n": 0}
    lock = threading.Lock()
    results: dict[str, tuple[int, dict[str, Any]]] = {}
    errors: list[BaseException] = []

    def mark() -> None:
        with lock:
            state["n"] += 1
            if state["n"] >= 2:
                arrived.set()
        if not release.wait(5):
            raise TimeoutError("release")

    def fake_ingest(*_args: Any, **_kwargs: Any) -> RunResult:
        mark()
        return RunResult(
            run_id="ingest-run",
            status="completed",
            output=json.dumps({"no_news": True, "items": []}),
            usage={},
            runtime={"provider": "openrouter", "model": "test-model"},
            raw={},
        )

    def review_open(request: Any, _timeout: float) -> _Resp:
        if request.get_method() == "POST":
            mark()
            return _Resp(b'{"run_id":"review-run"}')
        if request.get_method() == "GET":
            body = {
                "run_id": "review-run",
                "status": "completed",
                "output": '{"verdict":"pass"}',
                "usage": {"cost_usd": 0.01},
                "runtime": {"provider": "openrouter", "model": "gpt-6.2-sol"},
            }
            return _Resp(json.dumps(body).encode("utf-8"))
        return _Resp(b'{"status":"completed","run_id":"review-run"}')

    monkeypatch.setattr("jarvise_intel.app.run_research", fake_ingest)
    cfg = AdapterConfig()
    cfg.now = _slot_now("2026-11-26T07")
    cfg.review_open_url = review_open

    def run_ingest() -> None:
        try:
            results["ingest"] = handle_ingest(cfg, {"slot": "2026-11-26T07"})
        except BaseException as exc:
            errors.append(exc)
            arrived.set()

    def run_review() -> None:
        try:
            results["review"] = _review(
                cfg.review,
                {"bundle": {"symbol": "BTCUSDT"}},
                open_url=review_open,
            )
        except BaseException as exc:
            errors.append(exc)
            arrived.set()

    ingest_thread = threading.Thread(target=run_ingest)
    review_thread = threading.Thread(target=run_review)
    try:
        ingest_thread.start()
        review_thread.start()
        assert arrived.wait(5), errors
        assert digest_mod._INFLIGHT_HANDLE is not None
        held = review_handles()
        assert len(held) == 1
        assert held[0] is not digest_mod._INFLIGHT_HANDLE
    finally:
        release.set()
        ingest_thread.join(5)
        review_thread.join(5)
        reset_review_admission()
        release_inflight()
    assert errors == []
    assert results["ingest"][0] == 200
    assert results["ingest"][1]["ok"] is True
    assert results["review"][0] == 200
    assert results["review"][1]["ok"] is True
    assert review_handles() == ()


def test_g3_review_and_ingest_tokens_are_separate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _arm_adapter(tmp_path, monkeypatch)
    cfg = AdapterConfig()
    cfg.review_open_url = _opener("gpt-6.2-sol", [])
    server, thread = _serve(cfg)
    port = server.server_address[1]
    try:
        status, body = _post(port, "/v2/review", b"{}", None)
        assert status == 401
        assert body["error"] == "unauthorized"

        status, body = _post(port, "/v2/review", b"{}", INGEST_TOKEN)
        assert status == 401

        status, body = _post(port, "/v2/review", b"{}", REVIEW_TOKEN)
        # The bearer passes. The missing ticket is a 401 of its own (N2).
        assert body["error"] != "unauthorized"
        assert body["error"] == "ticket"

        status, body = _post(port, "/ingest", b"{}", REVIEW_TOKEN)
        assert status == 401

        status, body = _post(port, "/ingest", b"{}", INGEST_TOKEN)
        assert status != 401
    finally:
        _stop(server, thread)


def test_g4_model_must_match_the_requested_model() -> None:
    calls: list[Any] = []
    code, body = _review(
        _settings(),
        {"bundle": {"a": 1}, "model": "gpt-other"},
        open_url=_opener("gpt-6.2-sol", calls),
    )
    assert code == 200
    assert body["ok"] is True
    assert json.loads(calls[0].data)["model"] == "gpt-6.2-sol"

    calls.clear()
    code, body = _review(
        _settings(),
        {"bundle": {"a": 1}, "fallback": True},
        open_url=_opener("gpt-6.1-sol", calls),
    )
    assert body["ok"] is True
    assert body["model"] == "gpt-6.1-sol"
    assert json.loads(calls[0].data)["model"] == "gpt-6.1-sol"

    calls.clear()
    code, body = _review(
        _settings(),
        {"bundle": {"a": 1}},
        open_url=_opener("gpt-6.1-sol", calls),
    )
    assert code == 200
    assert body["verdict"] == "cannot_assess"
    assert body["error"] == "model_mismatch"
    assert calls

    calls.clear()
    code, body = _review(
        _settings(),
        {"bundle": {"a": 1}, "fallback": True},
        open_url=_opener("gpt-6.2-sol", calls),
    )
    assert code == 200
    assert body["error"] == "model_mismatch"
    assert calls


def test_g4_third_model_is_cannot_assess() -> None:
    calls: list[Any] = []
    code, body = _review(
        _settings(),
        {"bundle": {"a": 1}},
        open_url=_opener("gpt-other", calls),
    )
    assert code == 200
    assert body["verdict"] == "cannot_assess"
    assert body["error"] == "model_mismatch"
    assert body["raw"] is None
    assert calls

    calls.clear()
    _code, body = _review(
        _settings(),
        {"bundle": {"a": 1}},
        open_url=_opener("prefix/gpt-6.2-sol", calls),
    )
    assert body["error"] == "model_mismatch"
    assert calls


def test_f5_review_path_has_no_db_or_telegram() -> None:
    for path in _REVIEW_SOURCES:
        _assert_review_imports(path.read_text(encoding="utf-8"))
    review = _REVIEW_SOURCES[0].read_text(encoding="utf-8")
    assert "try_acquire_inflight" not in review
    assert "_INFLIGHT_HANDLE" not in review


def test_f5_sqlite_import_is_detected() -> None:
    source = _REVIEW_SOURCES[0].read_text(encoding="utf-8") + "\nimport sqlite3\n"
    with pytest.raises(AssertionError, match="sqlite3"):
        _assert_review_imports(source)
    locked = _REVIEW_SOURCES[0].read_text(encoding="utf-8") + "\ntry_acquire_inflight()\n"
    with pytest.raises(AssertionError, match="ingest lock"):
        _assert_review_imports(locked)


def test_compose_names_review_env_without_values() -> None:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    ingest = _service_env(text, "hermes-ingest")
    expected = {
        "JARVISE_HERMES_REVIEW_API_KEY": "${JARVISE_HERMES_REVIEW_API_KEY:-}",
        "JARVISE_HERMES_REVIEW_TOKEN": "${JARVISE_HERMES_REVIEW_TOKEN:-}",
        "JARVISE_HERMES_REVIEW_PROFILE": "${JARVISE_HERMES_REVIEW_PROFILE-reviewer}",
        "REVIEWER_MAX_BODY_BYTES": "${REVIEWER_MAX_BODY_BYTES:-}",
        "REVIEWER_MAX_CONCURRENCY": "${REVIEWER_MAX_CONCURRENCY:-}",
        "REVIEWER_TIMEOUT_S": "${REVIEWER_TIMEOUT_S:-}",
        "JARVISE_HERMES_REVIEW_TICKET_KEY": "${JARVISE_HERMES_REVIEW_TICKET_KEY:-}",
        "HERMES_REVIEWER_ENABLED": "${HERMES_REVIEWER_ENABLED:-}",
        "HERMES_REVIEWER_MODEL": "${HERMES_REVIEWER_MODEL:-}",
        "HERMES_REVIEWER_FALLBACK_MODEL": "${HERMES_REVIEWER_FALLBACK_MODEL:-}",
    }
    for key, value in expected.items():
        assert ingest[key] == value
        assert "sk-" not in value


def _arm_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    prompt = tmp_path / "prompt.md"
    prompt.write_text("fixed prompt", encoding="utf-8")
    monkeypatch.setenv("JARVISE_HERMES_INGEST_TOKEN", INGEST_TOKEN)
    monkeypatch.setenv("JARVISE_HERMES_API_KEY", "api-key-12345678")
    monkeypatch.setenv("HERMES_PROVIDER", "openrouter")
    monkeypatch.setenv("HERMES_MODEL", "test-model")
    monkeypatch.setenv("JARVISE_HERMES_DIGEST_DIR", str(tmp_path / "pilot-digests"))
    monkeypatch.setenv("JARVISE_HERMES_STATE_DIR", str(tmp_path / "adapter"))
    monkeypatch.setenv("JARVISE_HERMES_PROMPT_PATH", str(prompt))
    monkeypatch.setenv("JARVISE_HERMES_SOURCE_POLICY", str(SOURCE_POLICY))
    monkeypatch.setenv("JARVISE_HERMES_SHARED_LOCK", str(tmp_path / "locks" / "shared.lock"))
    monkeypatch.setenv("JARVISE_HERMES_REVIEW_TOKEN", REVIEW_TOKEN)
    monkeypatch.setenv("JARVISE_HERMES_REVIEW_API_KEY", REVIEW_KEY)
    monkeypatch.setenv("JARVISE_HERMES_REVIEW_TICKET_KEY", TICKET_KEY)
    monkeypatch.setenv("HERMES_REVIEWER_ENABLED", "1")
    monkeypatch.setenv(
        "JARVISE_HERMES_REVIEW_PROFILE_CONFIG",
        str(ROOT / "config" / "hermes" / "profiles" / "reviewer" / "config.yaml"),
    )
    monkeypatch.delenv("JARVISE_HERMES_REVIEW_PROFILE", raising=False)
    monkeypatch.delenv("REVIEWER_MODEL", raising=False)
    monkeypatch.delenv("REVIEWER_FALLBACK_MODEL", raising=False)
    monkeypatch.delenv("HERMES_REVIEWER_MODEL", raising=False)
    monkeypatch.delenv("HERMES_REVIEWER_FALLBACK_MODEL", raising=False)


def test_disabled_profile_default_and_token_reuse_make_no_call() -> None:
    calls: list[Any] = []
    code, body = _review(
        _settings(HERMES_REVIEWER_ENABLED="0"),
        {"bundle": {"a": 1}},
        open_url=_opener("gpt-6.2-sol", calls),
    )
    assert code == 200
    assert body["error"] == "disabled"
    assert calls == []

    calls.clear()
    named = _settings(JARVISE_HERMES_REVIEW_PROFILE="default")
    assert named.profile == "default"
    assert named.runs_base() is None
    code, body = _review(named, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    assert body["error"] == "profile_or_key"
    assert calls == []

    calls.clear()
    reused = _settings(
        JARVISE_HERMES_REVIEW_TOKEN="same-token-value1",
        JARVISE_HERMES_INGEST_TOKEN="same-token-value1",
    )
    code, body = _review(reused, {"bundle": {"a": 1}}, open_url=_opener("gpt-6.2-sol", calls))
    assert body["error"] == "token_reuse"
    assert calls == []


def test_ticket_gates_the_call_and_ignores_the_fallback_bit() -> None:
    calls: list[Any] = []
    code, body = handle_review(
        _settings(),
        {"bundle": {"a": 1}},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert body["error"] == "ticket"
    assert calls == []

    short = _settings(JARVISE_HERMES_REVIEW_TICKET_KEY="too-short")
    code, body = handle_review(
        short,
        {"bundle": {"a": 1}, "ticket": "anything"},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert body["error"] == "ticket_key"
    assert calls == []

    bad_model = _ticket(model="prefix/gpt-6.2-sol")
    code, body = handle_review(
        _settings(),
        {"bundle": {"a": 1}, "ticket": bad_model},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert body["error"] == "model"
    assert calls == []

    expired = _ticket(now_ms=1_000, ttl_s=1)
    code, body = handle_review(
        _settings(),
        {"bundle": {"a": 1}, "ticket": expired},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=10_000,
    )
    assert body["error"] == "ticket"
    assert calls == []

    primary = _ticket()
    code, body = handle_review(
        _settings(),
        {"bundle": {"a": 1}, "fallback": True, "ticket": primary},
        open_url=_opener("gpt-6.2-sol", calls),
        now_ms=1_700_000_000_000,
    )
    assert body["ok"] is True
    assert json.loads(calls[0].data.decode("utf-8"))["model"] == "gpt-6.2-sol"


def test_transport_timeout_keeps_an_accepted_run_id() -> None:
    def opener(request: Any, _timeout: float) -> _Resp:
        if request.get_method() == "POST":
            return _Resp(b'{"run_id":"run-kept"}')
        raise TimeoutError("slow")

    code, body = _review(_settings(), {"bundle": {"a": 1}}, open_url=opener)
    assert code == 200
    assert body["verdict"] == "cannot_assess"
    assert body["error"] == "transport"
    assert body["run_id"] == "run-kept"
