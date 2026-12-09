// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import { canonicalThb } from "./depositAmount.ts";

test("accepts up to 2 decimals and normalises", () => {
  assert.deepEqual(canonicalThb("1,800.5"), { ok: true, satang: 180050, thb: 1800.5, text: "1800.50" });
  assert.deepEqual(canonicalThb("1800.000"), { ok: true, satang: 180000, thb: 1800, text: "1800.00" });
  assert.deepEqual(canonicalThb(" 0050 "), { ok: true, satang: 5000, thb: 50, text: "50.00" });
  assert.equal(canonicalThb("10000000").ok, true);
});

test("rejects more than 2 decimals (server: bad_amount_precision)", () => {
  for (const raw of ["1800.004", "0.001", "100.123"]) {
    assert.deepEqual(canonicalThb(raw), { ok: false, reason: "bad_amount_precision" }, raw);
  }
});

test("rejects above the ceiling (server: above_max_deposit)", () => {
  for (const raw of ["10000000.01", "99999999999999999999", "20000000"]) {
    assert.deepEqual(canonicalThb(raw), { ok: false, reason: "above_max_deposit" }, raw);
  }
  assert.deepEqual(canonicalThb("150", 100), { ok: false, reason: "above_max_deposit" });
});

test("rejects junk, zero, negatives and exponents", () => {
  for (const raw of ["abc", "-5", "1e5", "NaN", "Infinity", "1.2.3", "0", "0.00", "."]) {
    const out = canonicalThb(raw);
    assert.equal(out.ok, false, raw);
  }
  assert.deepEqual(canonicalThb(""), { ok: false, reason: "empty" });
});
