import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { approveConfirmBody } from "./approvalConfirm.ts";

describe("approveConfirmBody", () => {
  it("keeps the paper open line for a non-FLAT card", () => {
    assert.equal(approveConfirmBody("LONG", false), "ระบบจะจำลองการเปิดไม้ตามการ์ดนี้");
    assert.equal(approveConfirmBody("short", false), "ระบบจะจำลองการเปิดไม้ตามการ์ดนี้");
  });

  it("says a real open when live trading is on", () => {
    assert.equal(approveConfirmBody("LONG", true), "ระบบจะส่งคำสั่งเปิดไม้จริงตามการ์ดนี้");
  });

  it("says a simulated close for FLAT on paper", () => {
    assert.equal(approveConfirmBody("FLAT", false), "ระบบจะจำลองการปิดไม้ตามการ์ดนี้");
  });

  it("says a real close for FLAT when live trading is on", () => {
    assert.equal(approveConfirmBody("FLAT", true), "ระบบจะส่งคำสั่งปิดไม้จริงตามการ์ดนี้");
  });

  it("treats the FLAT action case-insensitively", () => {
    assert.equal(approveConfirmBody("flat", false), "ระบบจะจำลองการปิดไม้ตามการ์ดนี้");
    assert.equal(approveConfirmBody("Flat", true), "ระบบจะส่งคำสั่งปิดไม้จริงตามการ์ดนี้");
  });
});
