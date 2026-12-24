"""A one-symbol fake venue for the PR-4b protective tests. No socket, no key, no real order.

``World`` is both the guard reader (every read takes an optional ``timeout_s``)
and the writer. Its writes go through the real ``run_fenced_dispatch``, so
the attempt row, the lease check, the replacement rules and the bounded
duplicate rules are the production ones. Only the last hop (the send) is
scripted: ``script`` holds the outcome of the next writes.

Outcomes: ``accept`` (applied, status NEW), ``accept_lost`` (applied, answer
lost), ``lost`` (not applied, answer lost), ``reject``, ``reduce_only``,
``would_trigger`` (terminal rejects), ``rest`` (an order that rests, no fill).
"""

from __future__ import annotations

import sqlite3
import zlib
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from jarvise_assist.futures import FuturesPosition, SymbolFilters
from jarvise_assist.quick_live.alerts import Alerter
from jarvise_assist.quick_live.client import UnfencedWrite
from jarvise_assist.quick_live.errors import (
    NOT_SENT,
    REDUCE_ONLY_REJECTED,
    STOP_WOULD_TRIGGER,
    TERMINAL_REJECT,
    UNKNOWN,
)
from jarvise_assist.quick_live.fence import OutcomeView, swap_pairs_problem
from jarvise_assist.quick_live.guard_core import GuardCoreSettings, GuardSnapshot
from jarvise_assist.quick_live.protect_core import ProtectCtx, load_protect_settings
from jarvise_assist.quick_live.protect_gate import ROUTE_EXCHANGE, ROUTE_PAPER, WriteRoute
from jarvise_assist.quick_live.repo import run_fenced_dispatch, set_intent_state
from jarvise_assist.quick_live.transport import QuickReadError, QuickTransportError

SYMBOL = "BTCUSDT"
INTENT = "aei_abcdef123456"
VENUE = "demo"


class TClock:
    def __init__(self, wall: int = 2_000_000, mono: int = 9_000_000) -> None:
        self.wall = wall
        self.mono = mono

    def wall_ms(self) -> int:
        return self.wall

    def mono_ms(self) -> int:
        return self.mono

    def sleep(self, seconds: float) -> None:
        self.wall += int(seconds * 1000)
        self.mono += int(seconds * 1000)


class Book:
    """What the patched ledger says the bot holds."""

    def __init__(self, bot_qty: str = "1", side: str = "long") -> None:
        self.bot_qty = Decimal(bot_qty)
        self.side = side
        self.generation = 0
        self.pending = False
        self.conflict = False
        self.ingest_ok = True
        self.ingest_reason = "stale"

    def snapshot(self, symbol: str) -> GuardSnapshot:
        return GuardSnapshot(
            symbol=symbol,
            phase="OPEN" if self.bot_qty > 0 else "FLAT",
            side=self.side,
            bot_qty=self.bot_qty,
            exchange_qty=None,
            intent_id=INTENT if self.bot_qty > 0 else None,
            generation=self.generation,
            pending=self.pending,
            conflict=self.conflict,
        )


class World:
    def __init__(self, conn: sqlite3.Connection, clock: TClock, book: Book) -> None:
        self.conn = conn
        self.clock = clock
        self.book = book
        self.position = Decimal("1")
        self.mark = Decimal("100")
        self.entry = Decimal("100")
        self.algos: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []
        self.script: list[str] = []
        self.wire: list[tuple[str, dict[str, Any]]] = []
        self.query_status: dict[str, str] = {}
        self.fill_fraction = Decimal("1")
        self.fresh_trades: list[dict[str, Any]] = []
        self.read_fails = False
        # How the two order-list reads answer: "ok", "error" (raises) or "malformed" (not a list).
        self.orders_mode = "ok"
        self.algos_mode = "ok"
        # When set, the algo-order read switches to this mode right after the next write lands.
        self.algos_mode_after_write: str | None = None
        # Final ``executedQty`` the venue reports per entry client id; None means "not asked".
        self.executed: dict[str, str] = {}
        self.query_fails = False
        # True records every ``strict`` value the two order reads were called with.
        self.strict_seen: list[bool] = []
        self.cancel_is_noop = False
        # Every read the venue saw: (method, symbol argument). A guard checkpoint
        # may only ever show the one symbol here and none of the account reads.
        self.read_log: list[tuple[str, str | None]] = []
        # (from_id, limit) of every trade page asked.
        self.trade_calls: list[tuple[int | None, int | None]] = []
        # When not empty, each ``user_trades`` call returns the next page from here.
        self.trade_script: list[list[dict[str, Any]]] = []
        # ``last`` is None until a test sets it; ``last_fails`` models an unreadable last price.
        self.last: Decimal | None = Decimal("100")
        self.last_fails = False
        # Seconds every write (the send hop) takes on the test clock.
        self.write_delay_s = 0.0
        # Seconds every read takes, and how many reads were made.
        self.read_delay_s = 0.0
        self.reads = 0
        # The read count at each wire write: strictly rising means a fresh re-read between writes.
        self.reads_at_write: list[int] = []
        # One ordered log of wire writes and alert texts, to pin operation order.
        self.timeline: list[str] = []
        # The reply_markup of every alert text, in send order (None for a plain text).
        self.markups: list[dict[str, Any] | None] = []
        self._next_id = 1000
        # Exact-id queries (GET by algoId / orderId). The venue remembers every id it
        # ever showed: algoId -> clientAlgoId, orderId -> clientOrderId, and an algo
        # child's orderId (``actualOrderId``) -> its parent's clientAlgoId.
        self.order_status: dict[str, str] = {}
        self._algo_client: dict[str, str] = {}
        self._order_client: dict[str, str] = {}
        self._child_parent: dict[str, str] = {}

    # -- reads (guard reader and ledger reader surface) --------------------
    def position_risk(self, *, symbol: str | None = None, timeout_s: int = 3) -> list[FuturesPosition]:
        del timeout_s
        self.read_log.append(("position_risk", symbol))
        self._read()
        if self.read_fails:
            raise OSError("read")
        if self.position == 0:
            return []
        return [FuturesPosition(SYMBOL, "BOTH", self.position, self.entry, self.mark)]

    def open_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del timeout_s
        self.read_log.append(("open_orders", symbol))
        self._read()
        self.strict_seen.append(strict)
        if self.orders_mode == "error":
            raise QuickReadError("open_orders")
        if self.orders_mode == "malformed":
            return {"code": -1}  # type: ignore[return-value]
        self._index()
        return [dict(row) for row in self.orders]

    def open_algo_orders(
        self, *, symbol: str | None = None, strict: bool = False, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del timeout_s
        self.read_log.append(("open_algo_orders", symbol))
        self._read()
        self.strict_seen.append(strict)
        if self.algos_mode == "error":
            raise QuickReadError("open_algo_orders")
        if self.algos_mode == "malformed":
            return ["not-a-row"]  # type: ignore[list-item]
        self._index()
        return [dict(row) for row in self.algos]

    def _order_id_for(self, client: str) -> str:
        self._index()
        for order_id, found in self._order_client.items():
            if found == client:
                return order_id
        order_id = str(zlib.crc32(client.encode("ascii")) % 1_000_000_000)
        self._order_client[order_id] = client
        return order_id

    def _algo_id_for(self, client: str) -> str:
        self._index()
        for algo_id, found in self._algo_client.items():
            if found == client:
                return algo_id
        algo_id = str(zlib.crc32(client.encode("ascii")) % 1_000_000_000)
        self._algo_client[algo_id] = client
        return algo_id

    def _index(self) -> None:
        for row in self.algos:
            if row.get("algoId") is not None and row.get("clientAlgoId"):
                self._algo_client[str(row["algoId"])] = str(row["clientAlgoId"])
            child = row.get("actualOrderId")
            if child not in (None, "", 0, "0") and row.get("clientAlgoId"):
                self._child_parent[str(child)] = str(row["clientAlgoId"])
        for row in self.orders:
            if row.get("orderId") is not None and row.get("clientOrderId"):
                self._order_client[str(row["orderId"])] = str(row["clientOrderId"])

    def last_price(self, symbol: str, timeout_s: int = 3) -> Decimal | None:
        del timeout_s
        self.read_log.append(("last_price", symbol))
        self._read()
        if self.last_fails:
            raise OSError("last")
        return self.last

    def _read(self) -> None:
        self.reads += 1
        if self.read_delay_s:
            self.clock.sleep(self.read_delay_s)

    def user_trades(
        self, *, symbol: str, from_id: int | None = None, limit: int | None = None, timeout_s: int = 3
    ) -> list[dict[str, Any]]:
        del timeout_s
        self.read_log.append(("user_trades", symbol))
        self.trade_calls.append((from_id, limit))
        if self.trade_script:
            return [dict(row) for row in self.trade_script.pop(0)]
        return [dict(row) for row in self.fresh_trades]

    def query_order(
        self,
        *,
        symbol: str,
        orig_client_order_id: str | None = None,
        order_id: str | int | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
        self.read_log.append(("query_order", symbol))
        if self.query_fails:
            raise QuickReadError("query_order")
        if order_id is not None:
            return self._query_order_id(str(order_id))
        answer: dict[str, Any] | None
        live = next((row for row in self.orders if row["clientOrderId"] == orig_client_order_id), None)
        if live is not None:
            answer = {
                "status": "NEW",
                "symbol": symbol,
                "clientOrderId": orig_client_order_id,
                "orderId": live.get("orderId") or orig_client_order_id,
            }
        else:
            status = self.query_status.get(orig_client_order_id)
            answer = (
                None
                if status is None
                else {
                    "status": status,
                    "symbol": symbol,
                    "clientOrderId": orig_client_order_id,
                    "orderId": self._order_id_for(str(orig_client_order_id)),
                }
            )
        if answer is not None:
            answer["executedQty"] = self.executed.get(str(orig_client_order_id), "0")
        return answer

    def _query_order_id(self, order_id: str) -> dict[str, Any] | None:
        self._index()
        row = next((item for item in self.orders if str(item.get("orderId")) == order_id), None)
        client = self._order_client.get(order_id)
        status: str | None
        if row is not None:
            status = str(row.get("status") or "NEW")
        elif order_id in self.order_status:
            status = self.order_status[order_id]
        elif client is not None:
            status = self.query_status.get(client)
        elif order_id in self._child_parent:
            parent = self.query_status.get(self._child_parent[order_id])
            status = "FILLED" if parent in {"FINISHED", "FILLED"} else None
        else:
            status = None
        if status is None:
            return None
        return {
            "orderId": order_id,
            "status": status,
            "executedQty": self.executed.get(client or "", "0"),
            "symbol": SYMBOL,
            "clientOrderId": client or "",
        }

    def query_algo_order(
        self,
        *,
        symbol: str,
        client_algo_id: str | None = None,
        algo_id: str | None = None,
        timeout_s: int = 3,
    ) -> dict[str, Any] | None:
        del timeout_s
        self.read_log.append(("query_algo_order", symbol))
        if algo_id is not None:
            self._index()
            key = str(algo_id)
            row = next((item for item in self.algos if str(item.get("algoId")) == key), None)
            if row is not None:
                found = str(row.get("clientAlgoId") or "")
                answer = {
                    "algoId": key,
                    "algoStatus": str(row.get("algoStatus") or "NEW"),
                    "executedQty": self.executed.get(found, "0"),
                    "symbol": symbol,
                    "clientAlgoId": found,
                }
                if row.get("actualOrderId") not in (None, ""):
                    answer["actualOrderId"] = row.get("actualOrderId")
                return answer
            client = self._algo_client.get(key)
            if client is None or self.query_status.get(client) is None:
                return None
            return {
                "algoId": key,
                "algoStatus": self.query_status[client],
                "executedQty": self.executed.get(client, "0"),
                "symbol": symbol,
                "clientAlgoId": client,
            }
        live_algo = next((row for row in self.algos if row["clientAlgoId"] == client_algo_id), None)
        if live_algo is not None:
            return {
                "algoStatus": "NEW",
                "executedQty": self.executed.get(str(client_algo_id), "0"),
                "symbol": symbol,
                "clientAlgoId": client_algo_id,
                "algoId": live_algo.get("algoId") or client_algo_id,
            }
        status = self.query_status.get(str(client_algo_id))
        if status is None:
            return None
        return {
            "algoStatus": status,
            "executedQty": self.executed.get(str(client_algo_id), "0"),
            "symbol": symbol,
            "clientAlgoId": client_algo_id,
            "algoId": self._algo_id_for(str(client_algo_id)),
        }

    def income(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        self.read_log.append(("income", symbol))
        return []

    def server_time_ms(self) -> int:
        self.read_log.append(("server_time_ms", None))
        return self.clock.wall

    def position_risk_u(self, symbol: str) -> str | None:
        self.read_log.append(("position_risk_u", symbol))
        return None

    def close(self) -> None:
        return None

    def symbol_filters(self, symbol: str) -> SymbolFilters:
        del symbol
        return SymbolFilters(
            step_size=Decimal("0.001"),
            min_qty=Decimal("0.001"),
            min_notional=Decimal("5"),
            tick_size=Decimal("0.1"),
        )

    # -- scripted owner actions -------------------------------------------
    def owner_stop(
        self,
        *,
        qty: str = "1",
        trigger: str = "90",
        client: str = "owner-stop-1",
        working_type: str = "MARK_PRICE",
        side: str = "SELL",
    ) -> None:
        self._add_algo(client, side, Decimal(qty), Decimal(trigger), working_type)

    def owner_cancel(self, client_id: str) -> None:
        self.algos = [row for row in self.algos if row["clientAlgoId"] != client_id]
        self.query_status[client_id] = "CANCELED"

    # -- writes (fenced) ---------------------------------------------------
    def place_algo_stop(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        trigger: Decimal,
        order_type: str,
        client_id: str,
        dispatch: Any = None,
    ) -> dict[str, Any]:
        info = {
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "trigger": trigger,
            "order_type": order_type,
            "client_id": client_id,
        }
        return self._write(
            "place_algo_stop", dispatch, info, lambda: self._add_algo(client_id, side, qty, trigger)
        )

    def market_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        reduce_only: bool = False,
        client_id: str,
        dispatch: Any = None,
    ) -> dict[str, Any]:
        info = {
            "symbol": symbol,
            "side": side,
            "qty": qty,
            "reduce_only": reduce_only,
            "client_id": client_id,
        }
        return self._write(
            "market_order", dispatch, info, lambda: self._fill(side, qty), rest=lambda: self._rest(client_id)
        )

    def cancel_algo(self, *, symbol: str, algo_id: str | int, dispatch: Any = None) -> dict[str, Any]:
        info = {"symbol": symbol, "algo_id": str(algo_id)}
        return self._write("cancel_algo", dispatch, info, lambda: self._drop(str(algo_id), algo=True))

    def cancel_order(self, *, symbol: str, order_id: str | int, dispatch: Any = None) -> dict[str, Any]:
        info = {"symbol": symbol, "order_id": str(order_id)}
        return self._write("cancel_order", dispatch, info, lambda: self._drop(str(order_id), algo=False))

    # -- internals ---------------------------------------------------------
    def _add_algo(
        self, client: str, side: str, qty: Decimal, trigger: Decimal, working_type: str = "MARK_PRICE"
    ) -> None:
        self._next_id += 1
        self._algo_client[str(self._next_id)] = client
        self.algos.append(
            {
                "symbol": SYMBOL,
                "clientAlgoId": client,
                "algoId": str(self._next_id),
                "orderType": "STOP_MARKET",
                "side": side,
                "reduceOnly": True,
                "closePosition": False,
                "quantity": str(qty),
                "triggerPrice": str(trigger),
                "workingType": working_type,
                "algoStatus": "NEW",
            }
        )

    def _rest(self, client_id: str) -> None:
        self._next_id += 1
        self._order_client[str(self._next_id)] = client_id
        self.orders.append(
            {
                "symbol": SYMBOL,
                "status": "NEW",
                "clientOrderId": client_id,
                "orderId": str(self._next_id),
                "type": "LIMIT",
                "side": "BUY",
            }
        )

    def _fill(self, side: str, qty: Decimal) -> None:
        moved = (qty * self.fill_fraction).quantize(Decimal("0.00000001"))
        sign = Decimal(1) if self.position > 0 else Decimal(-1)
        self.position -= sign * moved
        # The ledger re-reads the fill on the next checkpoint.
        self.book.bot_qty = max(Decimal("0"), self.book.bot_qty - moved)

    def _drop(self, exchange_id: str, *, algo: bool) -> None:
        if self.cancel_is_noop:
            return
        key = "algoId" if algo else "orderId"
        client_key = "clientAlgoId" if algo else "clientOrderId"
        rows = self.algos if algo else self.orders
        self._index()
        for row in list(rows):
            if str(row[key]) == str(exchange_id):
                rows.remove(row)
                self.query_status[str(row[client_key])] = "CANCELED"

    def _write(
        self,
        name: str,
        dispatch: Any,
        info: dict[str, Any],
        effect: Any,
        *,
        rest: Any = None,
    ) -> dict[str, Any]:
        if dispatch is None:
            raise UnfencedWrite(name)
        swap = getattr(dispatch, "swap", None)
        if swap is not None:
            # The adapter's payload boundary, on the parameters it would sign.
            pairs = [
                ("side", str(info.get("side", "")).upper()),
                ("type", str(info.get("order_type", ""))),
                ("quantity", str(info.get("qty", ""))),
                ("triggerPrice", str(info.get("trigger", ""))),
                ("reduceOnly", "true"),
                ("workingType", "MARK_PRICE"),
            ]
            problem = "method" if name != "place_algo_stop" else swap_pairs_problem(swap, pairs)
            if problem is not None:
                raise QuickTransportError(f"swap_{problem}", sent=False, category=NOT_SENT)
        outcome = self.script.pop(0) if self.script else "accept"

        def sender(_signed: bytes) -> OutcomeView:
            self.wire.append((name, info))
            self.timeline.append(f"wire:{name}")
            self.reads_at_write.append(self.reads)
            if self.write_delay_s:
                self.clock.sleep(self.write_delay_s)
            if outcome in {"accept", "accept_lost"}:
                effect()
            if outcome == "rest" and rest is not None:
                rest()
            if self.algos_mode_after_write is not None:
                self.algos_mode = self.algos_mode_after_write
                self.algos_mode_after_write = None
            if outcome in {"lost", "accept_lost"}:
                return OutcomeView(transport="lost")
            if outcome in {"reject", "reduce_only", "would_trigger"}:
                return OutcomeView(status="REJECTED")
            if name in {"cancel_algo", "cancel_order"} and outcome == "accept":
                return OutcomeView(status="CANCELED")
            if name == "market_order" and outcome == "accept":
                # A market order is terminal on its answer: filled, or its remainder expired.
                client_id = str(info.get("client_id") or "")
                moved = (Decimal(str(info.get("qty") or "0")) * self.fill_fraction).quantize(
                    Decimal("0.00000001")
                )
                self.executed[client_id] = str(moved)
                status = "FILLED" if self.fill_fraction == 1 else "EXPIRED"
                self.query_status[client_id] = status
                return OutcomeView(status=status)
            return OutcomeView(status="NEW")

        result = run_fenced_dispatch(
            self.conn,
            dispatch.spec,
            build=lambda: b"body",
            signer=lambda body: b"signed:" + body,
            sender=sender,
            signed_ts_ms=self.clock.wall,
            recv_window_ms=5000,
            wall_ms=self.clock.wall_ms,
            mono_ms=self.clock.mono_ms,
            close=dispatch.close,
            swap=swap,
        )
        if not result.sent:
            raise QuickTransportError(result.reason, sent=False, category=NOT_SENT)
        if outcome in {"lost", "accept_lost"}:
            raise QuickTransportError(UNKNOWN, sent=True, category=UNKNOWN)
        categories = {
            "reject": TERMINAL_REJECT,
            "reduce_only": REDUCE_ONLY_REJECTED,
            "would_trigger": STOP_WOULD_TRIGGER,
        }
        if outcome in categories:
            raise QuickTransportError(outcome, sent=True, category=categories[outcome])
        return {"ok": True}

    # -- views for assertions ---------------------------------------------
    def wire_names(self) -> list[str]:
        return [name for name, _info in self.wire]


def patch_ledger(monkeypatch: Any, book: Book) -> None:
    """Replace the two ledger touches ``take_checkpoint`` makes. The fake book is the ledger.

    The reads (``read_symbol``) are production code against ``World``; only the
    database step (``ingest_symbol_read``) is faked. A read that observed a trade
    the fake book does not hold is not ingestable, so it is not ok.
    """
    from jarvise_assist.quick_live import guard as guard_mod
    from jarvise_assist.quick_live import protect_core

    def fake_ingest(_conn: Any, read: Any, **_kw: Any) -> Any:
        if not book.ingest_ok:
            return SimpleNamespace(ok=False, reason=book.ingest_reason)
        if read.trades:
            return SimpleNamespace(ok=False, reason="trades_unproven")
        return SimpleNamespace(ok=True, reason="ok")

    monkeypatch.setattr(protect_core, "ingest_symbol_read", fake_ingest)
    monkeypatch.setattr(
        guard_mod,
        "_book_snapshot",
        lambda _conn, _venue, _fp, symbol, _now, _core: book.snapshot(symbol),
    )


def seed(conn: sqlite3.Connection, fp: str, *, stop: str | None = "95", state: str = "OPEN") -> None:
    preview = "{}" if stop is None else f'{{"stop": "{stop}"}}'
    conn.execute(
        """
        INSERT INTO assist_exec_intent (id, kind, symbol, side, preview_json, created_at_ms, expires_at_ms, status)
        VALUES (?, 'entry', ?, 'long', ?, 1, 2, 'confirmed')
        """,
        (INTENT, SYMBOL, preview),
    )
    conn.commit()
    set_intent_state(
        conn,
        intent_id=INTENT,
        venue=VENUE,
        account_fp=fp,
        symbol=SYMBOL,
        state=state,
        position_flat=False,
        now_ms=1,
    )


def core_settings() -> GuardCoreSettings:
    return GuardCoreSettings(
        accept_owner_stop=True,
        accept_owner_trigger=frozenset({"mark", "last"}),
        accept_price_protect=False,
        last_price_max_age_ms=5000,
        grace_s=5,
    )


EXCHANGE = WriteRoute(ROUTE_EXCHANGE, "ok")
PAPER = WriteRoute(ROUTE_PAPER, "dryrun")


def make_ctx(
    conn: sqlite3.Connection,
    fp: str,
    world: World,
    clock: TClock,
    texts: list[str],
    *,
    route: WriteRoute = EXCHANGE,
    writer: Any = None,
    immediate: bool = True,
    route_check: Any = None,
    cards: bool = False,
    intent_id: str = INTENT,
) -> ProtectCtx:
    def sender(text: str, **kw: Any) -> int:
        texts.append(text)
        world.timeline.append(f"alert:{text}")
        world.markups.append(kw.get("reply_markup"))
        return 1

    return ProtectCtx(
        conn=conn,
        reader=world,
        writer=writer if writer is not None else world,
        route=route,
        venue=VENUE,
        account_fp=fp,
        symbol=SYMBOL,
        intent_id=intent_id,
        settings=load_protect_settings(conn),
        core=core_settings(),
        alerts=Alerter(sender),
        wall_ms=clock.wall_ms,
        mono_ms=clock.mono_ms,
        sleep=clock.sleep,
        immediate=immediate,
        route_check=route_check,
        cards=cards,
    )


def event_steps(conn: sqlite3.Connection, kind: str) -> list[str]:
    import json

    rows = conn.execute(
        "SELECT detail_json FROM assist_quick_event WHERE kind=? ORDER BY id", (kind,)
    ).fetchall()
    return [str(json.loads(str(row["detail_json"])).get("step")) for row in rows]


def attempts(conn: sqlite3.Connection, leg: str) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT attempt_id, state FROM assist_quick_attempt WHERE leg=? ORDER BY created_at_ms, attempt_id",
        (leg,),
    ).fetchall()
    return [(str(row["attempt_id"]), str(row["state"])) for row in rows]
