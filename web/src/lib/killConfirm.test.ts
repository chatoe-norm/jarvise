import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  CONFIRM_EXPIRED_TEXT,
  KILL_CONFIRM_FAILED_TEXT,
  KILL_ERROR_TEXT,
  confirmExpiresAtMs,
  confirmExpiry,
  confirmWordMatches,
  currentStateLine,
  killErrorText,
  killRefusalMessage,
  killStep2,
} from "./killConfirm.ts";

describe("confirmWordMatches", () => {
  it("requires the server word exactly", () => {
    assert.equal(confirmWordMatches("KILL", "KILL"), true);
    assert.equal(confirmWordMatches("kill", "KILL"), false);
    assert.equal(confirmWordMatches("KILL ", "KILL"), false);
    assert.equal(confirmWordMatches(" KILL", "KILL"), false);
    assert.equal(confirmWordMatches("", "KILL"), false);
  });
});

describe("currentStateLine", () => {
  it("names the live switch and an engaged reason", () => {
    assert.equal(currentStateLine({ engaged: false, known: true }), "Kill-Switch ไม่ทำงานอยู่");
    assert.equal(currentStateLine({ engaged: true, known: true, reason: null }), "Kill-Switch ทำงานอยู่");
    assert.equal(
      currentStateLine({ engaged: true, known: true, reason: "drawdown" }),
      "Kill-Switch ทำงานอยู่ (drawdown)",
    );
    assert.equal(currentStateLine({ engaged: true, known: false }), "ตอนนี้: ไม่ทราบสถานะ");
  });
});

describe("killStep2", () => {
  it("asks for the server word before engaging", () => {
    const step = killStep2(
      {
        action: "on",
        confirm_word: "STOP",
        current: { engaged: false, known: true, reason: null },
      },
      null,
    );
    assert.equal(step.title, "ยืนยันอีกครั้ง: เปิด Kill-Switch");
    assert.equal(step.tone, "danger");
    assert.equal(step.typedWord, "STOP");
    assert.equal(step.typedWordLabel, "พิมพ์ STOP เพื่อยืนยัน");
    assert.equal(step.confirmLabel, "ยืนยันอีกครั้ง");
    assert.equal(step.readonlyReason, null);
    assert.ok(step.lines.some((line) => line.includes("Kill-Switch ไม่ทำงานอยู่")));
  });

  it("shows the current state and the step-1 reason when clearing", () => {
    const step = killStep2(
      {
        action: "off",
        confirm_word: "KILL",
        current: { engaged: true, known: true, reason: "drawdown" },
      },
      "reviewed the halt",
    );
    assert.equal(step.title, "ยืนยันอีกครั้ง: ปลด Kill-Switch");
    assert.equal(step.typedWord, null);
    assert.equal(step.readonlyReason, "reviewed the halt");
    assert.equal(step.confirmLabel, "ยืนยันอีกครั้ง");
    assert.ok(step.lines.some((line) => line.includes("Kill-Switch ทำงานอยู่") && line.includes("drawdown")));
  });
});

describe("confirmExpiresAtMs", () => {
  it("starts the server TTL when the prepare response arrives", () => {
    assert.equal(confirmExpiresAtMs(60, 10_000), 70_000);
    assert.deepEqual(confirmExpiry(confirmExpiresAtMs(60, 10_000), 10_000), {
      expired: false,
      remainingSec: 60,
    });
    assert.deepEqual(confirmExpiry(confirmExpiresAtMs(15, 5_000), 19_000), {
      expired: false,
      remainingSec: 1,
    });
  });
});

describe("confirmExpiry", () => {
  it("expires at the deadline and counts whole seconds up", () => {
    assert.deepEqual(confirmExpiry(1_000, 1_000), { expired: true, remainingSec: 0 });
    assert.deepEqual(confirmExpiry(1_000, 1_001), { expired: true, remainingSec: 0 });
    assert.deepEqual(confirmExpiry(2_500, 1_000), { expired: false, remainingSec: 2 });
    assert.equal(CONFIRM_EXPIRED_TEXT, "หมดเวลา — กดปุ่มใหม่อีกครั้ง");
  });
});

describe("killRefusalMessage", () => {
  it("shows the server detail", () => {
    const detail = KILL_ERROR_TEXT.confirm_token_required;
    assert.equal(
      killRefusalMessage({ ok: false, error: "confirm_token_required", detail }, "", 400),
      detail,
    );
  });

  it("maps a known code when detail is missing", () => {
    assert.equal(
      killRefusalMessage({ error: "confirm_state_changed" }, "", 409),
      KILL_ERROR_TEXT.confirm_state_changed,
    );
    assert.equal(killErrorText("confirm_token_expired"), KILL_ERROR_TEXT.confirm_token_expired);
    assert.equal(killErrorText("nope"), null);
  });

  it("keeps an unrelated error string", () => {
    assert.equal(
      killRefusalMessage({ error: "live_trading requires WEB_BASIC_AUTH_USER and WEB_BASIC_AUTH_PASSWORD" }, "", 403),
      "live_trading requires WEB_BASIC_AUTH_USER and WEB_BASIC_AUTH_PASSWORD",
    );
  });
});

describe("owner copy", () => {
  it("does not tell the owner to retry", () => {
    const blob = [
      CONFIRM_EXPIRED_TEXT,
      KILL_CONFIRM_FAILED_TEXT,
      ...Object.values(KILL_ERROR_TEXT),
    ].join("\n");
    assert.equal(blob.includes("ลองใหม่"), false);
    assert.equal(blob.toLowerCase().includes("retry"), false);
  });
});
