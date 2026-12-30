"""Owner-run ``quick-demo-probe``. Demo host only. Read-only unless confirmed.

The order step does not insert ``assist_quick_attempt`` and does not take a
lease. It keeps an in-process ``ProbeDispatchRecord``: signed timestamp,
recvWindow, payload hash, client id, and the signed bytes. The bytes stay in
the process. Persist is the callback that accepts the record. A false return,
or a hash that does not match the bytes about to be sent, sends nothing.
There is no retry and the same bytes are not signed again. A cancel is a
second record.

``blocked_write_allowed`` accepts the probe name without a venue check. This
command refuses every base URL other than ``DEMO_FAPI_BASE`` before any
signed call, including when that allow would have passed. The transport
refuses the same allow unless its own base URL is that host and its venue
is demo. The Binance adapter refuses that allow on every host.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Annotated, Any, NoReturn

import httpx
import typer

from jarvise.charts import analytics_db_path
from jarvise_assist.quick_live.client import parse_usdt_wallet
from jarvise_assist.quick_live.errors import reason_th
from jarvise_assist.quick_live.identity import key_fingerprint
from jarvise_assist.quick_live.repo import signed_payload_hash
from jarvise_assist.quick_live.transport import (
    QuickReadError,
    QuickTransport,
    SignedDelivery,
    open_quick_client,
    plain_decimal,
    sign_form,
)
from jarvise_assist.quick_live.transport_settings import TransportSettings, resolve_transport_settings
from jarvise_assist.venue_window import VENUE_WINDOW_MSG, gate_signed_write, probe_allow
from jarvise_exchange.binance_spot import BinanceAuth
from jarvise_ingest.db import open_db

# Percent base, not a policy threshold. The distance comes from settings.
_PERCENT = 100

_REASON_TH = {
    "live_host": "ใช้ได้เฉพาะ demo-fapi — ไม่ได้ส่งคำสั่ง",
    "venue": "ใช้ได้เฉพาะบัญชี demo — ไม่ได้ส่งคำสั่ง",
    "fingerprint": "ลายนิ้วมือคีย์ไม่ตรงกับ demo — ไม่ได้ส่งคำสั่ง",
    "keys": "ยังไม่มีคีย์ — ไม่ได้ส่งคำสั่ง",
    "symbol": "ต้องระบุสัญลักษณ์ — ไม่ได้ส่งคำสั่ง",
    "settings": "ค่า transport ใช้ไม่ได้ — ไม่ได้ส่งคำสั่ง",
    "db": "อ่านบัญชี demo ไม่ได้ — ไม่ได้ส่งคำสั่ง",
    "clock": "ยังไม่มีเวลาตลาด — ไม่ได้ส่งคำสั่ง",
    "persist": "บันทึก probe ไม่ได้ — ไม่ได้ส่งคำสั่ง",
    "rate": "ถูกจำกัดอัตราคำขอ — ไม่ได้ส่งคำสั่ง",
    "venue_window": f"{VENUE_WINDOW_MSG} — ไม่ได้ส่งคำสั่ง",
    "combo": "ใช้ --order กับ --evidence พร้อมกันไม่ได้ — ไม่ได้ส่งคำสั่ง",
    "not_flat": "สัญลักษณ์นี้ยังไม่เรียบ — ไม่ได้ส่งคำสั่ง",
    "window": "หน้าต่างยังไม่ถูกบล็อก — ไม่ได้ส่งคำสั่ง",
}


@dataclass(frozen=True)
class ProbeDispatchRecord:
    """Attempt-free dispatch record. ``signed`` is not printed and not stored."""

    signed_ts_ms: int
    recv_window_ms: int
    payload_hash: str
    client_order_id: str
    symbol: str
    method: str
    path: str
    signed: bytes

    def public(self) -> dict[str, object]:
        return {
            "signed_ts_ms": self.signed_ts_ms,
            "recv_window_ms": self.recv_window_ms,
            "payload_hash": self.payload_hash,
            "client_order_id": self.client_order_id,
            "symbol": self.symbol,
            "method": self.method,
            "path": self.path,
        }


def demo_base_url() -> str:
    """The demo futures host. Imported from the public constant so it cannot drift."""
    from jarvise_assist.execute import DEMO_FAPI_BASE

    return DEMO_FAPI_BASE


def probe_limit_price(mark: Decimal, dev_pct: int, tick: Decimal) -> Decimal:
    """Buy-side limit, ``dev_pct`` percent under the mark, floored to the tick.

    A buy below the mark does not cross the spread. The percent comes from
    ``quick_probe_limit_dev_pct``.
    """
    shifted = mark * (Decimal(_PERCENT - dev_pct) / Decimal(_PERCENT))
    if tick <= 0:
        return shifted
    units = (shifted / tick).to_integral_value(rounding=ROUND_DOWN)
    return units * tick


def early_probe_refusal(
    *,
    base_url: str,
    venue: str,
    symbol: str,
    order: bool,
    confirm: str | None,
    evidence: bool = False,
) -> dict[str, object] | None:
    """Refusals that do not need keys, the database, or a socket."""
    if base_url != demo_base_url():
        return _fail("live_host")
    if venue != "demo":
        return _fail("venue")
    name = _clean_symbol(symbol)
    if name is None:
        return _fail("symbol")
    if order and evidence:
        return _fail("combo", symbol=name)
    if (order or evidence) and confirm != f"quick-demo-probe:{name}":
        return _fail("confirm", symbol=name)
    return None


def run_quick_demo_probe(
    *,
    base_url: str,
    venue: str,
    symbol: str,
    order: bool,
    confirm: str | None,
    evidence: bool = False,
    conn: sqlite3.Connection,
    trade_auth: BinanceAuth | None,
    read_auth: BinanceAuth | None,
    client: httpx.Client | None = None,
    settings: TransportSettings | None = None,
    wall_ms: Callable[[], int] | None = None,
    mono_ms: Callable[[], int] | None = None,
    persist: Callable[[ProbeDispatchRecord], bool] | None = None,
    open_client: Callable[[TransportSettings], httpx.Client] | None = None,
) -> dict[str, object]:
    """Run the probe. A refusal returns before any signed call.

    Pass ``client`` in tests. The owner CLI opens one only after the refusals
    above have passed, and only with ``trust_env`` off.
    """
    early = early_probe_refusal(
        base_url=base_url,
        venue=venue,
        symbol=symbol,
        order=order,
        confirm=confirm,
        evidence=evidence,
    )
    if early is not None:
        return early
    name = _clean_symbol(symbol)
    if name is None:
        return _fail("symbol")
    if trade_auth is None or read_auth is None:
        return _fail("keys", symbol=name)
    try:
        resolved = settings if settings is not None else resolve_transport_settings(conn)
    except ValueError:
        return _fail("settings", symbol=name)
    matched = _fingerprints(conn, trade_auth.api_key, read_auth.api_key)
    if matched is None:
        return _fail("db", symbol=name)
    trade_ok, read_ok = matched
    if not trade_ok or not read_ok:
        return _fail("fingerprint", symbol=name, trade_key_match=trade_ok, read_key_match=read_ok)
    owns = client is None
    http = client
    if http is None:
        opener = open_client if open_client is not None else open_quick_client
        http = opener(resolved)
    try:
        return _run_reads(
            base_url=base_url,
            symbol=name,
            order=order,
            evidence=evidence,
            conn=conn,
            trade_auth=trade_auth,
            read_auth=read_auth,
            client=http,
            settings=resolved,
            wall_ms=wall_ms,
            mono_ms=mono_ms,
            persist=persist,
        )
    finally:
        if owns:
            http.close()


def register_probe(parent: typer.Typer) -> None:
    """Attach ``quick-demo-probe`` to ``jarvise assist``."""
    parent.command("quick-demo-probe")(probe_command)


def _refuse_keys(symbol: str) -> NoReturn:
    """``keys`` JSON and exit 2. The PEM path and the exception text stay out."""
    cleaned = _clean_symbol(symbol)
    if cleaned is None:
        _emit(_fail("keys"))
    else:
        _emit(_fail("keys", symbol=cleaned))
    raise typer.Exit(code=2) from None


def _private_key_refused(auth: BinanceAuth | None) -> bool:
    """True when a loaded private key is not Ed25519 or RSA.

    HMAC and a missing credential are left to ``run_quick_demo_probe``.
    """
    if auth is None or auth.private_key is None:
        return False
    from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

    return not isinstance(auth.private_key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey))


def probe_command(
    symbol: Annotated[str, typer.Option("--symbol", help="One futures symbol, for example BTCUSDT.")],
    base_url: Annotated[
        str | None,
        typer.Option("--base-url", help="Must be the demo futures host. Any other host is refused."),
    ] = None,
    venue: Annotated[str, typer.Option("--venue", help="Must be demo.")] = "demo",
    order: Annotated[
        bool,
        typer.Option("--order", help="Place one far post-only limit, then cancel it. Needs --confirm."),
    ] = False,
    evidence: Annotated[
        bool,
        typer.Option(
            "--evidence", help="Record D-1 to D-5 demo responses. Needs --confirm. Not with --order."
        ),
    ] = False,
    confirm: Annotated[
        str | None,
        typer.Option("--confirm", help="Type quick-demo-probe:SYMBOL to allow --order or --evidence."),
    ] = None,
    db: Annotated[
        Path | None, typer.Option("--db", help="SQLite file. Default is the analytics database.")
    ] = None,
) -> None:
    """Demo-only probe. Read-only unless --order or --evidence and the confirm text. Never live. No retry."""
    url = demo_base_url() if base_url is None else base_url
    early = early_probe_refusal(
        base_url=url, venue=venue, symbol=symbol, order=order, confirm=confirm, evidence=evidence
    )
    if early is not None:
        _emit(early)
        raise typer.Exit(code=2)
    from cryptography.exceptions import UnsupportedAlgorithm

    try:
        trade = _auth_from_env(
            "BINANCE_TRADE_API_KEY",
            "BINANCE_TRADE_API_SECRET",
            "BINANCE_TRADE_PRIVATE_KEY_PATH",
            "BINANCE_TRADE_PRIVATE_KEY_PASSPHRASE",
        )
        read = _auth_from_env(
            "BINANCE_API_KEY",
            "BINANCE_API_SECRET",
            "BINANCE_API_PRIVATE_KEY_PATH",
            "BINANCE_API_PRIVATE_KEY_PASSPHRASE",
        )
    except (OSError, TypeError, ValueError, UnsupportedAlgorithm):
        # TypeError: encrypted PEM and no password was passed.
        # UnsupportedAlgorithm: an OID this backend will not load.
        _refuse_keys(symbol)
    if _private_key_refused(trade) or _private_key_refused(read):
        _refuse_keys(symbol)
    try:
        conn = open_db(db if db is not None else analytics_db_path())
    except (OSError, sqlite3.Error):
        _emit(_fail("db"))
        raise typer.Exit(code=2) from None
    try:
        payload = run_quick_demo_probe(
            base_url=url,
            venue=venue,
            symbol=symbol,
            order=order,
            confirm=confirm,
            evidence=evidence,
            conn=conn,
            trade_auth=trade,
            read_auth=read,
        )
    finally:
        conn.close()
    _emit(payload)
    if not payload.get("ok"):
        raise typer.Exit(code=2)


def _run_reads(
    *,
    base_url: str,
    symbol: str,
    order: bool,
    evidence: bool,
    conn: sqlite3.Connection,
    trade_auth: BinanceAuth,
    read_auth: BinanceAuth,
    client: httpx.Client,
    settings: TransportSettings,
    wall_ms: Callable[[], int] | None,
    mono_ms: Callable[[], int] | None,
    persist: Callable[[ProbeDispatchRecord], bool] | None,
) -> dict[str, object]:
    transport = QuickTransport(
        base_url=base_url,
        client=client,
        venue="demo",
        conn=conn,
        account_fp="quick",
        settings=settings,
        wall_ms=wall_ms,
        mono_ms=mono_ms,
    )
    try:
        positions = transport.signed_read(read_auth, "/fapi/v3/positionRisk", [("symbol", symbol)])
        orders = transport.signed_read(read_auth, "/fapi/v1/openOrders", [("symbol", symbol)])
        algos = transport.signed_read(
            read_auth,
            "/fapi/v1/openAlgoOrders",
            [("symbol", symbol), ("algoType", "CONDITIONAL")],
        )
        mark_body = transport.signed_read(read_auth, "/fapi/v1/premiumIndex", [("symbol", symbol)])
        wallet_body = transport.signed_read(read_auth, "/fapi/v3/balance", [])
        limits = transport.symbol_limits(symbol)
        rate_limits = transport.rate_limits()
        open_positions = _count_open(positions)
        mark = _mark_decimal(mark_body)
        balance, available = _wallet(wallet_body)
    except QuickReadError as exc:
        return _fail("read", symbol=symbol, reason_th=exc.reason_th, category=exc.category)
    estimate = transport.estimate
    if estimate is None:
        return _fail("clock", symbol=symbol)
    payload: dict[str, object] = {
        "ok": True,
        "venue": "demo",
        "symbol": symbol,
        "order": order,
        "evidence": evidence,
        "trade_key_match": True,
        "read_key_match": True,
        "clock": {
            "offset_ms": estimate.offset_ms,
            "uncertainty_ms": estimate.uncertainty_ms,
            "rtt_ms": estimate.rtt_ms,
        },
        "rate_limits": [
            {"kind": item.kind, "interval_s": item.interval_s, "limit": item.limit_value}
            for item in rate_limits
        ],
        "filters": {
            "tick": plain_decimal(limits.tick_size),
            "step": plain_decimal(limits.step_size),
            "min_qty": plain_decimal(limits.min_qty),
            "min_notional": plain_decimal(limits.min_notional),
        },
        "positions": open_positions,
        "open_orders": _count_list(orders),
        "open_algo_orders": _count_list(algos),
        "mark": plain_decimal(mark),
        "wallet": [plain_decimal(balance), plain_decimal(available)],
        "writes": 0,
    }
    if evidence:
        from jarvise_assist.quick_live.probe_evidence import run_probe_evidence

        return run_probe_evidence(
            payload=payload,
            transport=transport,
            trade_auth=trade_auth,
            read_auth=read_auth,
            settings=settings,
            persist=persist,
            limits=limits,
            mark=mark,
            symbol=symbol,
            send=_probe_send,
            client_id=_probe_client_id,
            run_suffix=_probe_run_suffix,
            wall_ms=wall_ms,
        )
    if not order:
        return payload
    price = probe_limit_price(mark, settings.probe_limit_dev_pct, limits.tick_size)
    qty = limits.min_qty if limits.min_qty > 0 else limits.step_size
    if price <= 0 or qty <= 0:
        return _fail("order", symbol=symbol, reason_th="ราคาหรือจำนวนไม่พอ — ไม่ได้ส่งคำสั่ง")
    suffix = _probe_run_suffix()
    place_id = _probe_client_id(symbol, "b", suffix)
    place = _probe_send(
        transport,
        trade_auth=trade_auth,
        read_auth=read_auth,
        method="POST",
        path="/fapi/v1/order",
        pairs=[
            ("symbol", symbol),
            ("side", "BUY"),
            ("type", "LIMIT"),
            ("timeInForce", "GTX"),
            ("quantity", plain_decimal(qty)),
            ("price", plain_decimal(price)),
            ("newClientOrderId", place_id),
            ("newOrderRespType", "RESULT"),
        ],
        client_order_id=place_id,
        symbol=symbol,
        settings=settings,
        persist=persist,
        query_pairs=[("symbol", symbol), ("origClientOrderId", place_id)],
        wall_ms=wall_ms,
    )
    if place is None or place.record is None:
        return _fail(_place_reason(place), symbol=symbol)
    writes = 1 if place.sent else 0
    canceled = False
    order_id = _order_id(place.body)
    if place.sent and place.category is None and order_id is not None:
        cancel_id = _probe_client_id(symbol, "x", suffix)
        cancel = _probe_send(
            transport,
            trade_auth=trade_auth,
            read_auth=read_auth,
            method="DELETE",
            path="/fapi/v1/order",
            pairs=[("symbol", symbol), ("orderId", order_id)],
            client_order_id=cancel_id,
            symbol=symbol,
            settings=settings,
            persist=persist,
            query_pairs=[("symbol", symbol), ("orderId", order_id)],
            wall_ms=wall_ms,
        )
        if cancel is not None and cancel.sent:
            writes += 1
            canceled = cancel.category is None
    payload["writes"] = writes
    payload["probe_order"] = {
        "client_order_id": place.record.client_order_id,
        "payload_hash": place.record.payload_hash,
        "category": place.category,
        "canceled": canceled,
    }
    if not place.sent:
        reason = _place_reason(place)
        payload["ok"] = False
        payload["reason"] = reason
        payload["reason_th"] = _REASON_TH[reason]
    return payload


@dataclass(frozen=True)
class _Sent:
    sent: bool
    category: str | None
    body: Any
    record: ProbeDispatchRecord | None
    http_status: int | None = None
    code: int | None = None
    recv_ms: int | None = None


def _probe_send(
    transport: QuickTransport,
    *,
    trade_auth: BinanceAuth,
    read_auth: BinanceAuth,
    method: str,
    path: str,
    pairs: list[tuple[str, str]],
    client_order_id: str,
    symbol: str,
    settings: TransportSettings,
    persist: Callable[[ProbeDispatchRecord], bool] | None,
    query_pairs: list[tuple[str, str]] | None = None,
    query: bool = True,
    signed_ts_ms: int | None = None,
    wall_ms: Callable[[], int] | None = None,
) -> _Sent | None:
    """Sign once, accept the record, then send those bytes. No second signature."""
    if transport.rate_refusal() is not None:
        return _Sent(False, "rate", None, None)
    if gate_signed_write(method, path, dict(pairs), allow=probe_allow()) is not None:
        return _Sent(False, "venue_window", None, None)
    estimate = transport.ensure_clock()
    if estimate is None:
        return None
    signed_ts = transport.timestamp_ms(estimate) if signed_ts_ms is None else signed_ts_ms
    signed = sign_form(
        trade_auth,
        pairs,
        timestamp_ms=signed_ts,
        recv_window_ms=settings.write_recv_window_ms,
    )
    record = ProbeDispatchRecord(
        signed_ts_ms=signed_ts,
        recv_window_ms=settings.write_recv_window_ms,
        payload_hash=signed_payload_hash(signed),
        client_order_id=client_order_id,
        symbol=symbol,
        method=method,
        path=path,
        signed=signed,
    )
    accept = persist if persist is not None else _accept
    if not accept(record):
        return _Sent(False, "persist", None, record)
    if record.signed != signed or signed_payload_hash(record.signed) != record.payload_hash:
        return _Sent(False, "persist", None, record)
    delivery: SignedDelivery = transport.deliver_signed(
        method=method,
        path=path,
        signed=record.signed,
        auth=trade_auth,
        gate_params=dict(pairs),
        allow=probe_allow(),
        read_auth=read_auth,
        query_path=path if query else None,
        query_pairs=query_pairs if query else None,
    )
    recv = wall_ms() if wall_ms is not None else int(time.time() * 1000)
    return _Sent(
        delivery.handed_off,
        delivery.decision_category,
        delivery.body,
        record,
        delivery.view.http_status,
        delivery.view.code,
        recv,
    )


def _accept(_record: ProbeDispatchRecord) -> bool:
    return True


def _fingerprints(conn: sqlite3.Connection, trade_key: str, read_key: str) -> tuple[bool, bool] | None:
    try:
        row = conn.execute(
            "SELECT trade_key_fp, read_key_fp FROM assist_quick_account WHERE venue=?",
            ("demo",),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return False, False
    return (
        str(row["trade_key_fp"]) == key_fingerprint("demo", trade_key),
        str(row["read_key_fp"]) == key_fingerprint("demo", read_key),
    )


def _clean_symbol(symbol: str) -> str | None:
    if type(symbol) is not str:
        return None
    text = symbol.strip().upper()
    if text == "" or not text.isalnum():
        return None
    return text


_PROBE_ID_MAX = 36
_PROBE_SUFFIX_BYTES = 4


def _probe_run_suffix() -> str:
    """8 hex characters. Unique per probe run. Inside the client-id charset."""
    return secrets.token_hex(_PROBE_SUFFIX_BYTES)


def _probe_client_id(symbol: str, kind: str, suffix: str) -> str:
    """``qdp`` + symbol + kind + per-run suffix, at most 36 characters."""
    tail = f"{kind}{suffix}"
    head = f"qdp{symbol}"
    if len(head) + len(tail) <= _PROBE_ID_MAX:
        return f"{head}{tail}"
    keep = _PROBE_ID_MAX - len(tail)
    if keep < 1:
        return tail[:_PROBE_ID_MAX]
    return f"{head[:keep]}{tail}"


def _order_id(body: Any) -> str | None:
    if not isinstance(body, dict) or body.get("orderId") in (None, ""):
        return None
    return str(body.get("orderId"))


def _count_list(body: Any) -> int | str:
    """Count dict rows. A non-list body or a non-dict row is ``unknown``."""
    if not isinstance(body, list):
        return "unknown"
    if any(not isinstance(row, dict) for row in body):
        return "unknown"
    return len(body)


def _mark_decimal(body: Any) -> Decimal:
    if not isinstance(body, dict) or "markPrice" not in body:
        raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
    return _required_decimal(body.get("markPrice"))


def _required_decimal(raw: object) -> Decimal:
    if raw is None or raw == "":
        raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise QuickReadError(reason_th("READ_FAIL_CLOSED")) from None
    if not number.is_finite():
        raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
    return number


def _count_open(body: Any) -> int:
    if not isinstance(body, list):
        raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
    count = 0
    for row in body:
        if not isinstance(row, dict) or "positionAmt" not in row:
            raise QuickReadError(reason_th("READ_FAIL_CLOSED"))
        amount = _required_decimal(row.get("positionAmt"))
        if amount != 0:
            count += 1
    return count


_RATE_REASONS = frozenset({"rate", "BANNED", "RATE_COOLDOWN"})


def _place_reason(place: _Sent | None) -> str:
    """Rate, a missing clock, and a venue-window refusal keep their own reasons."""
    if place is None:
        return "clock"
    if place.category in _RATE_REASONS:
        return "rate"
    if place.category == "venue_window":
        return "venue_window"
    return "persist"


def _wallet(body: Any) -> tuple[Decimal, Decimal]:
    """USDT wallet. A missing row or field raises ``QuickReadError``."""
    return parse_usdt_wallet(body)


def _fail(reason: str, **extra: object) -> dict[str, object]:
    symbol = extra.get("symbol")
    if reason == "confirm" and type(symbol) is str:
        text = f"ต้องยืนยัน quick-demo-probe:{symbol} — ไม่ได้ส่งคำสั่ง"
    elif "reason_th" in extra and type(extra["reason_th"]) is str:
        text = extra["reason_th"]
    else:
        text = _REASON_TH.get(reason, "ไม่ได้ส่งคำสั่ง")
    payload: dict[str, object] = {"ok": False, "reason": reason, "reason_th": text, "writes": 0}
    for key, value in extra.items():
        if key == "reason_th":
            continue
        payload[key] = value
    return payload


def _auth_from_env(
    key_name: str,
    secret_name: str,
    pem_name: str,
    passphrase_name: str | None = None,
) -> BinanceAuth | None:
    key = os.environ.get(key_name) or ""
    if key == "":
        return None
    pem = os.environ.get(pem_name) or ""
    if pem != "":
        from jarvise_exchange.binance_spot import load_private_key_pem

        passphrase = None
        if passphrase_name:
            passphrase = os.environ.get(passphrase_name) or None
        return BinanceAuth(
            api_key=key,
            private_key=load_private_key_pem(Path(pem), passphrase=passphrase),
        )
    secret = os.environ.get(secret_name) or ""
    if secret == "":
        return None
    return BinanceAuth(api_key=key, hmac_secret=secret)


def _emit(payload: dict[str, object]) -> None:
    typer.echo(json.dumps(payload, sort_keys=True, default=str))
