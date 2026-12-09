import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { appNav } from "./AppShell.tsx";

describe("appNav", () => {
  it("shows one Partner item and no Admin item", () => {
    const partners = appNav.filter((item) => item.to === "/partner");
    assert.equal(partners.length, 1);
    assert.equal(partners[0]?.label, "Partner");
    assert.equal(
      appNav.some((item) => item.to === "/admin" || item.label === "Admin"),
      false,
    );
  });
});
