import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { formatUnitsE8 } from "./partnerUnits.ts";

describe("formatUnitsE8", () => {
  it("formats whole and fractional units", () => {
    assert.equal(formatUnitsE8(100_000_000), "1");
    assert.equal(formatUnitsE8(123_456_789), "1.23456789");
    assert.equal(formatUnitsE8(150_000_000), "1.5");
  });

  it("keeps small values and groups thousands", () => {
    assert.equal(formatUnitsE8(1), "0.00000001");
    assert.equal(formatUnitsE8(0), "0");
    assert.equal(formatUnitsE8(123_456_700_000_000), "1,234,567");
  });

  it("handles negatives and non-finite input", () => {
    assert.equal(formatUnitsE8(-250_000_000), "-2.5");
    assert.equal(formatUnitsE8(Number.NaN), "—");
  });
});
