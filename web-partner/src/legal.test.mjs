// Run: npm test (node --test; Node strips the TypeScript types).
import assert from "node:assert/strict";
import { test } from "node:test";

import { buildTerms } from "./legal.ts";

test("buildTerms fills min deposit, fee %, and partner % from meta", () => {
  const doc = buildTerms({
    terms_version: "2026-12-15",
    min_deposit_usdt: "75",
    fee_default_pct: "40",
    min_withdraw_usdt: "12",
    min_convert_usdt: "11",
    close_min_days: 45,
    request_ttl_hours: 12,
  });
  const depositItem = doc.sections
    .flatMap((s) => s.items)
    .find((item) => item.includes("ฝากขั้นต่ำ"));
  const shareItem = doc.sections
    .flatMap((s) => s.items)
    .find((item) => item.includes("ผู้ให้บริการได้ส่วนแบ่ง"));
  assert.ok(depositItem?.includes("75 USDT"), depositItem);
  assert.ok(shareItem?.includes("40%"), shareItem);
  assert.ok(shareItem?.includes("60%"), shareItem);
  assert.equal(doc.heading.includes("2026-12-15"), true);
});

test("buildTerms uses defaults when meta is missing", () => {
  const doc = buildTerms(null);
  const depositItem = doc.sections
    .flatMap((s) => s.items)
    .find((item) => item.includes("ฝากขั้นต่ำ"));
  const shareItem = doc.sections
    .flatMap((s) => s.items)
    .find((item) => item.includes("ผู้ให้บริการได้ส่วนแบ่ง"));
  assert.ok(depositItem?.includes("100 USDT"), depositItem);
  assert.ok(shareItem?.includes("50%"), shareItem);
  assert.ok(shareItem?.includes(" พาร์ทเนอร์ได้ 50%"), shareItem);
});

test("buildTerms discloses custody and unit NAV model", () => {
  const doc = buildTerms(null);
  const custody = doc.sections.find((s) => s.title.includes("การเก็บรักษาเงินและการคิดมูลค่า"));
  assert.ok(custody, "missing custody section");
  const custodySentence = custody.items.find((item) =>
    item.includes("รวมอยู่ในบัญชีเทรดชื่อเจ้าของพอร์ตบน exchange"),
  );
  assert.ok(custodySentence, custody?.items.join(" | "));
});
