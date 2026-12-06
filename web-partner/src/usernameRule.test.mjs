// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  USERNAME_ASCII_RE,
  USERNAME_INVALID_CHARS_TH,
  usernameCharsetOk,
  usernameHint,
} from "./usernameRule.ts";

test("accepts English letters and digits only", () => {
  for (const name of ["Chana", "toto99", "ABC123", "  Nicha  "]) {
    assert.equal(usernameCharsetOk(name), true, name);
    assert.equal(USERNAME_ASCII_RE.test(name.trim()), true, name);
  }
});

test("rejects Thai, symbols, space, emoji, and fullwidth", () => {
  for (const name of ["ทดสอบ", "a.b", "a_b", "a-b", "a b", "😀", "ａｄｍｉｎ", "ﬁle"]) {
    assert.equal(usernameCharsetOk(name), false, name);
  }
  assert.equal(usernameCharsetOk(""), false);
  assert.equal(usernameCharsetOk("   "), false);
});

test("hint uses the server min and max", () => {
  assert.equal(usernameHint(3, 24), "ภาษาอังกฤษและตัวเลขเท่านั้น 3–24 ตัว");
  assert.equal(usernameHint(5, 8), "ภาษาอังกฤษและตัวเลขเท่านั้น 5–8 ตัว");
  assert.equal(
    USERNAME_INVALID_CHARS_TH,
    "ใช้ได้เฉพาะตัวอักษรภาษาอังกฤษ (A-Z, a-z) และตัวเลข (0-9) เท่านั้น",
  );
});
