// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import { LOCK_TOAST_FALLBACK, dockButtonState, resolveLockedTap } from "./dockButtons.ts";

test("prefers display_text over the Telegram lock label", () => {
  const state = dockButtonState({
    text: "🔒 กำลังตรวจยอด",
    action: "pp:lk",
    code: "cv",
    display_text: "🔁 ทบกำไร",
    locked: true,
    lock_code: "unrecorded_transfer",
    lock_toast: "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
  });
  assert.equal(state.text, "🔁 ทบกำไร");
  assert.equal(state.locked, true);
  assert.equal(state.lockToast, "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน");
  assert.equal(state.action, "pp:lk");
  assert.equal(state.key, "cv");
});

test("falls back to text when display_text is missing", () => {
  const state = dockButtonState({
    text: "🔁 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    locked: false,
  });
  assert.equal(state.text, "🔁 ทบกำไร");
  assert.equal(state.locked, false);
  assert.equal(state.lockToast, null);
  assert.equal(state.key, "cv");
});

test("shows a lock toast only when the button is locked", () => {
  const shown = dockButtonState({
    text: "🔒 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    display_text: "🔁 ทบกำไร",
    locked: true,
    lock_toast: "ยังไม่มีกำไร ทำรายการนี้ไม่ได้",
  });
  assert.equal(shown.lockToast, "ยังไม่มีกำไร ทำรายการนี้ไม่ได้");
  assert.equal(shown.locked, true);

  const unlocked = dockButtonState({
    text: "🔁 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    locked: false,
    lock_toast: "ไม่ควรโชว์",
  });
  assert.equal(unlocked.locked, false);
  assert.equal(unlocked.lockToast, null);
});

test("locked with empty or missing toast uses the fallback and does not route", () => {
  for (const lock_toast of [undefined, null, ""]) {
    const state = dockButtonState({
      text: "🔒 ทบกำไร",
      action: "pp:rq:cv",
      code: "cv",
      display_text: "🔁 ทบกำไร",
      locked: true,
      lock_toast,
    });
    assert.equal(state.locked, true);
    assert.equal(state.lockToast, LOCK_TOAST_FALLBACK);
    assert.equal(state.lockToast, "ตอนนี้ทำรายการนี้ไม่ได้");
    // Dashboard calls onButton only when locked is false, so this action is not run.
    assert.equal(state.action, "pp:rq:cv");
    assert.notEqual(state.lockToast, null);
  }
});

test("keeps non-NAV buttons on their own text and does not lock them", () => {
  const view = dockButtonState({ text: "🔄 ดูยอด", action: "pp:v" });
  assert.deepEqual(view, {
    key: "pp:v🔄 ดูยอด",
    text: "🔄 ดูยอด",
    locked: false,
    lockToast: null,
    action: "pp:v",
  });

  const stray = dockButtonState({
    text: "💰 แจ้งฝาก",
    action: "pp:dep",
    lock_toast: "ไม่ควรโชว์",
  });
  assert.equal(stray.text, "💰 แจ้งฝาก");
  assert.equal(stray.locked, false);
  assert.equal(stray.lockToast, null);
  assert.equal(stray.key, "pp:dep💰 แจ้งฝาก");
});

test("NAV key is the code and stays the same when the action flips", () => {
  const keys = ["cv", "wd", "cl"].map((code) => {
    const locked = dockButtonState({
      text: "🔒 กำลังตรวจยอด",
      action: "pp:lk",
      code,
      display_text: code,
      locked: true,
      lock_toast: "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
    });
    const open = dockButtonState({
      text: "🔁 ทบกำไร",
      action: `pp:rq:${code}`,
      code,
      display_text: "🔁 ทบกำไร",
      locked: false,
    });
    assert.equal(locked.key, code);
    assert.equal(open.key, locked.key);
    assert.notEqual(locked.action, open.action);
    return locked.key;
  });
  assert.deepEqual(keys, ["cv", "wd", "cl"]);
});

const lockedPrev = {
  text: "🔒 ทบกำไร",
  action: "pp:lk",
  code: "cv",
  display_text: "🔁 ทบกำไร",
  locked: true,
  lock_toast: "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
};

test("missing toast uses the Thai fallback and does not route to an action", () => {
  for (const lock_toast of [undefined, null, ""]) {
    const decision = resolveLockedTap(lockedPrev, [
      {
        text: "🔒 ทบกำไร",
        action: "pp:rq:cv",
        code: "cv",
        display_text: "🔁 ทบกำไร",
        locked: true,
        lock_toast,
      },
    ]);
    assert.deepEqual(decision, { kind: "note", message: LOCK_TOAST_FALLBACK });
    assert.equal("action" in decision, false);
    assert.equal(decision.message, "ตอนนี้ทำรายการนี้ไม่ได้");
  }
});

test("fresh card unlocked clears the note and does not preview", () => {
  const decision = resolveLockedTap(lockedPrev, [
    {
      text: "🔁 ทบกำไร",
      action: "pp:rq:cv",
      code: "cv",
      display_text: "🔁 ทบกำไร",
      locked: false,
    },
  ]);
  assert.deepEqual(decision, { kind: "clear" });
  assert.equal("action" in decision, false);
});

test("still locked uses the fresh toast", () => {
  const decision = resolveLockedTap(lockedPrev, [
    {
      text: "🔒 ทบกำไร",
      action: "pp:lk",
      code: "cv",
      display_text: "🔁 ทบกำไร",
      locked: true,
      lock_toast: "ยังไม่มีกำไร ทำรายการนี้ไม่ได้",
    },
  ]);
  assert.deepEqual(decision, {
    kind: "note",
    message: "ยังไม่มีกำไร ทำรายการนี้ไม่ได้",
  });
});

test("fetch failed keeps the old message", () => {
  const decision = resolveLockedTap(lockedPrev, null);
  assert.deepEqual(decision, {
    kind: "keep",
    message: "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
  });
});
