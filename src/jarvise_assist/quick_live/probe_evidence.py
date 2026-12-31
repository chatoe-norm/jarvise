"""D-1 to D-5 demo evidence for ``quick-demo-probe --evidence``.

Signs each write once. Writes are never retried. The D-1 lookup reads at most
3 times in total on ``-2013``. After the D-1 DELETE is accepted, D-1 passes
only when a GET by the same ``clientAlgoId`` returns ``algoStatus``
``CANCELED``. That post-cancel GET re-reads ``NEW`` or ``-2013`` at most 3
times in total, 1 s apart. Does not write the database. Cleanup always runs
after the checks start.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import ROUND_UP, Decimal
from typing import Any

from jarvise_assist.quick_live.client import algo_stop_pairs
from jarvise_assist.quick_live.probe import _REASON_TH, ProbeDispatchRecord, _Sent, probe_limit_price
from jarvise_assist.quick_live.transport import QuickReadError, QuickTransport, SymbolLimits, plain_decimal
from jarvise_assist.quick_live.transport_settings import TransportSettings
from jarvise_assist.venue_window import effective_window_state
from jarvise_exchange.binance_spot import BinanceAuth

_BODY_KEYS = (
    "orderId",
    "clientOrderId",
    "algoId",
    "clientAlgoId",
    "status",
    "algoStatus",
    "symbol",
    "side",
    "type",
    "price",
    "origQty",
    "quantity",
    "executedQty",
    "reduceOnly",
    "timeInForce",
    "goodTillDate",
    "triggerPrice",
    "stopPrice",
    "code",
    "msg",
)
_BAND_CODES = frozenset({-4016, -4024})
_POST_ONLY = -5022
_GTD_TOO_SOON = -5040
_STALE_MARGIN_MS = 5_000
_GTD_SHORT_S = 300
_GTD_LONG_S = 700
_ALGO_NOT_FOUND = -2013
_LOOKUP_READS = 3
_LOOKUP_GAP_S = 1.0
_sleep = time.sleep
_CLEANUP_TH = "ตรวจบัญชีเดโมแล้วปิดสถานะหรือคำสั่งที่ค้างบนเว็บเดโม"

SendFn = Callable[..., _Sent | None]
IdFn = Callable[[str, str, str], str]
SuffixFn = Callable[[], str]


def run_probe_evidence(
    *,
    payload: dict[str, object],
    transport: QuickTransport,
    trade_auth: BinanceAuth,
    read_auth: BinanceAuth,
    settings: TransportSettings,
    persist: Callable[[ProbeDispatchRecord], bool] | None,
    limits: SymbolLimits,
    mark: Decimal,
    symbol: str,
    send: SendFn,
    client_id: IdFn,
    run_suffix: SuffixFn,
    wall_ms: Callable[[], int] | None,
) -> dict[str, object]:
    """Run D-5, D-1/D-2, D-3, D-4. Always cleanup after the first write attempt."""
    try:
        window = effective_window_state()
    except Exception:
        window = ""
    if window != "blocked":
        return _refuse(payload, "window")
    if not _flat(payload):
        return _refuse(payload, "not_flat")
    suffix = run_suffix()
    requests: list[dict[str, object]] = []
    checks = {"D-5": "fail", "D-1": "fail", "D-2": "fail", "D-3": "fail", "D-4": "fail"}
    order_ids: list[str] = []
    algo_ids: list[str] = []
    writes = 0
    stop_later = False
    try:
        writes += _run_d5(
            requests,
            checks,
            order_ids,
            algo_ids,
            transport=transport,
            trade_auth=trade_auth,
            read_auth=read_auth,
            settings=settings,
            persist=persist,
            limits=limits,
            mark=mark,
            symbol=symbol,
            send=send,
            client_id=client_id,
            suffix=suffix,
            wall_ms=wall_ms,
        )
        if _position_appeared(transport, read_auth, symbol):
            stop_later = True
        if not stop_later:
            writes += _run_d12(
                requests,
                checks,
                algo_ids,
                transport=transport,
                trade_auth=trade_auth,
                read_auth=read_auth,
                settings=settings,
                persist=persist,
                limits=limits,
                mark=mark,
                symbol=symbol,
                send=send,
                client_id=client_id,
                suffix=suffix,
                wall_ms=wall_ms,
            )
            if _position_appeared(transport, read_auth, symbol):
                stop_later = True
        if not stop_later:
            writes += _run_d3(
                requests,
                checks,
                order_ids,
                transport=transport,
                trade_auth=trade_auth,
                read_auth=read_auth,
                settings=settings,
                persist=persist,
                limits=limits,
                mark=mark,
                symbol=symbol,
                send=send,
                client_id=client_id,
                suffix=suffix,
                wall_ms=wall_ms,
            )
            if _position_appeared(transport, read_auth, symbol):
                stop_later = True
        if not stop_later:
            writes += _run_d4(
                requests,
                checks,
                order_ids,
                transport=transport,
                trade_auth=trade_auth,
                read_auth=read_auth,
                settings=settings,
                persist=persist,
                limits=limits,
                mark=mark,
                symbol=symbol,
                send=send,
                client_id=client_id,
                suffix=suffix,
                wall_ms=wall_ms,
            )
    except Exception:
        checks = {key: checks.get(key, "fail") for key in ("D-5", "D-1", "D-2", "D-3", "D-4")}
    cleanup = _cleanup(
        requests,
        order_ids,
        algo_ids,
        transport=transport,
        trade_auth=trade_auth,
        read_auth=read_auth,
        settings=settings,
        persist=persist,
        symbol=symbol,
        send=send,
        client_id=client_id,
        suffix=suffix,
        wall_ms=wall_ms,
    )
    cancels = cleanup.get("cancels")
    writes += cancels if isinstance(cancels, int) else 0
    payload["writes"] = writes
    payload["requests"] = requests
    payload["checks"] = checks
    payload["cleanup"] = {key: value for key, value in cleanup.items() if key != "cancels"}
    if stop_later or not cleanup.get("ok"):
        payload["ok"] = False
        payload["reason"] = "cleanup" if not cleanup.get("ok") else "position"
        payload["reason_th"] = _CLEANUP_TH
    return payload


def evidence_qty(price: Decimal, limits: SymbolLimits) -> Decimal:
    """Smallest step-aligned quantity that meets min qty and min notional."""
    step = limits.step_size if limits.step_size > 0 else Decimal("0.001")
    qty = limits.min_qty if limits.min_qty > 0 else step
    if price > 0 and limits.min_notional > 0:
        need = limits.min_notional / price
        units = (need / step).to_integral_value(rounding=ROUND_UP)
        qty = max(qty, units * step)
    units = (qty / step).to_integral_value(rounding=ROUND_UP)
    return units * step


def _run_d5(
    requests: list[dict[str, object]],
    checks: dict[str, str],
    order_ids: list[str],
    algo_ids: list[str],
    **ctx: Any,
) -> int:
    price = probe_limit_price(ctx["mark"], ctx["settings"].probe_limit_dev_pct, ctx["limits"].tick_size)
    qty = evidence_qty(price, ctx["limits"])
    trigger = probe_limit_price(ctx["mark"], ctx["settings"].probe_limit_dev_pct, ctx["limits"].tick_size)
    stale = _stale_ts(ctx["transport"], ctx["settings"])
    order_cid = ctx["client_id"](ctx["symbol"], "5", ctx["suffix"])
    algo_cid = ctx["client_id"](ctx["symbol"], "a", ctx["suffix"])
    order_ids.append(order_cid)
    algo_ids.append(algo_cid)
    writes = 0
    order = _send(
        ctx,
        check="D-5",
        method="POST",
        path="/fapi/v1/order",
        pairs=[
            ("symbol", ctx["symbol"]),
            ("side", "BUY"),
            ("type", "LIMIT"),
            ("timeInForce", "GTX"),
            ("quantity", plain_decimal(qty)),
            ("price", plain_decimal(price)),
            ("newClientOrderId", order_cid),
            ("newOrderRespType", "RESULT"),
        ],
        client_order_id=order_cid,
        query=False,
        signed_ts_ms=stale,
        requests=requests,
    )
    if order is not None and order.sent:
        writes += 1
    algo = _send(
        ctx,
        check="D-5",
        method="POST",
        path="/fapi/v1/algoOrder",
        pairs=algo_stop_pairs(
            symbol=ctx["symbol"],
            side="SELL",
            qty=ctx["limits"].min_qty if ctx["limits"].min_qty > 0 else ctx["limits"].step_size,
            trigger=trigger,
            order_type="STOP_MARKET",
            client_id=algo_cid,
        ),
        client_order_id=algo_cid,
        query=False,
        signed_ts_ms=stale,
        requests=requests,
    )
    if algo is not None and algo.sent:
        writes += 1
    if _code(order) == -1021 and _code(algo) == -1021:
        checks["D-5"] = "pass"
    else:
        checks["D-5"] = "fail"
    return writes


def _run_d12(
    requests: list[dict[str, object]],
    checks: dict[str, str],
    algo_ids: list[str],
    **ctx: Any,
) -> int:
    trigger = probe_limit_price(ctx["mark"], ctx["settings"].probe_limit_dev_pct, ctx["limits"].tick_size)
    qty = ctx["limits"].min_qty if ctx["limits"].min_qty > 0 else ctx["limits"].step_size
    cid = ctx["client_id"](ctx["symbol"], "1", ctx["suffix"])
    algo_ids.append(cid)
    writes = 0
    placed = _send(
        ctx,
        check="D-2",
        method="POST",
        path="/fapi/v1/algoOrder",
        pairs=algo_stop_pairs(
            symbol=ctx["symbol"],
            side="SELL",
            qty=qty,
            trigger=trigger,
            order_type="STOP_MARKET",
            client_id=cid,
        ),
        client_order_id=cid,
        query=False,
        requests=requests,
    )
    if placed is not None and placed.sent:
        writes += 1
    if placed is None or not _accepted(placed):
        checks["D-2"] = "fail"
        checks["D-1"] = "inconclusive"
        return writes
    checks["D-2"] = "pass"
    queried = _query_algo(ctx, cid, requests, "D-1")
    canceled = _send(
        ctx,
        check="D-1",
        method="DELETE",
        path="/fapi/v1/algoOrder",
        pairs=[("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
        client_order_id=cid,
        query=True,
        query_pairs=[("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
        requests=requests,
    )
    if canceled is not None and canceled.sent:
        writes += 1
    accepted = canceled is not None and canceled.sent and canceled.category is None
    canceled_ok = _query_algo_canceled(ctx, cid, requests, "D-1") if queried and accepted else False
    if queried and accepted and canceled_ok:
        checks["D-1"] = "pass"
    else:
        checks["D-1"] = "fail"
    return writes


def _run_d3(
    requests: list[dict[str, object]],
    checks: dict[str, str],
    order_ids: list[str],
    **ctx: Any,
) -> int:
    price = probe_limit_price(ctx["mark"], ctx["settings"].probe_limit_dev_pct, ctx["limits"].tick_size)
    qty = evidence_qty(price, ctx["limits"])
    now_s = _server_s(ctx["transport"])
    short_cid = ctx["client_id"](ctx["symbol"], "s", ctx["suffix"])
    long_cid = ctx["client_id"](ctx["symbol"], "l", ctx["suffix"])
    order_ids.extend([short_cid, long_cid])
    writes = 0
    short = _gtd(ctx, requests, short_cid, price, qty, (now_s + _GTD_SHORT_S) * 1000)
    if short is not None and short.sent:
        writes += 1
    long = _gtd(ctx, requests, long_cid, price, qty, (now_s + _GTD_LONG_S) * 1000)
    if long is not None and long.sent:
        writes += 1
    short_accepted = short is not None and _accepted(short)
    long_accepted = long is not None and _accepted(long)
    if _code(short) == _GTD_TOO_SOON and long_accepted:
        checks["D-3"] = "pass"
    elif short_accepted or _code(long) == _GTD_TOO_SOON:
        checks["D-3"] = "fail"
    else:
        checks["D-3"] = "inconclusive"
    return writes


def _run_d4(
    requests: list[dict[str, object]],
    checks: dict[str, str],
    order_ids: list[str],
    **ctx: Any,
) -> int:
    up = ctx["limits"].percent_up
    if up is None or up <= 0:
        checks["D-4"] = "inconclusive"
        return 0
    raw = ctx["mark"] * up * Decimal("1.01")
    tick = ctx["limits"].tick_size
    if tick > 0:
        units = (raw / tick).to_integral_value(rounding=ROUND_UP)
        price = units * tick
    else:
        price = raw
    qty = evidence_qty(price, ctx["limits"])
    cid = ctx["client_id"](ctx["symbol"], "4", ctx["suffix"])
    order_ids.append(cid)
    placed = _send(
        ctx,
        check="D-4",
        method="POST",
        path="/fapi/v1/order",
        pairs=[
            ("symbol", ctx["symbol"]),
            ("side", "BUY"),
            ("type", "LIMIT"),
            ("timeInForce", "GTX"),
            ("quantity", plain_decimal(qty)),
            ("price", plain_decimal(price)),
            ("newClientOrderId", cid),
            ("newOrderRespType", "RESULT"),
        ],
        client_order_id=cid,
        query=False,
        requests=requests,
    )
    writes = 1 if placed is not None and placed.sent else 0
    code = _code(placed)
    if code in _BAND_CODES:
        checks["D-4"] = "pass"
    elif code == _POST_ONLY or (placed is not None and _accepted(placed)):
        checks["D-4"] = "inconclusive"
    else:
        checks["D-4"] = "fail"
    return writes


def _gtd(
    ctx: dict[str, Any],
    requests: list[dict[str, object]],
    cid: str,
    price: Decimal,
    qty: Decimal,
    good_till: int,
) -> _Sent | None:
    return _send(
        ctx,
        check="D-3",
        method="POST",
        path="/fapi/v1/order",
        pairs=[
            ("symbol", ctx["symbol"]),
            ("side", "BUY"),
            ("type", "LIMIT"),
            ("timeInForce", "GTD"),
            ("quantity", plain_decimal(qty)),
            ("price", plain_decimal(price)),
            ("goodTillDate", str(good_till)),
            ("newClientOrderId", cid),
            ("newOrderRespType", "RESULT"),
        ],
        client_order_id=cid,
        query=False,
        requests=requests,
    )


def _cleanup(
    requests: list[dict[str, object]],
    order_ids: list[str],
    algo_ids: list[str],
    **ctx: Any,
) -> dict[str, object]:
    cancels = 0
    for cid in order_ids:
        sent = _send(
            ctx,
            check="cleanup",
            method="DELETE",
            path="/fapi/v1/order",
            pairs=[("symbol", ctx["symbol"]), ("origClientOrderId", cid)],
            client_order_id=cid,
            query=True,
            query_pairs=[("symbol", ctx["symbol"]), ("origClientOrderId", cid)],
            requests=requests,
        )
        if sent is not None and sent.sent:
            cancels += 1
    for cid in algo_ids:
        sent = _send(
            ctx,
            check="cleanup",
            method="DELETE",
            path="/fapi/v1/algoOrder",
            pairs=[("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
            client_order_id=cid,
            query=True,
            query_pairs=[("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
            requests=requests,
        )
        if sent is not None and sent.sent:
            cancels += 1
    try:
        positions = ctx["transport"].signed_read(
            ctx["read_auth"], "/fapi/v3/positionRisk", [("symbol", ctx["symbol"])]
        )
        orders = ctx["transport"].signed_read(
            ctx["read_auth"], "/fapi/v1/openOrders", [("symbol", ctx["symbol"])]
        )
        algos = ctx["transport"].signed_read(
            ctx["read_auth"],
            "/fapi/v1/openAlgoOrders",
            [("symbol", ctx["symbol"]), ("algoType", "CONDITIONAL")],
        )
        open_positions = _open_count(positions)
        open_orders = _list_count(orders)
        open_algos = _list_count(algos)
    except (QuickReadError, Exception):
        return {
            "ok": False,
            "reason_th": _CLEANUP_TH,
            "cancels": cancels,
        }
    flat = open_positions == 0 and open_orders == 0 and open_algos == 0
    result: dict[str, object] = {
        "ok": flat,
        "positions": open_positions,
        "open_orders": open_orders,
        "open_algo_orders": open_algos,
        "cancels": cancels,
    }
    if not flat:
        result["reason_th"] = _CLEANUP_TH
    return result


def _send(
    ctx: dict[str, Any],
    *,
    check: str,
    method: str,
    path: str,
    pairs: list[tuple[str, str]],
    client_order_id: str,
    query: bool,
    requests: list[dict[str, object]],
    query_pairs: list[tuple[str, str]] | None = None,
    signed_ts_ms: int | None = None,
) -> _Sent | None:
    sent = ctx["send"](
        ctx["transport"],
        trade_auth=ctx["trade_auth"],
        read_auth=ctx["read_auth"],
        method=method,
        path=path,
        pairs=pairs,
        client_order_id=client_order_id,
        symbol=ctx["symbol"],
        settings=ctx["settings"],
        persist=ctx["persist"],
        query_pairs=query_pairs,
        query=query,
        signed_ts_ms=signed_ts_ms,
        wall_ms=ctx["wall_ms"],
    )
    requests.append(_record(check, method, path, client_order_id, sent, ctx["wall_ms"]))
    return sent


def _recv_ms(ctx: dict[str, Any]) -> int:
    return ctx["wall_ms"]() if ctx["wall_ms"] is not None else int(time.time() * 1000)


def _query_algo(ctx: dict[str, Any], cid: str, requests: list[dict[str, object]], check: str) -> bool:
    for attempt in range(_LOOKUP_READS):
        if attempt > 0:
            _sleep(_LOOKUP_GAP_S)
        try:
            body = ctx["transport"].signed_read(
                ctx["read_auth"],
                "/fapi/v1/algoOrder",
                [("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
            )
        except QuickReadError as exc:
            requests.append(
                {
                    "check": check,
                    "method": "GET",
                    "path": "/fapi/v1/algoOrder",
                    "client_id": cid,
                    "signed_ts_ms": None,
                    "payload_hash": None,
                    "http_status": exc.http_status,
                    "code": exc.code,
                    "category": exc.category,
                    "msg": None,
                    "recv_ms": _recv_ms(ctx),
                    "body": None,
                }
            )
            if exc.code == _ALGO_NOT_FOUND and attempt + 1 < _LOOKUP_READS:
                continue
            return False
        code = body.get("code") if isinstance(body, dict) else None
        requests.append(
            {
                "check": check,
                "method": "GET",
                "path": "/fapi/v1/algoOrder",
                "client_id": cid,
                "signed_ts_ms": None,
                "payload_hash": None,
                "http_status": 200,
                "code": code if isinstance(code, int) else None,
                "category": None,
                "msg": body.get("msg") if isinstance(body, dict) else None,
                "recv_ms": _recv_ms(ctx),
                "body": _allow_body(body),
            }
        )
        if not isinstance(body, dict):
            return False
        found = str(body.get("clientAlgoId") or "")
        return found == cid
    return False


def _algo_status(body: dict[str, Any]) -> str:
    raw = body.get("algoStatus")
    if raw is None:
        raw = body.get("status")
    return str(raw or "").upper()


def _query_algo_canceled(
    ctx: dict[str, Any], cid: str, requests: list[dict[str, object]], check: str
) -> bool:
    for attempt in range(_LOOKUP_READS):
        if attempt > 0:
            _sleep(_LOOKUP_GAP_S)
        try:
            body = ctx["transport"].signed_read(
                ctx["read_auth"],
                "/fapi/v1/algoOrder",
                [("symbol", ctx["symbol"]), ("clientAlgoId", cid)],
            )
        except QuickReadError as exc:
            requests.append(
                {
                    "check": check,
                    "method": "GET",
                    "path": "/fapi/v1/algoOrder",
                    "client_id": cid,
                    "signed_ts_ms": None,
                    "payload_hash": None,
                    "http_status": exc.http_status,
                    "code": exc.code,
                    "category": exc.category,
                    "msg": None,
                    "recv_ms": _recv_ms(ctx),
                    "body": None,
                }
            )
            if exc.code == _ALGO_NOT_FOUND and attempt + 1 < _LOOKUP_READS:
                continue
            return False
        code = body.get("code") if isinstance(body, dict) else None
        requests.append(
            {
                "check": check,
                "method": "GET",
                "path": "/fapi/v1/algoOrder",
                "client_id": cid,
                "signed_ts_ms": None,
                "payload_hash": None,
                "http_status": 200,
                "code": code if isinstance(code, int) else None,
                "category": None,
                "msg": body.get("msg") if isinstance(body, dict) else None,
                "recv_ms": _recv_ms(ctx),
                "body": _allow_body(body),
            }
        )
        if not isinstance(body, dict):
            return False
        found = str(body.get("clientAlgoId") or "")
        if found != cid:
            return False
        status = _algo_status(body)
        if status in {"CANCELED", "CANCELLED"}:
            return True
        if status == "NEW" and attempt + 1 < _LOOKUP_READS:
            continue
        return False
    return False


def _record(
    check: str,
    method: str,
    path: str,
    client_id: str,
    sent: _Sent | None,
    wall_ms: Callable[[], int] | None,
) -> dict[str, object]:
    body = None if sent is None else sent.body
    msg = None
    code = None if sent is None else sent.code
    if isinstance(body, dict):
        if code is None and isinstance(body.get("code"), int):
            code = int(body["code"])
        raw_msg = body.get("msg")
        if isinstance(raw_msg, str):
            msg = raw_msg
    recv = None if sent is None else sent.recv_ms
    if recv is None:
        recv = wall_ms() if wall_ms is not None else int(time.time() * 1000)
    record = None if sent is None else sent.record
    return {
        "check": check,
        "method": method,
        "path": path,
        "client_id": client_id,
        "signed_ts_ms": None if record is None else record.signed_ts_ms,
        "payload_hash": None if record is None else record.payload_hash,
        "http_status": None if sent is None else sent.http_status,
        "code": code,
        "category": None if sent is None else sent.category,
        "msg": msg,
        "recv_ms": recv,
        "body": _allow_body(body),
    }


def _allow_body(body: Any) -> dict[str, object] | None:
    if not isinstance(body, dict):
        return None
    out: dict[str, object] = {}
    for key in _BODY_KEYS:
        if key in body:
            out[key] = body[key]
    return out


def _accepted(sent: _Sent) -> bool:
    if not sent.sent or sent.category is not None:
        return False
    if sent.code is not None and sent.code < 0:
        return False
    if isinstance(sent.body, dict) and isinstance(sent.body.get("code"), int) and int(sent.body["code"]) < 0:
        return False
    return True


def _code(sent: _Sent | None) -> int | None:
    if sent is None:
        return None
    if sent.code is not None:
        return sent.code
    if isinstance(sent.body, dict) and isinstance(sent.body.get("code"), int):
        return int(sent.body["code"])
    return None


def _stale_ts(transport: QuickTransport, settings: TransportSettings) -> int:
    estimate = transport.ensure_clock()
    now = transport.timestamp_ms(estimate) if estimate is not None else int(time.time() * 1000)
    return now - settings.write_recv_window_ms - _STALE_MARGIN_MS


def _server_s(transport: QuickTransport) -> int:
    estimate = transport.estimate
    if estimate is None:
        return int(time.time())
    return int(transport.timestamp_ms(estimate) // 1000)


def _flat(payload: dict[str, object]) -> bool:
    return (
        payload.get("positions") == 0
        and payload.get("open_orders") == 0
        and payload.get("open_algo_orders") == 0
    )


def _refuse(payload: dict[str, object], reason: str) -> dict[str, object]:
    payload["ok"] = False
    payload["reason"] = reason
    payload["reason_th"] = _REASON_TH[reason]
    payload["writes"] = 0
    return payload


def _position_appeared(transport: QuickTransport, read_auth: BinanceAuth, symbol: str) -> bool:
    try:
        body = transport.signed_read(read_auth, "/fapi/v3/positionRisk", [("symbol", symbol)])
    except QuickReadError:
        return True
    return _open_count(body) != 0


def _open_count(body: Any) -> int:
    if not isinstance(body, list):
        raise QuickReadError("positions")
    count = 0
    for row in body:
        if not isinstance(row, dict):
            raise QuickReadError("positions")
        amount = Decimal(str(row.get("positionAmt") or "0"))
        if amount != 0:
            count += 1
    return count


def _list_count(body: Any) -> int:
    if not isinstance(body, list) or any(not isinstance(row, dict) for row in body):
        raise QuickReadError("orders")
    return len(body)
