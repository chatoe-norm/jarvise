import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  ADMIN_OVERVIEW_POLL_MS,
  ADMIN_POLL_MS,
  ADMIN_TABS,
  adminPollMs,
  refreshOnVisible,
  RefreshGate,
  accountBanner,
  defaultAdminTab,
  fmtNav,
  fmtUnits,
  fmtUsdt,
  partnerMoney,
  showInitAction,
  verifyLabel,
  adminPostHeaders,
  buildCommand,
  countdownLabel,
  type AdminOverview,
} from "./adminPartner.ts";

describe("fmtUsdt", () => {
  it("floors to cents and groups thousands", () => {
    assert.equal(fmtUsdt("1000"), "1,000.00");
    assert.equal(fmtUsdt("1.239"), "1.23");
    assert.equal(fmtUsdt("-1.239"), "-1.23");
    assert.equal(fmtUsdt("-0.004"), "0.00");
    assert.equal(fmtUsdt("0"), "0.00");
    assert.equal(fmtUsdt(null), "—");
  });
});

describe("fmtNav and fmtUnits", () => {
  it("floors nav to 6 places and units to 4", () => {
    assert.equal(fmtNav("1.0000009"), "1.000000");
    assert.equal(fmtNav("1"), "1.000000");
    assert.equal(fmtUnits("1000.12349"), "1,000.1234");
  });
});

describe("defaultAdminTab", () => {
  it("reads the hash and falls back to overview", () => {
    assert.equal(defaultAdminTab("#due"), "due");
    assert.equal(defaultAdminTab("KYC"), "kyc");
    assert.equal(defaultAdminTab("#accounts"), "accounts");
    assert.equal(defaultAdminTab("#commands"), "commands");
    assert.equal(defaultAdminTab("#settings"), "settings");
    assert.equal(defaultAdminTab("#nope"), "overview");
    assert.equal(defaultAdminTab(""), "overview");
  });

  it("keeps the Thai tab order", () => {
    assert.deepEqual(
      ADMIN_TABS.map((tab) => tab.label),
      ["ภาพรวม", "บัญชีเว็บ", "ค้างจ่าย", "ปิดแล้ว", "KYC", "ตรวจสมุด", "คำสั่งจากเว็บ", "ตั้งค่า"],
    );
  });
});

describe("overview banners", () => {
  it("shows the read failure and hides partner money", () => {
    const data = {
      account_ok: false,
      error_text: "อ่านยอดไม่ได้",
      show_valuation: false,
    } as AdminOverview;
    assert.equal(accountBanner(data), "อ่านยอดไม่ได้");
    assert.equal(partnerMoney("1000", false), "—");
    assert.equal(partnerMoney(null, true), "—");
    assert.equal(partnerMoney("2160", true), "2,160.00");
  });

  it("polls on the same interval as the dashboard", () => {
    assert.equal(ADMIN_POLL_MS, 30_000);
  });

  it("polls the overview every 5 minutes because each read runs a Binance transfer audit", () => {
    assert.equal(ADMIN_OVERVIEW_POLL_MS, 300_000);
    assert.equal(adminPollMs("overview"), 300_000);
    for (const tab of ["accounts", "due", "closed", "kyc", "verify", "commands", "settings"] as const) {
      assert.equal(adminPollMs(tab), 30_000);
    }
  });
});

describe("verifyLabel", () => {
  it("names a code without inventing an amount", () => {
    assert.equal(verifyLabel("units_fold"), "หน่วยไม่พับตรง");
    assert.equal(verifyLabel("I2"), "โซ่หน่วยรวม");
  });
});

describe("partner command forms", () => {
  it("sends the admin header on every post", () => {
    assert.deepEqual(adminPostHeaders(), {
      "Content-Type": "application/json",
      "X-Jarvise-Admin": "1",
    });
  });

  it("shows ตั้งต้น only before the ledger has events", () => {
    assert.equal(showInitAction(false), true);
    assert.equal(showInitAction(true), false);
  });

  it("counts down a gated command", () => {
    assert.equal(countdownLabel(90_000, 0), "01:30");
    assert.equal(countdownLabel(1_000, 5_000), "00:00");
  });

  it("builds the cost body and drops a blank owner tran id", () => {
    assert.deepEqual(buildCommand({ cmd: "cost", name: "Bob", new_cost: "10", reason: "ปรับตามยอดจริง" }), {
      cmd: "cost",
      name: "Bob",
      new_cost: "10",
      reason: "ปรับตามยอดจริง",
    });
    assert.deepEqual(buildCommand({ cmd: "owner", side: "wd", amount: " 5 ", tran_id: "  " }), {
      cmd: "owner",
      side: "wd",
      amount: "5",
    });
  });
});

describe("RefreshGate", () => {
  it("a refresh for a tab the owner left neither runs nor invalidates the current tab", () => {
    const gate = new RefreshGate();
    const overview = gate.begin("overview", "overview");
    assert.notEqual(overview, null);
    // Owner switches to "due"; the due refresh starts.
    const due = gate.begin("due", "due");
    assert.notEqual(due, null);
    // A command submitted on overview finishes and asks to refresh the old tab.
    assert.equal(gate.begin("overview", "due"), null);
    // The due refresh is still the current one; the late overview answer is stale.
    assert.equal(gate.isCurrent(due as number, "due", "due"), true);
    assert.equal(gate.isCurrent(overview as number, "overview", "due"), false);
  });

  it("an older overlapping poll on the same tab is stale", () => {
    const gate = new RefreshGate();
    const first = gate.begin("kyc", "kyc") as number;
    const second = gate.begin("kyc", "kyc") as number;
    assert.equal(gate.isCurrent(first, "kyc", "kyc"), false);
    assert.equal(gate.isCurrent(second, "kyc", "kyc"), true);
  });
});

describe("refreshOnVisible", () => {
  it("skips the overview audit when the last overview read is under a minute old", () => {
    assert.equal(refreshOnVisible("overview", 1_000_000, 1_030_000), false);
    assert.equal(refreshOnVisible("overview", 1_000_000, 1_060_000), true);
    assert.equal(refreshOnVisible("overview", null, 1_000_000), true);
    assert.equal(refreshOnVisible("due", 1_000_000, 1_000_001), true);
  });
});
