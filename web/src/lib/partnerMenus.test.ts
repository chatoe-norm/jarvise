import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { partnerMenuEntries, webApprovalActions } from "./partnerMenus.ts";

describe("partnerMenuEntries", () => {
  it("opens the same deposit draft as the old button", () => {
    const dep = partnerMenuEntries("Ada", "default").find((entry) => entry.label === "ฝาก");
    assert.deepEqual(dep?.draft, { kind: "dep", name: "Ada", amount: "" });
  });

  it("hides the share item for the admin row", () => {
    assert.equal(
      partnerMenuEntries("Ada", "admin").some((entry) => entry.label === "ตั้งส่วนแบ่ง"),
      false,
    );
    assert.equal(
      partnerMenuEntries("Ada", "override").some((entry) => entry.draft.kind === "share"),
      true,
    );
  });
});

describe("webApprovalActions", () => {
  it("disables approve and reject while the account list is stale", () => {
    const locked = webApprovalActions("pending", true);
    assert.deepEqual(
      locked.map((item) => item.status),
      ["approved", "rejected"],
    );
    assert.equal(
      locked.every((item) => item.disabled),
      true,
    );
    assert.equal(
      webApprovalActions("pending", false).every((item) => item.disabled),
      false,
    );
  });
});
