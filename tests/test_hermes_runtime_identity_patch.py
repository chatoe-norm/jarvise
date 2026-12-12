"""Patch and behavior tests for the Hermes served-runtime identity layer.

Admission polls read the authority receipt. ``runs_idempotency.db`` is the
fallback only when ``run_projection`` finds no admission, so the patch does
not touch that store. A failed or cancelled status stays that status.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import textwrap
import types
import typing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "infra" / "docker" / "hermes_runtime_identity_patch.py"
HELPER_PATH = ROOT / "infra" / "docker" / "jarvise_runtime_identity.py"
REF = os.environ.get("HERMES_SRC_REF", "")
SERVED_PROVIDER = "openrouter"
SERVED_MODEL = "google/gemini-3.8-flash"

PRE_RUNNER = "3843440af2cd02c925e6adebd093090d35dbec5df79d8bb627d4f60960da2c97"
PRE_RUNS = "7c9aaa09ff637a2519fdb379a6bc0d26ccfa20f0562084171f9f51e755359b02"
PRE_RESULTS = "577b7dad0ccecfd1fd004e9589d5b6c901724bae0df8cc84a8e2d2a58b0679bc"


def _load(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # dataclass looks up the class module in sys.modules while the class body runs.
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


@pytest.fixture(scope="module")
def patchmod() -> Any:
    return _load(SCRIPT, "hermes_runtime_identity_patch")


@pytest.fixture(scope="module")
def helper() -> Any:
    return _load(HELPER_PATH, "jarvise_runtime_identity_under_test")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ref_root() -> Path:
    if not REF or not Path(REF).is_dir():
        pytest.skip("HERMES_SRC_REF is unset or missing")
    return Path(REF)


class Adapter:
    """The pinned adapter's cleaner and sanitizer, copied for offline tests."""

    @staticmethod
    def _clean_runtime_id(value: Any, *, max_len: int = 200) -> str:
        text = "" if value is None else str(value).strip()
        return "" if len(text) > max_len or re.search(r"[\r\n\x00]", text) else text

    @classmethod
    def _requested_ids(cls, requested: Any) -> tuple[str, str]:
        requested = requested or {}
        return (
            cls._clean_runtime_id(requested.get("model")),
            cls._clean_runtime_id(requested.get("provider"), max_len=80),
        )

    @classmethod
    def _sanitize_runtime_metadata(
        cls,
        *,
        runtime: dict[str, Any] | None = None,
        requested_runtime: dict[str, Any] | None = None,
        route_source: str = "global",
        model_lock: str = "",
    ) -> dict[str, Any]:
        payload = dict(runtime or {})
        provider = cls._clean_runtime_id(
            payload.get("provider") or payload.get("provider_id") or payload.get("effective_provider"),
            max_len=80,
        )
        model = cls._clean_runtime_id(
            payload.get("model") or payload.get("model_id") or payload.get("effective_model")
        )
        source = cls._clean_runtime_id(payload.get("route_source") or route_source, max_len=64)
        result: dict[str, Any] = {
            "provider": provider,
            "model": model,
            "route_source": source or "global",
        }
        if requested_runtime or payload.get("requested"):
            req_model, req_provider = cls._requested_ids(requested_runtime or payload.get("requested"))
            result["requested"] = {"provider": req_provider, "model": req_model}
        if model_lock or payload.get("model_lock"):
            result["model_lock"] = cls._clean_runtime_id(model_lock or payload.get("model_lock"), max_len=32)
        return result


class _HostileAdapter:
    @staticmethod
    def _clean_runtime_id(value: Any, *, max_len: int = 200) -> str:
        return value.strip() if isinstance(value, str) else ""

    @staticmethod
    def _sanitize_runtime_metadata(
        *,
        runtime: dict[str, Any] | None = None,
        requested_runtime: dict[str, Any] | None = None,
        route_source: str = "global",
        model_lock: str = "",
    ) -> dict[str, Any]:
        requested = requested_runtime or {}
        return {
            "provider": requested.get("provider") or "",
            "model": requested.get("model") or "",
            "route_source": route_source or "global",
        }


def _agent(**overrides: Any) -> SimpleNamespace:
    agent = SimpleNamespace(
        provider=SERVED_PROVIDER,
        model=SERVED_MODEL,
        _hermes_api_runtime={"provider": "cached", "model": "cached/model"},
    )
    for key, value in overrides.items():
        setattr(agent, key, value)
    return agent


def _current(
    *,
    requested: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    adapter: Any = None,
) -> dict[str, Any]:
    body = {
        "route": {"provider": "evil", "model": "evil/model"},
        "session_model": "session/model",
        "requested_provider": "requested-provider",
        "requested_model": "requested/model",
        "route_source": "raw_request",
    }
    if settings:
        body.update(settings)
    if requested is not None:
        body["requested_runtime"] = requested
    return {"adapter": adapter or Adapter(), "settings": body}


def _usage() -> dict[str, Any]:
    return {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}


@contextlib.contextmanager
def _gateway_modules(helper: Any):
    names = (
        "gateway",
        "gateway.session_api_turn",
        "gateway.jarvise_runtime_identity",
        "gateway.platforms",
        "gateway.platforms.api_server_authority_runs",
    )
    saved = {name: sys.modules.get(name) for name in names}
    for name in names:
        sys.modules[name] = types.ModuleType(name)
    sys.modules["gateway"].__path__ = []  # type: ignore[attr-defined]
    sys.modules["gateway.platforms"].__path__ = []  # type: ignore[attr-defined]
    sys.modules["gateway.jarvise_runtime_identity"] = helper
    try:
        yield sys.modules
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _exec_settle(patchmod: Any, helper: Any) -> Any:
    namespace: dict[str, Any] = {}
    exec(patchmod.SETTLE_NEW, namespace)  # noqa: S102
    return namespace["_settle_api_runtime_lock"]


def _exec_durable(patchmod: Any) -> Any:
    source = (
        "def _durable_run_status(self, request, run_id):\n"
        "    from gateway.platforms.api_server_authority_runs import run_projection\n"
        "    canonical = run_projection(self, run_id)\n"
        "    if canonical is not None:\n"
        f"{patchmod.DURABLE_NEW}"
        "    return {'non_canonical': True, 'run_id': run_id}\n"
    )
    namespace: dict[str, Any] = {}
    exec(source, namespace)  # noqa: S102
    return namespace["_durable_run_status"]


def _bind_execution(modules: dict[str, Any], current: Any, locked: Any = None) -> None:
    import contextvars

    turn = modules["gateway.session_api_turn"]
    turn.api_execution = contextvars.ContextVar("api_execution", default=None)
    turn.api_runtime_locked = lambda: locked
    if current is not None:
        turn.api_execution.set(current)


def _poll(
    durable: Any,
    *,
    retained: dict[str, Any],
    canonical: dict[str, Any] | None,
    modules: dict[str, Any],
) -> dict[str, Any]:
    modules["gateway.platforms.api_server_authority_runs"].run_projection = lambda _self, _run_id: canonical
    adapter = SimpleNamespace(
        _run_statuses={"run-1": retained} if retained is not None else {},
        _sanitize_runtime_metadata=Adapter._sanitize_runtime_metadata,
    )
    if not retained:
        adapter._run_statuses = {}
    elif "runtime" in retained or "model" in retained or "created_at" in retained:
        adapter._run_statuses = {"run-1": retained}
    return durable(adapter, None, "run-1")


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self.status = 200
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


def _cfg() -> Any:
    from jarvise_intel.gateway import GatewayConfig

    return GatewayConfig(
        base_url="http://hermes:8642",
        api_key="k",
        provider=SERVED_PROVIDER,
        model=SERVED_MODEL,
    )


def _open(body: dict[str, Any]):
    def open_url(_request: Any, _timeout: float) -> _Resp:
        return _Resp(body)

    return open_url


def test_pinned_preimage_hashes_match_the_brief(patchmod: Any) -> None:
    files = patchmod.PINNED.files
    assert files["gateway/run_turn_runner.py"].pre == PRE_RUNNER
    assert files["gateway/platforms/api_server_runs.py"].pre == PRE_RUNS
    assert files["gateway/session_results.py"].pre == PRE_RESULTS
    assert "gateway/platforms/api_server_authority_runs.py" not in files
    assert patchmod.HELPER_SHA256 == _sha(HELPER_PATH.read_bytes())
    lock_tail = (
        "    settings = api['settings']\n"
        "    try:\n"
        "        captured['usage']['runtime'] = api['adapter']._turn_runtime_metadata(\n"
        "            agent, route=settings.get('route'), requested_runtime=settings.get('requested_runtime'),\n"
        "            route_source=settings.get('route_source') or '', confirmed_runtime_lock=True)\n"
        "    except RuntimeError as exc:\n"
        "        result.update(final_response='', failed=True, completed=False, error=str(exc))\n"
    )
    assert lock_tail in patchmod.SETTLE_OLD
    assert lock_tail in patchmod.SETTLE_NEW
    assert "status_for_run" not in patchmod.DURABLE_NEW
    assert "runs_idempotency.db" in patchmod.DURABLE_NEW


def test_unlocked_records_served_pair_not_the_request(helper: Any) -> None:
    captured = {"usage": _usage()}
    helper.record_unlocked_served_runtime(
        _agent(),
        captured,
        _current(requested={"provider": "other", "model": "other/model"}),
    )
    runtime = captured["usage"]["runtime"]
    assert runtime["provider"] == SERVED_PROVIDER
    assert runtime["model"] == SERVED_MODEL
    assert runtime["requested"] == {"provider": "other", "model": "other/model"}
    assert captured["usage"]["input_tokens"] == 3


def test_blank_request_omits_requested_subdict(helper: Any) -> None:
    captured = {"usage": _usage()}
    helper.record_unlocked_served_runtime(
        _agent(),
        captured,
        _current(
            requested={"provider": "", "model": "  "},
            settings={
                "requested_provider": "",
                "requested_model": "",
            },
        ),
    )
    runtime = captured["usage"]["runtime"]
    assert runtime["provider"] == SERVED_PROVIDER
    assert runtime["model"] == SERVED_MODEL
    assert "requested" not in runtime


def test_blank_or_non_string_agent_attrs_write_nothing(helper: Any) -> None:
    requested = {"provider": "other", "model": "other/model"}
    cases = (
        {"provider": "", "model": SERVED_MODEL},
        {"provider": SERVED_PROVIDER, "model": "   "},
        {"provider": None, "model": SERVED_MODEL},
        {"provider": 12, "model": SERVED_MODEL},
        {"provider": SERVED_PROVIDER, "model": ["google/gemini-3.8-flash"]},
        {"provider": "open\nrouter", "model": SERVED_MODEL},
    )
    for overrides in cases:
        captured = {"usage": _usage()}
        helper.record_unlocked_served_runtime(_agent(**overrides), captured, _current(requested=requested))
        assert "runtime" not in captured["usage"]


def test_hostile_sanitizer_and_exceptions_leave_runtime_absent(helper: Any) -> None:
    captured = {"usage": _usage()}
    helper.record_unlocked_served_runtime(
        _agent(),
        captured,
        _current(requested={"provider": "other", "model": "other/model"}, adapter=_HostileAdapter()),
    )
    assert "runtime" not in captured["usage"]

    class Boom:
        @staticmethod
        def _clean_runtime_id(value: Any, *, max_len: int = 200) -> str:
            return str(value).strip()

        @staticmethod
        def _sanitize_runtime_metadata(**_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("sanitize failed")

    helper.record_unlocked_served_runtime(
        _agent(), captured, _current(requested={"provider": "other", "model": "other/model"}, adapter=Boom())
    )
    assert "runtime" not in captured["usage"]


def test_no_api_execution_and_missing_usage_are_unchanged(helper: Any) -> None:
    captured = {"usage": _usage()}
    helper.record_unlocked_served_runtime(_agent(), captured, None)
    assert "runtime" not in captured["usage"]
    bare: dict[str, Any] = {}
    helper.record_unlocked_served_runtime(_agent(), bare, _current())
    assert bare == {}


def test_patched_settle_lock_and_unlocked_paths(patchmod: Any, helper: Any) -> None:
    settle = _exec_settle(patchmod, helper)
    with _gateway_modules(helper) as modules:
        _bind_execution(modules, None, locked=None)
        captured = {"usage": _usage()}
        result = {"final_response": "ok", "completed": True}
        settle(_agent(), result, captured)
        assert "runtime" not in captured["usage"]
        assert result["completed"] is True

        _bind_execution(
            modules,
            _current(requested={"provider": "other", "model": "other/model"}),
            locked=None,
        )
        captured = {"usage": _usage()}
        result = {"final_response": "ok", "completed": True}
        settle(_agent(), result, captured)
        assert captured["usage"]["runtime"]["provider"] == SERVED_PROVIDER
        assert captured["usage"]["runtime"]["model"] == SERVED_MODEL
        assert captured["usage"]["runtime"]["requested"]["model"] == "other/model"

        original_record = helper.record_unlocked_served_runtime

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("unlocked helper must not run under a confirmed lock")

        helper.record_unlocked_served_runtime = refuse
        try:
            settings = {
                "route": {"provider": SERVED_PROVIDER, "model": "pinned"},
                "requested_runtime": {"provider": SERVED_PROVIDER, "model": "pinned"},
                "route_source": "raw_request",
            }

            class LockAdapter:
                @staticmethod
                def _turn_runtime_metadata(*_args: Any, **kwargs: Any) -> dict[str, Any]:
                    assert kwargs["confirmed_runtime_lock"] is True
                    raise RuntimeError("confirmed model lock runtime mismatch")

            locked = {"settings": settings, "adapter": LockAdapter()}
            _bind_execution(modules, locked, locked=locked)
            captured = {"usage": _usage()}
            result = {"final_response": "answer", "completed": True, "failed": False}
            settle(_agent(), result, captured)
            assert result["failed"] is True
            assert result["completed"] is False
            assert result["final_response"] == ""
            assert "runtime" not in captured["usage"]

            class MatchAdapter:
                @staticmethod
                def _turn_runtime_metadata(*_args: Any, **_kwargs: Any) -> dict[str, str]:
                    return {"provider": "from-lock", "model": "from-lock-model"}

            matched = {"settings": settings, "adapter": MatchAdapter()}
            _bind_execution(modules, matched, locked=matched)
            captured = {"usage": _usage()}
            result = {"final_response": "answer", "completed": True}
            settle(_agent(provider="not-the-lock", model="not-the-lock"), result, captured)
            assert captured["usage"]["runtime"] == {
                "provider": "from-lock",
                "model": "from-lock-model",
            }
            assert result.get("failed") is not True
        finally:
            helper.record_unlocked_served_runtime = original_record

        settle(_agent(), "not-a-dict", {"usage": _usage()})


def test_durable_status_uses_persisted_runtime_after_restart(patchmod: Any, helper: Any) -> None:
    durable = _exec_durable(patchmod)
    served = {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "route_source": "raw_request",
        "requested": {"provider": SERVED_PROVIDER, "model": SERVED_MODEL},
    }
    usage = {**_usage(), "runtime": served}
    with _gateway_modules(helper) as modules:
        restarted = _poll(
            durable,
            retained={},
            canonical={"status": "completed", "usage": usage, "output": "ok"},
            modules=modules,
        )
        assert restarted["status"] == "completed"
        assert restarted["runtime"]["provider"] == SERVED_PROVIDER
        assert restarted["runtime"]["model"] == SERVED_MODEL

        blank = _poll(
            durable,
            retained={"runtime": {"provider": "", "model": ""}, "model": "requested/model", "created_at": 1},
            canonical={"status": "completed", "usage": usage, "output": "ok"},
            modules=modules,
        )
        assert blank["runtime"]["model"] == SERVED_MODEL
        assert blank["model"] == "requested/model"
        assert blank["created_at"] == 1

        kept = _poll(
            durable,
            retained={"runtime": {"provider": SERVED_PROVIDER, "model": "kept-model"}},
            canonical={"status": "completed", "usage": usage, "output": "ok"},
            modules=modules,
        )
        assert kept["runtime"] == {"provider": SERVED_PROVIDER, "model": "kept-model"}

        missing = _poll(
            durable,
            retained={"runtime": {"provider": "", "model": SERVED_MODEL}},
            canonical={"status": "completed", "usage": _usage(), "output": "ok"},
            modules=modules,
        )
        assert "runtime" not in missing

        failed = _poll(
            durable,
            retained={},
            canonical={"status": "failed", "usage": usage, "output": ""},
            modules=modules,
        )
        assert failed["status"] == "failed"
        assert failed["runtime"]["provider"] == SERVED_PROVIDER

        fallback = _poll(durable, retained={}, canonical=None, modules=modules)
        assert fallback == {"non_canonical": True, "run_id": "run-1"}


def test_durable_restart_rejects_alias_and_non_string_receipts(patchmod: Any, helper: Any) -> None:
    """Persisted receipts must already have string provider and model.

    The pinned sanitizer stringifies non-strings and accepts alias keys.
    Restart recovery checks the persisted dict first, so those receipts
    yield no runtime.
    """
    durable = _exec_durable(patchmod)
    alias = {"effective_provider": SERVED_PROVIDER, "effective_model": SERVED_MODEL}
    id_alias = {"provider_id": SERVED_PROVIDER, "model_id": SERVED_MODEL}
    blank_alias = {
        "provider": "",
        "model": "",
        "effective_provider": SERVED_PROVIDER,
        "effective_model": SERVED_MODEL,
    }
    numeric = {"provider": 7, "model": 8}
    for receipt in (alias, id_alias, blank_alias, numeric):
        cleaned = Adapter._sanitize_runtime_metadata(runtime=receipt)
        assert cleaned["provider"]
        assert cleaned["model"]
    with _gateway_modules(helper) as modules:
        for receipt in (alias, id_alias, blank_alias, numeric):
            body = _poll(
                durable,
                retained={},
                canonical={
                    "status": "completed",
                    "usage": {**_usage(), "runtime": receipt},
                    "output": "ok",
                },
                modules=modules,
            )
            assert body["status"] == "completed"
            assert "runtime" not in body


def test_compaction_restore_and_anchor(helper: Any, patchmod: Any) -> None:
    runtime = {"provider": SERVED_PROVIDER, "model": SERVED_MODEL, "route_source": "raw_request"}
    stored = {"result": {"final_response": "ok"}, "usage": _usage()}
    before = {"usage": {**_usage(), "runtime": runtime}}
    helper.restore_persisted_runtime(stored, before["usage"])
    assert stored["usage"]["runtime"] == runtime
    assert stored["usage"]["input_tokens"] == 3

    kept = {"usage": {**_usage(), "runtime": dict(runtime)}}
    original = kept["usage"]["runtime"]
    helper.restore_persisted_runtime(kept, {"runtime": {"provider": "other", "model": "other/model"}})
    assert kept["usage"]["runtime"] is original

    dropped = {"result": {"final_response": "ok"}}
    prior = {**_usage(), "runtime": runtime}
    helper.restore_persisted_runtime(dropped, prior)
    assert dropped["usage"]["runtime"]["model"] == SERVED_MODEL
    assert dropped["usage"]["input_tokens"] == 3

    untouched = {"usage": _usage()}
    helper.restore_persisted_runtime(untouched, {"runtime": {"provider": "", "model": ""}})
    assert "runtime" not in untouched["usage"]

    source = "def prepare(row, result):\n    outcome = 'completed'\n" + patchmod.RESULTS_NEW
    namespace: dict[str, Any] = {"_redacted": lambda value: value}
    with _gateway_modules(helper):

        def compact_result(result: dict[str, Any], user_message: Any = None) -> dict[str, Any]:
            usage = dict(result["usage"])
            usage.pop("runtime", None)
            return {"result": result["result"], "usage": usage}

        sys.modules["session_rules"] = types.ModuleType("session_rules")
        sys.modules["session_rules.results"] = types.ModuleType("session_rules.results")
        sys.modules["session_rules.results"].compact_result = compact_result
        try:
            exec(source, namespace)  # noqa: S102
            prepared = namespace["prepare"](
                {"payload": {"text": "hi"}},
                {
                    "result": {"final_response": "ok", "messages": []},
                    "usage": {**_usage(), "runtime": runtime},
                },
            )
        finally:
            sys.modules.pop("session_rules.results", None)
            sys.modules.pop("session_rules", None)
    assert prepared[0] == "completed"
    assert prepared[1]["usage"]["runtime"]["provider"] == SERVED_PROVIDER
    assert prepared[1]["usage"]["input_tokens"] == 3


def test_inplace_compaction_restores_snapshotted_runtime(helper: Any, patchmod: Any) -> None:
    """A compactor that edits usage in place must not erase the served runtime."""
    runtime = {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "route_source": "raw_request",
        "requested": {"provider": "other", "model": "other/model"},
    }
    source = "def prepare(row, result):\n    outcome = 'completed'\n" + patchmod.RESULTS_NEW
    namespace: dict[str, Any] = {"_redacted": lambda value: value}
    payload = {
        "result": {"final_response": "ok", "messages": []},
        "usage": {**_usage(), "runtime": runtime},
    }
    seen: dict[str, Any] = {}
    with _gateway_modules(helper):

        def compact_result(result: dict[str, Any], user_message: Any = None) -> dict[str, Any]:
            usage = result["usage"]
            seen["usage"] = usage
            live = usage["runtime"]
            live["requested"]["model"] = "mutated-by-compact"
            live.pop("provider")
            live.pop("model")
            usage.pop("runtime")
            return result

        sys.modules["session_rules"] = types.ModuleType("session_rules")
        sys.modules["session_rules.results"] = types.ModuleType("session_rules.results")
        sys.modules["session_rules.results"].compact_result = compact_result
        try:
            exec(source, namespace)  # noqa: S102
            prepared = namespace["prepare"]({"payload": {"text": "hi"}}, payload)
        finally:
            sys.modules.pop("session_rules.results", None)
            sys.modules.pop("session_rules", None)
    assert seen["usage"] is not payload["usage"]
    assert payload["usage"]["runtime"] is runtime
    assert runtime["requested"]["model"] == "other/model"
    restored = prepared[1]["usage"]["runtime"]
    assert restored["provider"] == SERVED_PROVIDER
    assert restored["model"] == SERVED_MODEL
    assert restored["requested"] == {"provider": "other", "model": "other/model"}
    assert prepared[1]["usage"]["input_tokens"] == 3
    assert restored is not runtime


def test_retry_prepare_keeps_runtime_when_compaction_deletes_in_place(patchmod: Any) -> None:
    """The same capture is prepared twice. Compaction must not strip its runtime.

    ``settle_with_retry`` calls ``prepare_result`` again with the captured
    object. A compactor that deletes ``runtime`` in place and returns a
    detached usage must not make the second attempt lose the served pair.
    """
    runtime = {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "route_source": "raw_request",
        "requested": {"provider": "other", "model": "other/model"},
    }
    payload = {
        "result": {"final_response": "ok", "messages": []},
        "usage": {**_usage(), "runtime": runtime},
    }
    usage = payload["usage"]
    source = "def prepare(row, result):\n    outcome = 'completed'\n" + patchmod.RESULTS_NEW
    namespace: dict[str, Any] = {"_redacted": lambda value: value}
    seen: list[dict[str, Any]] = []
    with _gateway_modules(_load(HELPER_PATH, "jarvise_runtime_identity_retry")):

        def compact_result(result: dict[str, Any], user_message: Any = None) -> dict[str, Any]:
            live = result["usage"]
            seen.append(live)
            current = live.get("runtime")
            if isinstance(current, dict):
                requested = current.get("requested")
                if isinstance(requested, dict):
                    requested["model"] = "mutated-by-compact"
                live.pop("runtime", None)
            return {"result": result.get("result"), "usage": dict(live)}

        sys.modules["session_rules"] = types.ModuleType("session_rules")
        sys.modules["session_rules.results"] = types.ModuleType("session_rules.results")
        sys.modules["session_rules.results"].compact_result = compact_result
        try:
            exec(source, namespace)  # noqa: S102
            first = namespace["prepare"]({"payload": {"text": "hi"}}, payload)
            second = namespace["prepare"]({"payload": {"text": "hi"}}, payload)
        finally:
            sys.modules.pop("session_rules.results", None)
            sys.modules.pop("session_rules", None)
    assert payload["usage"] is usage
    assert usage["runtime"] is runtime
    assert runtime == {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "route_source": "raw_request",
        "requested": {"provider": "other", "model": "other/model"},
    }
    assert len(seen) == 2
    assert seen[0] is not usage
    assert seen[1] is not usage
    assert seen[0] is not seen[1]
    for prepared in (first, second):
        assert prepared[0] == "completed"
        restored = prepared[1]["usage"]["runtime"]
        assert restored["provider"] == SERVED_PROVIDER
        assert restored["model"] == SERVED_MODEL
        assert restored["requested"] == {"provider": "other", "model": "other/model"}
        assert prepared[1]["usage"]["input_tokens"] == 3
        assert restored is not runtime


def test_jarvise_finalize_accepts_served_pair_only(patchmod: Any, helper: Any) -> None:
    from jarvise_intel.gateway import GatewayError, finalize_completed, get_run

    captured = {"usage": _usage()}
    helper.record_unlocked_served_runtime(
        _agent(),
        captured,
        _current(requested={"provider": SERVED_PROVIDER, "model": SERVED_MODEL}),
    )
    durable = _exec_durable(patchmod)
    with _gateway_modules(helper) as modules:
        body = _poll(
            durable,
            retained={},
            canonical={
                "run_id": "run-1",
                "status": "completed",
                "output": "digest",
                "usage": captured["usage"],
            },
            modules=modules,
        )
    body["object"] = "hermes.run"
    cfg = _cfg()
    accepted = finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(body)))
    assert accepted.runtime["provider"] == SERVED_PROVIDER
    assert accepted.runtime["model"] == SERVED_MODEL

    mismatched = dict(body)
    mismatched["runtime"] = {"provider": "other", "model": SERVED_MODEL}
    with pytest.raises(GatewayError) as provider_mismatch:
        finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(mismatched)))
    assert provider_mismatch.value.category == "provider_mismatch"

    wrong_model = dict(body)
    wrong_model["runtime"] = {"provider": SERVED_PROVIDER, "model": "other/model"}
    with pytest.raises(GatewayError) as model_mismatch:
        finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(wrong_model)))
    assert model_mismatch.value.category == "model_mismatch"

    missing = dict(body)
    missing.pop("runtime")
    with pytest.raises(GatewayError) as absent:
        finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(missing)))
    assert absent.value.category == "provider_mismatch"

    substituted = dict(body)
    substituted["runtime"] = {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "requested": {"provider": SERVED_PROVIDER, "model": "other/model"},
    }
    with pytest.raises(GatewayError) as requested:
        finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(substituted)))
    assert requested.value.category == "model_mismatch"

    failed = dict(body)
    failed["status"] = "failed"
    with pytest.raises(GatewayError) as incomplete:
        finalize_completed(cfg, get_run(cfg, "run-1", open_url=_open(failed)))
    assert incomplete.value.category == "incomplete_run"


def _manifest_for(patchmod: Any, root: Path, files: dict[str, tuple[bytes, str, str]]) -> Any:
    helper = root / "gateway" / "jarvise_runtime_identity.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    if not helper.exists():
        helper.write_text("helper\n", encoding="utf-8")
    mapped = {}
    for rel, (raw, old, new) in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        updated = raw.decode("utf-8").replace(old, new, 1)
        mapped[rel] = patchmod.FilePatch(
            pre=_sha(raw),
            post=_sha(updated.encode("utf-8")),
            old=old,
            new=new,
        )
    return patchmod.Manifest(
        helper_rel="gateway/jarvise_runtime_identity.py",
        helper_sha256=_sha(helper.read_bytes()),
        files=mapped,
    )


def test_script_rejects_bad_hash_missing_file_and_repeated_anchor(tmp_path: Path, patchmod: Any) -> None:
    root = tmp_path / "tree"
    old = "ANCHOR-ONCE\n"
    new = "ANCHOR-ONCE\n# JARVISE-PATCH runtime-identity\n"
    manifest = _manifest_for(patchmod, root, {"gateway/sample.py": (old.encode(), old, new)})
    sample = root / "gateway" / "sample.py"
    original = sample.read_bytes()
    sample.write_bytes(b"corrupted\n")
    assert patchmod.execute(root, manifest) == 1
    assert sample.read_bytes() == b"corrupted\n"

    sample.write_bytes(original)
    other = root / "gateway" / "other.py"
    other.write_bytes(b"leave-me\n")
    missing = patchmod.Manifest(
        helper_rel=manifest.helper_rel,
        helper_sha256=manifest.helper_sha256,
        files={
            **manifest.files,
            "gateway/missing.py": patchmod.FilePatch("a" * 64, "b" * 64, "nope", "nope"),
        },
    )
    assert patchmod.execute(root, missing) == 1
    assert sample.read_bytes() == original
    assert other.read_bytes() == b"leave-me\n"

    doubled = (old + old).encode()
    twice_root = tmp_path / "twice"
    twice = _manifest_for(
        patchmod,
        twice_root,
        {"gateway/sample.py": (doubled, old, new)},
    )
    # The pre-image hash must describe the doubled file, and the anchor matches twice.
    before = (twice_root / "gateway" / "sample.py").read_bytes()
    assert before.count(b"ANCHOR-ONCE") == 2
    assert patchmod.execute(twice_root, twice) == 1
    assert (twice_root / "gateway" / "sample.py").read_bytes() == before

    absent_anchor = tmp_path / "absent"
    absent = _manifest_for(
        patchmod,
        absent_anchor,
        {"gateway/sample.py": (b"no anchor\n", old, new)},
    )
    # Force the pre-image digest to match the file while the anchor is absent.
    raw = b"no anchor\n"
    absent.files["gateway/sample.py"] = patchmod.FilePatch(_sha(raw), "c" * 64, old, new)
    assert patchmod.execute(absent_anchor, absent) == 1
    assert (absent_anchor / "gateway" / "sample.py").read_bytes() == raw


def test_script_applies_once_and_second_run_is_a_noop(tmp_path: Path, patchmod: Any) -> None:
    root = tmp_path / "ok"
    old = "ANCHOR-ONCE\n"
    new = "replaced\n# JARVISE-PATCH runtime-identity\n"
    manifest = _manifest_for(patchmod, root, {"gateway/sample.py": (old.encode(), old, new)})
    sample = root / "gateway" / "sample.py"
    os.chmod(sample, 0o640)
    cache = sample.parent / "__pycache__"
    cache.mkdir()
    stale = cache / "sample.cpython-311.pyc"
    stale.write_bytes(b"stale")
    assert patchmod.execute(root, manifest) == 0
    assert sample.read_text(encoding="utf-8") == new
    assert stat_mode(sample) == 0o640
    assert not stale.exists()
    first_mtime = sample.stat().st_mtime_ns
    assert patchmod.execute(root, manifest) == 0
    assert sample.stat().st_mtime_ns == first_mtime
    assert sample.read_text(encoding="utf-8") == new

    partial_root = tmp_path / "partial"
    partial = _manifest_for(
        patchmod,
        partial_root,
        {
            "gateway/one.py": (old.encode(), old, new),
            "gateway/two.py": (b"OTHER\n", "OTHER\n", "OTHER\n# JARVISE-PATCH runtime-identity\n"),
        },
    )
    done = (partial_root / "gateway" / "one.py").read_text(encoding="utf-8").replace(old, new, 1)
    (partial_root / "gateway" / "one.py").write_text(done, encoding="utf-8")
    two_before = (partial_root / "gateway" / "two.py").read_bytes()
    # one.py is the post-image; two.py is still the pre-image.
    one_spec = partial.files["gateway/one.py"]
    partial.files["gateway/one.py"] = patchmod.FilePatch(
        one_spec.pre, _sha(done.encode()), one_spec.old, one_spec.new
    )
    assert patchmod.execute(partial_root, partial) == 1
    assert (partial_root / "gateway" / "two.py").read_bytes() == two_before


def test_second_rename_failure_restores_every_target(
    tmp_path: Path, patchmod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "rollback"
    old_a = "ANCHOR-ONCE\n"
    new_a = "replaced-a\n# JARVISE-PATCH runtime-identity\n"
    old_b = "OTHER\n"
    new_b = "replaced-b\n# JARVISE-PATCH runtime-identity\n"
    manifest = _manifest_for(
        patchmod,
        root,
        {
            "gateway/one.py": (old_a.encode(), old_a, new_a),
            "gateway/two.py": (old_b.encode(), old_b, new_b),
        },
    )
    one = root / "gateway" / "one.py"
    two = root / "gateway" / "two.py"
    os.chmod(one, 0o640)
    os.chmod(two, 0o604)
    originals = {one: one.read_bytes(), two: two.read_bytes()}
    modes = {one: stat_mode(one), two: stat_mode(two)}
    seen: list[str] = []
    real = patchmod._replace_file

    def flaky(src: Path, dst: Path) -> None:
        seen.append(Path(dst).name)
        if len(seen) == 2:
            raise OSError("injected rename failure")
        real(src, dst)

    monkeypatch.setattr(patchmod, "_replace_file", flaky)
    try:
        assert patchmod.execute(root, manifest) == 1
    finally:
        monkeypatch.undo()
    assert seen == ["one.py", "two.py"]
    assert one.read_bytes() == originals[one]
    assert two.read_bytes() == originals[two]
    assert stat_mode(one) == modes[one]
    assert stat_mode(two) == modes[two]
    assert not list((root / "gateway").glob("*.jarvise-tmp"))

    assert patchmod.execute(root, manifest) == 0
    assert one.read_text(encoding="utf-8") == new_a
    assert two.read_text(encoding="utf-8") == new_b
    assert stat_mode(one) == modes[one]
    assert stat_mode(two) == modes[two]
    assert not list((root / "gateway").glob("*.jarvise-tmp"))


def test_later_rename_failure_restores_readonly_target(
    tmp_path: Path, patchmod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 0444 first target cannot be rewritten in place after a later rename fails.

    The directory stays writable, so the original bytes, mode, and owner
    come back by renaming the sibling copy. Both targets keep what they had.
    """
    root = tmp_path / "readonly"
    old_a = "ANCHOR-ONCE\n"
    new_a = "replaced-a\n# JARVISE-PATCH runtime-identity\n"
    old_b = "OTHER\n"
    new_b = "replaced-b\n# JARVISE-PATCH runtime-identity\n"
    manifest = _manifest_for(
        patchmod,
        root,
        {
            "gateway/one.py": (old_a.encode(), old_a, new_a),
            "gateway/two.py": (old_b.encode(), old_b, new_b),
        },
    )
    one = root / "gateway" / "one.py"
    two = root / "gateway" / "two.py"
    os.chmod(one, 0o444)
    os.chmod(two, 0o640)
    originals = {one: one.read_bytes(), two: two.read_bytes()}
    modes = {one: stat_mode(one), two: stat_mode(two)}
    assert modes[one] == 0o444
    seen: list[str] = []
    real = patchmod._replace_file

    def flaky(src: Path, dst: Path) -> None:
        seen.append(Path(dst).name)
        if len(seen) == 2:
            raise OSError("injected rename failure")
        real(src, dst)

    monkeypatch.setattr(patchmod, "_replace_file", flaky)
    try:
        assert patchmod.execute(root, manifest) == 1
    finally:
        monkeypatch.undo()
    assert seen == ["one.py", "two.py"]
    assert one.read_bytes() == originals[one]
    assert two.read_bytes() == originals[two]
    assert stat_mode(one) == modes[one]
    assert stat_mode(two) == modes[two]
    gateway = root / "gateway"
    assert not list(gateway.glob("*.jarvise-tmp"))
    assert not list(gateway.glob("*.jarvise-rollback"))

    assert patchmod.execute(root, manifest) == 0
    assert one.read_text(encoding="utf-8") == new_a
    assert two.read_text(encoding="utf-8") == new_b
    assert stat_mode(one) == modes[one]
    assert stat_mode(two) == modes[two]
    assert not list(gateway.glob("*.jarvise-tmp"))
    assert not list(gateway.glob("*.jarvise-rollback"))


def test_verification_failure_restores_every_target(
    tmp_path: Path, patchmod: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "verify"
    old_a = "ANCHOR-ONCE\n"
    new_a = "replaced-a\n# JARVISE-PATCH runtime-identity\n"
    old_b = "OTHER-ANCHOR\n"
    new_b = "replaced-b\n# JARVISE-PATCH runtime-identity\n"
    manifest = _manifest_for(
        patchmod,
        root,
        {
            "gateway/one.py": (old_a.encode(), old_a, new_a),
            "gateway/two.py": (old_b.encode(), old_b, new_b),
        },
    )
    files = [root / "gateway" / "one.py", root / "gateway" / "two.py"]
    originals = {path: path.read_bytes() for path in files}
    modes = {path: stat_mode(path) for path in files}
    called = {"n": 0}

    def fail_confirm(_root: Path, _manifest: Any) -> None:
        called["n"] += 1
        raise patchmod.PatchError("injected verify failure")

    monkeypatch.setattr(patchmod, "_confirm_written", fail_confirm)
    try:
        assert patchmod.execute(root, manifest) == 1
    finally:
        monkeypatch.undo()
    assert called["n"] == 1
    for path in files:
        assert path.read_bytes() == originals[path]
        assert stat_mode(path) == modes[path]
    assert not list((root / "gateway").glob("*.jarvise-tmp"))

    assert patchmod.execute(root, manifest) == 0
    for path, original in originals.items():
        assert path.read_bytes() != original


def stat_mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


def test_cli_on_pinned_hermes_tree(tmp_path: Path, patchmod: Any) -> None:
    ref = _ref_root()
    dest = tmp_path / "hermes"
    shutil.copytree(ref, dest)
    helper_dest = dest / "gateway" / "jarvise_runtime_identity.py"
    shutil.copyfile(HELPER_PATH, helper_dest)
    for rel, spec in patchmod.PINNED.files.items():
        assert _sha((dest / rel).read_bytes()) == spec.pre
    cache = dest / "gateway" / "__pycache__"
    cache.mkdir()
    (cache / "run_turn_runner.cpython-311.pyc").write_bytes(b"old")
    first = subprocess.run(
        [sys.executable, str(SCRIPT), str(dest)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert first.returncode == 0, first.stderr
    for rel, spec in patchmod.PINNED.files.items():
        text = (dest / rel).read_text(encoding="utf-8")
        assert _sha(text.encode()) == spec.post
        assert text.count(patchmod.MARKER) == 1
        py_compile.compile(str(dest / rel), doraise=True, cfile=str(tmp_path / (Path(rel).name + ".pyc")))
    py_compile.compile(str(helper_dest), doraise=True, cfile=str(tmp_path / "helper.pyc"))
    assert not (cache / "run_turn_runner.cpython-311.pyc").exists()
    second = subprocess.run(
        [sys.executable, str(SCRIPT), str(dest)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert second.returncode == 0, second.stderr
    assert "already applied" in second.stdout

    broken = tmp_path / "broken"
    shutil.copytree(ref, broken)
    shutil.copyfile(HELPER_PATH, broken / "gateway" / "jarvise_runtime_identity.py")
    target = broken / "gateway" / "run_turn_runner.py"
    original = target.read_bytes()
    target.write_bytes(original + b"\n")
    others = {
        rel: (broken / rel).read_bytes()
        for rel in patchmod.PINNED.files
        if rel != "gateway/run_turn_runner.py"
    }
    failed = subprocess.run(
        [sys.executable, str(SCRIPT), str(broken)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert failed.returncode != 0
    assert target.read_bytes() == original + b"\n"
    for rel, data in others.items():
        assert (broken / rel).read_bytes() == data

    missing = tmp_path / "missing"
    shutil.copytree(ref, missing)
    shutil.copyfile(HELPER_PATH, missing / "gateway" / "jarvise_runtime_identity.py")
    (missing / "gateway" / "session_results.py").unlink()
    runner_before = (missing / "gateway" / "run_turn_runner.py").read_bytes()
    assert (
        subprocess.run(
            [sys.executable, str(SCRIPT), str(missing)],
            check=False,
            capture_output=True,
            text=True,
        ).returncode
        != 0
    )
    assert (missing / "gateway" / "run_turn_runner.py").read_bytes() == runner_before


def test_real_sanitize_matches_the_offline_adapter() -> None:
    ref = _ref_root()
    source = (ref / "gateway" / "platforms" / "api_server.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    wanted = {"_clean_runtime_id", "_requested_ids", "_sanitize_runtime_metadata"}
    chunks: list[str] = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name in wanted:
                start = item.decorator_list[0].lineno if item.decorator_list else item.lineno
                segment = "\n".join(source.splitlines()[start - 1 : item.end_lineno])
                chunks.append(textwrap.dedent(segment))
    assert len(chunks) == 3
    namespace: dict[str, Any] = {"re": re, "Any": Any, "Optional": typing.Optional}
    exec("class Real:\n" + textwrap.indent("\n".join(chunks), "    "), namespace)  # noqa: S102
    real = namespace["Real"]
    sample = {
        "provider": SERVED_PROVIDER,
        "model": SERVED_MODEL,
        "requested": {"provider": "other", "model": "other/model"},
    }
    left = Adapter._sanitize_runtime_metadata(runtime=sample, route_source="raw_request")
    right = real._sanitize_runtime_metadata(runtime=sample, route_source="raw_request")
    assert left == right
