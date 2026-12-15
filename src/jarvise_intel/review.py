"""POST /review: one Hermes run on the reviewer profile. No ledger and no Telegram."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jarvise_intel.gateway import (
    TERMINAL_FAIL,
    TERMINAL_OK,
    GatewayConfig,
    GatewayError,
    RunResult,
    run_research,
)
from jarvise_intel.hermes_profile import served_profile_problems
from jarvise_intel.receipt import issue_receipt
from jarvise_intel.review_admission import release_review, try_acquire_review
from jarvise_intel.review_settings import ReviewSettings
from jarvise_intel.review_tickets import TicketStoreError, consume_ticket
from jarvise_intel.review_usage import run_tokens as _run_tokens
from jarvise_intel.ticket import bundle_digest, verify_ticket

_INSTRUCTIONS = "Read the bundle. Answer with one JSON object and no other text."
_SESSION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SESSION_TIMEOUT_S = 5.0
# A verdict is a short JSON object. Longer output is refused, and its receipt
# (base64 of the reply) stays well under REVIEWER_JOBS_MAX_BODY_BYTES (64 KiB).
MAX_OUTPUT_CHARS = 16_384
# Item 4: the cap that matters is bytes. 16,384 emoji are 65,536 UTF-8 bytes
# and an 87,978-byte receipt. A receipt past this bound is re-signed as an
# accounting-only reply (no output), so jobs' finish body stays under
# REVIEWER_JOBS_MAX_BODY_BYTES (64 KiB) with room for the ids.
MAX_RECEIPT_BYTES = 48 * 1024
_ACCOUNTING_KEYS = ("ok", "error", "unfinished", "run_id", "model", "usage", "terminal")
# Usage fields jobs settles from (token counts and the reported dollar fields).
_BOOKED_USAGE_KEYS = frozenset(
    {"input_tokens", "prompt_tokens", "output_tokens", "completion_tokens", "total_tokens"}
    | {"cost_usd", "cost", "actual_cost_usd", "estimated_cost_usd"}
)
# Hermes v0.23.4 GET /api/sessions/{id}. actual_cost_usd is null in this build.
_SESSION_COST_KEYS = ("actual_cost_usd", "estimated_cost_usd")


def _profile_safe(path: str) -> bool:
    """F2 / round 7 HIGH: the profile Hermes serves is the probed one (hash, caps, aux lanes)."""
    return bool(path) and served_profile_problems(Path(path)) == []


def cannot_assess(error: str, run_id: str | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "verdict": "cannot_assess",
        "raw": None,
        "run_id": run_id,
        "model": None,
        "usage": {},
        "error": error,
    }


def handle_review(
    settings: ReviewSettings,
    body: dict[str, Any],
    *,
    open_url: Any = None,
    sleep: Callable[[float], None] | None = None,
    monotonic: Callable[[], float] | None = None,
    now_ms: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """Verify the jobs ticket, then run that model. Fail closed before Hermes.

    N2: a bad ticket or a bundle that does not hash to the ticket's
    ``bundle_sha256`` is 401. Each attempt_id is spent once, right after the
    signature check and before the bundle check or any other refusal; a
    replay is 409. The ticket is spent before the concurrency slot, so a 429
    ``busy`` reply proves no run started and the ticket cannot start one later.

    N3: Hermes v0.23.4 takes no per-run cap and reports usage only at the end.
    A run whose tokens pass the ticket's ``max_tokens`` returns ``cost_cap``
    with its usage, and the output is dropped. The deadline still stops it.

    N1/N3: every reply to a verified ticket carries ``receipt``, signed with
    the ticket key and bound to the ticket's claim and attempt. Jobs settles
    from the receipt only, so n8n relays it and nothing else matters.

    The caller's ``fallback`` bit is ignored. The model and the attempt come
    from the ticket, and the model must be exactly ``REVIEWER_MODEL`` or
    ``REVIEWER_FALLBACK_MODEL`` on this process.
    """
    ticket: dict[str, Any] | None = None

    def keep(verified: dict[str, Any]) -> None:
        nonlocal ticket
        ticket = verified

    code, reply = _review(
        settings, body, keep, open_url=open_url, sleep=sleep, monotonic=monotonic, now_ms=now_ms
    )
    if ticket is not None:
        receipt = issue_receipt(settings.ticket_key, ticket, code, reply)
        if len(receipt.encode("utf-8")) > MAX_RECEIPT_BYTES:
            reply = _accounting_only(reply, code)
            receipt = issue_receipt(settings.ticket_key, ticket, code, reply)
        if len(receipt.encode("utf-8")) > MAX_RECEIPT_BYTES:
            # LOW 6: re-checked. Only the fields jobs books from are left.
            reply = _accounting_only(reply, code, minimal=True)
            receipt = issue_receipt(settings.ticket_key, ticket, code, reply)
        reply["receipt"] = receipt
    return code, reply


def _accounting_only(reply: dict[str, Any], code: int, *, minimal: bool = False) -> dict[str, Any]:
    """Item 4: the reply without its output, for a receipt past MAX_RECEIPT_BYTES.

    Usage, run_id and terminal stay so jobs books the real cost. A completed
    run becomes output_too_large. Text fields are cut to 256 characters.
    """
    kept: dict[str, Any] = {key: reply[key] for key in _ACCOUNTING_KEYS if key in reply}
    kept["raw"] = None
    if code == 200 and not reply.get("error"):
        kept["ok"] = False
        kept["error"] = "output_too_large"
    for key in ("error", "run_id", "model"):
        if isinstance(kept.get(key), str):
            kept[key] = kept[key][:256]
    usage = kept.get("usage")
    if isinstance(usage, dict):
        kept["usage"] = {
            k: v
            for k, v in usage.items()
            if isinstance(v, (int, float))
            and not isinstance(v, bool)
            and (not minimal or k in _BOOKED_USAGE_KEYS)
        }
    cost = reply.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        kept["cost_usd"] = cost
    if minimal:
        for key in ("error", "run_id", "model"):
            if isinstance(kept.get(key), str):
                kept[key] = kept[key][:64]
    return kept


def _review(
    settings: ReviewSettings,
    body: dict[str, Any],
    keep: Callable[[dict[str, Any]], None],
    *,
    open_url: Any,
    sleep: Callable[[float], None] | None,
    monotonic: Callable[[], float] | None,
    now_ms: int | None,
) -> tuple[int, dict[str, Any]]:
    clock = int(time.time() * 1000) if now_ms is None else now_ms
    if not settings.enabled:
        return 200, cannot_assess("disabled")
    if not settings.ticket_key_usable():
        return 200, cannot_assess("ticket_key")
    ticket = verify_ticket(body.get("ticket"), settings.ticket_key, now_ms=clock)
    if ticket is None:
        return 401, cannot_assess("ticket")
    keep(ticket)
    # N2: spent right after the signature check, before any other refusal, so
    # a ticket that was answered once can never start a run later.
    try:
        first_use = consume_ticket(
            settings.ticket_store_dir,
            str(ticket["attempt_id"]),
            int(ticket["exp_ms"]),
            clock,
            int(ticket["iat_ms"]),
        )
    except TicketStoreError:
        return 200, cannot_assess("ticket_store")
    if not first_use:
        return 409, cannot_assess("ticket_used")
    raw_bundle = body.get("bundle")
    if not isinstance(raw_bundle, dict) or not _bundle_matches(raw_bundle, str(ticket["bundle_sha256"])):
        return 401, cannot_assess("ticket_bundle")
    bundle: dict[str, Any] = raw_bundle
    base = settings.runs_base()
    if base is None or not settings.key_usable() or not _profile_safe(settings.profile_config):
        return 200, cannot_assess("profile_or_key")
    if settings.tokens_reused():
        return 200, cannot_assess("token_reuse")
    requested = settings.allowed_model(str(ticket["model"]))
    if requested is None:
        return 200, cannot_assess("model")
    if ticket["attempt"] == "fallback" and requested != settings.fallback_model:
        return 200, cannot_assess("model")
    if ticket["attempt"] == "primary" and requested != settings.model:
        return 200, cannot_assess("model")
    payload = json.dumps(bundle, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    if len(payload.encode("utf-8")) > settings.max_body_bytes:
        # F2: the per-run worst case assumes Hermes gets at most this many bytes.
        return 200, cannot_assess("bundle_size")
    handle = try_acquire_review(settings.max_concurrency)
    if handle is None:
        return 429, cannot_assess("busy")
    gateway = GatewayConfig(
        base_url=base,
        api_key=settings.api_key,
        provider=settings.provider,
        model=requested,
        deadline_s=float(settings.timeout_s),
    )
    accepted: list[str] = []

    def remember(run_id: str) -> None:
        accepted.append(run_id)

    try:
        try:
            kwargs: dict[str, Any] = {
                "instructions": _INSTRUCTIONS,
                "input_text": payload,
                "idempotency_key": _idempotency(str(ticket["claim_id"]), str(ticket["attempt"])),
                "open_url": open_url,
                "deadline_s": float(settings.timeout_s),
                "on_created": remember,
            }
            if sleep is not None:
                kwargs["sleep"] = sleep
            if monotonic is not None:
                kwargs["monotonic"] = monotonic
            result = run_research(gateway, **kwargs)
        except GatewayError as exc:
            return 200, _failed(exc, gateway, open_url, _accepted(accepted), int(ticket["max_tokens"]))
        except (TimeoutError, OSError):
            return 200, cannot_assess("transport", _accepted(accepted))
        reply = _success(result, _session_costs(gateway, result.raw, open_url), requested)
        if _run_tokens(reply["usage"]) > int(ticket["max_tokens"]):
            return 200, _over_cap(reply)
        if isinstance(reply["raw"], str) and len(reply["raw"]) > MAX_OUTPUT_CHARS:
            return 200, _too_large(reply)
        return 200, reply
    finally:
        release_review(handle)


def _failed(
    exc: GatewayError, gateway: GatewayConfig, open_url: Any, accepted: str | None, max_tokens: int
) -> dict[str, Any]:
    """A refused or unfinished run. Its usage and session cost are billable, so
    they travel with the error (N4), and ``terminal`` says Hermes reported the
    run finished, which jobs needs before it may start a fallback."""
    run = exc.run
    reply = cannot_assess(exc.category, run.run_id if run is not None else accepted)
    if run is None:
        return reply
    usage = dict(run.usage) if isinstance(run.usage, dict) else {}
    for key, number in _session_costs(gateway, run.raw, open_url).items():
        held = _cost_number(usage.get(key))
        usage[key] = number if held is None else max(held, number)
    reply["usage"] = usage
    if run.status in TERMINAL_OK or run.status in TERMINAL_FAIL:
        reply["terminal"] = True
    if _run_tokens(usage) > max_tokens:
        # r8 MED 2: cost_cap ends the card, but the run did not finish. The
        # signed receipt keeps its category so jobs still books it as unfinished.
        reply["unfinished"] = exc.category
        reply["error"] = "cost_cap"
    return reply


def _too_large(reply: dict[str, Any]) -> dict[str, Any]:
    """A completed output too long to be a verdict, and too long to relay in a
    receipt under the jobs body limit. Usage stays for booking."""
    refused = cannot_assess("output_too_large", reply.get("run_id"))
    refused["usage"] = reply["usage"]
    refused["terminal"] = True
    return refused


def _over_cap(reply: dict[str, Any]) -> dict[str, Any]:
    """N3: the run used more tokens than its ticket allows. The output is not
    used. run_id and usage stay so jobs books the real cost."""
    refused = cannot_assess("cost_cap", reply.get("run_id"))
    refused["usage"] = reply["usage"]
    refused["terminal"] = True
    return refused


def _bundle_matches(bundle: dict[str, Any], expected: str) -> bool:
    try:
        actual = bundle_digest(bundle)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def _accepted(accepted: list[str]) -> str | None:
    if not accepted:
        return None
    return accepted[-1]


def _default_open(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)


def _cost_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _session_costs(gateway: GatewayConfig, raw: Any, open_url: Any) -> dict[str, float]:
    """N4: Hermes session dollar fields for the finished run. Empty on any failure.

    /v1/runs usage has tokens and no dollars. The session row has
    ``estimated_cost_usd``. A failed read leaves jobs with the token estimate,
    or with the full reservation when there are no tokens either.
    """
    session_id = raw.get("session_id") if isinstance(raw, dict) else None
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        return {}
    request = urllib.request.Request(
        f"{gateway.base_url.rstrip('/')}/api/sessions/{session_id}",
        headers={"Authorization": f"Bearer {gateway.api_key}", "Accept": "application/json"},
        method="GET",
    )
    opener = open_url or _default_open
    try:
        with opener(request, _SESSION_TIMEOUT_S) as resp:
            if getattr(resp, "status", 200) != 200:
                return {}
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return {}
    session = payload.get("session") if isinstance(payload, dict) else None
    if not isinstance(session, dict):
        return {}
    costs: dict[str, float] = {}
    for key in _SESSION_COST_KEYS:
        number = _cost_number(session.get(key))
        if number is not None:
            costs[key] = number
    return costs


def _success(
    result: RunResult, costs: dict[str, float] | None = None, model: str | None = None
) -> dict[str, Any]:
    """``model`` is the ticket's model. run_research already proved the runtime
    ran it (bare or provider-prefixed), so the reply names it the way jobs
    prices and checks it."""
    usage = dict(result.usage) if isinstance(result.usage, dict) else {}
    for key, number in (costs or {}).items():
        held = _cost_number(usage.get(key))
        usage[key] = number if held is None else max(held, number)
    return {
        "ok": True,
        "terminal": True,
        "raw": result.output,
        "run_id": result.run_id,
        "model": model if model is not None else str(result.runtime.get("model") or ""),
        "usage": usage,
    }


def _idempotency(claim_id: str, attempt: str) -> str:
    digest = hashlib.sha256(f"{claim_id}:{attempt}".encode()).hexdigest()
    return digest[:32]
