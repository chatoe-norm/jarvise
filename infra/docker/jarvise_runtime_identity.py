"""Served runtime for a pinned Hermes gateway. Standard library only.

Jarvise accepts a completed ``GET /v1/runs/{id}`` only when ``runtime.provider``
and ``runtime.model`` are the pair that actually served the turn. This module
reads that pair from ``agent.provider`` and ``agent.model`` after the turn,
the same attributes Hermes's ``_served_runtime`` uses for a non-admission run.
After a fallback switch those attributes name the fallback pair.

The request is never copied into those two fields. ``requested_provider``,
``requested_model``, ``requested_runtime``, ``route``, ``session_model``,
``agent._hermes_api_runtime``, and config are not consulted for provider or
model. A requested pair is attached only as ``runtime["requested"]``.

If either agent attribute is missing, not a string, or empty after the
adapter's cleaner, nothing is written. Jarvise then fails closed.

Admission runs are canonical. ``run_projection`` finds the authority row and
``_durable_run_status`` returns before ``runs_idempotency.db``. That database
is only the fallback for a run id with no admission. Jarvise polls do not
need runtime stored there.

``captured['usage']`` is the dict copied into the authority receipt
(``session_ingress``). ``session_usage`` writes ``session_usage``, not
``usage``. ``run_turn_prepare`` writes ``result`` for a stopped claim and does
not replace ``usage``. ``prepare_result`` then compacts the transcript.
``settle_with_retry`` calls that prepare again with the same captured object.
``isolate_usage_for_compaction`` gives compaction a shallow copy of the result
whose usage, including ``runtime``, is a deep copy, so the capture is not
mutated. ``session_rules`` is not in the pinned gateway tree, so a served
``usage["runtime"]`` that compaction drops from the copy is put back by
``restore_persisted_runtime``. ``snapshot_served_runtime`` deep-copies that
runtime, including ``requested``, before compaction. A blank or missing prior
pair is not invented.

Restart: the in-memory run record is gone. The poll runtime is the persisted
``usage["runtime"]`` only when that dict already has nonblank string
``provider`` and ``model`` before ``_sanitize_runtime_metadata``. Alias keys
and non-string values are not a served pair, even when the sanitizer would
stringify them or read ``effective_provider`` / ``effective_model``. After
sanitizing, both ids must still be non-empty. A retained runtime with a blank
provider or model does not hide a valid persisted pair. Status is never
changed, so a failed, cancelled, or incomplete run stays failed.
"""

from __future__ import annotations

import copy
from typing import Any


def served_pair(runtime: Any) -> bool:
    """True when both ids are non-empty strings."""
    if not isinstance(runtime, dict):
        return False
    provider = runtime.get("provider")
    model = runtime.get("model")
    return (
        isinstance(provider, str)
        and bool(provider.strip())
        and isinstance(model, str)
        and bool(model.strip())
    )


def _settings(current: Any) -> dict[str, Any]:
    if not isinstance(current, dict):
        return {}
    settings = current.get("settings")
    return settings if isinstance(settings, dict) else {}


def _requested_runtime(settings: dict[str, Any]) -> dict[str, Any] | None:
    """Ids for the ``requested`` sub-dict only. Never the served pair."""
    raw = settings.get("requested_runtime")
    if isinstance(raw, dict):
        provider = raw.get("provider")
        model = raw.get("model")
        if _text(provider) or _text(model):
            return {"provider": provider, "model": model}
        return None
    provider = settings.get("requested_provider")
    model = settings.get("requested_model")
    if _text(provider) or _text(model):
        return {"provider": provider, "model": model}
    return None


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def record_unlocked_served_runtime(agent: Any, captured: Any, current: Any) -> None:
    """Attach the served pair to ``captured['usage']['runtime']``, or leave it absent.

    ``current`` is ``api_execution.get()``. ``None`` means this turn is not an
    API admission, and ``captured`` is left untouched. Any exception is
    swallowed and does not leave a provider or model behind.
    """
    try:
        _write_unlocked(agent, captured, current)
    except Exception:
        return


def _write_unlocked(agent: Any, captured: Any, current: Any) -> None:
    if current is None:
        return
    runtime = _unlocked_runtime(agent, current)
    if runtime is None or not isinstance(captured, dict):
        return
    usage = captured.get("usage")
    if not isinstance(usage, dict):
        return
    # One assignment. A failure here leaves the previous value in place.
    usage["runtime"] = runtime


def _unlocked_runtime(agent: Any, current: Any) -> dict[str, Any] | None:
    if not isinstance(current, dict):
        return None
    adapter = current.get("adapter")
    provider = getattr(agent, "provider", None)
    model = getattr(agent, "model", None)
    if not isinstance(provider, str) or not isinstance(model, str):
        return None
    if not provider.strip() or not model.strip():
        return None
    clean = getattr(adapter, "_clean_runtime_id", None)
    sanitize = getattr(adapter, "_sanitize_runtime_metadata", None)
    if not callable(clean) or not callable(sanitize):
        return None
    cleaned_provider = clean(provider, max_len=80)
    cleaned_model = clean(model)
    if (
        not isinstance(cleaned_provider, str)
        or not isinstance(cleaned_model, str)
        or not cleaned_provider
        or not cleaned_model
    ):
        return None
    settings = _settings(current)
    route_source = settings.get("route_source") or ""
    if not isinstance(route_source, str):
        route_source = ""
    payload = sanitize(
        runtime={"provider": cleaned_provider, "model": cleaned_model},
        requested_runtime=_requested_runtime(settings),
        route_source=route_source,
    )
    if not isinstance(payload, dict):
        return None
    # A sanitizer that substitutes the request is not served evidence.
    if payload.get("provider") != cleaned_provider or payload.get("model") != cleaned_model:
        return None
    return payload


def select_durable_runtime(retained: Any, usage: Any, sanitize: Any) -> dict[str, Any] | None:
    """Runtime to put on a canonical poll, or None so the key is omitted.

    A retained record that already has both ids is kept. Otherwise the
    persisted ``usage["runtime"]`` is used only when ``provider`` and ``model``
    are already nonblank strings. Alias keys and non-strings are not served
    evidence. That dict is then passed through ``sanitize`` and kept only when
    both ids survive. Exceptions omit the key and invent nothing.
    """
    try:
        if served_pair(retained):
            return retained if isinstance(retained, dict) else None
        if not isinstance(usage, dict) or not callable(sanitize):
            return None
        persisted = usage.get("runtime")
        if not isinstance(persisted, dict) or not served_pair(persisted):
            return None
        cleaned = sanitize(runtime=persisted)
        if isinstance(cleaned, dict) and served_pair(cleaned):
            return cleaned
        return None
    except Exception:
        return None


def isolate_usage_for_compaction(result: Any) -> Any:
    """Return a result compaction may edit without touching the capture.

    Settlement retries ``prepare_result`` with the same object
    (``settle_with_retry``). The returned mapping is a shallow copy whose
    ``usage``, including ``runtime``, is a deep copy. A non-dict result, or
    a result whose usage is not a dict, is returned unchanged.
    """
    if not isinstance(result, dict):
        return result
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return result
    cloned = dict(result)
    cloned["usage"] = copy.deepcopy(usage)
    return cloned


def snapshot_served_runtime(usage: Any) -> Any:
    """Copy a served runtime so this attempt's compaction cannot erase it.

    Pass the isolated usage, not the captured one. The capture stays intact
    only when compaction never sees it. When ``usage["runtime"]`` has
    nonblank string provider and model, the result is a shallow copy of
    usage whose runtime, including ``requested``, is a deep copy. Otherwise
    ``usage`` is returned unchanged. A non-mapping is returned as given.
    """
    if not isinstance(usage, dict):
        return usage
    runtime = usage.get("runtime")
    if not isinstance(runtime, dict) or not served_pair(runtime):
        return usage
    copied = dict(usage)
    copied["runtime"] = copy.deepcopy(runtime)
    return copied


def restore_persisted_runtime(stored: Any, usage_before: Any) -> Any:
    """Put a served runtime back when compaction dropped it.

    ``usage_before`` has to be the snapshot taken before compaction when the
    compactor edits usage in place. No-op when that snapshot has no served
    pair, when ``stored`` is not a mapping, or when the compacted usage
    already has both ids. Does not invent a pair. The runtime written back,
    including ``requested``, is a deep copy.
    """
    if not isinstance(usage_before, dict) or not isinstance(stored, dict):
        return stored
    runtime = usage_before.get("runtime")
    if not isinstance(runtime, dict) or not served_pair(runtime):
        return stored
    runtime_copy = copy.deepcopy(runtime)
    usage = stored.get("usage")
    if not isinstance(usage, dict):
        restored = dict(usage_before)
        restored["runtime"] = runtime_copy
        stored["usage"] = restored
        return stored
    if served_pair(usage.get("runtime")):
        return stored
    usage["runtime"] = runtime_copy
    return stored
