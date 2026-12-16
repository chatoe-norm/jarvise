# Card Review Button Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

## Context

The owner (Thai, Telegram) wants a **🔍 รีวิว** button on each Main signal card, so before entering a trade he can ask "is this trade still OK to take?" and get an answer right away.

What is true today:
- The Hermes Reviewer already comments on each new card, but only as a separate message 1–2 minutes later. Its pass/reject is **deterministic**: `build_review_bundle` runs 11 rule checks, and the LLM only writes the comment. The finish step rejects any LLM verdict that does not match the bundle.
- On the VPS `JARVISE_ASSIST_EXECUTE=off`, so cards show only "⏭ ข้าม". The owner enters manually on Binance.
- Tonight (16 Dec, 20:25 round) the reviewer rejected both BTC and ETH: `stop_beyond_swing`, `reachable_r`, and others.

Owner decisions, 16 Dec 2026:
1. **Warn only.** A reject never blocks or changes entry. No change to `execute.py` or the "เข้าไม้" flow.
2. **Instant rule check.** On tap, run the same 11 checks on the latest closed bars (no LLM, no cost, under 1 s). Also show the Hermes verdict from card time, if there is one.

Outcome: tap 🔍 รีวิว → one Thai message: pass or not, which checks failed with value and threshold, the Hermes verdict at card time, and a "warning only" line.

**Goal:** add an on-demand, deterministic review of a Main signal card, reachable from a button on the card.

**Architecture:**
- A new pure module `jarvise_review/tap.py` builds the review text from `assist_signal` + `market_technicals` + `hermes_review`, reusing `card_from_signal` and `build_review_bundle`.
- `keyboard.py` adds the button. `listen.py` routes the new `rv:` callback and sends the text through the listener's existing `send_fn`.

**Tech stack:** Python 3.12, sqlite3, pytest. Existing modules only, no new dependencies.

## Global Constraints

- Do not edit any path in `tests/review/test_main_untouched.py::DENY`: `execute.py`, `watch.py`, `store.py`, `quick_execute.py`, `signals.py`, `messages.py` under `src/jarvise_assist/`, and `src/jarvise_analyze/engine.py`. `test_c2` fails the branch if any of them changes.
- `src/jarvise_review/*.py` must not import from `FORBIDDEN` (`jarvise_assist.store`, `.execute`, `.signals`, `jarvise_trade`, `redis`, …), and must not call `send_message`. Guard test: `test_a3`. In `tap.py`, read `assist_signal` with SQL, not `get_signal`.
- Card text and the Hermes flow stay unchanged. The only Main card change is one extra inline button. `hermes_review` rows are read only; the tap never writes them and never calls Hermes or n8n.
- The tap writes nothing to the DB.
- Live off, VPS `.env` untouched, floors 0.55/0.70, analyzer formula, 1.5× ATR stop, `flat_exit`, `same_side_hold`, universe: all unchanged.
- Callback prefix `rv:` + signal id. It must fit Telegram's 64-byte limit; ids look like `as_1437bd708c364083`.

## Review Focus

1. **Expired card:** `expires_at_ms < now`. Reply `การ์ดนี้หมดอายุแล้ว — กด 🔎 coin trend เพื่อคิดราคาใหม่` and compute nothing. Test in Task 1.
2. **Stale or missing bars:** the bundle returns `cannot_assess`. Show `⚠️ ประเมินไม่ได้` with the bundle's `missing` list, never "pass". Test in Task 1.
3. **Unknown or old signal id:** reply `ไม่พบสัญญาณ`, no crash. Test in Task 1.
4. **No Hermes row yet** (tap within 1–2 minutes of the card): omit the Hermes line, do not error. Test in Task 1.
5. **Exception inside the review:** the listener answers the callback, sends `รีวิวไม่สำเร็จ ลองใหม่อีกครั้ง`, and logs the exception. Test in Task 2.

---

### Task 1: `jarvise_review/tap.py`: review text for one signal

**Files:**
- Create: `src/jarvise_review/tap.py`
- Modify: `src/jarvise_review/job.py`, `card_from_signal`:
  - add the keyword `as_of_ms: int | None = None`; when it is `None`, `as_of = int(row["sent_at_ms"])` as today;
  - widen `row` to `Mapping[str, Any]`.
  - Existing callers do not change.
- Test: `tests/review/test_tap.py`. Use `tests/review/support.py`: `open_review_db`, `insert_signal`, `cards_by_id("cards.json")`, `reviewer_settings`.

**Interfaces:**
- Produces:
  - `REVIEW_TAP_PREFIX = "rv:"`
  - `review_signal_now(conn: sqlite3.Connection, signal_id: str, *, now_ms: int, settings: TraderSettings | None = None, card: Mapping[str, Any] | None = None) -> str`
  - `card` is a test injection, the same pattern as `prepare_review(cards=...)`. When it is `None`, build the card with `card_from_signal(conn, row, settings, now_ms=now_ms, as_of_ms=now_ms)`.
  - When `settings` is `None`, use `load_trader_settings(quiet=True)` from `src/jarvise_trader/settings.py:461`.
- Consumes:
  - `build_review_bundle` (`src/jarvise_review/bundle.py:233`)
  - `PASS_LINE_TH` (`src/jarvise_review/message.py:10`)

**Message copy:** exact; values come from the bundle.

```
🔍 รีวิว {SYMBOL} {SIDE}  · ตรวจตอน {HH:MM ICT}
✅ ผ่านครบ {n} ข้อ                       # verdict pass
❌ ไม่ผ่าน {k} จาก {n} ข้อ                # verdict reject
✗ {label}: {value} (ต้อง {threshold})    # one line per failing check, bundle order
⚠️ ประเมินไม่ได้: {missing joined ", "}  # cannot_assess
Hermes ตอนส่งการ์ด {HH:MM}: {verdict}    # only when hermes_review.status='finished'
{PASS_LINE_TH}                           # pass only
คำเตือนเท่านั้น — ไม่ได้ล็อกการเข้าไม้
```

Thai labels, keyed by check id:

| Check id | Label |
|---|---|
| `adx_min` | แนวโน้มแรงพอ |
| `adx_rising` | ADX กำลังเพิ่ม |
| `di_gap` | ทิศ DI ตรงฝั่ง |
| `structure` | โครงสร้าง swing 4h |
| `not_local_range` | ไม่อยู่ในกรอบแคบ |
| `not_mid_range` | ไม่อยู่กลางกรอบ |
| `opposing_zone_distance` | ห่างแนวฝั่งตรงข้ามพอ |
| `stop_beyond_swing` | stop พ้น swing |
| `reachable_r` | ระยะถึงเป้า (R) |
| `btc_check` | BTC ไม่กดดัน |
| `max_chase` | ราคาไม่หนีจุดเข้า |
| `majors_mutex` | ไม่ชนไม้ major ฝั่งเดียวกัน |

An unknown id falls back to the raw id.

`{value}`:
- a scalar is formatted like `message._fmt`, e.g. `24.9005`;
- a dict or list value is shown as `—`, and the threshold still prints.

- [ ] **Step 1: Write failing tests** in `tests/review/test_tap.py`:
  - `test_pass_card_lists_no_failures`: fixture P1 card injected. Text contains `✅ ผ่านครบ` and `PASS_LINE_TH`, and no `✗`.
  - `test_reject_card_lists_each_failing_check_with_threshold`: a reject fixture card. One `✗` line per `bundle["failing"]` id, each with its Thai label and `(ต้อง ` + the check's threshold. Text contains `คำเตือนเท่านั้น`.
  - `test_cannot_assess_never_says_pass`: card with empty klines. Text contains `⚠️ ประเมินไม่ได้`, and contains neither `✅` nor `PASS_LINE_TH`.
  - `test_expired_signal_short_circuits`: `expires_at_ms = now_ms - 1`. Returns exactly the expired copy. `build_review_bundle` is not called (monkeypatch it to raise).
  - `test_unknown_signal`: returns `ไม่พบสัญญาณ`.
  - `test_hermes_line_only_when_finished`: no row → no `Hermes` line; a finished row with verdict `reject` → a line containing `Hermes ตอนส่งการ์ด` and `reject`.
  - `test_tap_writes_nothing`: `signal_bytes(conn)` and `SELECT * FROM hermes_review` are equal before and after.
  - `test_card_from_signal_as_of_override`: with `as_of_ms`, the returned card's `as_of_ms` equals the override. Without it, it equals `sent_at_ms`.
- [ ] **Step 2:** `.venv\Scripts\python.exe -m pytest tests/review/test_tap.py -v` → FAIL (module missing).
- [ ] **Step 3:** Implement `tap.py`, plus the `card_from_signal` keyword.
- [ ] **Step 4:** `.venv\Scripts\python.exe -m pytest tests/review -q` → all pass. This includes `test_main_untouched` (A3 import and send guards).
- [ ] **Step 5:** Commit `feat(review): on-demand rule review text for a signal card`.

### Task 2: Button on the card + `rv:` callback route

**Files:**
- Modify: `src/jarvise_assist/keyboard.py`, `skip_inline_keyboard`. Row order becomes:
  - `[🔍 รีวิว (rv:{signal_id})]`
  - then the existing `เข้าไม้` / Quick label button when `entry=True`
  - then `⏭ ข้าม`

  The signature does not change, so `signals.py` stays untouched.
- Modify: `src/jarvise_assist/listen.py`. Inside the callback branch (owner chat check at :151 is already done), add a branch before the exec-prefix branch at :249:

  ```
  if data.startswith(REVIEW_TAP_PREFIX):
      answer_fn(cq_id, text="กำลังตรวจ…")
      try:
          text = review_signal_now(conn, data.removeprefix(REVIEW_TAP_PREFIX), now_ms=ts)
      except Exception: logger.exception(...); text = "รีวิวไม่สำเร็จ ลองใหม่อีกครั้ง"
      send_fn(text)
      return {"ok": True, "review_tap": signal_id}
  ```

  This must run before the fallback `get_signal(conn, data)` skip handler. An `rv:` payload must never mark a card skipped.
- Test: `tests/test_assist_listen.py`. Update any test that pins the old exact `skip_inline_keyboard` row; grep `tests/` for `skip_inline_keyboard` and `"⏭ ข้าม"`.

- [ ] **Step 1: Write failing tests:**
  - `test_card_keyboard_has_review_button_first`: `skip_inline_keyboard("as_x")["inline_keyboard"][0][0] == {"text": "🔍 รีวิว", "callback_data": "rv:as_x"}`. With `entry=True` the row has 3 buttons, ending with `⏭ ข้าม`.
  - `test_review_tap_sends_review_and_does_not_skip`: seed a signal, monkeypatch `listen_mod.review_signal_now` to return `"R"`, process a callback `rv:<id>` from the owner chat. One send with text `"R"`; signal status unchanged (not `skipped`); `answer_fn` called once.
  - `test_review_tap_error_reports_and_keeps_listener`: the patched function raises. One send `รีวิวไม่สำเร็จ ลองใหม่อีกครั้ง`; no exception escapes.
  - `test_review_tap_from_foreign_chat_ignored`: the same callback from chat 999 sends nothing.
- [ ] **Step 2:** Run these tests → FAIL.
- [ ] **Step 3:** Implement the `keyboard.py` and `listen.py` changes; fix pinned-row assertions in existing tests.
- [ ] **Step 4:** Run the full check suite (see Verification) → green. `test_c1_c3_main_sender_payload_matches…` must still pass: the reviewer off and on both get the same button.
- [ ] **Step 5:** Commit `feat(assist): 🔍 รีวิว button on signal cards`.

## Verification

- `.venv\Scripts\ruff.exe check src tests`
- `.venv\Scripts\ruff.exe format --check src tests`
- `.venv\Scripts\python.exe -m mypy src`
- `.venv\Scripts\python.exe -m pytest`

All must pass. `web/` does not change.

After deploy:
1. At the next signal round (:25 of 00/04/08/12/16/20 ICT), the new card shows `🔍 รีวิว` next to `⏭ ข้าม`.
2. The owner taps it. One message arrives within about 2 s.
3. `docker logs jarvise-jobs-1` shows no traceback.
4. `select count(*) from hermes_review` is the same before and after the tap.
5. Cards sent before the deploy have no button. That is expected.

## Handoff (Cursor)

Cursor implements; Claude reviews the PR.

- Ship: `fdpy` up to the PR with CI green. **Open the PR, do not merge.** The owner types "merge #N".
- No merge, deploy or restart in the blackouts: 08:13–08:21 ICT, minutes :18–:26 of hours 00/04/08/12/16/20 ICT, and the 30 minutes before each.
- Hermes E3 is still counting real reviews; deadline Thu 17 Dec 20:44 ICT. This change must not alter `hermes_review` or the n8n flow.
- Report: PR URL, CI result, and the text of one `review_signal_now` output for a reject fixture.
