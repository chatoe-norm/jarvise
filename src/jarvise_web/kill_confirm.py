"""Single-use confirm tokens for the manual web kill switch.

The automatic engage path (``engage_kill_switch``) does not use this module.

Storage: the raw token is returned once to the browser. Redis keeps only
``jarvise:kill_switch:confirm:<sha256>`` and the JSON snapshot (actor, action,
engaged flag, reason, expiry). ``SET`` uses ``EX`` so a forgotten token dies
with the TTL.

Consumption: ``GETDEL`` (Redis 6.2+) deletes the key in one atomic command.
If that command is missing, a Lua ``GET``+``DEL`` does the same. The last
resort is ``WATCH`` / ``MULTI`` / ``DEL`` on one connection. Two confirms
cannot both observe the value. A token that was present is consumed before
action, user, expiry, and snapshot checks, so a wrong action burns it. A
missing key (garbage, Redis TTL, or a second use) is
``confirm_token_invalid_or_expired``.

The HTTP handler still requires the OFF owner reason after a successful
redeem, so a short reason cannot skip the token check. That 422 leaves the
switch unchanged and the token already spent.

Apply: the live switch and its reason are compared to the prepare snapshot
and the target is written in one Redis step (``EVAL``, or ``WATCH`` /
``MULTI`` when ``EVAL`` is missing). ``stale`` writes nothing. ``noop``
means the snapshot still matches and the switch is already the target, so
nothing is written. ``applied`` is the one ``SET`` of ``1`` or ``0``. The
reason key is only read. The handler writes one success owner-decision row
for ``applied`` and ``noop``, and none for ``stale``.

TTL and the confirm word read the environment at call time. Out of range or
unparseable values fall back to the default. This is stricter than
``bounded_int_env``, which clamps.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections.abc import Mapping
from typing import Any

CONFIRM_KEY_PREFIX = "jarvise:kill_switch:confirm:"
DEV_OPEN_ACTOR = "dev-open"
MAX_TOKEN_CHARS = 512

TTL_ENV = "JARVISE_KILL_CONFIRM_TTL_SEC"
WORD_ENV = "JARVISE_KILL_CONFIRM_WORD"
DEFAULT_TTL_SEC = 60
MIN_TTL_SEC = 10
MAX_TTL_SEC = 600
DEFAULT_WORD = "KILL"

UNAVAILABLE_CODE = "kill_confirm_unavailable"
UNAVAILABLE_DETAIL = "ยืนยันไม่ได้ตอนนี้ เพราะอ่านหรือเก็บสถานะไม่สำเร็จ — Kill-Switch ไม่ถูกเปลี่ยน"
GENERIC_DETAIL = "ยืนยันไม่สำเร็จ — กดปุ่ม Kill-Switch แล้วเริ่มใหม่"

CONFIRM_DETAIL: dict[str, str] = {
    "confirm_token_required": "ต้องมีรหัสยืนยันจากปุ่ม Kill-Switch — กดปุ่มแล้วเริ่มใหม่",
    "confirm_token_invalid": "รหัสยืนยันใช้ไม่ได้ — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
    "confirm_token_expired": "หมดเวลา — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
    "confirm_token_invalid_or_expired": "รหัสยืนยันใช้ไม่ได้หรือหมดเวลา — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
    "confirm_token_wrong_action": "รหัสนี้สำหรับคนละคำสั่ง — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
    "confirm_token_wrong_user": "รหัสนี้ไม่ตรงกับผู้ใช้ที่กดปุ่ม — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
    "confirm_state_changed": "สถานะ Kill-Switch เปลี่ยนไปแล้ว — กดปุ่มแล้วเริ่มใหม่",
    "confirm_action_invalid": "คำสั่ง Kill-Switch ไม่ถูกต้อง — กดปุ่ม Kill-Switch แล้วเริ่มใหม่",
}

CONFIRM_STATUS: dict[str, int] = {
    "confirm_token_required": 400,
    "confirm_token_invalid": 400,
    "confirm_token_expired": 400,
    "confirm_token_invalid_or_expired": 400,
    "confirm_token_wrong_action": 400,
    "confirm_token_wrong_user": 400,
    "confirm_state_changed": 409,
    "confirm_action_invalid": 422,
}

_WORD_RE = re.compile(r"^[A-Z0-9]{2,16}$")

_CONSUME_LUA = """
local value = redis.call('GET', KEYS[1])
if value then
  redis.call('DEL', KEYS[1])
end
return value
"""

# Same read as kill_switch_state: missing or any other word is off.
# Keep this script in step with _live_switch_view / _plan_apply.
# KEYS: switch, reason. ARGV: snapshot on-flag ("1"/"0"), snapshot reason
# ("" when none), target ("1" or "0"). The reason key is never written.
_APPLY_LUA = """
local switch_raw = redis.call('GET', KEYS[1])
local reason_raw = redis.call('GET', KEYS[2])
local snap_on = ARGV[1]
local snap_reason = ARGV[2]
local target = ARGV[3]
local live_on = '0'
if switch_raw then
  local trimmed = string.match(switch_raw, '^%s*(.-)%s*$')
  local v = string.lower(trimmed)
  if v == '1' or v == 'true' or v == 'on' or v == 'yes' then
    live_on = '1'
  end
end
local live_reason = ''
if live_on == '1' then
  if reason_raw then
    if reason_raw ~= '' then
      live_reason = reason_raw
    end
  end
end
if live_on ~= snap_on or live_reason ~= snap_reason then
  return 'stale'
end
if live_on == target then
  return 'noop'
end
redis.call('SET', KEYS[1], target)
return 'applied'
"""

_SWITCH_ON = frozenset({"1", "true", "on", "yes"})


class KillConfirmError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        self.status_code = CONFIRM_STATUS.get(code, 400)
        super().__init__(code)


class KillConfirmUnavailable(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def confirm_detail(code: str) -> str:
    return CONFIRM_DETAIL.get(code, GENERIC_DETAIL)


def user_facing_messages() -> tuple[str, ...]:
    return tuple(CONFIRM_DETAIL.values()) + (GENERIC_DETAIL, UNAVAILABLE_DETAIL)


def now_ms() -> int:
    return int(time.time() * 1000)


def normalize_kill_action(state: str) -> str:
    """Accept only ``on`` and ``off``.

    The Ops page and the deploy note send those two words. The check is
    case-insensitive and does not strip, same as the old ``state.lower()``.
    Any other string is refused before a token is stored or spent.
    """
    lowered = state.lower()
    if lowered == "on":
        return "on"
    if lowered == "off":
        return "off"
    raise KillConfirmError("confirm_action_invalid")


def kill_confirm_ttl_sec(env: Mapping[str, str] | None = None) -> int:
    """Seconds. Blank, non-integer, or outside 10..600 keeps the default."""
    raw = _env_value(TTL_ENV, env)
    if not raw:
        return DEFAULT_TTL_SEC
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TTL_SEC
    if value < MIN_TTL_SEC or value > MAX_TTL_SEC:
        return DEFAULT_TTL_SEC
    return value


def kill_confirm_word(env: Mapping[str, str] | None = None) -> str:
    """Confirm word. Blank or not 2..16 chars of A-Z0-9 keeps ``KILL``."""
    raw = _env_value(WORD_ENV, env)
    if _WORD_RE.fullmatch(raw) is None:
        return DEFAULT_WORD
    return raw


def confirm_key(raw_token: str) -> str:
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    return f"{CONFIRM_KEY_PREFIX}{digest}"


def issue_confirm(
    client: Any,
    *,
    actor: str,
    action: str,
    current: Mapping[str, Any],
    ttl_sec: int,
    word: str,
    now_ms: int,
) -> dict[str, Any]:
    """Store a hashed token. Does not write the kill-switch key."""
    if current.get("known") is not True:
        raise KillConfirmUnavailable("unknown")
    if action not in {"on", "off"}:
        raise KillConfirmUnavailable("action")
    token = secrets.token_urlsafe(32)
    expires_at_ms = int(now_ms) + int(ttl_sec) * 1000
    payload = {
        "actor": actor,
        "action": action,
        "engaged": bool(current.get("engaged")),
        "reason": _snapshot_reason(current),
        "expires_at_ms": expires_at_ms,
    }
    try:
        client.set(
            confirm_key(token),
            json.dumps(payload, separators=(",", ":")),
            ex=int(ttl_sec),
        )
    except Exception as exc:
        raise KillConfirmUnavailable(type(exc).__name__) from exc
    return {
        "ok": True,
        "token": token,
        "action": action,
        "ttl_sec": int(ttl_sec),
        "expires_at_ms": expires_at_ms,
        "current": {
            "engaged": bool(current.get("engaged")),
            "known": True,
            "reason": _snapshot_reason(current),
        },
        "confirm_word": word,
    }


def redeem_confirm(
    client: Any,
    *,
    raw_token: str,
    actor: str,
    action: str,
    current: Mapping[str, Any],
    now_ms: int,
) -> dict[str, Any]:
    """Atomically take a known token, then check expiry, user, action, snapshot.

    A present token is deleted even when a later check fails.
    """
    if len(raw_token) > MAX_TOKEN_CHARS:
        raise KillConfirmError("confirm_token_invalid")
    raw = atomic_take(client, confirm_key(raw_token))
    if raw is None:
        raise KillConfirmError("confirm_token_invalid_or_expired")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise KillConfirmError("confirm_token_invalid") from exc
    if not isinstance(data, dict):
        raise KillConfirmError("confirm_token_invalid")
    expires = data.get("expires_at_ms")
    if isinstance(expires, bool) or not isinstance(expires, int) or now_ms >= expires:
        raise KillConfirmError("confirm_token_expired")
    stored_actor = data.get("actor")
    stored_action = data.get("action")
    if not isinstance(stored_actor, str) or not isinstance(stored_action, str):
        raise KillConfirmError("confirm_token_invalid")
    if not _same_text(stored_actor, actor):
        raise KillConfirmError("confirm_token_wrong_user")
    if not _same_text(stored_action, action):
        raise KillConfirmError("confirm_token_wrong_action")
    ticket = {
        "actor": actor,
        "action": action,
        "engaged": bool(data.get("engaged")),
        "reason": data.get("reason")
        if isinstance(data.get("reason"), str) and data.get("reason") != ""
        else None,
    }
    if not snapshots_match(ticket, current):
        raise KillConfirmError("confirm_state_changed")
    return ticket


def snapshots_match(ticket: Mapping[str, Any], current: Mapping[str, Any]) -> bool:
    """True when the live switch still equals the prepare-time snapshot."""
    if current.get("known") is not True:
        return False
    if bool(ticket.get("engaged")) != bool(current.get("engaged")):
        return False
    return _snapshot_reason(ticket) == _snapshot_reason(current)


def before_confirmed_apply(client: Any) -> None:
    """Test seam. Production does nothing.

    Runs after the handler's snapshot recheck and before the atomic
    compare-and-apply, so a test can engage or clear the switch in that window.
    """
    del client


def commit_confirmed_switch(
    client: Any,
    *,
    key: str,
    reason_key: str,
    action: str,
    snapshot_engaged: bool,
    snapshot_reason: str | None,
) -> str:
    """Compare the snapshot and write the target in one Redis step.

    Returns ``applied``, ``noop``, or ``stale``. ``stale`` means the live
    switch or reason moved and nothing was written. Redis errors propagate.
    """
    if action not in {"on", "off"}:
        raise KillConfirmUnavailable("action")
    before_confirmed_apply(client)
    snap_on = "1" if snapshot_engaged else "0"
    # Reason is part of the snapshot only while the switch is on.
    snap_reason = ""
    if snapshot_engaged and isinstance(snapshot_reason, str) and snapshot_reason != "":
        snap_reason = snapshot_reason
    target = "1" if action == "on" else "0"
    return _atomic_apply(client, key, reason_key, snap_on, snap_reason, target)


def _atomic_apply(
    client: Any,
    switch_key: str,
    reason_key: str,
    snap_on: str,
    snap_reason: str,
    target: str,
) -> str:
    eval_cmd = getattr(client, "eval", None)
    if callable(eval_cmd):
        try:
            raw = eval_cmd(_APPLY_LUA, 2, switch_key, reason_key, snap_on, snap_reason, target)
        except Exception as exc:
            if not _command_missing(exc, "eval"):
                raise
        else:
            return _outcome(raw)
    return _apply_watch(client, switch_key, reason_key, snap_on, snap_reason, target)


def _apply_watch(
    client: Any,
    switch_key: str,
    reason_key: str,
    snap_on: str,
    snap_reason: str,
    target: str,
) -> str:
    factory = getattr(client, "pipeline", None)
    if not callable(factory):
        raise KillConfirmUnavailable("no_atomic_apply")
    last: Exception | None = None
    for _ in range(8):
        try:
            with factory() as pipe:
                pipe.watch(switch_key, reason_key)
                switch_raw = pipe.get(switch_key)
                reason_raw = pipe.get(reason_key)
                outcome, write = _plan_apply(
                    switch_raw,
                    reason_raw,
                    snap_on=snap_on,
                    snap_reason=snap_reason,
                    target=target,
                )
                if write is None:
                    unwatch = getattr(pipe, "unwatch", None)
                    if callable(unwatch):
                        unwatch()
                    return outcome
                pipe.multi()
                pipe.set(switch_key, write)
                pipe.execute()
                return outcome
        except KillConfirmUnavailable:
            raise
        except Exception as exc:
            if type(exc).__name__ != "WatchError":
                raise
            last = exc
    raise KillConfirmUnavailable("watch") from last


def _live_switch_view(switch_raw: Any, reason_raw: Any) -> tuple[str, str]:
    """``('1'|'0', reason)``. Reason is empty unless the switch is on."""
    text = _decode_redis(switch_raw)
    engaged = text is not None and text.strip().lower() in _SWITCH_ON
    if not engaged:
        return "0", ""
    reason = _decode_redis(reason_raw)
    if reason is None or reason == "":
        return "1", ""
    return "1", reason


def _plan_apply(
    switch_raw: Any,
    reason_raw: Any,
    *,
    snap_on: str,
    snap_reason: str,
    target: str,
) -> tuple[str, str | None]:
    """WATCH-path twin of ``_APPLY_LUA``. The second item is the value to SET."""
    live_on, live_reason = _live_switch_view(switch_raw, reason_raw)
    if live_on != snap_on or live_reason != snap_reason:
        return "stale", None
    if live_on == target:
        return "noop", None
    return "applied", target


def _decode_redis(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, str):
        return value
    return str(value)


def _outcome(value: Any) -> str:
    text = _text(value)
    if text in {"stale", "applied", "noop"}:
        return text
    raise KillConfirmUnavailable("apply")


def atomic_take(client: Any, key: str) -> str | None:
    """Delete ``key`` and return its previous value. One winner under concurrency."""
    getdel = getattr(client, "getdel", None)
    if callable(getdel):
        try:
            return _text(getdel(key))
        except Exception as exc:
            if not _command_missing(exc, "getdel"):
                raise KillConfirmUnavailable(type(exc).__name__) from exc
    eval_cmd = getattr(client, "eval", None)
    if callable(eval_cmd):
        try:
            return _text(eval_cmd(_CONSUME_LUA, 1, key))
        except Exception as exc:
            if not _command_missing(exc, "eval"):
                raise KillConfirmUnavailable(type(exc).__name__) from exc
    try:
        return _consume_watch(client, key)
    except KillConfirmUnavailable:
        raise
    except Exception as exc:
        raise KillConfirmUnavailable(type(exc).__name__) from exc


def _consume_watch(client: Any, key: str) -> str | None:
    factory = getattr(client, "pipeline", None)
    if not callable(factory):
        raise KillConfirmUnavailable("no_atomic_take")
    last: Exception | None = None
    for _ in range(8):
        try:
            with factory() as pipe:
                pipe.watch(key)
                current = pipe.get(key)
                pipe.multi()
                pipe.delete(key)
                pipe.execute()
                return _text(current)
        except KillConfirmUnavailable:
            raise
        except Exception as exc:
            if type(exc).__name__ != "WatchError":
                raise
            last = exc
    raise KillConfirmUnavailable("watch") from last


def _snapshot_reason(state: Mapping[str, Any]) -> str | None:
    if not state.get("engaged"):
        return None
    reason = state.get("reason")
    if isinstance(reason, str) and reason != "":
        return reason
    return None


def _env_value(name: str, env: Mapping[str, str] | None) -> str:
    source = os.environ if env is None else env
    return (source.get(name) or "").strip()


def _same_text(left: object, right: object) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left, right)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _command_missing(exc: BaseException, command: str) -> bool:
    if isinstance(exc, AttributeError):
        return True
    text = str(exc).lower()
    return "unknown command" in text and command.lower() in text
