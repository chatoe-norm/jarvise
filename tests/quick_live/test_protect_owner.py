"""PR-4b owner entry points: the ``qg:`` callback, the re-arm CLI, the guard task that runs them.

Every test uses the temporary SQLite database and the scripted fake venue. A
tap or a CLI command only records a request; the guard task does the work, and
these tests drive that task through ``choose_task`` and ``run_task``, which are
the entry points the read pass uses. No socket, no key, no real order.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.quick_live.http_guard import install_socket_guard
from tests.quick_live.protect_world import INTENT, SYMBOL, VENUE, attempts, event_steps, make_ctx
from tests.quick_live.test_protect import Rig, _own_tp, link_identity
from typer.testing import CliRunner

from jarvise.cli import app
from jarvise_assist.listen import process_update
from jarvise_assist.quick_live.alerts import Alerter, alert_text
from jarvise_assist.quick_live.guard_core import REPLACE_STOP, GuardAction
from jarvise_assist.quick_live.owner_actions import (
    QG_PREFIX,
    pending_owner_request,
    rearm_confirm_text,
    record_request,
    release_keyboard,
)
from jarvise_assist.quick_live.protect_core import CARD_KINDS
from jarvise_assist.quick_live.protect_gate import ROUTE_NONE, ROUTE_PAPER, WriteRoute
from jarvise_assist.quick_live.protect_pool import (
    TASK_OWNER,
    TASK_RELEASED,
    TASK_RESTORE,
    OwnedWriter,
    ProtectHooks,
    Task,
    choose_task,
    run_task,
)
from jarvise_assist.quick_live.protect_restore import restore_stop
from jarvise_assist.store import ensure_settings

CHAT = 42
NOW = 1_800_000_000_000
runner = CliRunner()


@pytest.fixture(autouse=True)
def _no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    install_socket_guard(monkeypatch)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", str(CHAT))


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    made = Rig(tmp_path, monkeypatch)
    ensure_settings(made.conn)
    yield made
    made.close()


def _button(*, generation: int = 0, version: int | None = None) -> str:
    return release_keyboard(INTENT, generation, version)["inline_keyboard"][0][0]["callback_data"]


class Chat:
    """What the owner chat saw: texts, their markups, and the answered callback ids."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.answers: list[str] = []

    def send(self, text: str, **kw: Any) -> None:
        self.sent.append({"text": text, "markup": kw.get("reply_markup")})

    def answer(self, cq_id: str, text: str | None = None) -> None:
        del text
        self.answers.append(cq_id)


def _tap(rig: Rig, chat: Chat, data: str, *, chat_id: int = CHAT) -> dict[str, Any]:
    update = {
        "callback_query": {
            "id": f"cq-{len(chat.answers)}",
            "data": data,
            "message": {"chat": {"id": chat_id}, "message_id": 1},
        }
    }
    return process_update(rig.conn, update, send=chat.send, answer=chat.answer, now_ms_value=NOW)


def _request(rig: Rig, *, generation: int = 0, version: int | None = None) -> None:
    record_request(
        rig.conn,
        step="release_requested",
        venue=VENUE,
        symbol=SYMBOL,
        intent_id=INTENT,
        generation=generation,
        version=version,
        now_ms=10,
        proof="telegram",
    )


# --- callback ----------------------------------------------------------------


def test_the_button_data_is_in_the_qg_namespace_and_short_enough_for_telegram() -> None:
    data = _button(generation=3, version=120)
    assert data.startswith(QG_PREFIX) and data == "qg:rl:abcdef123456:3:120"
    assert len(data.encode()) <= 64
    assert len(_button(generation=3, version=None).encode()) <= 64


def test_a_foreign_chat_cannot_reach_the_handler(rig: Rig) -> None:
    chat = Chat()
    out = _tap(rig, chat, _button(), chat_id=99)
    assert out == {"ignored": "foreign_chat"}
    assert chat.sent == [] and chat.answers == []
    assert pending_owner_request(rig.conn, INTENT) is None
    assert event_steps(rig.conn, "protect_hold") == []


def test_the_first_tap_asks_to_confirm_and_the_second_records_a_request_only(rig: Rig) -> None:
    chat = Chat()
    assert restore_stop(rig.ctx).status == "placed"
    wire_before = list(rig.world.wire)
    first = _tap(rig, chat, _button())
    assert first == {"ok": True, "confirm": True}
    card = chat.sent[-1]["markup"]["inline_keyboard"][0][0]["callback_data"]
    assert card == _button() + ":y"
    assert pending_owner_request(rig.conn, INTENT) is None
    second = _tap(rig, chat, card)
    assert second == {"ok": True, "requested": "release"}
    request = pending_owner_request(rig.conn, INTENT)
    assert request is not None and request[0] == "release" and request[2] is True
    assert request[1]["generation"] == 0 and request[1]["version"] is None
    # Recording the request neither released the trade nor touched the venue.
    assert rig.state() == "OPEN"
    assert rig.world.wire == wire_before
    assert chat.answers == ["cq-0", "cq-1"]


@pytest.mark.parametrize("data", ["qg:rl:abcdef123456:0:n", "qg:rl:abcdef123456:0:n:y"])
def test_a_card_for_an_older_generation_is_refused_on_either_tap(rig: Rig, data: str) -> None:
    link_identity(rig)
    rig.conn.execute("UPDATE assist_quick_identity SET position_gen=1 WHERE intent_id=?", (INTENT,))
    rig.conn.commit()
    chat = Chat()
    out = _tap(rig, chat, data)
    assert out == {"ok": False, "reason": "stale"}
    assert pending_owner_request(rig.conn, INTENT) is None
    assert chat.sent and "เก่า" in chat.sent[-1]["text"]


def test_a_card_for_an_older_ledger_watermark_is_refused(rig: Rig) -> None:
    chat = Chat()
    assert _tap(rig, chat, "qg:rl:abcdef123456:0:5:y") == {"ok": False, "reason": "stale"}
    assert pending_owner_request(rig.conn, INTENT) is None


def test_malformed_unknown_and_already_released_taps_do_nothing(rig: Rig) -> None:
    chat = Chat()
    assert _tap(rig, chat, "qg:zz:abcdef123456:0:n") == {"ignored": "bad_qg"}
    assert _tap(rig, chat, "qg:rl:abcdef123456:x:n") == {"ignored": "bad_qg"}
    assert _tap(rig, chat, "qg:rl:abcdef123456:0:n:z") == {"ignored": "bad_qg"}
    assert _tap(rig, chat, "qg:rl:nosuchintent:0:n:y") == {"ok": False, "reason": "intent"}
    rig.conn.execute("UPDATE assist_quick_intent SET state='RELEASED_OPEN' WHERE intent_id=?", (INTENT,))
    rig.conn.commit()
    assert _tap(rig, chat, "qg:rl:abcdef123456:0:n:y") == {"ok": False, "reason": "state"}
    assert pending_owner_request(rig.conn, INTENT) is None


def test_no_qg_collision_with_the_other_callback_prefixes() -> None:
    src = Path(__file__).resolve().parents[2] / "src" / "jarvise_assist" / "listen.py"
    text = src.read_text(encoding="utf-8")
    assert text.count('data.startswith("qg:")') == 1
    assert text.count("qg:") == 1
    # The Quick guard namespace sits after the owner-chat gate and is its own branch.
    for taken in ("qs:", "qc:", "qk:"):
        assert text.count(f'data.startswith("{taken}")') == 1, taken
    assert text.index('data.startswith("qc:")') < text.index('data.startswith("qg:")')


# --- cards -------------------------------------------------------------------


def test_a_blocked_alert_carries_the_release_button_and_a_plain_one_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = Rig(tmp_path, monkeypatch, name="cards.db", stop=None)
    try:
        ctx = make_ctx(made.conn, made.fp, made.world, made.clock, made.texts, cards=True)
        assert restore_stop(ctx).status == "no_level"
        shown = [item for item in made.world.markups if item is not None]
        assert shown and shown[-1]["inline_keyboard"][0][0]["callback_data"] == "qg:rl:abcdef123456:0:n"
        assert "unprotected_blocked" in CARD_KINDS and "restore_placed" not in CARD_KINDS
        assert made.world.wire == []
    finally:
        made.close()


def test_without_cards_no_markup_is_attached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = Rig(tmp_path, monkeypatch, name="nocards.db", stop=None)
    try:
        assert restore_stop(made.ctx).status == "no_level"
        assert all(item is None for item in made.world.markups)
    finally:
        made.close()


# --- the guard task runs the request ------------------------------------------


def test_the_task_the_read_pass_picks_carries_out_the_release(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    assert choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ()) is None
    _request(rig)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None and task.kind == TASK_OWNER
    assert run_task(rig.ctx, task.kind) == "released"
    assert rig.state() == "RELEASED_OPEN"
    assert len(rig.world.algos) == 1 and rig.world.algos[0]["clientAlgoId"].endswith("-sl2")
    assert event_steps(rig.conn, "protect_hold")[-1] == "released"
    # The request is closed: the next pass follows RELEASED_OPEN.
    follow = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert follow is not None and follow.kind == TASK_RELEASED


def test_a_release_with_an_unproven_cancel_stays_a_task_until_it_is_proven(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    _own_tp(rig)
    rig.world.cancel_is_noop = True
    _request(rig)
    assert run_task(rig.ctx, TASK_OWNER) == "pending"
    assert rig.state() == "OPEN"
    again = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert again is not None and again.kind == TASK_OWNER
    request = pending_owner_request(rig.conn, INTENT)
    assert request is not None and request[2] is False
    rig.world.cancel_is_noop = False
    assert run_task(rig.ctx, TASK_OWNER) == "released"
    assert rig.state() == "RELEASED_OPEN"
    follow = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert follow is not None and follow.kind == TASK_RELEASED


def test_a_request_older_than_the_generation_is_refused_when_the_task_runs(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    link_identity(rig)
    _request(rig, generation=0)
    rig.conn.execute("UPDATE assist_quick_identity SET position_gen=1 WHERE intent_id=?", (INTENT,))
    rig.conn.commit()
    wire_before = list(rig.world.wire)
    fresh = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts)
    assert run_task(fresh, TASK_OWNER) == "refused"
    assert rig.state() == "OPEN"
    assert rig.world.wire == wire_before
    assert event_steps(rig.conn, "protect_hold")[-1] == "request_stale"
    assert alert_text("stale_request", SYMBOL) in rig.texts
    assert pending_owner_request(rig.conn, INTENT) is None


def test_a_release_never_runs_while_the_position_has_no_stop(rig: Rig) -> None:
    _request(rig)
    uncovered = (GuardAction(REPLACE_STOP, SYMBOL, "x", intent_id=INTENT),)
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, uncovered)
    assert task is not None and task.kind == TASK_RESTORE
    assert run_task(rig.ctx, TASK_OWNER) == "refused"
    assert rig.state() == "OPEN"
    assert rig.world.wire == []


def test_a_held_intent_acts_only_on_a_rearm_request(rig: Rig) -> None:
    rig.conn.execute("UPDATE assist_quick_intent SET state='RELEASED_OPEN' WHERE intent_id=?", (INTENT,))
    rig.conn.commit()
    _request(rig)
    held = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert held is not None and held.kind == TASK_RELEASED
    record_request(
        rig.conn,
        step="rearm_requested",
        venue=VENUE,
        symbol=SYMBOL,
        intent_id=INTENT,
        generation=0,
        version=None,
        now_ms=11,
        proof="cli",
    )
    task = choose_task(rig.conn, VENUE, rig.fp, SYMBOL, ())
    assert task is not None and task.kind == TASK_OWNER


# --- the CLI -----------------------------------------------------------------


def _cli(rig: Rig, *extra: str, venue: str = VENUE, confirm: str | None = None) -> Any:
    db = Path(rig.conn.execute("PRAGMA database_list").fetchone()["file"])
    args = [
        "assist",
        "quick-account",
        "rearm-legacy",
        "--venue",
        venue,
        "--symbol",
        SYMBOL,
        "--intent-id",
        INTENT,
        "--confirm",
        confirm if confirm is not None else rearm_confirm_text(SYMBOL, INTENT),
        "--db",
        str(db),
        *extra,
    ]
    return runner.invoke(app, args)


def _held(rig: Rig) -> None:
    assert restore_stop(rig.ctx).status == "placed"
    rig.conn.execute("UPDATE assist_quick_intent SET state='DETACHED' WHERE intent_id=?", (INTENT,))
    rig.conn.commit()


def test_the_cli_records_a_request_after_the_identity_checks_and_sends_nothing(rig: Rig) -> None:
    _held(rig)
    link_identity(rig)
    wire_before = list(rig.world.wire)
    result = _cli(rig)
    assert result.exit_code == 0, result.stdout
    assert json.loads(result.stdout)["ok"] is True
    request = pending_owner_request(rig.conn, INTENT)
    assert request is not None and request[0] == "rearm"
    assert rig.state() == "DETACHED"
    assert rig.world.wire == wire_before


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"confirm": "rearm:BTCUSDT"}, "confirm"),
        ({"venue": "paper"}, "venue"),
        ({"venue": "live"}, "no_intent"),
    ],
)
def test_the_cli_refuses_a_wrong_confirm_a_paper_venue_and_an_unknown_intent(
    rig: Rig, kwargs: dict[str, str], reason: str
) -> None:
    _held(rig)
    link_identity(rig)
    result = _cli(rig, **kwargs)
    assert result.exit_code == 2
    assert json.loads(result.stdout) == {"ok": False, "reason": reason}
    assert pending_owner_request(rig.conn, INTENT) is None


def test_the_cli_refuses_an_intent_with_no_identity_row_and_a_wrong_account(rig: Rig) -> None:
    _held(rig)
    missing = _cli(rig)
    assert missing.exit_code == 2 and json.loads(missing.stdout)["reason"] == "no_identity"
    link_identity(rig)
    wrong = _cli(rig, "--account-fp", "someone-else")
    assert wrong.exit_code == 2 and json.loads(wrong.stdout)["reason"] == "mismatch"
    assert pending_owner_request(rig.conn, INTENT) is None


# --- hook plumbing, factory ownership, and the paper route --------------------


class _Disposable:
    def __init__(self) -> None:
        self.disposed = 0

    def dispose(self) -> None:
        self.disposed += 1


class _Client:
    def __init__(self) -> None:
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


def _hooks(rig: Rig, writer: Any, *, route: WriteRoute, paper_reads: Any = None) -> ProtectHooks:
    db = Path(rig.conn.execute("PRAGMA database_list").fetchone()["file"])
    return ProtectHooks(
        db_path=str(db),
        reader_factory=lambda _v, _c, _fp: (rig.world, None),
        writer_factory=lambda _v, _c, _fp: (writer, None),
        route=lambda _g, _v: route,
        paper_reads=paper_reads,
        alerts=Alerter(lambda _text, **_kw: 1),
    )


def test_the_hook_starts_an_owner_task_for_a_symbol_with_no_decided_actions(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs: list[Any] = []
    hooks = _hooks(rig, _Disposable(), route=WriteRoute("exchange", "ok"))
    hooks._runner = jobs.append
    seen: list[str] = []
    monkeypatch.setattr(hooks, "execute", lambda task: seen.append(task.kind) or "ok")
    assert hooks.on_outcome(rig.conn, VENUE, rig.fp, SYMBOL, (), 5) == "none"
    _request(rig)
    assert hooks.on_outcome(rig.conn, VENUE, rig.fp, SYMBOL, (), 6) == "started"
    jobs[0]()
    assert seen == [TASK_OWNER]


def test_execute_disposes_a_factory_owned_writer_and_leaves_a_caller_double_alone(rig: Rig) -> None:
    owned = _Disposable()
    task = Task(TASK_OWNER, VENUE, rig.fp, SYMBOL, INTENT)
    assert _hooks(rig, owned, route=WriteRoute("exchange", "ok")).execute(task) == "refused"
    assert owned.disposed == 1

    class _Plain:
        pass

    assert _hooks(rig, _Plain(), route=WriteRoute("exchange", "ok")).execute(task) == "refused"


def test_the_owned_writer_closes_its_client_once_and_hides_the_adapter_behind_it() -> None:
    from jarvise_assist.quick_live.protect_core import unwrap_writer

    class _Adapter:
        marker = "adapter"

    client = _Client()
    owned = OwnedWriter(_Adapter(), client)
    assert owned.marker == "adapter"
    assert isinstance(unwrap_writer(owned), _Adapter)
    owned.dispose()
    owned.dispose()
    assert client.closed == 1


def test_the_paper_route_builds_a_paper_adapter_and_reaches_no_signed_write(rig: Rig) -> None:
    from jarvise_assist.quick_live.protect_core import send_write  # noqa: F401  (import pins the surface)

    class _Signed:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"signed writer touched: {name}")

    hooks = _hooks(
        rig, _Signed(), route=WriteRoute(ROUTE_PAPER, "dryrun"), paper_reads=lambda _c, _fp: rig.world
    )
    task = Task(TASK_RESTORE, VENUE, rig.fp, SYMBOL, INTENT, immediate=True)
    assert hooks.execute(task) == "dry_run"
    assert rig.world.wire == []
    assert attempts(rig.conn, "sl") == []


def test_a_paper_task_without_dry_run_reads_opens_no_writer(rig: Rig) -> None:
    hooks = _hooks(rig, object(), route=WriteRoute(ROUTE_PAPER, "dryrun"), paper_reads=None)
    hooks._reader_factory = lambda *_args: pytest.fail("paper task tried to open an exchange reader")
    task = Task(TASK_RESTORE, VENUE, rig.fp, SYMBOL, INTENT, immediate=True)
    assert hooks.execute(task) == "reader_unavailable"
    assert rig.world.wire == []


def test_a_signed_writer_is_refused_on_the_paper_route_and_a_paper_adapter_on_the_exchange_route(
    rig: Rig,
) -> None:
    from jarvise_assist.quick_live.client import PaperAdapter

    paper = make_ctx(
        rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route=WriteRoute(ROUTE_PAPER, "dryrun")
    )
    result = restore_stop(paper)
    assert (result.status, result.detail) == ("blocked", "paper_needs_paper_adapter")
    exchange = make_ctx(
        rig.conn,
        rig.fp,
        rig.world,
        rig.clock,
        rig.texts,
        writer=PaperAdapter(rig.world),
    )
    result = restore_stop(exchange)
    assert (result.status, result.detail) == ("blocked", "exchange_needs_signed_adapter")
    assert rig.world.wire == []


def test_the_route_is_read_again_at_every_write_and_a_closed_gate_stops_the_task(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def gate() -> WriteRoute:
        calls["n"] += 1
        return WriteRoute("exchange", "ok") if calls["n"] == 1 else WriteRoute(ROUTE_NONE, "assist_off")

    rig.world.fill_fraction = Decimal("0.5")
    ctx = make_ctx(rig.conn, rig.fp, rig.world, rig.clock, rig.texts, route_check=gate)
    from jarvise_assist.quick_live.protect_close import close_bot

    # The fake ledger already debits the partial fill in World._fill.
    monkeypatch.setattr(
        "jarvise_assist.quick_live.protect_close._ingested_close_qty", lambda _ctx, _row: Decimal("0.5")
    )
    result = close_bot(ctx, "test")
    assert rig.world.wire_names() == ["market_order"]
    assert calls["n"] == 2
    assert (result.status, result.detail) == ("blocked", "route_assist_off")


def test_a_route_that_changed_kind_since_the_task_began_writes_nothing(rig: Rig) -> None:
    ctx = make_ctx(
        rig.conn,
        rig.fp,
        rig.world,
        rig.clock,
        rig.texts,
        route_check=lambda: WriteRoute(ROUTE_PAPER, "dryrun"),
    )
    result = restore_stop(ctx)
    assert result.status == "blocked" and result.detail == "route_route_changed"
    assert rig.world.wire == []
