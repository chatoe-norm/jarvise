// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import { dockButtonState } from "./dockButtons.ts";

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
  assert.equal(state.key, "pp:lkcv");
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
});

test("routes a lock toast only when the button is locked and the toast is non-empty", () => {
  const shown = dockButtonState({
    text: "🔒 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    display_text: "🔁 ทบกำไร",
    locked: true,
    lock_toast: "ยังไม่มีกำไร ทำรายการนี้ไม่ได้",
  });
  assert.equal(shown.lockToast, "ยังไม่มีกำไร ทำรายการนี้ไม่ได้");

  const missing = dockButtonState({
    text: "🔒 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    display_text: "🔁 ทบกำไร",
    locked: true,
    lock_toast: null,
  });
  assert.equal(missing.locked, true);
  assert.equal(missing.lockToast, null);

  const empty = dockButtonState({
    text: "🔒 ทบกำไร",
    action: "pp:rq:cv",
    code: "cv",
    locked: true,
    lock_toast: "",
  });
  assert.equal(empty.lockToast, null);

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

test("locked NAV buttons keep distinct keys when the Telegram label is shared", () => {
  const keys = ["cv", "wd", "cl"].map(
    (code) =>
      dockButtonState({
        text: "🔒 กำลังตรวจยอด",
        action: "pp:lk",
        code,
        display_text: code,
        locked: true,
        lock_toast: "มีเงินโอนที่ยังไม่บันทึก — รอแอดมิน",
      }).key,
  );
  assert.deepEqual(keys, ["pp:lkcv", "pp:lkwd", "pp:lkcl"]);
});
